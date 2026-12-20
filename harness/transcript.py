"""The transcripts of an agent run (stdlib only): Pi's event stream and the runner's stderr, each gzipped to its own file
beside the record as it arrives, with keys and this machine's home folder taken out.

A file is new at every launch ("xb") and is never renamed. Every piece is followed by a sync flush, so that what a
killed harness leaves can be read up to its last complete line. The compressed size is capped: the start is kept, and
a "transcript_cut" line marks the place.
"""
import os
import re
import secrets
import sys
import threading
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import client as C       # noqa: E402
import relay as RL       # noqa: E402
import run as R          # noqa: E402

TRANSCRIPT_CAP = 256 << 20      # most bytes of one file, compressed
PIECE = 64 << 10                # most taken or compressed in one go
NUMBERS = 4096                  # most of a run of numbers held back past the rest, for a mount-table line
CUT_ROOM = 1024                 # kept below the cap, past one piece, for the two marks and the end of the gzip stream
CUT_MARK = b'{"type":"transcript_cut"}\n'
CUT_END = b'{"type":"transcript_cut","dropped_bytes":%d}\n'


class TranscriptError(Exception):
    """A transcript could not be opened. The message holds no path."""


def _describe(exc):
    """What went wrong, without the path that str() of an OSError holds."""
    return "%s: %s" % (type(exc).__name__, exc.strerror) if isinstance(exc, OSError) else type(exc).__name__


def _write_all(out, data):
    view = memoryview(data)
    while view:
        view = view[out.write(view):]


class TranscriptWriter:
    """One transcript file. write() and close() never raise: `error` says what failed, and nothing more is written.

    `redact` is client._Redactor and `scrub` relay._host_scrubber(); what is written is what redact() and then the
    scrubber's rules for JSON text would give for the whole stream, however it arrives. The holds of the two are the
    longest texts they can match. A home path is told by what follows it, which may be the key, so that much of an
    unfinished line, both added together, is held back, as it came, until more arrives. `cut` and `dropped` tell of the cap,
    `late` counts the bytes given after close()."""

    def __init__(self, path, redact, scrub):
        self.name = os.path.basename(path)
        self.cut, self.dropped, self.error, self.late = False, 0, None, 0
        self._redact, self._scrub = redact, scrub
        self._hold = redact.hold + scrub.json_hold
        self._keys = [(form, re.compile(re.escape(form))) for form in redact.forms]
        self._before, self._held = b"", b""     # the end of what has been settled, as written, for the rules that look back
        self._written, self._newline, self._closed = 0, True, False
        self._lock = threading.Lock()
        try:
            self._out = open(path, "xb", buffering=0)
            try:
                self._pack = zlib.compressobj(6, zlib.DEFLATED, 31)      # 31: with a gzip header
                self._put(b"")
            except BaseException:
                self._out.close()
                raise
        except (OSError, zlib.error) as exc:
            raise TranscriptError(_describe(exc)) from None

    def write(self, data):
        with self._lock:
            if self._closed:
                self.late += len(data)
                return
            if self.error is not None:
                return
            try:
                for at in range(0, len(data), PIECE):
                    if self.cut:                        # nothing more is decoded or scrubbed
                        self.dropped += len(data) - at
                        break
                    self._feed(data[at:at + PIECE])
            except Exception as exc:
                self.error = _describe(exc)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self.error is None:
                    # a stream that ends part-way through a key leaves no start of it
                    before, text = self._window(b"")
                    out = self._settle(text, len(before), len(text))[0]
                    self._emit(self._encode(self._redact.drop_partial(out)))
                    if self.cut:
                        self._put(CUT_END % self.dropped)
                    self._send(self._pack.flush(zlib.Z_FINISH))
            except Exception as exc:
                self.error = _describe(exc)
            try:
                self._out.close()
            except OSError as exc:
                self.error = self.error or _describe(exc)

    def _window(self, data):
        """(what was written before what is held, and that, what is held and `data` as one text)."""
        # surrogateescape: bytes that are not UTF-8 come out as they went in
        before = self._before.decode("utf-8", "surrogateescape")
        return before, before + (self._held + data).decode("utf-8", "surrogateescape")

    def _settle(self, text, start, end):
        """(what to write for text[start:stop], stop), where stop is `end` or, if a key or a rule's match lies across
        it, the start of that match. The rules see all of `text`, so that what they look at on either side is there."""
        rules = [(pattern, C.REDACTED) for form, pattern in self._keys if form in text]      # the keys first
        rules += self._scrub.json_rules_for(text)
        while end > start:
            out, cut = text, end            # out[cut:] stays text[end:]: only what ends before the cut is replaced
            for pattern, neutral in rules:
                parts, done, shift = [], 0, 0
                # also past the cut: what a later rule looks ahead at is then what it will be when written
                for match in pattern.finditer(out, start):
                    if match.start() < cut < match.end():
                        break
                    new = match.expand(neutral)
                    parts += (out[done:match.start()], new)
                    done = match.end()
                    if done <= cut:
                        shift += len(new) - len(match[0])
                else:
                    out, cut = "".join(parts) + out[done:], cut + shift
                    continue
                end -= cut - match.start()              # and again from the text as it came
                break
            else:
                return out[start:cut], end
        return "", start

    @staticmethod
    def _encode(text):
        return text.encode("utf-8", "surrogateescape")

    def _feed(self, data):
        before, text = self._window(data)
        # no match spans a line end, and what a rule looks ahead at is there before one
        end = max(text.rfind("\n") + 1, len(text) - self._hold, len(before))
        # A rule for a mount-table line ("98:0 /name") matches numbers of any length. A cut inside them would leave the
        # rest of the line with no start to be known by, so it goes back before them.
        floor = max(end - NUMBERS, len(before))
        while end > floor and (text[end - 1] in ": \\/" or text[end - 1].isdecimal()):
            end -= 1
        out, end = self._settle(text, len(before), end)
        self._before = self._encode((before + out)[-RL.JSON_LOOK_BACK:])
        self._held = self._encode(text[end:])
        self._emit(self._encode(out))
        if self.cut:
            self.dropped += len(self._held)
            self._held = b""

    def _emit(self, data):
        for at in range(0, len(data), PIECE):
            if not self.cut and self._written >= TRANSCRIPT_CAP - (PIECE + CUT_ROOM):
                self._put((b"" if self._newline else b"\n") + CUT_MARK)
                self.cut = True
            if self.cut:
                self.dropped += len(data) - at
                return
            self._put(data[at:at + PIECE])

    def _put(self, data):
        self._send(self._pack.compress(data) + self._pack.flush(zlib.Z_SYNC_FLUSH))
        if data:
            self._newline = data.endswith(b"\n")

    def _send(self, data):
        _write_all(self._out, data)
        self._written += len(data)


def open_pair(rec_path, redact, scrub):
    """(the events writer, the stderr writer) of one launch, named after the record at `rec_path`. Raises
    TranscriptError; a first file already made then stays, holding no text."""
    stem = "%s.%s-%s" % (rec_path[:-len(".json")], R.file_stamp(), secrets.token_hex(4))
    events = TranscriptWriter(stem + ".events.jsonl.gz", redact, scrub)
    try:
        errors = TranscriptWriter(stem + ".stderr.log.gz", redact, scrub)
    except TranscriptError:
        events.close()
        raise
    return events, errors

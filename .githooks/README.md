# Maintainer note: the secret check

This is for people who push to this repository. Using the benchmark does not need it.

## Install (once per clone)

    .githooks/install

This writes a small `pre-push` stub into the clone's own hooks folder, shared by
its linked worktrees. The stub runs `.githooks/pre-push` from the checked-out
tree. If that tree does not have it, or it is not executable, the push is
blocked, including a branch deletion: check out a branch that has it.

Running the script again is safe. It removes `core.hooksPath = .githooks` from
this clone, the earlier way of installing. It refuses, and changes nothing, if
there is no work tree, if a different `pre-push` hook is already there, or if
`core.hooksPath` is set in any other way (remove it yourself). It looks for
that in the configuration of every worktree of this clone, and in every file
named by `include.path` or `includeIf.<condition>.path`, whether or not the
condition holds now. It also refuses if a worktree or such a file cannot be
checked (for a deleted worktree, run `git worktree prune`). A named file that
does not exist is only noted, because git skips it too; if it is created later
and sets `core.hooksPath`, the hook is bypassed.

Needs `git`, `python3` and gitleaks: either a working `gitleaks`
on the path, or [mise](https://mise.jdx.dev/), which the hook calls as
`mise x gitleaks@8.30.1 -- gitleaks`.

## Supply the two private lists

Put these in the repository root. Git ignores both. A symbolic link to a copy
kept elsewhere is fine. In a linked worktree, a list that is not at its root is
taken from the main worktree. The check fails if either is missing or empty;
an empty or broken list in a linked worktree is not passed over.

`private-words.local`, one term per line:

    # comment
    exampleword            whole word; "_" and punctuation end a word
    re:example[-_ ]?name   regular expression

Case is ignored. Do not put comments after a term on the same line.

`leave-out.local`, one entry per line:

    sha256:<64 hex digits>      content of a file that must not be published
    name:<file name>            its base name, anywhere (case ignored)
    path:<folder/file name>     a path ending, for base names that are too common
    func:<identifier>           a function name from that code (case matters)

## What the hook checks

Every commit in a push that the destination does not have yet, not only the
newest one. The hook asks the destination for its refs (`git ls-remote` on the
push URL); local remote-tracking branches are not trusted. If it cannot ask, or
the answer is not as expected, or git would rewrite that URL, it says so and
checks more history instead. In those commits it runs:

- gitleaks on all new file contents, commit messages and tag messages;
- the word list on file contents, file paths, ref names, commit and tag
  messages, and author, committer and tagger identities;
- the leave-out list on file contents and paths;
- the inside of gzip, bzip2, xz, zip and tar files. Other compressed formats
  (and PDF) are refused, because they cannot be looked into.

Any error blocks the push. There is no allow comment or ignore file.

## Check text or files by hand

    harness/tools/check_text PATH [PATH...]

Runs the word check (not gitleaks, not the leave-out list) on files or folders,
including inside archives. Use it on issue, pull request and release text before
posting, and on the test download before release. `--words FILE` selects another
list. Exit status: 0 clean, 1 words found, 2 the check could not be completed.

When building a tar file for release, add `--owner=0 --group=0 --numeric-owner`,
so that your user name is not stored in it.

## Recheck all history

A push skips what the destination already has. After adding to either list, push
everything to a new, empty bare repository on your own disk, so that the hook
runs both lists and gitleaks over the whole history. From the top of the work
tree:

    mkdir -p .scratch
    new=$(mktemp -d .scratch/recheck.XXXXXX)
    git init --quiet --bare "$new"
    git push "$new" 'refs/heads/*:refs/heads/*' 'refs/tags/*:refs/tags/*' 'refs/remotes/*:refs/remotes/*'

This covers local branches, tags and remote-tracking branches as last fetched
(run `git fetch --all --tags` first). It does not cover stashes, notes or other
refs. Use a new folder each time, since anything already in it is skipped, and
delete it afterwards.

## What it cannot catch

The check is a backstop. The main control is copying only files on an allowed
list, and reading them through.

- `git push --no-verify`, a clone without the install step, and a stub that has
  since been removed or edited.
- `core.hooksPath` set after the install, in any git configuration, environment
  variable or command line (including a new worktree's own configuration, or an
  included file created later): git then does not run the stub.
- A checked-out branch with an older or altered copy of the check: that copy is
  what runs.
- Anything published without a push: web edits, issue and pull request text,
  releases and uploads.
- Text that is encoded, split across lines, misspelt, inside images, or
  compressed in a way not recognised.
- A left-out file that has been edited and renamed, with its listed function
  names changed.
- Function names in commit messages.
- History the destination already has is not checked again by a push. After
  adding to a list, recheck all history as above. (A merge or an edit that
  carries such a file into a new commit is still checked.)
- A destination ref you have not fetched cannot be matched to local history, so
  history behind it may be checked again.

## Tests

    python3 -m unittest discover -s harness/tests -p 'test_secret_check.py'

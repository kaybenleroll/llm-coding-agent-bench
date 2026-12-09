# Status reporting for autonomous runs

An autonomous run reports in two places.

## Private: `.scratch/status.md`

- Private. Never committed (`.scratch/` is ignored).
- Update it after every issue.
- Sections, in this order:
  - **done**: issues finished, with the commit or PR.
  - **running**: the issue in progress.
  - **assumptions**: choices made where the plan was silent.
  - **stopped-on**: the stop condition hit, if any.

## Public: comment on #1

- Post a short comment on #1 at the end of each unit and at any stop.
- Pass the text through `harness/tools/check_text` first. Post only if it is clean.
- Keep it factual: what finished, the PR link, and why the run stopped if it did.
- Do not include private paths, list contents or anything from `.scratch/status.md` that is not needed.

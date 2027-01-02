---
status: approved
issue: 1928
intent: intent/2026-12-25-1928-unique-temp-names.md
---

# Spec: unique temporary names through `core.file_utils.atomic_write`

## Design

`atomic_write` in `apps/backend/core/file_utils.py` already writes a uniquely
named file in the target folder, renames it and removes it on error. The six
writers use it. Two gaps in the helper are closed first:

- **Mode.** `mkstemp` creates `0600`. The six writers create `0666` less the
  umask today. A keyword `perms`, default `0o600`, is passed to `os.open` with
  `O_CREAT | O_EXCL` in the opener of `open()`; the six pass `0o666`. The kernel applies the umask. The
  name is `.<target>.tmp.<16 hex>`. Existing callers keep `0600`.
- **Failed rename.** `os.replace` sits in the `else` branch, so a failed rename
  leaves the temporary file. It moves inside the `try`.
- **Interrupt.** Cleanup catches `BaseException`, not `Exception`, so Ctrl-C and
  `SystemExit` also remove the temporary file. The one handler also covers
  opening the file; `open()` closes the descriptor itself if it fails, so the
  helper never closes it by hand. The error is raised again.

Content is unchanged: the same `json.dumps` arguments, and no fsync before or
after. The explicit UTF-8 encoding changes no bytes: five writers emit ASCII
(`ensure_ascii` is left at its default), and the catalog already wrote UTF-8.

## Alternatives rejected

- A unique name in each of the six places: six copies of what the helper does.
- `write_json_atomic`: its output differs (`ensure_ascii=False`, no
  `sort_keys`, a fallback for unknown types).
- `mkstemp` then `chmod`: needs the umask, which can only be read by setting it
  for the whole process.
- Locking: the issue is mixed data, not update order.

## Risks

- A killed process now leaves a `.<target>.tmp.<hex>` file that the next write
  does not overwrite. The names are hidden and match no `*.json` listing.
- `atomic_write` has other callers. They keep their mode; they gain cleanup
  after a failed rename or an interrupt.

## Verification

`tests/test_atomic_temp_names.py`, all six writers:

- O1: two threads held at the rename, both must succeed.
- O2: the rename fails; the old file stays and no temporary file is left. The
  same when the `with` body raises `OSError` or `KeyboardInterrupt`, and when
  opening fails (an unknown `encoding`, `LookupError`).
- O3: with umask `022` the file is `0644`; the helper's default stays `0600`.

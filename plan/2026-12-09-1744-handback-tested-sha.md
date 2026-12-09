---
status: draft
issue: 1744
spec: spec/2026-12-09-1744-handback-tested-sha.md
coders:
  1: agy # owner rule (2026-11-20 and 2026-12-09): agy or Codex implement; Codex out of quota until 2026-12-10 23:52
tiers:
  1: "standard — one helper and two payload fields in send.py, with tests"
reviewers:
  - agy (plan) # agent-team: the step is not light; Codex out of quota
  - claude (diff) # a provider other than the implementer (agy)
files:
  - apps/backend/agents/handback/send.py
  - tests/test_handback_send.py
  - intent/2026-12-09-1744-handback-tested-sha.md
  - spec/2026-12-09-1744-handback-tested-sha.md
  - plan/2026-12-09-1744-handback-tested-sha.md
dependencies: []
---

# Plan: TFactory's handback names the commit it tested

TFactory, branch `fix/1744-handback-tested-sha`, base `dev`. Step 1 is handed to agy.

## Decisions carried from the spec

- **The tested commit is `context/source.json["source_sha"]`.** The planner's drift guard (`apps/backend/agents/planner.py:1071-1140`) guarantees every run, reruns included, verifies exactly that commit. Never read `status.json["git_writer"]`, which is TFactory's own write-back.
- **In `apps/backend/agents/handback/send.py`:**
  - Add `_tested_sha(spec: Path) -> str | None` near `_correlation_key_for`. It reads `spec / "context" / "source.json"` with `json.loads`, takes `source_sha`, and returns it lower-cased when `re.fullmatch(r"[0-9a-fA-F]{40}", value)` matches. Otherwise, and on `OSError`, `ValueError` or `TypeError`, it returns `None`.
  - In `send_correction` (payload at lines 282-299), add `"tested_sha": tested_sha`, where `tested_sha = _tested_sha(spec)` is computed once next to `correlation_key`. Add it to `json_doc` (lines 260-267) as well.
  - In `default_sender` (body at lines 180-196), add `"tested_sha": payload.get("tested_sha")` with a one-line comment: the commit the failing run verified (AIFactory#2178); AIFactory rejects a stale one, and null means unknown.
- **No resend logic.** AIFactory's stale reply is kept in `SendResult.response` as today.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Every live handback POST carries the tested 40-hex commit | tests/test_handback_send.py: payload and default_sender body carry source_sha | pre-merge |
| O2 Never the write-back commit; omitted when unknown or malformed | tests/test_handback_send.py: git_writer SHA never sent; missing or bad source_sha gives None | pre-merge |

## Steps

1. Add the tests to `tests/test_handback_send.py` and run them red. Then change `send.py`.
   - `test_send_payload_carries_tested_sha_from_source`: write `context/source.json` with `source_sha` = 40 upper-case hex characters, and write `status.json` with `{"git_writer": {"commit_sha": "<another 40-hex>"}}`. Capture the payload with `sender_fn`, as `test_send_payload_carries_self_callback` (around line 78) does. Assert `payload["tested_sha"]` equals the lower-cased `source_sha` and is not the write-back SHA. Assert `findings/handback_request.json` has the same `tested_sha`.
   - `test_tested_sha_is_none_when_unknown`, parametrised over no `source.json`, `source.json` without `source_sha`, and a 39-character value. `payload["tested_sha"] is None`.
   - Extend or copy `test_default_sender_forwards_callback_fields` (around line 96): the POST body has `tested_sha`.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_handback_send.py ../../tests/test_handback_283.py ../../tests/test_handback_loop.py ../../tests/test_handback_request.py ../../tests/test_handback_webhook.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/backend/agents/handback/send.py tests/test_handback_send.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/backend/agents/handback/send.py tests/test_handback_send.py
   ```
   Deps: none
   Traps:
   - The worktree has no venv. Use `/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin`.
   - `send_correction` posts only when `dry_run=False` and `confirm=True`. The capture tests must pass both.
   - Look at how the existing tests in this file build `spec_dir` (`SOURCE` at line 16, `_request()` at line 33) and reuse them. `source.json` goes under `<spec>/context/`.
   - `re` may not be imported in `send.py` yet.
   - Check for a ruff config the repo uses for `tests/`, and run ruff the way CI does (`.github/workflows`), if that differs.

## Tests

The step 1 commands. All pass.

## Post-merge

1. Close #1744. AIFactory may now make `tested_sha` required (a separate AIFactory change, per #2178).

## Rollback

Revert the squash commit on `dev`. AIFactory accepts handbacks without `tested_sha`.

## Deviations

None yet.

## Evidence

## Review triage

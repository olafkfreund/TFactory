---
status: approved
issue: 1906
author: Olaf Krasicki-Freund
---

# Intent: the hand-back works for verify Jobs

## Problem

With `TFACTORY_VERIFY_EXEC=kubejob` the Triager runs in a verify Job. The Job
gets a fixed list of variables (`agents/verify_dispatch.py`). No
`TFACTORY_HANDBACK_*` variable is on it.

- `TFACTORY_HANDBACK_SEND=1` on the pod: nothing is sent, and nothing says so.
- `TFACTORY_HANDBACK_PREPARE=0`: ignored.
- `TFACTORY_HANDBACK_MAX_CYCLES`: not ignored. The issue is wrong here. Only
  the callback route on the control plane reads it (`routes/handback.py`,
  `decide_loop`). The count is `correction_cycle` in `context/source.json` on
  the workspace volume. The next Job gets it in its packed workspace. But the
  restore copies the Job's `source.json` back, so a Job can lower the count.

Passing `SEND` to the Job is not enough. The Job has no `APP_API_TOKEN`, no
`TFACTORY_AIFACTORY_API_URL` (the token is then dropped, `send._auth_headers`)
and no `TFACTORY_SELF_API_URL` (the callback would be `localhost`). A send
refused for now (#1903) would be queued on the Job's own disk and lost.

## Outcome

- **O1.** A failing verify Job result is handed back when the operator turned
  sending on.
- **O2.** Nothing is sent by default.
- **O3.** `PREPARE=0` works in a Job.
- **O4.** The verify Job never holds the AIFactory token.

## Affected

Deployments with verify Jobs and the hand-back turned on. A send starts an
AIFactory correction, which costs money. factory-gitops sets no hand-back
variable today, so nothing is sent there until the operator sets them.

## Constraints

- Sending stays off unless `TFACTORY_HANDBACK_SEND` is set.
- The cycle cap must hold: a Job cannot change the count.
- A Job's result must not redirect what the control plane writes.
- No new setting, dependency or service.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:

1. The control plane sends, not the Job.
2. Other settings the Job does not get stay as they are. None is documented to
   work in a Job. A follow-up can add them one by one.

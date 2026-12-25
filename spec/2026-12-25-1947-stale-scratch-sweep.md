---
status: approved
issue: 1947
intent: intent/2026-12-25-1947-stale-scratch-sweep.md
---

# Spec: sweep stale scratch copies at web-server start, daily and before a lane run

## Design

One helper removes an entry of one folder only when all of these hold:

- the name matches `_nixrun-[0-9a-f]{12}` in full;
- it is a real directory, not a symlink;
- its `st_ctime` is more than 48 hours old.

No link is followed from a swept root downwards. A folder to sweep that is itself a symlink is
left alone; the daily walk also skips a spec whose root, `workspaces`, project,
`specs` or spec folder is a symlink. A volume root that is a link is
therefore not swept. Links above the root are followed: with `~/.tfactory`
itself a link, the default volume root under it is still swept (its spec walk
under the data root is not).

`copytree` keeps the checkout's modes, so a scratch can hold read-only folders
that `rmtree` cannot empty. Before removal, the chosen folder and the folders in
it get owner rwx. Only real directories (`lstat`) are changed, never files,
links or anything outside the chosen folder.

`shutil.rmtree` does not follow links inside the folder. An `OSError` while
listing or reading keeps the entry and never fails the run. If the folder is
still there after removal (`os.path.lexists`), a warning names it.

The helper is called:

- by the web server, at start and every 24 hours, in its own background task, for
  the project volume root (`workspace_root()`), the data root
  (`default_workspace_root()`) and every `workspaces/<project>/specs/<spec>`
  folder under both. The deletion runs in a thread, off the event loop. An
  error is logged and the next day tries again; shutdown cancels the task. No
  `status.json` or terminal state is needed: age protects live runs;
- by `run_pytest_lane_via_nix`, beside its own checkout, before it makes a scratch.

The lane Job script is not changed. `KubeJobSandbox` always packs the workdir
(since #1391): the Job works in an emptyDir, and the caller unpacks the results
with `filter="data"`, so they are the caller's files.

**How we know a run ended.** We do not know it directly: the owner may be in
another pod. Age is the proof. A run holds its scratch for the copy plus at most
two dispatches of 900 s, plus the wait for the dispatch gate (`_NIX_JOB_LOCK` or
`_NIX_JOB_SEM`). 48 hours is far above that.

**Why ctime.** `shutil.copytree` ends with `copystat`, which gives the new
scratch the checkout's mtime. An mtime rule would delete a live scratch of a
project that had not changed for a while. ctime is set by the file system when
the folder is made or changed. Anything else that touches it (a volume `chown`)
only makes the folder look younger, so it is kept.

## Alternatives rejected

- mtime, as the junit artifact sweep uses: wrong here, see above.
- A heartbeat or lock file per scratch: more code, and locks are not reliable on
  every shared volume.
- Only the sweep beside the running lane: it misses every finished or abandoned
  spec, which is most leftovers.
- The liveness sweep loop as the daily hook: it is off by default.
- A new CronJob: a new service for a disk leak.
- The #1942 work: it deletes spec folders on request and has no sweep to reuse.

## Risks

- A run that holds a scratch untouched for over 48 hours loses it. That needs
  about a hundred queued runs ahead of it on the serial gate.
- Root-owned files that Jobs from before #1391 may have left stay. The warning
  names the folder; it is retried by each daily sweep (after a partial removal
  its ctime is new, so not before 48 hours) and needs one manual delete.
  File ownership is read from code, not observed on a cluster.
- A large backlog makes the first lane run after an upgrade slow if it gets there
  before the web server's sweep. The delay is not measured.
- Shutdown cancels the task at once, but the thread finishes its walk; the
  process may wait for it until it is killed. A half-removed copy is swept later.
- A user folder named exactly `_nixrun-` plus 12 hex digits, in a swept folder,
  would be removed.

## Verification

`tests/test_nixrun_sweep.py`: an old scratch goes; other names, a file, a link
and the link targets stay, as does a name with a suffix; a new folder with an old
mtime stays, as does one 47 hours old; a finished spec and the volume root are
cleaned with no lane run; a linked root, `workspaces`, project, `specs` or spec
folder is skipped; read-only folders are removed and modes behind a link stay;
a missing folder and a failed removal do not raise; the web server sweeps both
roots at start and again after 24 hours, off the event loop and after a failed
tick; the lifespan schedules that task (checked
in the source, as starting the app needs a database).

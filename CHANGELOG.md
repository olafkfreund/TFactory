# Changelog

## Unreleased

### Fixed

- A Python test that TFactory adds no longer fails the `ruff check` of a project that uses ruff. What ruff cannot fix by itself
  used to stay. The file now says at its end that TFactory wrote it and that the project's lint rules do not apply. (#2104)

## 0.16.1 - 2027-01-02

### Fixed

- A wrong test that TFactory rewrote well is no longer rejected when the first version contradicted another criterion than
  the one it tests. The reviewers may name either one; all must name the same. (#2100)

## 0.16.0 - 2027-01-02

### Added

- An app that commits its own `flake.nix`, `flake.lock` and language lock is tested with exactly those (Factory#4091).
  A missing, untracked or outdated file stops the task, and the message names it. The report names the commit, the
  SHA-256 of each file and the runner image. This needs `environment.provisioning.committed: true` in the contract.
- One package list for image, CI and developer shell: `requirements.lock` names every Python package with its hash, so a
  commit always gives the same packages. `nix develop` has Python 3.15 and Node 26 like the image; the second, outdated
  `shell.nix` is gone. `scripts/lock-python.sh` renews the list (Factory#4091).

### Fixed

- A test whose only check is an expected error (`pytest.raises`) is checked for its strength, too. It used to be accepted
  only with a note. A broad error, or one the test raises itself, still is. (#2091)
- A deploy check uses only the result of the same evaluation. After a failed or skipped check, the result of an earlier
  evaluation used to count for the new commit. The triage report now says why a required deploy is not proven. (#2094)
- An evaluation uses only the findings it made itself. A solved conflict between acceptance criteria no longer sends the
  run to a person, and old reviews, browser results and coverage no longer count for a new commit. (#2095)

## 0.15.10 - 2027-01-02

### Fixed

- A test lane survives a short outage of the cluster's API server: failed calls are tried again for about half a
  minute. One `500` used to end the stability check of a passing test as an error. (#2086)
- UI: the Settings header shows the project name, not the pod path; small badges use the caption size; toggles have names. (#1660)
- CI tests the service on Python 3.15, the version the image ships; one job stays on 3.12 (Factory#4000).

## 0.15.9 - 2027-01-02

### Fixed

- The evaluator removes the test files it staged in the checkout, so a rerun on the same checkout does not
  add a renamed copy beside them. Files that were there before, or were changed
  by someone else meanwhile, stay. (#2076)
- A rerun of an old release can no longer tag or push it over a newer one, and only one release runs at a time.
  Only plain `x.y.z` versions are released. (#2078)
- A terminal session that nobody watched no longer leaves a process behind when it ends. (#2073)
- The signature checks after signing wait up to a minute for the registry, and the Release workflow can be
  rerun when the tag is on the same commit and has no release yet.
- `triage_report.json` keeps accepted and delivered tests apart (#2053): `accepted` names every accepted test,
  `committed` only those that reached the branch. The test results page shows both numbers and why a test was not
  delivered. A dry run or a skipped write now reports nothing delivered, so `committed_count` reads 0 there.
- The Rust and Go tests TFactory adds are formatted with `rustfmt` and `gofmt` before they run, so the tested and
  committed files are the same. When that fails, the test is still delivered and the report says it is not formatted
  (#2072).
- The Rust lane uses the repository's committed `flake.nix` and no longer writes over it (#2059). The flake's builds
  and `shellHook` run as the verify Job's root, as in the browser and Jest lanes.
- A criterion that says `cargo test` passes has its own check: the app's tests run on the pinned revision, without
  generated tests.
- A rewritten Java or Kotlin test can replace the original (#2067): it gets a class name that Maven and Gradle run
  (`WidgetRegen1Test`), the reports of those lanes no longer read as a change of the product, and a failed class shows its
  own failures. This covers a test rejected for its quality or for contradicting a criterion. A Java or Kotlin test
  judged faulty itself is not rewritten and stays rejected: TFactory cannot prove that the rewrite checks the same thing.
- The shared Nix environment file is up to date with the hub: Rust environments have OpenSSL and pkg-config, and
  Python 3.11 comes from the pinned nixpkgs. A Python version the pin does not have (3.9, 3.10) now ends the lane
  with the versions that work, instead of failing the whole evaluation or running on another Python. (#2077)

## 0.15.8 - 2027-01-01

### Fixed

- A wrong generated Go or Rust test can be repaired (#2066). The reports the Go lane writes into the checkout no longer
  read as a change of the product, which threw every rewrite away. A stable rewrite can replace the original in a
  language without a mutation step. A rewrite of a faulty Go or Rust test has to keep every test and assertion. A failed
  Go or Rust test shows its own output, not that of the whole module, and a test that asks for more than its criterion
  is named as a contradiction.
- A generated browser test checks a state on the element that shows it (#2068), not by the absence of a word in the
  joined text of a whole row.

## 0.15.7 - 2026-12-31

### Fixed

- A lost connection to the git server no longer ends a run (#2062). Fetching the build and fetching and pushing the
  branch for the tests are tried up to three times when the network fails. A refusal is still reported at once.
- The project's tests no longer run as root (#2058). The verify job still starts as root for Nix, and each
  lane's script then starts again as an ordinary user (the job script's owner, else 65532), so a right test for a file without permission passes. The
  browser lane stays root. The judges and the report now say when a language has no mutation step, and that
  this, like unmeasured coverage, is not a reason to flag a test.
- A committed test no longer breaks the project's own tests or build (#2057). A test that failed in every run is
  rejected even when the judges accept it, only a test that passed in every run is committed, and a TypeScript test
  with a type error (the project's `tsc --noEmit`) goes back to its author and is not committed if the error stays.
- A generated Go, Rust, vitest or Jest test that does not compile or load goes back to its author before the
  verdict, with the compiler's message, at most twice in a run. A repair that drops a test function or an
  assertion is thrown away, and the test counts as not run. A compile error in the app starts no repair (#2052).
- A wrong generated test is no longer reported as a fault of the app (#2054). A test pytest could not run
  (missing plugin or fixture) is rewritten by its author. So is an always failing test when every judge (at
  least three) blames the test and quotes the failure output to prove it. The rewrite must be accepted, keep its tests
  and checks, and at least three judges who see the change must find it checks nothing less, or the
  rejection stands. A rewritten browser test runs again with the app
  started, and the judges see what a failed browser check printed and the page it saw. Test authors use only the plugins the
  project has and locators that stay unique.
- New Go, Rust and TypeScript apps can be verified (#2050). Each Go and Rust test is graded from its own
  result, and a test without a result counts as not run. A generated test that does not compile is set aside
  and reported as "did not run: does not compile", and the other tests still run. The Go job always has
  `gotestsum` and `gocover-cobertura`. Go imports are no longer checked as JavaScript. vitest runs a test
  outside the app's `include`, and the Jest config works in a `"type": "module"` package. A Playwright test
  is not committed to a project that does not list `@playwright/test`. A started app gets `PORT`. A stable
  test rejected only by the flake lint is counted as weak, not as a failure of the app.

## 0.15.6 - 2026-12-30

### Fixed

- The tests TFactory commits no longer break the project's own test suite: each file has its own name, a test
  that needs the running app is skipped without it, and the project's ruff rules are applied (#2041).
- A test job no longer dies with "builder failed due to signal 9" when another Nix build runs on the same
  node (#2039).

## 0.15.5 - 2026-12-30

### Fixed

- The code reviewer of a task handed over by AIFactory reads its requirements. It looked for a file the task
  does not have, and reported "NOT READY" for that reason (#2035).
- The task list and task detail say `failure` with `verify_job_failed` when a verify Job failed after it
  wrote a good verdict, as the completion event does (#2020).
  They also name `identity_mismatch` when the control plane refused the returned result for that reason.
- Deploy lane: the server dry run gets only manifests. A Kustomize folder is built first, in a Job without
  the service account, and its result is checked; Helm chart files get no kubectl step. An answer about the
  test cluster (name exists, no right, other namespace, kind not installed, not reachable) is `not_run` with
  that answer; a rejected manifest stays `failed`. `TFACTORY_DEPLOY_DRYRUN_SA` stays off (#2015, #1920).
- A project link such as `/p/demo` opens the same project in every browser, also after a project with the same name was removed (Factory#3869).
- The VAL-3 Job gets the project: its commands work in a temporary copy without `.git`, `.env` and `.env.*`,
  and the checkout is never changed. Before, the Job's folder was empty. This needs `S3_ENDPOINT`. A command
  that could not run, or whose result was lost, is now `not_run`, not failed (#1920).

### Security

- The route authorization test now needs a registered guard or a listed reason for every route. Who may do
  what does not change. (#1875)
- The image carries `tar` 8.1.5 inside npm instead of 8.0.2 (CVE-2026-162048, CVE-2026-162092).

## 0.15.4 - 2026-12-29

### Fixed

- A generated test that passes against the app, but checks too little, no longer marks its verification
  level as failed. It stays rejected and proves nothing (#2024).
- A generated Python test that imports `requests` or `httpx` is refused when the project does not declare
  it. Such a test ran in TFactory and stopped the project's own `pytest` at collection (#2017).
- Deploy lane: the server dry run gets its own Job. Only that Job has the service account, and it holds
  only the manifests. `TFACTORY_DEPLOY_DRYRUN_SA` still does not reach verify Jobs (#2014, #2015).
- The warning that the shared token was used (`authz.legacy_token_bypass`) is logged at most once an hour
  per project. It came on every request and filled the log. Access does not change (#2007).
- The deploy lane plans the server dry run for manifests directly in `k8s/` and for `.yml` files, not
  only for `.yaml` files in a folder below it. The trivy scan covers `.yml` files there too (#2011).
- API tests run for an app TFactory does not recognise: it is started with the command the spec names, or
  as the package with `__main__.py`, and may write beside itself. Without a start command the test does
  not run and says why. The report names every test that did not run (#2018).

## 0.15.3 - 2026-12-28

### Fixed

- `docker compose up -d --build` over an existing installation no longer stops with `permission denied`
  on a private folder in `data/`, such as `data/gh` (#2006).
- A criterion is no longer reported as verified when one of its tests ran and failed an assertion in
  every run. It is listed as unverified and the table names the test. Tests that did not run, or were
  rejected for another reason, change nothing (#2004).

## 0.15.2 - 2026-12-28

### Fixed

- `task_rerun` works against a server TFactory (`TFACTORY_API_URL`). It takes no lane there. A finished
  result that was not dismissed is still refused, and the answer now says to dismiss it first instead of
  "Task is already active" (#1999).
- Stop also ends a run that is writing its tests. Before, it answered "Task is not running" and the
  run went on spending money (#1995).
- The verdict sentence names every level that did not pass, also one below the level that was reached.
  Before, a run whose unit tests did not run read as if they had (Factory#4082).
- A generated test has to assert only the numbers that the spec states. Numbers from the planner's own
  words, such as "JUnit 5", no longer reject a correct test (#1994).
- A generated test that the agent wrote into the code checkout instead of the run folder is taken from
  there. Before, it counted as not written and was planned again at extra cost (#1993).

## 0.15.1 - 2026-12-28

### Fixed

- A verify started from the portal or over MCP is packed for its Job again. Since 0.15.0 it ended with
  `verify_workspace_pack_failed`, because the new file guard also refused the server's own temporary
  folder (#1988).
- A generated test that writes a number as `1300L`, `1_300`, `5m` or `5u32` counts as asserting it.
  Before, correct Java tests were rejected and planned again at extra cost (#1989).

## 0.15.0 - 2026-12-28

### Security

- Portal file writes and deletes are refused inside `.git` and on a gitfile, also through a symbolic link. Git reads in the file, project, changelog and context routes run without repository hooks or fsmonitor.
- `detect-repo` and `branches` outside every registered project need an administrator, a git credential is used only by its own organization, and only an administrator takes the default organization slug.
- A link in a cloned repository is checked out as a text file (`core.symlinks=false`), so it
  cannot lead out of the clone or into `.git`. Projects that rely on links are affected.
- An `acw_` key counts as administrator only when its owner is one and it has the new scope `admin`,
  which only an administrator may give a new key. `api:full` is not enough. **Existing keys lose the
  administrator routes; make new ones.**
- A link that leads out of a project folder, clone or task workspace is not opened by a portal
  request, so it cannot hand out server secrets. Triager merge skips absolute and `..` test paths.
- Host account status (`cli-accounts` detect and status, `settings/auth-status`,
  `settings/claude-credentials-exist`, `github/token`) needs an administrator. Others no longer see
  how the host is signed in to an Insights provider.
- An `acw_` key without the `admin` scope cannot change organizations, members or API keys, erase an
  account or read the audit log. A key is refused outside its own organization, also for stored
  credentials. **Automations that did this need a new key.**
- Nothing is removed, renamed, linked, truncated or created through a link that leads out of a
  project. A refused file answers `403`.
- A
  non-administrator no longer reads undeclared settings keys; an administrator gets secret-named
  ones masked.
- Only an administrator (or the shared token while `APP_LEGACY_SHARED_TOKEN_FULL_ACCESS` is on) may
  read stored deployment secrets, change settings or credentials, run installs, logins, updates and
  jobs on the host, have the host ask a model server at an address the settings do not hold, read
  server logs, search across projects, or register an account. The same now holds for opening a terminal and for registering or repointing a
  project at a local path (REST and MCP). The same holds for driving a terminal or a live agent
  console, using the host's GitHub account, and touching host folders outside a project. Other signed-in users get `403`. `GET /api/settings` leaves stored secrets out
  for them, `GET /api/settings/token` returns the token masked, and erasing another user needs an
  administrator. See "Portal administrators" in `guides/security-hardening.md`.
- Four narrow cases of that check: an IPv6 origin keeps its brackets, so a port cannot read as part of the address; an origin with a transport other than `http`, `https`, `ssh`, `git`, `git+ssh`, `ssh+git` or `file` (lower case), a network URL with no host, or one with a `name::address` remote helper, is refused, as is an scp form with a bracketed host that is not an IPv6 address (use `ssh://host:port/path`); a branch name holding a Kubernetes variable reference reaches the verify Job unchanged; and the merge route reports an identity mismatch (409) before any verdict error. A task whose recorded origin is an IPv6 address is not pushed to until ingested again; one with a refused form needs its clone URL changed first. (#1839)

### Added

- The `## CI-native lane` section of the triage report says whether the Jobs lane credentials are limited to the policy's secret refs or withheld, and why (Part of #1649)
- `GET /api/tfactory/tasks` rows carry `repo`, the same value as the task's
  completion event: the GitHub `owner/name` of the origin TFactory recorded from
  the checkout. It is `null` in every other case (no origin, local path, other
  host). The event no longer repeats the `repo` the ingest caller named, and a
  `git_url` that was never cloned is no longer recorded as the origin (#1828).

### Fixed

- A pytest lane run that was killed (pod eviction, restart, out of memory) left its `_nixrun-*` copy of the project on the workspaces volume for good. The web server now removes copies older than 48 hours at start and once a day, and a lane run removes those beside its checkout. Root-owned files that versions before #1391 may have left stay; the log warns and they need a one-off manual delete (#1947).

- A task with "Delegate coding to the project's autonomous agent" ticked no longer starts a local
  run when it cannot be delegated (no linked issue, or a provider without a coding agent): Start
  says why and starts nothing, and the page shows it (#1981). The task wizard cannot link an
  issue, so a ticked task made there is refused. A ticked task that needs a review is handed over
  by Start once its plan is approved. Two tasks on one issue can no longer both be handed over.
  The server now follows a task that Start handed over, and the task API keeps the choice.
- A task handed to Copilot or GitLab Duo is now followed by the server itself, also with no page
  open and with Auto-Fix off (#1979). Every 5 minutes
  (`APP_DELEGATION_FOLLOW_INTERVAL_MINUTES`, `0` turns it off) the agent's pull request is noticed,
  open, merged or closed without merging, and a hand-over with none after 24 hours is marked
  declined. Nothing is started. After the upgrade, old hand-overs with no pull request are marked
  declined on the first check. A Copilot pull request is now also recognised with the `gh`
  provider, and `#12` no longer matches `#123`.
- Start on a task that Copilot or GitLab Duo already has no longer begins a local run that fails and marks the task as failed: it is refused with a reason. When it cannot be told whether the hand-over went through, it counts as handed over, so nothing is paid for twice; check the issue, then use Recover on the task. A second click during a hand-over is refused. A failed or declined hand-over can be started again, and a delegated task no longer shows as completed after planning. (#1973)
- A server restart during evaluation or triage no longer leaves the task stuck. The task is
  marked as failed, says that the restart interrupted it, and can be run again. Runs in
  Kubernetes Jobs are not affected, and nothing is run again by itself (#1972).
- A test run whose pod never started (it could not be scheduled, or its image
  could not be pulled) is now reported as "could not run", with the pod's state
  as the reason. Before, a regression run recorded it as a failed test (#1974).
- With `TFACTORY_TRIAGER_PR_COMMENT` on, verifying the same GitHub pull request again now updates
  the earlier comment instead of adding another one. Only a comment written by the same GitHub
  account is changed; if that cannot be told, a new one is added. Comments posted before this
  change stay as they are (#1975).
- When Copilot or GitLab Duo refuses an assignment, the task no longer shows as delegated with
  nobody working on it. The task and the Auto-Fix queue say why, and Start works again without
  posting the plan comment a second time (#1966).
- A `gh` call that may write (a comment, a new issue, a merge) is no longer repeated after a
  time-out; it may have reached GitHub the first time (Factory#4072).
- Two quick clicks on Start no longer start two planners (#1958). The task is
  claimed before the start waits for anything, so a second start of a task that
  is starting or queued is refused and nothing is recorded as failed:
  `POST /api/tasks/{id}/start` and an Auto-Fix start answer 409. A running
  task is refused the same way, except that `/start` on a manually
  approved plan still stops the run and starts again. A cancelled start gives
  its place back.
- Auto-Fix refuses a start it cannot carry out, and starts one run per issue
  (#1960). Without delegation nothing is written and the start answers why (409).
  A second start of a running or delegated issue is refused. A failed start,
  also one that could not import the issue, is reported to the button. A retried
  spec that does not say takes `delegateByDefault`, so it can assign Copilot.
- A GitLab project's triage report is now posted on its merge request, and a later run updates the same note. It uses the GitHub switch, `TFACTORY_TRIAGER_PR_COMMENT`, with `GITLAB_TOKEN` (scope `api`) and `GITLAB_INSTANCE_URL`. With the switch already on and these set, posting to GitLab starts on upgrade, and the verify Job of a GitLab task receives both (with a provider Secret, key `gitlab-token`). Under the chart's default NetworkPolicy an instance on a private address or a port other than 443 needs a `networkPolicy.egress.extraRules` entry (in kubejob mode also `networkPolicy.jobPods.extraEgressRules`). (#1953)
- A run that had ended could keep its place under `TFACTORY_MAX_CONCURRENT_VERIFIES` for good: after a planner-only run, a Stop, or a wait for plan review, new tasks queued and never started (#1956). The place is now freed when the run's process ends. A released row reads `stuck`. A run that dispatched a Kubernetes Job is left to the verify reaper, and a row held before this change that already names a Job keeps its place. After startup, places still held by runs of the previous server are freed too, as soon as no other replica is alive (never with two or more replicas), unless `APP_INLINE_ORPHAN_RECONCILE_ENABLED=0`. A start that had to wait for a free place crashed; it now waits.
- The server now checks the Auto-Fix switch (#1955). A `check-new` call for a
  project with Auto-Fix New off lists and starts no issue, also from a page that
  was opened before it was switched off, and a poll that is running stops before
  its next start (`waiting` counts the issues left). A `check-new` call still
  advances delegated tasks; a page loaded with Auto-Fix off does not poll, as
  before, so their status does not move until Auto-Fix is on again or
  `check-new` is called. A script that calls `check-new` on a project that never
  had Auto-Fix switched on now starts nothing; the one-issue start still works.
- A `gh` call that runs out of time now ends in time, also when something it started
  still holds its output (Factory#4068).
- A new commit of a task that was already handed over is now tested. `POST /api/specs/ingest` answered `409` for every known task id. When the earlier run has ended and the body names another `source_sha`, the run is replaced and its verdicts and reports stay readable as the previous run. The same commit still answers `409 spec already exists`. A new one that cannot be taken (the run has not ended, it may still be working, or the branch checkout does not contain it) answers `409` with a text that says it was not tested, and the earlier run is left as it was. A stopped attempt that is replaced keeps its previous verdicts the same way. The attached pull request number is kept. (#1952)
- Auto-Fix no longer starts a run for every new issue at once (#1948). One poll of
  a project starts at most 3, oldest first; the rest wait for a later poll and the
  log and the `check-new` answer (`waiting`) say how many. Change the limit with
  `APP_AUTO_FIX_MAX_STARTS_PER_ROUND` (0 starts none). Overlapping polls of one
  project no longer start an issue twice, and the page no longer sends a second
  start for each issue the server had just started, which with delegation planned
  the issue twice. Waiting issues start only on a later poll while Auto-Fix New is
  on: every 5 minutes or on Refresh with the project's GitHub Issues page open,
  or on a direct `check-new` call. A poll lists only the newest 100 open
  issues, so an older waiting issue can drop out and then never starts on its own;
  start it with its button. An issue that fails to import is retried first and
  keeps a slot, so if nothing new starts, check the server log. A poll also skips
  issues already made into a task or imported by hand. Reload open portal tabs
  after upgrading: an old tab still sends the second start.
- A spec that was handed over can be deleted from its page in the portal (#1942). Deleting is refused (409, with the reason) while the spec runs, is queued or waits for its verify Job or that Job's result, when its `status.json` cannot be read and when its folder is, or is under, a link. A spec resting between stages (`pending`, `planned`, `evaluated` and the like, or a review that died) can be deleted once its `status.json` is older than the stall deadline (15 minutes by default). The same rule now applies to `DELETE /api/tasks/{task_id}`, which used to delete a running spec.
- Hand-back claim files (`.handback-claims/` in the data folder) are removed once they are a week old, while Job verify is on (#1942). They used to stay for good.
- GitLab lists apply the label and branch filter on the server and read every page up to the limit, so labelled issues behind the first page are found. Azure DevOps work items count as closed in every process, custom states included (the hub's fix, Factory#4062).
- Two writers of one file no longer share a temporary file, so one can no longer move the other's half-written data into place: regression runs and quarantine, flaky history, coverage trend, tests catalog, docs registry and red-proof verdicts. A failed write now leaves no temporary file (#1928).
- Delegation to a coding agent stops when the planner fails, times out or returns an empty plan: no plan comment is posted and no agent is assigned. The task shows why. Retry with Start (wizard tasks) or the issue's Auto-Fix button, whose queue item is marked `failed` with the reason. A plan written in the planner's worktree is now copied back before the comment is built. A planner that cannot be started counts as failed, and a retry started by rate-limit failover is waited for. A delegation run no longer starts Gen-Functional or a build run after the plan. (#1951)
- A replan counts a rejection once. The model and the code both raised `replan_count`, so a subtask was stuck after one rejection and the replan budget of 12 ran out after 6. On a full 30-subtask plan the replacement subtask is now kept: the cap grows by one per counted rejection, to 41 at most. The rejection that spends the budget starts no Planner session. The rejected subtask is marked `failed` and only its replacement is generated; a replan that adds no replacement leaves it pending. Counts already stored in a plan are not changed. (#1910)
- Helm chart: the regression CronJob pod could start on a node that cannot attach a ReadWriteOnce workspaces volume, so the nightly run did nothing. It now runs on the portal pod's node unless `workspaces.accessMode` is `ReadWriteMany`, gets the chart's `tolerations`, and `ReadWriteOncePod` is refused at render time. The default render is unchanged. After upgrading, delete any unfinished `<fullname>-regression-*` Job: one stuck attaching the volume blocks every later run. (#1932)
- A JUnit suite of a Java api-lane subtask now runs with `mvn test` (or `gradle test`); before, the evaluator handed the `.java` or `.feature` file to pytest and graded the failure. A Karate suite, or a JUnit suite with no test file, no Java sandbox or a run without test results (compile, sandbox or Job failure), is flagged `not run:` with the reason; a hand-back whose failing test then did not run is refused (409 `no_verdict`) instead of answering `passed`; and a JUnit class whose test cases were all skipped is no longer a pass (also in the Java and Kotlin unit lanes). A Maven/Gradle module with api suites gets 3 more Nix Jobs (up to 900 s each) inside the verify Job's 3600 s deadline. Not yet proven on a cluster. (#1929)
- A Vitest suite could be run with `npx jest` and reported as failed. The subtask's framework now picks the runner (`package.json` only when it names none, or when a Jest-labelled file is Vitest code). A Jest-labelled suite that uses Vitest globals without `vi` or a `vitest` import now runs with Jest, also where only Vitest is declared. A Vitest run that fails without running a test is flagged `not run:` with the reason. A host without the Nix runner needs the `tfactory-runner-vitest` image. The planner prompt no longer offers TypeScript on the api lane (#1943).
- `docker compose up` now passes `.env` to the app, and a data folder that uid 65532
  cannot write (the first start on Linux) now stops the app with the one `chown`
  command to run, instead of a traceback (#1925). No file is re-owned for you. Values in
  `.env` that were ignored before now apply, except `HOME`, `APP_HOST`, `APP_PORT`,
  `APP_DEBUG`, `APP_PROJECTS_DATA_DIR`, `APP_BACKEND_PATH`, `TFACTORY_WORKSPACE_ROOT`
  and `PROJECT_WORKSPACE_ROOT`. Check `.env` before
  upgrading: `APP_API_TOKEN` replaces the generated token, `APP_DISABLE_AUTH=true`
  makes the server refuse to start unless `APP_ALLOW_INSECURE_AUTH=true` is set, an
  incomplete KMS setting also stops it, and `DATABASE_URL` switches the database.
  Under Docker Compose a line like `KEY=   # text`, as older `.env.example` files had,
  now sets `KEY` to `# text`: remove such comments.
  `./data` is no longer part of the
  image build context. Needs Docker Compose 2.24.0 or newer, or podman-compose 1.2.0 or newer.
  Provider API keys and base URLs in `.env` apply too, so agents may use and bill
  them. A comma-separated or empty `APP_CORS_ORIGINS` no longer crashes the server
  at start (an empty value allows no origin). `pydantic-settings` 2.7.0 or newer
  is now required.
- Helm chart: a stuck regression run is now ended after
  `regressionSchedule.activeDeadlineSeconds` (default 82800, 23 hours; `null`
  for no limit) instead of blocking every later run, and the CronJob no longer
  sets `TFACTORY_WORKSPACES_PVC`, which nothing in it read. A Job created before
  the upgrade gets no limit, so delete any unfinished
  `<fullname>-regression-*` Job once. `helm upgrade --reuse-values` does not
  take the new default: set the value there. (#1940)
- `GET /api/tfactory/tasks` and `GET /api/tfactory/tasks/{spec_id}` carry `halt_reason` beside `outcome` when there is one, for tasks that are `triaged`, `triaged_empty` or `triager_failed` and have a verdict count, so a rejected run can be told from one that stopped for another reason. Such a run that stopped at its token ceiling now reads `outcome: failure` there, as in its completion event. A run that ended `evaluator_failed` or `stuck` still shows neither field. A run restored and announced from a verify Job before this release is not backfilled. (#1927)
- The portal's merge of accepted tests works for ingested tasks. It reads the branch spec ingest records, takes the folder from the task's project (a `repo_dir` sent by a client is refused), and pushes to the recorded origin and branch. Only files in the task's `tests/` folder are committed, and symlinked and `.git` paths are refused. The recorded branch is pushed even when it is the default branch. Without an origin, the branch must not be checked out anywhere. `merge_method` `squash` or `rebase` on a task worktree is refused instead of doing a plain merge, and GitLab merge requests refuse `rebase`. On GitLab, a plain `merge` still follows the merge request's own squash setting. A repeated merge says the tests are already on the branch, and the answer says when a commit stayed local. The push needs `GH_TOKEN`/`GITHUB_TOKEN` in the web pod (chart: `mcpCredentials.providers.github`) or an SSH origin; other HTTPS hosts, GitLab included, cannot be pushed to from here (#1913).
- The portal's task page follows the run. The Evidence tab loads per-test evidence without opening Verdicts first. Verdicts and merge count are fetched again when the run's status or status time changes; the report and acceptance ledger too, when their tab is open. A failed fetch keeps what was shown and is retried on the next tab click. The Logs tab takes a new snapshot with each detail poll and says Live only when a recent one brought new lines. A dropped log stream is not reconnected while the page is hidden or after the run ended. A task that fails to load is not polled and shows a Retry button. A finished run is no longer polled: a tab click, or coming back to the hidden page, looks again, so a hand-back or rerun does not show on an untouched page until then. (#1914)
- The regression baseline was always the first run, so a test added later never counted as a regression. It now moves to each full run that makes nothing worse, and passes from stored runs count: any run for a test the baseline lacks, a later run for a test it records as failing. After upgrading, a test that passed once and fails now is reported as a regression. (#1912)
- A test subtask lost to a session error stays visible: `gen_functional_warnings` in `status.json` names it with the reason, and the acceptance-criteria report lists it and no longer counts its criterion as verified (the traceability row reads `not_run` unless every test that ran was rejected). A rerun clears the previous run's warnings. A later generation pass counts and verifies the tests of earlier passes; before, a later pass that lost all its subtasks failed the run with `no tests generated`, even with tests from earlier passes on disk. (#1911)
- The Helm chart can keep the app data directory on a volume: `persistence.data.enabled=true` (off by default, so an upgrade changes nothing). Without it the project registry, verification run data, saved profiles, `.jwt_secret` and `.token` are lost whenever the pod is replaced. Copy the folder out before turning it on: see the chart README (#1915).
- MCP creation tools: a `repo` that is not a GitHub `owner/name` or https URL, nor `gitlab:`/`azure_devops:` qualified, is refused (the registered project's clone was verified instead), and so is `pr_number` without `branch`/`ref` (the default branch was verified and the verdict posted on the pull request). A timed-out call reports the real wait, not 30s, and says to check `task_status` before repeating it, also on a proxy's 504/524 (#1574).
- With `TFACTORY_VERIFY_EXEC=kubejob`, documented evaluator and triager settings now reach the verify Job (#1909): judge votes, dependency-age check, equivalence lane, red proof, egress, runner and verify backend, harvest, Backstage fact, stage events, completion sentinel and a few run knobs. **A value already set on the deployment starts to act.** More than 3 `TFACTORY_VERDICT_VOTES` costs more model calls. A verify Job has no container engine: leave `TFACTORY_VERIFY_BACKEND` unset or set `nixjob`, do not set `TFACTORY_RUNNER_MODE=docker`, and give the equivalence lane `TFACTORY_EQUIVALENCE_BACKEND=kube` (its default `docker` cannot run there; `kube` is not tried in a Job). `TFACTORY_BACKSTAGE_TOKEN` and `TFACTORY_STAGE_EVENT_WEBHOOK` reach the Job only from a provider Secret (keys `tfactory-backstage-token`, `tfactory-stage-event-webhook`); without a provider Secret, or without the token's key in it, a set `TFACTORY_BACKSTAGE_TECHINSIGHTS_URL` posts with no token. `TFACTORY_DEPLOY_DRYRUN_SA`, `TFACTORY_VAL3_*`, `TFACTORY_TRIAGER_GIT_SIGN`, `TFACTORY_TRIAGER_HARVEST_GLOBAL` and docs emission (`TFACTORY_DOCS_*`) still do not apply in Jobs.
- A pytest api-lane test that passes its first stability run and keeps failing afterwards now says so in its verdict reasons, naming shared state as one possible cause. The verdict itself is unchanged. The karate and junit generator prompts now carry the shared-state guidance pytest already had. (#1632)
- The quality-gate commit status is now published: it reads the commit ingest recorded (`source_sha`), and `/api/specs/ingest` keeps the `quality_gate` policy from origin's default branch. A commit that TFactory's test write-back pushes gets `pending` or `failure`, never `success`, and nothing is posted to GitHub for a GitLab project. The status goes only to the checked-out GitHub repository, and only when the checkout was at `source_sha`. After the upgrade, handover tasks with the gate and `TFACTORY_PR_STATUS=1` on start posting, and each git spec ingest fetches the default branch once more (a failure is an ingest warning) (#1908)
- With verify Jobs, `TFACTORY_HANDBACK_SEND=1` now sends the hand-back: the control plane sends it after it restores the Job's packed result. `TFACTORY_HANDBACK_PREPARE` reaches the Job. A restore no longer takes the correction cycle count from the Job (#1906).
- A hand-back that AIFactory cannot take yet (409 while the task waits in its build queue, or 503) is sent again, unchanged, with the completion outbox's backoff and attempt bound and for at most 24 hours; a newer run or verdict stops it. The task's detail view says when a correction is waiting or was not delivered (`handback_delivery` in `status.json`). The web server's outbox relay now always runs for this; `APP_COMPLETION_RELAY_ENABLED` still decides only the completion events. (#1903)
- A GitLab project can attach its merge request (`repo_slug: gitlab:group/project`) instead of getting `404 Project not found`. The path must be the one the project was cloned from and the one, with its host, recorded at ingest. A github.com clone under any spelling is never taken as GitLab. Any other prefix, such as `bitbucket:`, `gitea:` or `azure_devops:`, is answered with 422 (#1901).
- With the completion relay off (the default) and a webhook set, the result of a packed verify Job that ends normally is now sent. Before, it was restored and nobody was told. A send that fails is retried by the verify reconcile loop. A result of `evaluator_failed` that the Job ended with was refused or left unsent with the relay on or off; it is now sent too. Results restored before this release are not sent by it (#1897).
- With `TFACTORY_ORG_CONTEXT` on, every provider gets the org context pack, not only Claude (#1893).
- A verdict's stability, mutation, CI-parity, coverage and lint values come from the recorded runs, so the confidence score does too. From the judge model only its own decision is read (test id and file, verdict, semantic relevance and notes, reasons, the quoted contradiction, and the criterion a replacement names on accept); every other field is dropped. An accept with no recorded stable run becomes a flag, a pass with no recorded run grades no verification level, a lane with no recorded run is not shown as executed, a verdict that names no generated test is removed, and a failure while adding the recorded values fails the run. (Factory#3985)
- `TFACTORY_ORG_CONTEXT` reaches the verify Jobs. Before, only sessions in the web pod got the org context pack (#1896).
- A verify Job that pushed back its result and was then reaped sends that result only, with its own outcome. Before, a `failed` event went out beside it, and the result itself was reported as a failure. A reaped Job with no pushed result is still reported as failed, one reconcile tick later. A restore builds the event before it copies and copies `status.json` last, so a restore that fails part-way cannot leave a final status that nobody announces. With the completion relay off, such a result is queued in the completion outbox and sent once. (#1718)
- A completion sent again from another process, for example after a web-server restart, still names a token-ceiling stop instead of reporting `success` (#1889)
- GitLab: a person's access is read from the exact user name and that user's own membership. Before, it came from the first hit of a search, which could be somebody else. Inactive, expired and unclear memberships count as no access (#1890).
- A verify Job stopped by the token ceiling says so: its completion event carries `halt_reason: token_ceiling: ...`. Before, the event sent after the restore said `verify_job_failed: Job ended without a valid verdict` (#1718).
- The image build stops when the rmux download, its checksum or its unpacking fails, and it tries the download again after a temporary refusal. Before, a wrong checksum printed an error and the archive was installed anyway (#1885).
- The stdio MCP proxy (`/api/mcp-stdio/*`) can read a task's logs and diff, approve a plan, create a pull request and merge again: all five answered 500 because they imported functions that had moved. The portal's own task log view failed for the same reason and works again. The audit row for create-pr and merge now records `success`, and the logs route no longer declares a `tail` parameter, which the log reader does not take. approve-plan, create-pr and merge answer 422 to a body that is not a valid JSON object, instead of running with default options. (#1879)
- The stdio MCP proxy calls that add a project, create and run a task, start a task and recover a task answer 422 to a body that is not a valid JSON object with valid fields, and nothing runs; before, broken JSON ran them with default options. Adding a project without a `path` or `gitUrl` answers 422 instead of 500. Recover through the proxy now resolves a bare id of an ingested task, as the direct route does. (#1880)
- The handover skills now say the project id must be a UUID, and the KMS tests no longer leave reloaded modules behind that failed a later terminal test (#1835)
- An unreadable project registry, or a project it does not list, no longer makes the AIFactory handback webhook answer 500 or 404 for an existing task: it is refused with 409 and the reason, and nothing is written. The MCP tools `task_rerun`, `task_status` and `report_get` answer an unreadable registry with an error result instead of raising. (#1837)
- Actions on an ingested test task now get an answer (#1870). Recover re-runs it, under the same conditions as a rerun. Stop answers 409 while its verify Job has not ended, because it cannot end the Job. A reject (`POST /api/tasks/{task_id}/apply-correction`) is refused with 409 and a reason. Approve (create-pr, merge) is refused: no ingested task is pushed or merged by these routes; use `POST /api/tfactory/tasks/{spec_id}/merge`. A bare id works when one visible project holds it.
- A handback for a run that left no verdict (`verdicts.json` missing, unreadable or empty) is refused (409 `no_verdict`) instead of being answered `passed`, and only a run that reached the Triager can be answered `passed`. The Evaluator now removes an earlier run's `verdicts.json` when it starts. (#1866)
- Deleting `project:spec` after an ingest was killed now ends that task and frees the id for bare calls; it was answered 404 until the task was ingested again. A bare id never does this, and a running ingest is refused (409) (#1861).
- A server that dies while starting a verify no longer leaves the task at `generated`: after the
  restart the task is failed with `control_plane_restart`, and a rerun starts it again. Tasks already
  stuck before this release are not changed (#1857)
- Helm chart: `extraEnv` was documented but no template read it, so a chart-only install could not set the object store (`S3_ENDPOINT` and the other `S3_*` variables) and no packed test lane ran. It now reaches the portal pod and the regression CronJob; the chart README lists the variables. Before upgrading, check any `extraEnv` you already set: it is now applied, must be a list of named entries, and changing it restarts the portal. A lane that cannot be packed is now `not_run` in the deploy lane, and stops a regression run, instead of counting as failed. A lane that ran but whose results could not be brought back is `not_run` in the deploy lane and still counted as failed in a regression run. So is a lane whose pod never started (unschedulable, image pull error), as before (#1936). Test output that only prints the lane marker is no longer read as an environment problem.

- A rerun is now refused (409) while the verify Job of the earlier run has not ended, or its state cannot be read. An earlier run's late result no longer replaces a rerun. (#1853)
- A rerun no longer loses the earlier verdict: it is kept as the previous run (`previous-run/verdicts.json` and `previous-run/triage-report.md`), and the earlier run's reports are no longer shown as the new run's (#1852).

## 0.14.17 - 2026-12-23

Merged to `dev` since 0.14.16.

### Fixed

- A saved final result is always announced. The event stays owed until a receiver accepts it, keeps one id, and is never sent for an attempt that was replaced. (#1846, #1863)
- Starting a verify Job no longer blocks the server or its health check. A stop that arrives while the Job is being created is refused with 409. (#1856, #1862)
- A bare task id never reaches another project's task. (#1844, #1860)
- A failed re-ingest keeps the stopped task's worktree and its uncommitted files. (#1845, #1858)

### Changed

- Base images refreshed. (#1695, #1859)

## 0.14.16 - 2026-12-23

Merged to `dev` since 0.14.15.

### Fixed

- A rerun started within five minutes of the last one no longer restarts TFactory: the finished verify Job is replaced, and in Job mode a verification never falls back to the server container. A task whose Job cannot be created fails and can be rerun. (#1850, #1854)
- A rerun that cannot succeed, because the source revision was never recorded, is refused before any model call. (#1849, #1851)

## 0.14.15 - 2026-12-23

Merged to `dev` since 0.14.14.

### Added

- Generated tests need a red proof, and a correction that weakens a test is refused. (#1784, #1647)
- A legacy project can be renamed and keeps its old name as an alias; ambiguous project references are refused instead of guessed. (#1831, #1660)
- A first slice of the CI-native verify lane, off by default. (#1824, #1649)
- An organisation context pack in the agent prompt, off unless `TFACTORY_ORG_CONTEXT` is set, and an optional `APP_PROJECT_ROOTS` allowlist for project paths. (#1791, #1787, #1781, #1652)

### Changed

- The runtime moves to Python 3.15, and a changed base image is built in the required job. (#1801, Factory#4000)
- The generator is asked for computed values as literals, and criterion literals are compared exactly at any length. (#1827, #1619, #1786, #1780)
- Baked agent CLI pins: claude-code 2.1.353, gemini-cli 0.74.1, codex 0.179.0. (#1812)

### Fixed

- A rerun restores its own results and sends its own completion. (#1829, #1823)
- One writer per task folder: a re-ingest during a run answers 409, and an interrupted one can be retried without losing the old attempt. (#1847, #1843, #1800, #1785)
- A handback fetches the fix commit with the right credentials, rebuilds a missing worktree and keeps the old one when it fails. (#1806, #1797, #1803, #1798, #1799, #1795, #1792, #1788)
- Worktree clean-up no longer blocks on files, links or partly deleted trees. (#1796, #1793, #1805, #1802, #1807, #1804, #1809, #1808)
- Private GitHub repositories are cloned with the pod's token, which is sent only to github.com. (#1779, #1777, #1782, #1778)
- Raw HTML in Markdown no longer crashes the page. (#1833, #1832)

### Security

- Only the repository identity recorded at ingest is trusted, and stored Git credentials are used only for https clone URLs. (#1836, #1825, #1815, #1810)
- The credential policy for verify Jobs also covers the agent environment. (#1830, #1826)
- Redaction and repository targeting re-vendored from the hub; dependency alerts cleared. (#1834, #1840, #1821, #1838)

## 0.14.14 - 2026-12-11

### Added

- An opt-in, isolated acceptance designer writes independent pytest tests from an approved spec and its base snapshot. (#1729, Factory#3882)
- The review lane prepends the Factory reviewer contract and records the verdict, what was checked, what was left unchecked and the cause of each finding. (#1727, #1721)
- After the first AIFactory review round, only existing failures, regressions from the fix, findings tied to an acceptance criterion and security findings trigger another repair; the rest become notes. (#1752, #1648)

### Changed

- Portal captions and body text are larger, and the pipeline strip wraps on narrow screens. (#1762, Factory#4015)
- The welcome screen and onboarding describe generating, running and triaging tests. (#1745, #1759, #1660)
- i18next 26, react-i18next 16.6.6 and newer baked Claude Code, Gemini CLI and Codex versions. (#1756, #1655)

### Fixed

- A failed spec worktree removes the Git ref it wrote. (#1773, #1768)
- Concurrent database initialisation no longer fails on the default user. (#1772, #1770)
- A rerun after an AIFactory fix tests the fixed commit, and verification tests the exact commit AIFactory handed over. (#1771, #1767, #1769, #1766)
- A repair request sent back to AIFactory names the commit the failing run tested. (#1765, #1744)
- The QA reviewer and fixer prompts are restored. (#1764, #1728)
- Onboarding progress announces each step to screen readers. (#1761, #1760)
- The runtime base builds again on Python 3.14, and the root Dockerfile may not touch the package index. (#1753, #1754, #1757, Factory#3880)
- The evaluator quotes the failing run output beside the judge's rationale. (#1751, #1610)
- An all-reject triage is shown and scored as failed. (#1750, #1706)
- Regenerated tests count toward their original acceptance criterion. (#1747, #1707)
- Reconciliation preserves a terminal verdict. (#1743)
- Kubernetes Jobs no longer inherit service-link environment variables. (#1740, Factory#3855)

### Security

- The metered acceptance designer requires an explicit Claude Console API key and refuses missing or mixed credentials. (#1737, #1736, #1732, #1731)
- Updated React Router, cross-spawn, minimatch, npm's tar and OpenSSL for security advisories. (#1734, #1733, #1755, #1739)

## 0.14.13 - 2026-11-29

### Fixed

- Direct-ingest verify Jobs use project-scoped IDs. Packed restore checks that the durable Job owns the workspace before publishing a completion receipt. (#1722)
- Verification runs an explicitly required checked-in pytest suite from the pinned revision. A generated test with grounded evidence of a spec contradiction can get bounded regeneration, with fresh execution and independent acceptance required for replacement. (#1716)

## 0.14.12 - 2026-11-27

Merged to `dev` since 0.14.11.

### Added

- Spec ingest (`POST /api/specs/ingest` and the mcp-stdio proxy) accepts an optional `correlation_key`. The key must be at most 128 characters from a safe set and never all digits; a blank value means no key. It is stored in `context/source.json`, so a `factory test` verify can join the run's CFactory work item. A handoff contract's own key still wins. (#1713, #1714, Factory#3939)

## 0.14.11 - 2026-11-27

Merged to `dev` since 0.14.10.

### Fixed

- A generated test that contradicts the spec no longer fails a correct build.
  - **Regeneration:** the regeneration brief names the contradiction. The replacement is judged independently of the first pass, and it may drop the expectation that contradicts the spec.
  - **Discard:** if the replacement is again unanimously rejected for contradicting the same acceptance criterion, the test is discarded as a test defect and does not count as a code failure. This needs at least 3 votes per pass and a consistent assertion failure, and the test's plan phase and the run must each keep a passing test. Each discard is listed in the triage report. (#1710, #1711)

## 0.14.10 - 2026-11-27

Merged to `dev` since 0.14.9.

### Fixed

- A test TFactory generated badly no longer fails a correct build.
  - **Which rejects are regenerated:** test-quality rejects (the test passed, was flaky or was judged weak or not relevant) get one regeneration inside the evaluator, on the same build. A consistently failing assertion qualifies only when every judge quotes the acceptance criterion it contradicts.
  - **When a replacement counts:** it must be stable, kill its mutation and be accepted. Otherwise the original stays `reject`.
  - **All-reject runs:** these now end `triaged`, with completion `failure`/`product_failed`, not `triaged_empty` or success. (#1701, #1708)
- At OIDC login the organization's recorded owner keeps `owner`, whatever the IdP groups claim says. A failed project-settings save now shows the server's reason. (#1702, #1703)
- An SSO login is bound to an existing account by email only when the ID token says `email_verified: true` and the account isn't linked to another identity. Binding clears the local password. A refused bind returns 403. (#1704, #1705)

## 0.14.9 - 2026-11-26

Merged to `dev` since 0.14.8.

### Fixed

- Verify Job names end in a 12-hex hash of the full job id, and the verify reaper leaves a row alone when the Job under its name belongs to another job id. (Factory#3922, #1699)

## Unreleased

### Security

- A task's repository identity (provider, repository, branch, commit, callback address) is now recorded at ingest, outside the workspace, and only that record is trusted. A `context/source.json` that holds a value never recorded fails the stage (`identity_mismatch`). Until ingested again, tasks created before this release and tasks in flight at deploy still run and report, but TFactory no longer pushes their tests, posts their PR comment (it is written to `findings/pr_comment_body.md`) or commit status, sends a handback or regression revert request, or runs the CI-native lane; a merge needs an explicit `target_branch`, and the completion event and task detail carry no repository, branch or commit. A push is also refused when the checkout's `origin` differs from the recorded clone URL. (#1825)

### Added

- Opt-in CI-native verify lane: with `TFACTORY_CI_NATIVE_LANE=1` and a `.factory.yml` listing `ci`, TFactory dispatches the repository's trusted GitHub workflow, reads the JUnit result and gates the sandbox (Jobs lane) credentials by policy; the same policy limits broker credentials in agent environments, which get none while the lane is on and no policy grant is known; with the flag off the triage report ignores earlier CI records (Part of #1649, #1826)

### Fixed

- A task is now reserved while it is created, replaced, changed or deleted: a second request for the same task is refused (409) instead of colliding with the first, and an ingest that was interrupted recovers on the next try. A task folder already left stuck by an older version still has to be removed by hand. (#1843)

## 0.14.8 — top-bar project dropdown fix (2026-11-25)

### Fixed

- **ui (Factory#3903, #1694, #1696):** the project dropdown is no longer clipped by the top bar, and the page name is no longer truncated next to the project pill.

## 0.14.7 — mcp-stdio tasks archive proxy (2026-11-24)

### Added

- **mcp-stdio (#1687, Factory#3882 step 1b, #1689):** proxy routes for the factory CLI, including the tasks archive proxy that `factory archive tf:` needs.

## 0.14.6 — Project switcher fix and GHCR runtime base (2026-11-24)

### Fixed

- **Frontend (Factory#3887, #1688):** the top-bar project switcher no longer shows the pod filesystem path.

### Changed

- **CI (Factory#3880, #1682):** the runtime image base is hosted on GHCR (phase 1), so releases stop depending on Chainguard.
- **Deps (#1684):** bump chainguard/python in /docker.

## 0.14.5 — Mobile top bar and auth comment (2026-11-23)

### Changed

- **Frontend (Factory#3876, #1678):** re-vendor the shared shell at hub 3b02535; the top bar fits at 390px.

### Maintenance

- **Auth (#1673, #1677):** explain the fail-closed `except` in WebSocket cookie auth (comment only).

## 0.14.4 — WebSocket SSO cookie auth (2026-11-23)

### Fixed

- **Auth (#1673, #1674):** WebSockets accept the SSO `access_token` cookie for same-host origins; the log stream accepts and then closes with 4001/4003 instead of an HTTP 403; the log viewer stops after repeated failures.

## 0.14.3 — Shared Factory shell (2026-11-23)

### Changed

- **Frontend (Factory#3876, #1670):** adopt the shared Factory shell: AppShell with a 48px top bar, a 64px pipeline strip, WorkCard / WorkColumn, Settings and Preferences routes, ProjectTabBar removed, and the factory-ui pin moved to c6cf953.

## 0.14.2 — Factory design tokens and Tests view buttons (2026-11-23)

### Changed

- **Frontend (#1665, #1667):** adopt the shared Factory design tokens: new dark and light colours, `data-portal="test"`, the terminal palette, and the factory-ui drift pin moved to 7f3ca3f.

### Fixed

- **Frontend (#1660, #1666):** the Failed filter and the Re-run/Dismiss buttons use the house Button.

## 0.14.1 — UI test fixes for the project view (2026-11-23)

### Fixed

- **Backend (#1660, #1661):** the project env viewer no longer returns 403 and redacts secret values; runs and the rerun route are project-scoped; `GET /api/projects` returns `slug` and `repoLabel`.
- **Frontend (#1660, #1662):** the Tests view is project-scoped, with a Failed (N) filter and Re-run/Dismiss actions; the app version is shown; Add Project has sensible defaults.
- **Deps (#1658):** bump typescript-eslint to 8.73 for minimatch 11.

### Added

- **Specs (#1659):** `no_register` ingest, `planner_reason` and contract provenance fields (Factory#3865).

## 0.14.0 — Project-role enforcement and the project view (2026-11-23)

### Added

- **Authz:** `require_project_role` enforces scopes ∩ project grants on every project-scoped path; the legacy shared token keeps full access by default (`APP_LEGACY_SHARED_TOKEN_FULL_ACCESS=true`) (#1650, #1651).
- **Frontend:** the AIFactory-style project view with `/p/:slug` routes, breadcrumb and My projects (#1653, #1654).

## 0.13.6 — Claude 5.5, GPT-6 and Gemini 4 models, CLI update fix (2026-11-19)

### Added

- **Models:** enable the Claude 5.5, GPT-6 and Gemini 4 model families for Claude, Codex and agy (#1641, #1643).

### Fixed

- **CLI accounts:** CLI Update/Install writes into a writable prefix and surfaces real errors (#1642, #1644).

## 0.13.5 — Preflight same-named package roots (2026-11-19)

### Fixed

- **Preflight:** try every same-named package root before rejecting a missing attribute, and the runner PYTHONPATH covers them (#1637, #1638).

## 0.13.4 — Verify api lane app selection, literal gate params (2026-11-19)

### Fixed

- **Verify:** the api lane serves the python app nearest the spec targets, with requests installed (#1582, #1633).
- **Verify:** literal gate layout params, a verify-running status, and API-lane DB isolation (#1630, #1631, #1632, #1634).

## 0.13.3 — Triager Go paths, status identity guard, verify Job env (2026-11-19)

### Fixed

- **Triager:** a verdict's test file resolves at the spec root when `tests/<file>` is absent and is committed under its real name; blank or undecodable sources are rejected with a reason (#1624, #1627).
- **Status:** a status.json naming another task never answers for the requested id (#1597, #1627).
- **Verify:** serve targets are inferred from script files named in the spec when source.json has none (#1609, #1627); verify Job pods no longer receive service-link env, and a contract-less FastAPI api lane takes the nix Job (#1625, #1582, #1626).

## 0.13.2 — Lane env fixes and literal-gate waiver (2026-11-19)

### Fixed

- **Lanes:** authenticated nix fetches via an optional Kubernetes Secret, an honest not_run result when `nix develop` fails, and a bounded SUT health wait that reports why it failed (#1617, #1618, #1621).
- **Verify:** the criterion-literal gate is waived after repeated rejection of the same subtask, and a unit-only framework declared on the api lane is moved to unit (#1619, #1616, #1620).

## 0.13.1 — Verify status ingest, contract-less API services, safe multi-replica reconciler (2026-11-19)

### Fixed

- **Verify:** task status is ingested from the Job result, contract-less api services start, and a node subdir is served from its own directory (#1597, #1582, #1609, #1611).
- **Web server:** the inline-stage reconciler is owner-aware, so multiple replicas no longer reap each other's running stages (#1599, #1612).

## 0.13.0 — Services and self-served SUT in the verify Job (2026-11-19)

### Added

- **Verify:** postgres/redis sidecars and a self-served system under test in the nix pytest Job, so specs that declare services now run instead of halting early (#1582, #1606).

### Fixed

- **Verify:** a running verify Job is no longer reaped; task status reads the ingest workspace (#1599, #1597, #1605).
- **Shell lane:** per-file bats runs, no nix/network tests, full TAP counts (#1601, #1604).
- **Git writer:** delivery works from a detached checkout when the branch is in use (#1598, #1602).
- **Lanes:** vitest subpackages run vitest; playwright accepts `.spec.js` and `testDir` (#1600, #1579, #1603).

## 0.12.2 — Workspace refresh no longer breaks on a deleted branch (2026-11-19)

### Fixed

- **Ingest:** `POST /api/specs/ingest` with `repo` no longer returns 502 when the shared workspace clone sits on a branch deleted upstream; a no-branch refresh now resets the local default branch onto the remote default tip instead of `git pull --ff-only` (#1594).

## 0.12.1 — Zero executed tests cannot claim a VAL level (2026-11-19)

### Fixed

- **Verify:** a run that executed zero tests (collection error, nothing run) can no longer claim a VAL level (#1583).
- **Verify:** a spec that declares sidecar services halts early instead of running tests that cannot pass; provisioning services is still open (#1582, #1586).

## 0.12.0 — Rust and shell lanes, branch verify over MCP (2026-11-19)

### Added

- **Verify:** verify a cluster-built branch over MCP via `repo`/`branch`/`pr_number` (#1574, #1587).
- **Shell lane:** `frameworks/bats` and an in-cluster bats + shellcheck unit lane
  (the project's own flake devShell when it has one), so a bash project gets
  `.bats` tests instead of pytest wrappers (#1581).
- **Rust lane:** `frameworks/cargo-test` and an in-cluster `cargo test` unit lane,
  so the Planner can emit Rust subtasks and the Evaluator runs them in the
  per-task Nix shell (#1578).

### Fixed

- An all-skipped pytest run is `not_run` (exit 125), not a pass or a surviving
  mutant, on the Nix, host and Docker runners (#1581).
- Completed subtasks that no lane admits fail closed instead of `evaluated_empty` (#1580, #1585).
- **Verify:** Go test-name collisions and `.ts` paths in JS-only repos (#1577, #1579, #1584).

## 0.11.8 — Missing runner image is a not-run, not a rejection (2026-11-18)

### Fixed

- **Verify:** docker exit 125 (runner image missing) is now a lane `not_run`
  like exit 126/127, instead of `consistent_fail` rejecting every test and
  handing AIFactory a handback that blames correct code (#1573, #1575).

## 0.11.7 — Plan-Slug trailers in gitops bump (2026-11-18)

### Changed

- **CD:** carry Plan-Slug trailers into the factory-gitops image bump commit
  (#1568, #1570).

### Docs

- Add the tfactory-deploy-runbook skill and align RELEASE.md with the
  workflows (#1958, #1569).

## 0.11.6 — WebSocket handler fix and Bitbucket provider (2026-11-18)

### Fixed

- **Frontend:** keep WebSocket handlers across reconnects (#1564, #1565).

### Changed

- **Runners:** vendor the Bitbucket code provider from the hub
  (Factory#3776, #1561).

## 0.11.5 — WebSocket key-owner check (2026-11-18)

### Fixed

- **WebSocket:** check the API key owner is active; log WS key and
  org-lookup failures (#312, #1560).

## 0.11.4 — String work-item identifier and Docker CVE floor (2026-11-17)

### Changed

- **Contracts:** work-item identifier is a string; `provenance.issue_number`
  synced from the hub schema; factory-github re-vendored
  (Factory#3774, #1556, #1557).

### Security

- **Docker:** Python 3.14 floor for CVE-2026-119170 (#1555).

## 0.11.3 — Memory cross-process lock and pool merge (2026-11-17)

### Fixed

- **Memory:** cross-process lock, pool merge, Graphiti caps and project pool
  (#389, #1548).

## 0.11.2 — Provider protocol callers, contract sync, sandbox pin (2026-11-17)

### Changed

- **GitHub:** service callers use the provider protocol; factory-github
  re-vendored (RFC-0022 2b, #1547).
- **Contracts:** `execution.route` and `phase_routes` synced from the hub
  schema (Factory#3801, #1549).
- **Sandbox:** agent_sandbox `.hub-sha` pinned to hub fa47f57
  (Factory#3737, #1546).

## 0.11.1 — Sandbox git baseline and project org stamp (2026-11-17)

### Added

- **Sandbox:** git metadata baseline and remote program refusal
  (Factory#3737, #1539).

### Fixed

- **RBAC:** new projects are stamped with the creator's org_id (#1537, #1538).

## 0.11.0 — Memory ranking, scratchpad dead ends and promotion gates (2026-11-17)

### Added

- **Memory:** retrieval ranking, a scratchpad for dead ends and promotion gates
  (RFC-0021, Factory#3765, #3766, #3767, #1540).

## 0.10.3 — Sandbox env re-vendor (2026-11-17)

### Changed

- Hub `agent_sandbox` env.py re-vendored, pinned to hub b3844b8
  (Factory#3737, #1532).

## 0.10.2 — Git signing env, ingest provenance bounds, verify Job storage limit, CLI pins (2026-11-17)

### Fixed

- **Review git writer signing env** is set explicitly, and ingest provenance
  fields are bounded and validated (#1511, #1529).
- **Verify and lane Jobs carry an ephemeral-storage limit** (#1507, #1530).

### Changed

- **Baked agent-CLI pins bumped:** claude-code 2.1.325, gemini-cli 0.68.0,
  codex 0.169.0 (#1505).
- Hub shared packages re-vendored (Factory#3745, #1531).

## 0.10.1 — Review fixes: run guard, verify Job limits, project .env URLs (2026-11-16)

### Fixed

- **Run guard false halts:** the same-tool halt now counts failures per tool
  and input signature, so eight different failing Bash calls no longer stop a
  session (a true loop of identical calls still halts at eight). The token
  ceiling now bounds a single run, not the task's lifetime (#1525, #1526).
- **Run limits reach the verify Job:** the act guardrail, run token ceiling,
  max-turns and guardrail settings are forwarded to the verify Job (#1515,
  #1524).
- **Scoped assertion lock:** only the criterion's literals are locked, not
  every draft constant (#1516, #1524).

### Security

- **Project `.env` URL redirectors** load only when the host holds no matching
  credential (including the `OPENAI_API_KEY` fallback), and `GRAPHITI_MCP_URL`
  is removed from the allowlist (#1506, #1524).

## 0.10.0 — WebSocket and terminal access control, agent sandbox hardening, verify through the model gateway (2026-11-16)

### Added

- **Verify Jobs can route through the model gateway, behind a flag**
  (Factory#1959, #1520).
- **A failing post-merge regression run is reported to AIFactory's revert
  route** (#1517).
- **Agent run guardrails:** anti-loop guardrail, a run token ceiling and a
  configurable max-turns setting (#1510, #1515).
- **Memory:** an exact-repeat gate on memory writers (RFC-0021 Phase 1, #1497),
  per-session-type caps, `last_confirmed_at` and demotion (Phase 2, #1514).
- **Originator and agent identity** carried from ingest to the completion event
  (#1513).
- **Scoped `acw_` API keys are accepted on WebSocket** (Factory#312, #1496).
- Docs site refreshed for August-November 2026 (#1503).

### Security

- **WebSockets are confined to the caller's orgs:** `/ws/events` (#1500),
  per-task sockets with fresh memberships (#1509) and `/ws/logs` and
  `/ws/progress` (#1512).
- **Terminal PTY sessions are bound to their owner and project** (#1518).
- **Agent sandbox:** agent children get an allowlisted environment (#1501),
  project `.env` keys loaded into the runner env are allowlisted (#1506), the
  shared `agent_sandbox` package is adopted and git calls are pinned (#1511),
  runner secrets are stripped and the server is non-dumpable (#1519).
- Base-image and dependency floors: libexpat1 `2.10.0-r0` (#1498).

### Fixed

- **Boot migrations are serialised with a Postgres advisory lock** (#1488,
  #1491).
- **Chart:** alembic hook Job for `migrations.autoApply=false` (#1493).
- **Memory:** session files are never overwritten and the novelty gate edge
  cases are hardened (#1508).
- **Functional test generation** writes assertions from the criterion before
  the diff (#1502, #1516).

### Changed

- Cleared open CodeQL alerts on the new code: unused globals, empty excepts, lazy imports read as cycles (#1522).
- Baked agent-CLI pins bumped: claude-code 2.1.319, gemini-cli 0.67.0,
  codex 0.167.0 (#1494); github-actions group bumped (#1499); `artifact_store`
  re-vendored with `get_bytes(max_bytes=)` (#1507).

## 0.9.49 — worktree resolve by exact project id, Copilot MCP fails closed (2026-10-31)

### Changed

- **Behaviour change: worktree resolve writes need `project_id:spec_id`
  (#1479, #1484).** `POST /api/tasks/{task_id}/worktree/resolve-uncommitted`
  and `/worktree/resolve-git-merge` match the project by exact id, like
  `/worktree/diff`, `/worktree/status` and `/worktree/merge-preview`; a bare
  spec id gets `400` and there is no scan across projects. The web UI already
  sends `project_id:spec_id`.
- **Worktree reads have a viewer check (#1479, #1484).**
  `GET .../worktree/merge-preview`, `/worktree/status` and `/worktree/diff`
  now require `viewer` on the task, in shadow mode behind
  `RBAC_ENFORCE_TASK_ROUTES` (still off) like the other task routes.
- **Copilot dispatch carries the task id (#1487, #1489).** The issue body and
  the `@copilot` prompt now contain `project_id:spec_id` and name it as the
  `task_id` for `tfactory_get_test_plan`, `tfactory_get_spec` and
  `tfactory_get_ac_map`. `dispatch_test_writing` takes required `project_id`
  and `spec_id` keyword arguments.

### Security

- **Behaviour change: the Copilot MCP endpoint fails closed (#1480, #1485).**
  `/mcp` answers `503` on every request when `COPILOT_MCP_TFACTORY_TOKEN` is
  unset or blank (the route stays mounted). Prod does not set the token, so
  `/mcp` answers `503` in prod; this is intended. The bearer is compared with
  `hmac.compare_digest`; a wrong or missing bearer still gets `401`. Tools take
  `task_id` as `project_id:spec_id` (bare or unsafe id → `400`); the scan
  across every project is gone.
- **uv floor `>=0.13.6-r1` (#1486)** in the Docker image, past
  CVE-2026-111943 (HIGH), which failed the Trivy P0 gate.

No new env vars.

## 0.9.48 — project-scoped synthetic correlation key, merge preview by exact project id (2026-10-30)

### Changed

- **Behaviour change: the synthetic correlation key is project-scoped
  (AIFactory#1972, #1477).** It is now `tf-<project_id>:<spec_id>` (was
  `tf-<spec_id>`), because spec ids repeat across projects. The project id
  comes from `status.json` or `source.json`; only the
  `workspaces/<project_id>/specs/<spec_id>` layout falls back to the directory
  name. With no project id, or a key over 128 characters, TFactory logs a
  warning, sets no key (never truncates) and does not send the completion
  event; the hand-back mirror and the docs emit skip as well. Contract,
  handoff and `<repo>#<n>` keys are unchanged. Existing `tf-` work items stay
  as history (none in flight).
- **Behaviour change: worktree merge preview needs `project_id:spec_id`
  (#1474, #1478).** `GET /api/tasks/{task_id}/worktree/merge-preview` matches
  the project by exact id, like `/worktree/diff` and `/worktree/status`; a
  bare spec id gets `400`. This also fixes the web UI's merge preview, which
  already sent `project_id:spec_id` and could not be resolved.

### Security

- **joserfc floor `>=1.7.5` (#1476)** in `apps/web-server/requirements.txt`,
  past CVE-2026-119283 (HIGH, GHSA-jpxq-7h8p-2q76), which failed the Trivy P0
  gate. Not reachable here: the flaw is in `joserfc.jwe.decrypt_json` (JWE
  General JSON), and the OIDC client only verifies compact JWS through
  `joserfc.jwt.decode`.

## 0.9.47 — RBAC read paths, remote MCP authz, OIDC claims, DB pool caps (2026-10-30)

### Changed

- **Behaviour change: worktree diff/status need `project_id:spec_id` (#1466,
  #1472).** `GET /api/tasks/{task_id}/worktree/diff` and `/worktree/status`
  now match the project by exact id; a bare spec id gets `400` and there is
  no cross-project spec scan. Callers passing a bare spec id must send
  `project_id:spec_id`.
- **Behaviour change: MCP/REST read-path RBAC (#1466, #1472).** The stdio MCP
  read proxies (`/tasks/{id}`, `/status`, `/logs`, `/worktree/diff`) check the
  key at `viewer` (`_authorized_key` now takes a minimum role; writes stay at
  `member`). A cross-org key gets `403` always. An org-scoped `acw_` key on an
  unknown project gets `404` always. A project registry read error now returns
  `503` for org-scoped keys, lists included (previously failed open in shadow
  mode). The list proxies (`/projects`, `/tasks`, `/tasks/running`) filter out
  other orgs' projects. `GET /api/tasks/{task_id}/agent-console/sse` now needs
  `viewer`, and `console.attach`/`console.detach` audit rows record the actor.
  Same-org role checks stay in shadow mode behind `RBAC_ENFORCE_TASK_ROUTES`
  (still off).
- **Task-route RBAC gaps closed before S6 (#1458, #1465).** Project task
  create/archive/unarchive and agent-console attach/detach need `member`; logs
  watch/unwatch and the console WebSocket need `viewer` (log watch was
  `member`); stdio MCP write proxies check the key's principal at `member`.
  All in shadow mode behind `RBAC_ENFORCE_TASK_ROUTES`, except the stdio MCP
  cross-org check, which always denies (`403`). The authz check releases its
  pooled connection on every path. Agent-console attach/detach/WebSocket
  return `404` when the project prefix does not match the session's project.
- **Behaviour change: repo-scoped correlation key (#1467, #1468).** A task with
  an issue but no known repo now gets the synthetic `tf-<spec_id>` key instead
  of a bare issue number (triager completion and hand-back). Contract/handoff
  keys and `<repo>#<n>` are unchanged. A task already in flight under a bare
  number continues on a new CFactory card.
- **Postgres pool caps (#1469, #1471).** Main engine 2 + 2 per pod (was
  5 + 10), per-dispatch verify engine 1 + 0 (was 5 + 10), checkout timeout
  10 s (was 30 s). **New env vars** (optional, defaults as listed):
  `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `VERIFY_DB_POOL_SIZE`,
  `VERIFY_DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`. SQLite is unaffected.

### Security

- **Remote MCP authorizes the calling key per tool call (#1456, #1470).** Tool
  calls check the key's owner against the target project (`viewer` for
  `mcp:read`, `member` for `mcp:write`, always enforced); `list_projects`
  returns only the key's org; each SSE session is bound to the key that opened
  it (`403` otherwise). Ported to the mcp 2.x lowlevel API
  (`apps/web-server/requirements.txt` pins `mcp>=2.0`); tool calls no longer
  fail with "missing auth context". Remote MCP stays off by default
  (`TFACTORY_MCP_REMOTE_ENABLED`). Once enabled, projects without `org_id`
  refuse owned keys.
- **OIDC ID-token claims enforced (#1460, #1464).** The callback rejects an ID
  token whose `iss` is not `APP_OIDC_ISSUER_URL` (trailing slash accepted),
  whose `aud` lacks the client id, that has no `exp`, or that is not signed
  RS/ES/PS 256–512, whatever discovery advertises. Azure AD v1 issuers must
  switch to the v2.0 endpoint.
- **`postcss-selector-parser` override `^6.1.5` (#1473, Dependabot #71)**, and
  `@tailwindcss/typography` 0.5.20. Frontend build only.

## 0.9.46 — task-route RBAC (shadow mode) and API-key scope caps (2026-10-30)

### Added

- **Task-route role checks, shadow mode (#1450, #1457).** The 20 task-keyed
  write routes under `/api/tasks/{task_id}` (start/stop/recover, status and
  task edits, delete, clarifications, log watch, plan approve/reject, worktree
  actions) now require `member` in the project's org. New env var
  `RBAC_ENFORCE_TASK_ROUTES` (`APP_RBAC_ENFORCE_TASK_ROUTES`), default **off =
  shadow mode**: a would-be denial is logged and audited as
  `authz.task.would_deny` and the handler runs unchanged; lookup errors fail
  open. With it on, denials return `403` and are audited as
  `authz.task.denied`. Do not enable it before RBAC slice S6: TFactory
  projects have no `org_id` yet, so enforcing now would lock every human out.

### Changed

- **Behaviour change: `acw_` API-key scope caps (#1450, #1457).** At mint, an
  `acw_` principal cannot mint keys (`403`), and a caller below `member` may
  request only `mcp:read` (`403` otherwise). At auth, a key's scopes are
  capped by its owner's *current* role in the key's org; with no membership
  the key has no scopes (REST returns `403`). Applies to remote MCP and the
  REST `acw_` path. Prod had 0 `api_keys` rows when this shipped.

### Security

- **Authlib floor raised to `>=1.9.1` (#1459)** in
  `apps/web-server/requirements.txt`, past CVE-2026-96760 (CRITICAL),
  CVE-2026-114615 and CVE-2026-114616. The image already resolved the latest
  release; not reachable in this code (ID tokens are verified with joserfc).
- **Image: `py3-pip-wheel>=26.2.2-r1` floor (#1463)** past CVE-2026-114613
  (HIGH), a memory leak in the msgpack 1.2.1 vendored by the base image's pip
  wheel. Image only; no runtime change.

### CI

- **GitHub Actions bumps (#1461):** setup-python 7.1.0, setup-uv 10.3.2,
  codeql-action 4.39.1, docker/login-action 4.7.0.

## 0.9.45 — audit export gated on org admin or service principal (2026-10-27)

### Changed

- **Behaviour change: `GET /api/audit/export` is gated (#1451, #1452).** With
  `org_id`, the caller needs `admin`/`owner` in that org (read from the DB
  `OrgMember` row, never a JWT role); an `acw_` API key may export only its
  own org. Without `org_id`, only a service principal (the legacy
  `APP_API_TOKEN`, or `DISABLE_AUTH` dev) may export. Anyone else gets a
  `403`. The auth middleware now marks those principals `is_service`. No new
  env var.

### Tests

- **Worktree repair test accepts the git 2.56 broken-gitfile message (#1453,
  #1454).** Test only; no runtime change.

## 0.9.44 — contract signature verification (warn), authenticated handback and completion events (2026-10-26)

### Added

- **Contract signature verification, warn mode (#1432, #1444).** Spec ingest
  verifies PFactory's Ed25519 `approval.pubkey_signature` (over
  `signed_contract`, or `contract` when there is none) and checks that the
  signed `provenance.repo` matches the request's `repo` and its `git_url` /
  `clonedFrom`. New env vars: `TFACTORY_CONTRACT_SIGNATURE_MODE` (default
  `warn`: a failure is logged as `task contract signature invalid for ...`
  and ingest continues; `enforce` rejects; an unknown value fails closed),
  `TFACTORY_CONTRACT_PUBKEY_<AUTHORITY>__<KID>` (the keyring) and
  `TFACTORY_CONTRACT_RETIRED_KIDS` (revoked keys). With no keys configured,
  every contract warns `unsigned` and still ingests. Ingest takes an optional
  `signed_contract` field. `cryptography>=42` is now a direct dependency.

### Changed

- **Behaviour change: handback sends AIFactory a bearer token (#1445,
  #1446).** `default_sender` sends `Authorization: Bearer $APP_API_TOKEN` to
  AIFactory's apply-correction route, only when the target has the scheme and
  host of `TFACTORY_AIFACTORY_API_URL`. Sending stays off by default
  (`TFACTORY_HANDBACK_SEND`). No new env var.
- **Behaviour change: completion events to CFactory carry `APP_API_TOKEN`
  (CFactory#501, #1448).** The completion outbox and the triager's direct
  POST send `Authorization: Bearer $APP_API_TOKEN` to `/api/events`, only to
  the configured completion-webhook origin. Without the token nothing
  changes. No new env var.
- **Baked agent-CLI pins bumped (#1439):** claude-code 2.1.310, gemini-cli
  0.65.0, codex 0.164.0.

### Tests

- **Provider credentials reaching dispatched Jobs are pinned (Factory#1959,
  #1447).** Test only; no runtime change.

## 0.9.43 — task-contract schema enforced by default (2026-10-26)

### Changed

- **Behaviour change: task-contract schema enforcement is now the default
  (#1431, #1442).** `TFACTORY_CONTRACT_SCHEMA_MODE` defaults to `enforce`:
  spec ingest rejects a contract that fails the vendored schema with a `400`
  before creating a workspace. Set `TFACTORY_CONTRACT_SCHEMA_MODE=warn` to log
  and continue instead. An unknown value still enforces; a request with no
  contract is unchanged.

### Docs

- **Intent, spec and plan for contract signature verification (#1432, #1441).**
  No code.

## 0.9.42 — a schema-valid proof-run contract, and triage on every handback (2026-10-26)

### Fixed

- **Proof-run ingest template sends a schema-valid task contract (#1431, #1438).**
  A checked-in ingest template carries a contract that passes the vendored
  RFC-0002 schema (`contract_version` "2", feature, workflow_type, phases), and
  a test validates it. This is the first half of #1431; flipping
  `TFACTORY_CONTRACT_SCHEMA_MODE` to `enforce` follows.
- **Every handback path sends triage (#1430, #1436).** The three markdown-only
  handback skills now run `python -m agents.handback <spec_dir> --send`, which
  sends triage, `manifest_hash` and `correlation_key`. The MCP
  `task_apply_correction` call stays only as a marked fallback.

### Changed

- **Git ref and date validators live in `_specpath` (#1435, #1437).** No
  behaviour change.

## 0.9.41 — check the task contract at ingest, and keep CodeQL at zero (2026-10-24)

### Added

- **Spec ingest checks the task contract against its schema (#1427, #1433).**
  `POST /api/specs` validates an incoming RFC-0002 task contract against the
  vendored JSON schema before the spec dir is created. Errors name the field
  path and validator, never the contract's values. `TFACTORY_CONTRACT_SCHEMA_MODE`
  is `warn` by default (log and continue) or `enforce` (reject with `400`); an
  unknown value enforces. Warn is the default because 7 of the 14 stored
  contracts fail today (#1431 tracks fixing the sender and then flipping the
  default). A request with no contract is unchanged. New dependency:
  `jsonschema>=4.18`.
- **Weekly CodeQL ratchet (Factory#813, #1426).** A scheduled workflow fails
  when open critical, high, error or medium CodeQL alerts exceed
  `.github/codeql-baseline.json`, which is now 0 for all four.

### Security

- **Two CodeQL injection alerts no longer re-open (#1428, #1429).** Worktree
  create routes the name through `safe_component`. `GET /files/{id}/diff`
  checks `base` against the same git ref allow-list as the changelog routes,
  so a `base` with `~` or `^` (e.g. `HEAD~1`) now gets a `400`. The
  command-injection CodeQL query trusts that allow-list.

## 0.9.40 — no custom launch program, and project browsing stays under your roots (2026-10-24)

### Security

- **Open in IDE / terminal no longer takes a custom program (Factory#813,
  #1424).** `customPath` on the worktree open-in-IDE and open-in-terminal
  routes is refused with a `400`; the program always comes from the fixed IDE
  and terminal tables. The frontend stops sending it, so a saved custom IDE or
  terminal path is ignored instead of failing every open. A CodeQL twin query
  replaces stock `py/command-line-injection`, with `_safe_arg` as its barrier.
- **Project browsing and scan are confined to browse roots (Factory#813,
  #1424).** `/files/discover` and `POST /projects/scan` now answer `403` for a
  path outside `$HOME` and the new `APP_FILE_BROWSE_ROOTS` (an `os.pathsep`
  list). Registered projects do not widen the roots. An unresolvable path
  (unknown `~user`, symlink loop) fails closed. The Add Project dialog now
  starts at `~` instead of `/home`.

## 0.9.39 — image floors past two HIGH CVEs: undici and brotli (2026-10-24)

### Security

- **npm's vendored undici 6.29.1 and Wolfi brotli 1.2.0-r7 (#1422).** The
  image's npm bundle shipped undici 6.28.1 (CVE-2026-109869, HIGH); the
  vendored-deps overlay now pins 6.29.1 and asserts it. The base layer's
  `libbrotlicommon1`, `libbrotlidec1` and `libbrotlienc1` were 1.2.0-r5
  (CVE-2026-111497, HIGH); they now have an apk floor of 1.2.0-r7.

## 0.9.38 — verify a known ref, honour the repo flake, and never count a missing tool as a kill (2026-10-23)

### Changed

- **Spec ingest ref follow-ups (#1416).** Reclaiming a terminal spec's
  worktree now also deletes its `refs/tfactory/specs/<id>` fetch ref, so its
  objects can be garbage-collected. An ingest with both `ref` and
  `source_branch` is rejected with a `400` instead of dropping `ref`. The spec
  sources guide and the creating-tests doc describe `ref` and say a commit
  must be a full 40-character SHA.

- **Spec ingest verifies a fetched, recorded ref, never the shared checkout as
  it stands (#1404).** A target-mode ingest (no `source_branch`) used to test
  whatever the project's shared checkout had on disk; live, that was a task
  branch a month old. Ingest now takes an optional `ref` (branch, tag or
  commit), defaulting to origin's default branch, fetches it, and verifies a
  detached per-run worktree of that commit, as `source_branch` already did.
  The shared checkout is not touched. `source_ref` and `source_sha` are
  recorded in `status.json` and `source.json`, so the verdict's commit is the
  one verified. A fetch or resolve failure fails the run as `not_run` /
  `environment`. A git project with no `origin` now fails this way too.
- **A git-tracked repo `flake.nix` puts a contract-less run on Nix (#1397).** The evaluator and the pytest lane now share one check, `has_nix_env`: a contract-declared Nix env, or a `flake.nix` that git tracks. A contract-less run with a committed flake sends its lanes to a Nix Job in the repo devShell instead of falling back to host/docker. An untracked or generated flake never counts.

### Fixed

- **A mutant that never ran is `not_run`, not `killed` (#1415).** In the batched Nix path, `run_mutate_probe` and the Java and Rust probes, an exit of 126 or 127 now gives `not_run`, from the same code list stability uses. A `not_run` mutation drops out of confidence, like having no mutation signal.
- **A missing Stryker is `not_run`, not `no_mutant` (#1419).** The TypeScript probe returns `not_run` when Stryker exits 126/127 or writes no report. `no_mutant` stays for a real report with zero mutants.

## 0.9.37 — verify always packs; the repo PVC co-mount is gone (2026-10-23)

### Changed

- **Verify always packs its workspace; the repo PVC co-mount is gone (#1160
  PR B).** No verify Job or nested lane Job mounts the workspaces PVC any more
  (the `/nix` warm-store PVC is unchanged). `TFACTORY_PACK_WORKSPACE` is
  ignored (logged once if still set), and `TFACTORY_WORKSPACES_PVC` is no
  longer read. A pack failure is no longer fail-open. At dispatch, it
  records the run `failed` with `verify: not_run`, `failure_kind: environment`
  and applies no Job, so there is no co-mount and no in-pod fallback. A lane
  pack or input-fetch failure is classified `environment`, so its verdict is
  `not_run`. The control-plane restore of the pushed-back workspace is
  unchanged.

### Fixed

- A generated, untracked `flake.nix`/`flake.lock` is removed on every lane exit path, including the early return when no Nix runner image is set and a failed module-dir lookup or staging. A git-tracked flake is never deleted. (#1405, #1410)

## 0.9.36 — Nix lanes keep their junit and coverage (2026-10-23)

### Fixed

- Nix batched pytest lanes now save their `junit.xml` and `coverage.xml` to `findings/_run_artifacts/<stem>/`, packed and unpacked, so the verdict's coverage is measured instead of reading 0. The reports were always written and brought back, but the batched stability and signals passes never kept them. This predates packing. (#1407, #1408)

## 0.9.35 — a stray generated flake no longer poses as the repo's (2026-10-22)

### Fixed

- A `flake.nix` counts as repo-owned only when git tracks it. An untracked flake that an earlier fallback generated into the shared checkout was honoured as the repo's own, so verify lanes ran in the wrong devShell (Node-only, no Python). Lanes now delete the generated, untracked flake and lock after the job, and the log names the flake's origin and hash. (#1400, #1403)
- A lane that exits 126 or 127 (the command was not found or could not run) is graded `not_run` with an environment cause, not a consistent failure the reviewers reject. (#1401, #1402)

## 0.9.34 — packed lanes can hand their results back (2026-10-22)

### Fixed

- Packed verify lanes (`TFACTORY_PACK_WORKSPACE=true`) now presign their result upload with SigV4, so `x-amz-tagging` is a signed header the lane script sends. Before, the presign was SigV2 with the tag in the query string, so MinIO answered the upload with 403 and every lane graded `not_run`. A round-trip test runs against MinIO when `TF_TEST_MINIO_ENDPOINT` is set. (#1396, #1398)

## 0.9.33 — packed verify lanes stop riding the RWO PVC (2026-10-22)

Both changes sit behind `TFACTORY_PACK_WORKSPACE`, which stays unset in this
release, so default behaviour is unchanged. They prepare step 5 of #1160
(drop `repo_pvc` so verify can run on any node).

- **Packed verify lanes get their workdir through the object store, not the
  RWO PVC (#1391, PR #1392).** In packed mode the verify Job no longer forwards
  `TFACTORY_WORKSPACES_PVC`/`TFACTORY_DATA_ROOT` to its per-lane Nix Jobs. Each
  lane packs its workdir, runs on an emptyDir using two single-object presigned
  URLs (no S3 credentials in the lane), and its junit, coverage and screenshots
  are restored into the verify Job's workdir through the safe extractor.
- **Packed lanes are hardened (#1393, PR #1394).**
  - Results that never came back are never a pass: the lane's exit markers are
    neutralised and pytest/jest lanes grade as an infra `not_run`.
  - Lane objects are always deleted, even when Job creation or polling raises,
    and the output object carries the workspace lifecycle tag.
  - The lane command runs under a reserved time budget so the result
    push-back fits inside the Job deadline.

## 0.9.32 — security floors, JVM grading per class, and Swift says it is unsupported (2026-10-22)

- **Image security floors (PR #1380).** The runtime image floors `curl`,
  `libcurl-openssl4` and `ca-certificates-bundle` so the Trivy P0 gate passes
  on the current base.
- **`apk del` no longer pretends to remove `py3-pip-wheel` (#1350, PR #1388).**
  python-3.14 depends on it, so apk refused and exited 0. It now ships
  deliberately (its CVEs ride base-digest bumps), and the build asserts the pip
  packages that are removed really are gone.
- **Swift is explicitly not supported (#1340, PR #1389).** There is no
  in-cluster Swift lane, so a Swift subtask is now refused with a clear reason
  instead of looking supported.
- **JVM tests are graded per class, with one stability pass per build root
  (#1341, #1356, PR #1383).**
- **The evaluator finds `.tfactory.yml` in the spec worktree when no snapshot
  exists (#1347, #1343, PR #1385).**
- **`rotate-root` runs through the async engine (#1336, #1355, PR #1384).**
- **The liveness sweep summary names the deadline and max idle (#1342,
  PR #1386).**
- Dependency bumps: baked agent-CLI pins (PR #1151), dompurify, source-map-js,
  brace-expansion, katex and mermaid, vite, vitest, GitHub Actions and CodeQL
  (PRs #1360-#1364, #1381, #1382, #1387).

## 0.9.31 — a verdict names the commit it tested, and correlation keys name their repo (2026-10-17)

- **`GET /api/tfactory/tasks/{spec_id}` returns `source_sha` (AIFactory#1766,
  PR #1378).** It is the commit the spec worktree was pinned to and verified,
  read from `context/source.json`, or `null` when unknown. Additive. AIFactory's
  merge gate compares it to the PR head, so a verdict for an older commit no
  longer passes a newer one.
- **Correlation keys are repo-scoped, `<repo>#<n>` (AIFactory#1775, PR #1377).**
  With no contract key, the completion event and the hand-back fall back to
  `<repo>#<n>` (prefixed `<provider>:` off GitHub) instead of a bare issue
  number; a build-only AIFactory contract's `correlation_key` is kept; and
  `task_control` reads `github_issue` from a qualified key. `/api/tfactory/tasks`
  rows declare `correlation_key` and `created_at`, so a poll and an event share
  a key and the newest task owns it (CFactory#484). CFactory accepts both key
  formats since CFactory#487.

## 0.9.30 — terminal states read as terminal everywhere (2026-10-15)

- **Every terminal verify status reaches CFactory (#1366, PR #1372).** The
  completion event was sent only from the Triager and the handback route, so a
  run that ended earlier (`planner_failed`, `gen_functional_failed`,
  `generated_empty`, `evaluator_failed`, or a checkout, reaper or orphan
  `failed`) stayed pending in CFactory. The shared status writer now sends it
  for every terminal status, and the notify never raises.
- **A build interrupted by a restart stops showing `in_progress` (#1368, PR
  #1375).** At startup, phases still `active` in `task_logs.json` are closed as
  `failed` with an `interrupted` marker, behind the existing
  `APP_INLINE_ORPHAN_RECONCILE_ENABLED` switch.
- **MCP `task_status` derives `lane_progress` on read (#1369, PR #1373),** as
  the portal already did, so after `evaluator_failed` it no longer reports the
  all-`pending` value written at creation.
- **`fix-stuck-tasks.py` never rewrites a terminal or unknown plan status
  (Factory#3589, PR #1374).** `failed` was missing from its list, so a plan
  closed as failed was revived as running. An unknown status is now reported
  and left unchanged.
- **The pipeline board gives `failed` and `generated_empty` terminal badges
  (#1367, PR #1371).** `failed` showed as blue "in flight", and a reaped verify
  now sits in the Report column.
- CI: factory-github drift runs on every PR (Factory#3585, PR #1370), and the
  path-filtered job no longer claims to be blocking (Factory#1026, PR #1359).
  `factory_common` http and url_safety re-vendored from hub `2364589` (PR
  #1358). Docs: six runner images are shared with PFactory (Factory#1003, PR
  #1365).

## 0.9.29 — Java runs in-cluster through Maven or Gradle, and environment failures stop blaming the subject (2026-10-08)

- **Gradle-built Java runs `gradle test` in-cluster (Factory#3151, PR #1351).**
  The Planner still pins `(java, maven, unit)`; at run time the Java runner
  picks gradle only when the project has no `pom.xml` anywhere and does have a
  Gradle build marker, adding `gradle` to that task's `system_packages` so only
  Gradle-shaped Java pays its store cost. Every other case runs Maven as before.
- **A failure that never reached the subject is `not_run` (#1344, PR #1348).**
  Environmental failures were classified `assertion`, so the handback told
  AIFactory the subject's behaviour was wrong about code no test had contacted.
- **CI unblocked (PR #1349):** npm's own vendored brace-expansion and undici are
  replaced in the image to clear three HIGH CVEs the P0 Trivy gate rejected, and
  the `secrets` gate is repaired.
- Docs: the maven descriptor header states how the Planner picks between maven
  and junit for `java.unit` (PR #1352). Dependabot: base image and
  github-actions group.
- **Java's unit lane runs in-cluster through Maven (Factory#1321, PR #1333).**
  Java was where Kotlin was before 0.9.28 with one extra gap: `.java` mapped to
  no language, no acceptance-criteria token named Java, and the only JVM
  framework (`frameworks/junit`) named a docker-host runner image this cluster
  has no container runtime for -- so a Java deliverable was unpinned, and
  pinning it would have planned subtasks that could not execute.
  `frameworks/maven` now declares Java's in-cluster unit lane, and
  `run_maven_lane_via_nix` runs it in a per-task Nix Job beside the proven
  Gradle lane, merging Surefire's per-class JUnit XML and keeping the evidence
  rule (a zero exit with no report, no tests, or recorded failures is a
  failure). `frameworks/junit` keeps its unit lane: a real, tested Java wedge
  sits behind it on the docker-host substrate. Where both claim the lane, the
  framework declaring `source_extensions` for the language wins -- the same
  field the language pin is derived from -- so Java resolves to maven, not to
  the image this cluster cannot run.
  Proven live: a three-test Maven fixture through a real Nix Job
  (`tests="3" failures="0"`, 159s cold local repository against a 900s budget),
  a mutated assertion flipping it to `failures="1"`, and the real Planner
  emitting `(java, maven, unit)` past the post-emit validator unmodified.

## 0.9.28 — Kotlin plans reach the Gradle lane, and provider install works again (2026-09-26)

- **The Planner can emit Kotlin subtasks (Factory#1311, PR #1322).** The
  in-cluster Gradle lane shipped in 0.9.27 but nothing could produce a subtask
  for it: the prompt admitted only python|typescript|go|rust, `.kt` mapped to no
  language, and the only JVM framework was `junit: language=java`, so a Kotlin
  repo read as Java and was dropped. The prompt's language vocabulary is now
  derived from the framework registry — the same registry the post-emit
  validator already enforced — and `frameworks/gradle/descriptor.yaml` declares
  Kotlin's unit lane, test paths and JUnit 5 generation guidance. Proven with a
  real Planner run: two `(kotlin, gradle, unit)` subtasks that passed the
  validator unmodified and ran green in-cluster, failing correctly under
  mutation.
- **Provider install/update works again for pip-kind runtimes (Factory#2823,
  PR #1329).** `install_argv` built a pip command, but the runtime image ships
  no pip (removed in #1284 to clear the vendored-SBOM HIGHs), so the action had
  been dead for three weeks, failing as a non-zero result nobody surfaces. It
  now runs through uv against the service interpreter and upgrades **only** the
  requested package: a bare `--upgrade` moved `starlette` off the pin that
  fastapi 0.137 broke routing over. A missing uv raises with a named cause.
- **The judge reports measured coverage, not a lane label (#1258, PR #1317).**
  Plus a regression test pinning the `covered_sut_lines=0` flag rule.
- **Models match the migrations, and drift is gated (#1314, PR #1318)** with an
  `alembic check`.
- **`ruff format` is now a required check on `dev` and `main`**
  (Factory#2943). It ran on every PR and blocked nothing, which is how #1322
  merged red and needed #1323 to repair `dev`.
- **Hub pins refreshed** to `5477f12a` across verification-core, factory-ui and
  the test-collection gate (PRs #1325, #1326) — the last had been ~32 days
  stale, so that gate was running an old checker.
- **Security:** js-yaml 4.3.2 clears `CVE-2026-84375` (PR #1293); Dependabot
  bumps for the github-actions group, vitest, browserslist and the base image.

## 0.9.27 — Kotlin runs in-cluster, and timestamps reach Postgres (2026-09-18)

- **Kotlin/Gradle verify lane runs in-cluster (Factory#1712, PR #1310).** A
  Kotlin subtask matched no lane filter, so it was silently dropped and a
  Kotlin-only plan ended as `evaluated_empty`. Kotlin now runs as a per-task
  Nix Job (`run_gradle_lane_via_nix`): the module is built in `/tmp`, JUnit
  reports are merged, and a zero Gradle exit with no report, zero tests or
  recorded failures is treated as a failure. Kotlin never goes through the
  pytest Nix batch. Proven live: a minimal module passed 3/3 and, mutated,
  failed 1/3 with the failing test named.
- **Every model timestamp is stored as naive UTC (#1308, PR #1309).** Columns
  are `timestamp without time zone`, and tz-aware values were rejected by
  asyncpg: minting an API key with an expiry returned HTTP 500,
  `ApiKey.last_used_at` was never recorded, test-target credential
  resolution raised, and `EmailAccount.token_expiry` could not be stored.
  Fixed at the column type (`UTCDateTime`) rather than at each call site.
- **Re-vendored from the hub (PR #1312):** the Kotlin descriptor, and
  `job_dispatch.py`, which now rejects a mounted service-account token without
  an explicit service account.
- **Runtime Node guards (Factory#1710, PRs #1306, #1307):** Dependabot digest
  auto-merge applies only to PRs into `dev`, and the image build fails if apk
  ever installs `nodejs`.

## 0.9.26 — measured facts and model opinion are told apart, and packed verify workspaces come home (2026-09-18)

- **Unit-lane coverage reaches the verdict (#1258, PR #1296).** Verdicts were
  matched to plan subtasks only by the judge's own `test_id`, which nothing
  validates, and coverage was read only from `findings/runs/<id>/` while the
  host runner persists it to `findings/_run_artifacts/<stem>/`. A paraphrased
  id left every verdict `lane=None` with the judge's fabricated `0`. Verdicts
  now resolve by id, then test file, then basename only when unique; coverage
  falls back to the run artifacts; a verdict without `signals_summary` can no
  longer keep a judge zero.
- **`lane_progress` reflects lanes that have run (#1259, PR #1297).** It read
  `pending` for every lane while a run had executed tests on disk. It is now
  derived from the plan and run artifacts, recomputed on every portal read, and
  guarded against a rerun's leftover files. The portal lane grid also stops
  rendering `executed` and `error` both as "in flight".
- **Model-written rationale is labelled apart from measured facts (#1195, PR
  #1298).** The handback printed every verdict reason as "Observed:" and
  AIFactory's QA Fixer acts on it. `reasons` mixes the judge LLM's prose with
  lines five deterministic writers add; provenance is now recorded where each
  line is written (`reasons_source`), rendered as **Measured** vs
  **LLM-authored, not verified** in the handback, triage report and PR
  comment, and enforced by a test that fails on any bypassing writer. The
  handback JSON change is additive.
- **Bad imports in generated tests are repaired without a Planner replan
  (#1174, PR #1300).** Imports are judged from where the test runs (a correct
  relative import was being reported), rewritten when exactly one real module
  matches, otherwise retried once with feedback
  (`TFACTORY_GEN_IMPORT_RETRIES`, default 1), then recorded — never routed to
  the replan loop #1194 reverted for its cost. The verdict names an
  unresolvable import as the cause instead of a generic flaky.
- **Packed verify workspaces are restored on the control plane; new
  `TFACTORY_PACK_WORKSPACE` toggle, default off (#1160, PR #1299).** Nothing
  read a packed Job's pushed-back workspace, so every PVC reader would have
  shown the spec at its pre-dispatch state. A restore sweep now brings back the
  spec subtree (never the worktree or the shared base clone) for finished
  Jobs, trusting an archive only when the Job's own push-back marker names it.
  Nothing changes until the toggle is set.
- **Alembic migrations no longer raise permanent CodeQL false positives
  (#1257, PR #1295).** The four identifiers Alembic reads through its loader
  are declared in `__all__` in the template and every migration; 40 open
  `py/unused-global-variable` alerts closed as fixed, with no CodeQL exclusion.
- **The runtime image takes Node from the official image, not apk (#1301,
  Factory#1710).** apk's `nodejs` required exactly the image's `GLIBC_2.44`
  with zero headroom, and the Chainguard base pins glibc exactly, so
  `apk upgrade` could not follow (#1277). Node now comes from the official
  image (v26, matching `.nvmrc`; its highest `GLIBC_` need is 2.28), with a
  build-time drift check against `.nvmrc`. Image size +3.4%.

- **Starting a task with auto-continue off no longer crashes it, after the agent
  has already spawned (#1104).** The human-review gate -- `spec_dir`,
  `require_review`, and the `--force` decision -- sat one indent level too deep,
  inside `if auto_continue:`. Nothing about reading `task_metadata.json` depends
  on auto-continue; the block had drifted under the two-line `if` above it.
  `auto_continue` is a client-supplied API field, so `POST` with
  `"auto_continue": false` reached the `spec_dir` read at
  `agent_service.py:3144`, outside the block, and raised `UnboundLocalError` --
  *after* `create_subprocess_exec` had returned. The caller was told the task
  failed while an orphaned agent process kept running against it. Two quieter
  casualties shared the block: `--force` was never decided on that path, and
  `_write_skill_context` never ran, so a task's selected skills were silently
  dropped. The same defect was present in PFactory and AIFactory and is fixed in
  all three; CodeQL flagged it here and in PFactory but not in AIFactory, so the
  alert list was not evidence of absence.
- **A retry that exhausted every attempt raises the real exception (#1104).**
  `RetryingRunner.run` ended in `raise last_exc` under a `# type: ignore[misc]`.
  It is genuinely unreachable with `None`, but stating that in code rather than
  silencing the analyzer means a future change to the `max(1, ...)` floor
  produces a named error instead of
  `TypeError: exceptions must derive from BaseException` from this frame,
  burying the real fault.
- **A generated test whose prose claims it corrected the spec is rejected
  (#995).** A coding agent that finds the behaviour disagrees with an acceptance
  criterion sometimes resolves the conflict by adjusting the test and noting that
  the criterion was wrong. The suite goes green, and the green measures the
  test's agreement with the code rather than with the requirement.
- **A contradictory acceptance criterion is reported `UNVERIFIABLE` (#896).**
  Neither pass nor fail is honest when the question is incoherent, and inventing
  one destroys the information that the criterion needs fixing.
- **Verdict lanes are stamped from the test plan, and an unattributed verdict is
  excluded rather than defaulted (#1018).** `val_block` grouped verdicts by lane
  and treated a missing lane as `unit`. Nothing ever wrote that field, so API,
  browser and integration verdicts were all graded as unit, VAL-2 saw none, and
  every run capped at VAL-0. The ceiling was structural, not earned.
- **The VAL claim names the flag count so it cannot read as a clean pass
  (#1022).** `_PASS_VERDICTS` counted a flag as a pass while the AC-fidelity
  report counted flagged-only as unverified. Two honest components disagreeing
  produced a dishonest headline.
- **A Job that exited 0 handed off; it did not die (#1014).** The reaper inferred
  death from `active == 0`, which conflates "succeeded" with "was killed" - so a
  Job that finished its stage and dispatched the next had its whole spec marked
  failed. This was the mechanism behind the false FAILURE anomalies on the board.
- **Coverage is measured from the lane's own report (#1024).** Both runner
  branches built the JUnit and coverage paths inside a scratch directory and
  removed it in a `finally` that runs before the result reaches the caller, so
  the files existed at construction and never again. They are now persisted
  before the scratch dies and re-filed under the subtask id.
- **`tests_generated` is recorded on the replan-budget partial-verify path
  (#1023).**
- **The sandbox flag is forwarded into the dispatched Job (#1012).** The verify
  Job builds a curated environment allowlist and the flag lived only on the
  control-plane deployment, so the agent inside re-enabled its sandbox and the
  pod's own seccomp profile denied it - every agent shell call failed. Third
  instance of that allowlist trap.
- **The deploy lane also runs for medium `risk_class` (#608).** An
  intermediate-risk change still warrants a dry-run proof before merge; the lane
  was previously `not_run` for it. Widening the trigger cannot make an apply
  effectful - the production guard (`assert_dry_run` / `ProductionApplyError`)
  lives in `deploy_runner`, not in the trigger.
- **A skipped equivalence lane is recorded in findings, not only in the log
  (#972),** and **project coverage is the union of covered lines, not the mean of
  per-file percentages (#865).**
- **Runner images are signed, pinned by digest, published with parseable tags and
  labelled with their source repo**, and the signing job declares its identity
  token at the job rather than the whole workflow (#957).
- **Trace context is carried into the verify Job and emitted from inside it
  (Factory#638),** so a verification is work in the trace rather than a gap
  between two spans.


- **The equivalence lane no longer reads a dead harness's empty stdout as a
  golden corpus (#959).** `agents/equivalence_lane.py` took the runner's
  `.stdout` and ignored its exit status, so a harness that never ran — missing
  interpreter, import error, unresolvable Nix env, a `parity_harness` the target
  does not expose — parsed to `[]`, and that empty list became the corpus the
  candidate was compared against. Same defect class as the ratchet's
  `ruff_counts()` (Factory#590, found in PFactory#455): a control reporting
  success while measuring nothing, surviving here in application code rather
  than a CI gate. `_require_harness_ran` reuses the shape of
  `scripts/ratchet_helpers.require_tool_ran` minus a tier this harness does not
  have — ruff and mypy exit 1 for "ran and found something", while the parity
  protocol reports divergence *in its stdout JSON* and still exits 0, so 0 is
  the only exit that means "ran". That helper's `measured` qualifier maps to
  "results were parsed": a target-supplied `parity_harness` may exit non-zero
  having still emitted a full corpus, and results on stdout prove it ran, so
  only "no results AND not a clean exit" is fatal. One case ruff and mypy never
  face: `runner_fn` is injected and duck-typed, so a runner carrying no
  `.returncode` at all cannot show its harness ran and fails closed too. The
  **verdict now names the failed measurement**: the old partial mitigation
  (`declared - covered` as `uncovered_modules`) failed on the *manifest's*
  declarations, so a dead oracle read as "modules X UNPROVEN (no corpus
  coverage)" — a sentence about the manifest and the candidate for a failure in
  neither, the Factory#430 shape, and a wrong explanation costs more than none.
  The lane returns a single `reject` verdict naming the dead harness, which also
  covers the two paths that had no second line of defence at all (a manifest
  declaring nothing; the non-Python oracle), and writes no `golden_corpus.json`
  for an unmeasured run so `[]` cannot mint a stable, meaningless digest. An
  empty corpus from a *working* harness is unchanged — it is a measurement, it
  does not raise, its corpus is written, and 0/0 still does not pass.
  `scripts/demo_equivalence.py` now returns the `CompletedProcess` itself rather
  than a shim exposing only `.stdout`; as the reference implementation of the
  runner protocol it was modelling the broken contract.

- **The schema-drift gate no longer soft-skips on a TLS certificate failure
  (#940).** `scripts/check_schema_drift.py` treated *any* `urlopen` failure as a
  transient outage — warn, exit 0. That is defensible for a GitHub blip; it is
  not for a certificate failure, which is deterministic, recurs every run, and
  behind a TLS-inspecting proxy leaves the gate permanently green without ever
  once comparing the vendored Task Contract schema against the hub. A silent
  skip is indistinguishable from a pass (Factory#433). A new `is_transient()`
  unwraps `URLError.reason` recursively and defaults to "not transient" — only a
  read timeout or a DNS failure may soft-skip; TLS errors, HTTP 4xx/5xx and
  malformed JSON now fail the step with an explicit message. The surviving
  soft-skip is loud (banner, `::warning` annotation, job-summary note) so a gate
  that has stopped running is visible rather than quietly green. The regression
  test drives a real `urlopen` against a local self-signed HTTPS server, because
  the trap is where the error lands: `urlopen` raises `URLError` with the cert
  error on `.reason` and `__context__` but **not** `__cause__`, and the raised
  object is not an `ssl.SSLError` — so a mock, or an `except ssl.SSLError`,
  encodes the same wrong assumption and changes nothing. Ported from PFactory's
  fix for the identical defect (PFactory#440, PR #442).
- **`id-token: write` no longer exists on the pull_request path of the
  runner-image workflows (#948).** Signing the runner images (Factory#524)
  required the OIDC token capability, and `permissions:` takes no expression.
  All three publishing workflows were a single job spanning both `push` and
  `pull_request`, so although every `cosign` step was guarded with
  `if: github.event_name == 'push'`, the *capability* was granted to PR runs
  too — runs that build a PR-controlled Dockerfile. A step-level guard cannot
  fix this; permissions are granted per job, so only a job boundary can.

  Each workflow is now `build` + `publish`. `publish` is push-only and is the
  sole holder of `packages: write` and `id-token: write`; `build` runs on the
  PR path with `contents: read` and nothing else — it also drops the
  `packages: write` that PR runs had before Factory#524, and (for
  `nix-runner-image.yml`) the GHCR login it never needed, since the base image
  is public and nothing is pushed.

  Not a live hole, which is why it was filed rather than folded into the
  signing change: a PR-minted certificate carries
  `...@refs/pull/N/merge`, and both the self-tests and the live
  `verify-tfactory-runner-signature` rule anchor `...@refs/heads/main$`, so the
  signature it could mint is rejected by the control it would be forging. The
  residual was any *other* consumer trusting `repo:olafkfreund/TFactory`
  without pinning the ref.

  Nothing about the signatures changed. The cosign certificate SAN is derived
  from the workflow **file**, not the job, so all eleven images still sign as
  `.../.github/workflows/<file>.yml@refs/heads/main` — no workflow was renamed,
  and the admission rule's three-way alternation still matches. In
  `runner-images.yml` the nine-runner list now appears in two `strategy.matrix`
  blocks (a matrix job cannot fan out into another matrix job leg-by-leg);
  `tests/test_runner_image_workflows.py` holds them equal so one cannot drift
  into building an image that is never published or signed. The cost of that
  shape is that `publish` needs the whole `build` matrix, so one failing smoke
  now blocks publication of all nine rather than just its own — deliberate, and
  loud rather than silent.

  `tests/test_runner_image_workflows.py::test_pull_request_runs_are_not_granted_id_token_write`
  computes each job's effective permissions and asserts no `pull_request`-
  reachable job in any workflow gets `id-token: write`. Mutation-checked by
  reverting each of the three workflows to its pre-fix state, by granting the
  capability at job level, and via the inheritance path (a job with no
  `permissions:` block of its own under a workflow-level grant).
- **The deploy dry-run now reads nothing, and the production guard no longer has
  a filename-shaped hole (Factory#569).** The VAL-2 k8s rung ran
  `kubectl apply --dry-run=server`. Measured against the live cluster, `apply`
  GETs every object first to compute its merge patch, so it needed `get` on every
  kind in the descriptor — including `secrets`. That is why the
  `tfactory-deploy-dryrun` ServiceAccount could read every Secret in the
  `factory` namespace: `factory-secrets`, the `factory-db-*` DATABASE_URLs,
  `minio-creds`, the oauth2-proxy client secrets. It is the one credential handed
  to a Job that executes model-generated content (the descriptors, and
  `tofu init`/`plan`, which runs provider code).

  The rung now runs `kubectl create --dry-run=server`, which POSTs with
  `dryRun=All` and needs `create` alone — verified 6/6 green on a Secret,
  ConfigMap, Deployment, Service, Job and Ingress under an identity holding no
  read verb at all. The matching Role narrowing ships in factory-gitops and drops
  `get`/`list` from every rule. No verdict is lost: on a name that already exists
  both spellings already failed (`apply` 403s for want of `patch`, `create`
  returns `AlreadyExists`).

  Two bypasses closed in `assert_dry_run`, which this change makes the only thing
  separating a dry-run from a real write: `plan`/`template`/`validate` were in the
  dry-run set as bare subcommands, so `kubectl create -f plan` — a file named
  `plan` — was accepted; and `startswith("--dry-run")` accepted `--dry-run=none`,
  kubectl's "actually do it" value. Both are now exact flag matches, and `create`,
  `delete`, `replace` and `patch` were added to the effectful set.

- **The runner images are now signed (Factory#524).** The cosign work in
  Factory#430 covered `deploy.yml`, `release.yml` and `build-nix.yml` — the
  images that run first-party application code. It did not cover the runner
  images, which are the sandbox in which *generated* code is built and executed:
  `tfactory-runner-nix` (`AIFACTORY_SANDBOX_IMAGE`, `TFACTORY_VAL3_K8S_JOB_IMAGE`,
  `TFACTORY_NIX_RUNNER_IMAGE`), `tfactory-runner-portal-ui`, and the nine
  framework runners. All of them shipped unsigned, on a floating `:latest` for
  two of the three pins, and the admission policy's `ghcr.io/olafkfreund/tfactory:*`
  glob does not select them — the literal `:` after the service name stops it —
  so they were not even reported. The signature control was pointed at the
  images we already trust most.

  `nix-runner-image.yml`, `portal-ui-runner-image.yml` and `runner-images.yml`
  now sign the published digest with the same keyless GitHub OIDC flow
  `deploy.yml` uses, and self-verify. Signing is by digest, so one signature
  covers both the immutable tag and `:latest`. Signing runs on push to main
  only: a pull_request build is loaded, never pushed, and a fork PR has no
  `id-token` to sign with.

  The self-test asserts the **exact** identity the admission rule will pin,
  anchored at both ends
  (`^https://github\.com/olafkfreund/TFactory/\.github/workflows/<file>\.yml@refs/heads/main$`),
  rather than the repo prefix `deploy.yml` used. A prefix accepts any workflow in
  the repo on any ref, so a self-test built on one reports success on signatures
  the gate would deny — the same hole Factory#522 found in the policy. The
  Kyverno rule covering `ghcr.io/olafkfreund/tfactory-runner-*` is deliberately
  a separate, later change: added before signing landed it would only produce
  Audit noise and block the Enforce flip.

  `tests/test_runner_image_workflows.py` holds the invariant — every workflow
  that pushes a runner image must request `id-token: write`, sign, and
  self-verify against its own anchored identity — so the next runner image
  cannot be published unsigned by omission. Mutation-checked against all three
  failure modes.

- **A verify run now records which model actually ran (#869).** `status.json`'s
  `usage.model` had existed for exactly this and came back empty on a confirmed
  Claude run — cost_usd was $7.76, priced off a Claude-only table, so the model
  was known well enough to bill and still did not survive into the field that
  names it. Root cause: the Claude Agent SDK's `ResultMessage` has no `.model`
  attribute, and the normaliser read `getattr(obj, "model", "")`. The unit tests
  stayed green because their fake ResultMessage had one.

  `usage` now carries a per-phase `workers` list in the same shape AIFactory's
  `token_usage.json` uses, so CFactory renders both services' attribution
  identically. Each record separates `requested_model` (what the seam asked for)
  from `model` (what actually served the tokens, taken only from the provider's
  own answer — `AssistantMessage.model` per turn, else `ResultMessage.model_usage`
  weighted by tokens served). `model` is never back-filled from the request: a
  fallback reported as the request is how a benchmark table credits a model that
  never executed, and an empty field honestly reads as UNKNOWN.

  The Ollama and OpenAI-compatible adapters report no token counts at all, so
  they previously wrote nothing and the non-Claude cells had no evidence
  whatsoever. They now pass up the id the server echoed — which diverges from the
  request more often than the Claude path does (tag resolution, gateway
  substitution) — and the record is written on model evidence alone, tokens or
  not. `routing.actual` in the v2 contract stays unwritten on purpose: that
  contract is the signed input whose digest feeds the approval content-hash.

  Documented in `docs/model-attribution.md`, along with the finding that there is
  no `testing` phase to control — verification runs on the `coding` key, and a
  contract carrying `phase_models.testing` is silently dropped by task_control's
  whitelist. Also pins the three SDK field facts the reader depends on: this
  suite's `conftest.py` replaces `claude_agent_sdk` with a MagicMock, which
  reports every attribute as present, so no test here could have observed the
  missing `.model`.

## 0.9.25 — the Nix runner image pre-bakes the common Python closure (2026-07-22)

- **The Nix verify lane no longer cold-fetches its toolchain per test (#768, PR
  #772).** The evaluator dispatches one nix Job per (test x stability-rerun x
  mutation-candidate) — `S x (3 + M)` Jobs for a spec — and each re-realised the
  identical closure (python, pytest, gcc-wrapper, stdenv) from cache.nixos.org.
  Spec 008 (12 tests) blew the 3600s verify deadline before a single verdict;
  the same spec on the host runner takes ~10 minutes. Realising the closure once
  before the loop is impossible on this cluster (`TFACTORY_NIX_IN_IMAGE=true`, so
  each Job's `/nix` is its own pod-local image store, no shared mount — the
  warm-store PVC is RWO and was dropped for concurrency, #623). So the closure is
  baked into the runner image instead: a warm-up flake carrying
  `python313.withPackages [pytest pytest-cov pip]` at `DEFAULT_NIXPKGS` is
  realised at build time with `nix develop --profile` (gcrooted so a store GC
  cannot drop it). A per-task flake resolving to those same paths finds them
  present and skips the fetch; the SUT's own requirements still pip-install per
  Job (#764). Drift is guarded by `tests/docker/test_p0_nix_warmup.py` (rev +
  package set pinned to the generator, both halves mutation-checked) and the PR
  image build proves the bake with an `--offline` realise. This removes the
  dominant per-Job cost; the Job-dispatch fan-out is a separate lever, measured
  on a live re-drive before deciding whether it also needs reducing.

## 0.9.24 — a reaped verify Job now finishes its spec (2026-07-21)

- **A deadline-killed Job no longer strands its workspace (#767, PR #769).**
  `reap_if_orphaned` (#464) marked the durable job-state row `stuck` and stopped
  there, but every reader that asks whether a spec is finished reads
  `status.json` — so a killed Job left the workspace reading `evaluating`
  forever, indistinguishable from still working. Observed on spec
  `008-mcp-health-nix-lane-proof`: the Job hit `activeDeadlineSeconds=3600`, was
  removed by `ttlSecondsAfterFinished=300`, and 87 minutes later the spec still
  read `evaluating | evaluator_initial_started | tests=12` with no Job left in
  the cluster to finish it — and no logs left to explain it.

  The reaper could not have fixed it even if asked: `worker_ref` carried
  kind/namespace/job_name/node and no path, so nothing connected a `job_id` back
  to a workspace. Dispatch now records the control plane's own `spec_dir` there
  (deliberately not the existing `spec_subpath`, which is the path the *Job*
  mounts), and the reap writes `status=failed`, `phase=verify_job_reaped` and
  the reason that named the row.

  A spec already `triaged`/`failed`/`generated_empty` is untouched — the Job's
  own verdict always wins over the reaper's inference — and rows written before
  this change carry no `spec_dir`, so they skip the workspace write and mark the
  row exactly as before.

## 0.9.23 — the Nix verify lane installs the SUT's own dependencies (2026-07-21)

- **A repo that declares its deps in requirements.txt is now installable in the
  Nix lane (#764, PR #765 + hub Factory#308).** The lane built its Python set
  from `_PYPROJECT_DEP_MAP`, a curated 21-entry PyPI-to-nixpkgs allowlist read
  out of `pyproject.toml`. That list can never be complete, and a repo declaring
  dependencies in `requirements.txt` got nothing from it at all — this repo is
  exactly that shape (`apps/web-server/requirements.txt`,
  `apps/backend/requirements.txt`, no root `pyproject.toml`). A real application
  was therefore unimportable in the lane and every acceptance criterion came
  back a collection error against correct code, the same failure #759 fixed on
  the host runner.

  Rather than growing a map that cannot be finished, the lane installs the SUT's
  requirements at run time: `pip` ships in the generated flake when the checkout
  declares any, and the Job runs `pip install --target /tmp/tf_sut_deps` per
  file with that directory first on PYTHONPATH. `--target` sidesteps
  ensurepip/venv availability in the nix interpreter, and `/tmp` is the one
  location the Job's non-root uid can write. Each file installs separately under
  the script's existing `set +e`, so one unresolvable pin cannot take the rest
  down and the package roots stay the fallback.

  A checkout with no `requirements.txt` gets no pip in its closure and a
  byte-identical PYTHONPATH export, so hermetic repos are untouched — the
  pre-existing export assertion passes unmodified, which is what proves it.

  `nix_provisioner.py` is vendored from the hub, so the canonical half landed as
  Factory#308 first and was re-vendored here byte-exact with HUB_PIN_SHA bumped
  to `aad8d9e`. The drift gate rejected editing the vendored copy directly,
  which is precisely its job.

## 0.9.22 — a rejected import says which file answered (2026-07-21)

- **The pre-flight now reports the resolved file, and no longer calls shadowing
  a hallucination (#754, PR #762).** Three defects landed on this path in one
  day — #732 (wrong import roots), #742 (shared clone on another spec's branch),
  #752 (CWD outranking PYTHONPATH, so the running service's own copy answered) —
  and every one surfaced as the same undiagnosable line, `X has no attribute Y`,
  while the symbol existed perfectly well in the code under test. Each cost
  hours, and fixing one only exposed the next, because several independent
  layers decide which copy of a module wins.

  The probe already imports the module, so it already holds `__file__`. The
  rejection reason now carries it, which would have made all three obvious on
  sight: the path was outside the checkout.

  Classification changes narrowly with it. When the answering file is a
  *different copy of a package the checkout also provides*, the symbol's absence
  says nothing about the code under test, so the import is skipped as a
  resolution failure rather than rejected as a hallucination — the same
  environment-vs-hallucination call #707 makes for a missing module. The
  "checkout also provides it" condition is the guardrail: `from json import
  nope` also resolves outside the checkout and genuinely is a hallucination, so
  it must keep failing, and a regression test pins that. An over-broad version
  of this change would have quietly gutted the guard's purpose.

## 0.9.21 — the lane venv installs the app's own dependencies (2026-07-21)

- **A monorepo's dependencies now reach the test-execution venv (#759, PR
  #760).** Run 6 produced 11 well-targeted tests with zero replan cycles and
  flagged all 11 anyway, `ac_fidelity 0/6`, every verdict stating plainly that
  *"consistent_fail is the shared sandbox import error, not a test defect"*. The
  evaluator even wrote the fix into the run: install
  `apps/web-server/requirements.txt` into the lane venv.

  `_ensure_host_venv` looked for dependencies in exactly two places, both at the
  repo root — `requirements.txt` and `pyproject.toml`. This repo has **neither**
  at the root; it declares them in `apps/web-server/` and `apps/backend/`. Both
  branches were skipped, the venv received only pytest, pytest-cov and requests,
  and every test importing the app died at collection on fastapi — grading
  correct code as an error. `requirements_files` discovers them at the same
  bounded depth and with the same vendor-dir skips as `package_root_rel_paths`
  (#756), each installed in its own pip call so one unresolvable pin cannot take
  the others down with it.

  Worth recording: #759 originally blamed the Nix lane's missing SUT
  dependencies. The Nix lane never ran — with no task contract there is no
  RFC-0005 environment manifest, `is_nix_environment` is False, and verify falls
  through to this host runner. The Nix lane's own gap is real but separate: it
  maps a curated 21-name allowlist and has no `requirements.txt` support at all,
  which bites on the PFactory-planned path where it does run.

## 0.9.20 — generated tests can finally run on a monorepo (2026-07-21)

- **The test-execution path now carries a monorepo's package roots (#756, PR
  #757).** Run 5 reached a triaged verdict on a real repo for the first time — 8
  tests generated, evaluator ran, triager reported — and flagged all 8 with one
  reason: *the subject module could not be imported/collected in the sandbox*.
  The tests were sound (`mutation=killed`, `semantic=high`, `ci_parity=yes`);
  they never got to run. The runners built PYTHONPATH as `<root>/src` +
  `<root>`, which covers flat and src-layout repos and misses a monorepo whose
  package sits at `apps/web-server/server`, so pytest failed at collection and
  every acceptance criterion came back an error against correct code.

  `package_root_rel_paths` is the execution-time counterpart to #732's
  `package_roots_for`: the probe asks where THIS module lives, the runner asks
  what pytest needs on the path to collect anything at all, since at execution
  time it is handed a directory of tests rather than one module. Wired into the
  Nix Job (roots discovered from the scratch the Job co-mounts, mapping 1:1 onto
  in-Job paths) and the host runner; the historical entries stay, last, so flat
  and src-layout repos are byte-identical. The Docker runner still hardcodes
  `/scratch/src:/scratch` — unused on this cluster, so left alone rather than
  changed blind.

  This was the last link. Everything upstream already worked: the build lands
  (AIFactory #984), the handoff carries the build branch (#980), the planner
  targets symbols that exist (#737/#743), the clone is the right one (#742), and
  the probe reads the checkout (#752). Tests were being written correctly and
  then could not be executed.

## 0.9.19 — the import probe reads the checkout, not the running service (2026-07-21)

- **Pre-flight resolved against TFactory's own tree when package names collided
  (#752, PR #753).** `python -c` puts the current directory at the front of
  `sys.path`, ahead of everything `PYTHONPATH` says. The pre-flight subprocess
  passed no `cwd`, so it inherited the running service's working directory —
  `apps/web-server` — which silently outranked the checkout roots #732 computes.

  Invisible until TFactory verifies a repo whose package names match its own,
  which is exactly what verifying TFactory does: both trees provide
  `server.routes.git`. Found live on run 5, where the planner correctly targeted
  `_is_safe_mcp_url` (the symbol the build actually created, surfaced by the
  #737 block) and the probe rejected it as nonexistent. Same PYTHONPATH, only
  cwd differing, in the pod:

        $ PYTHONPATH=$CHECKOUT python -c "import server.routes.git as m; ..."
        resolved to: /home/projects/MagesticAI/.../server/routes/git.py
        has _is_safe_mcp_url: False

        $ cd /tmp && PYTHONPATH=$CHECKOUT python -c "..."
        resolved to: /home/nonroot/.tfactory/workspaces/.../server/routes/git.py
        has _is_safe_mcp_url: True

  The probe now runs from the checkout. This is the third distinct way the
  pre-flight has read the wrong copy of a module — #732 (wrong roots), #742
  (wrong branch), #752 (CWD outranking both) — and all three surfaced as the
  same indistinguishable "module has no attribute X". Reporting the resolved
  file on rejection would have made each obvious immediately; tracked in #754.

## 0.9.18 — the release can actually push its image (2026-07-21)

**Correction to 0.9.17.** That entry claimed #740 had restored image signing. It
had not. Dropping arm64 was necessary but not sufficient: with the arm64 leg
gone the frontend built cleanly on amd64, and the step then failed one stage
later, pushing —

    ERROR: failed to push ghcr.io/olafkfreund/tfactory:v0.9.17:
    unexpected status from HEAD request to
    https://ghcr.io/v2/olafkfreund/tfactory/blobs/sha256:6433...: 403 Forbidden

— so 0.9.17 skipped cosign, Syft, attestation and the signature self-test
exactly as 0.9.15 and 0.9.16 did. The arm64 failure had been masking this: it
died before reaching the push, so the 403 could not surface. Two independent
defects stacked in one step, and the first diagnosis stopped at the first error
(buildx reports the first failing platform, not the only problem).

- **The release pushes to GHCR with the same credentials deploy.yml uses (#740,
  PR #747).** `deploy.yml` pushes to this exact package on every merge to main
  and has always carried a `GHCR_PAT` fallback, with a comment explaining the
  package needs either this repo added with Write or a classic PAT holding
  `write:packages`. `release.yml` only ever used the default `GITHUB_TOKEN`, so
  the two lanes disagreed about whether they could push the same image — and
  only the lane nobody watched was wrong. The secret was already configured;
  release.yml now uses the same login as the lane that demonstrably works.

This release is the proof: the `v0.9.17` tag and GitHub release were created
before the push failed, so the fix could not be validated by re-running that
workflow — only by the next version bump. If 0.9.18 publishes a signed image
with an SBOM attached, the supply-chain gap that silently swallowed three
releases is closed.

## 0.9.17 — the symbol block points at the right build, and verify refuses the wrong tree (2026-07-21)

Three fixes from a live run that exposed how much of the verify path was
resolving against the wrong code.

- **The delivered-symbols block now diffs against the branch the build was cut
  from (#737, PR #743).** 0.9.16's block rendered but listed the wrong files: it
  inherited its base from `_source_branch_changed_files`, which asked the repo
  which branch is its *default* (`origin/HEAD` = `main`) rather than which
  branch the build came from (`dev`, for every repo in this fleet). Measured on
  TFactory's own checkout: 53 files against `origin/main` versus the 5 the build
  actually touched. The block therefore reported dev's entire lead over main as
  "what this build changed", and the 25-file cap crowded out the one file the
  build had written. The base is now chosen by distance — try `origin/HEAD`,
  `origin/dev`, `origin/main`, `origin/master` and keep whichever sits fewest
  commits behind HEAD, since the branch was cut from exactly one of them. The
  wrong base pre-dated the block: the same helper feeds the language verdict,
  where a majority vote over noisy input still lands on the right answer, which
  is why nothing surfaced it until a consumer with no noise tolerance appeared.

- **Verify refuses to plan against a tree that is not this spec's build (#742,
  PR #745).** `project_dir` is one shared clone per project and spec ingest
  moves its HEAD, so whichever spec ran last owns HEAD for every other spec on
  the project. Observed live: while spec 005 was being verified, the clone was
  on spec 003's branch from the previous evening — so the planner's Glob/Grep,
  the language signal, the import pre-flight (#732) and the symbol block were
  all describing a different build than the one under test. Same failure class
  as #732 but at the branch level, where #732's package-root fix cannot see it.
  Ingest now records the commit it landed on (`source.json` `source_sha`) and
  the planner compares it to HEAD, failing with `planner_source_checkout_drift`
  on a mismatch. Failing is deliberate: verifying an unrelated tree produces a
  confident verdict about code nobody asked about. Re-checking-out would be
  self-healing but can yank the tree from under a concurrent spec; per-spec
  worktrees are the real fix and stay open in #742. No recorded SHA means no
  evidence of drift, and plans as before.

- **The release signs its images again (#740, PR #744).** The release built
  `linux/amd64,linux/arm64` under QEMU and the arm64 leg failed in the frontend
  build (`vite`, `src/index.css`) for 0.9.15 and 0.9.16. Being the first image
  step, its failure skipped the dev/demo build, cosign signing, SBOM generation,
  attestation and the signature self-test — so two releases published unsigned
  with no SBOM while the tag and GitHub release were created normally and
  `deploy.yml` kept shipping to the cluster from its own lane. Nothing consumes
  arm64 (`deploy.yml` is amd64-only and is what the cluster runs), so the leg is
  dropped along with the QEMU setup that existed only for it.
  `test_release_workflow_signs_with_cosign`'s docstring, which claimed the
  self-test "fails the release if the signature doesn't verify", is corrected: a
  skipped step enforces nothing, and that claim is why a green test sat beside
  two unsigned releases.

## 0.9.16 — the plan targets symbols the build actually delivered (2026-07-21)

Fixes #737. Across three runs of the same issue with the same acceptance
criteria, the coder produced three different APIs: `assert_safe_mcp_url` in a
new `validators/` module, then the same name in `routes/git.py`, then a private
`_is_safe_mcp_url_host` returning bool. All three satisfy the criteria —
criteria describe behaviour, a test plan names symbols. Run 3's planner
generated tests importing a public `assert_safe_mcp_url` raising
`UnsafeMcpUrlError`, an API it inferred from the issue prose; the import
pre-flight correctly rejected every subtask, the 12-replan budget drained, and
the spec ended `planner_replan_budget_exhausted` with zero tests. That made
verify on a real repo partly a coin flip — it worked on the demo helpers because
`is_even(n)` has one obvious signature, and failed here because "a helper that
validates a URL" has many.

The information needed was already on hand and being discarded:
`_checkout_source_branch` puts the build branch on disk before the planner runs,
and `_source_branch_changed_files` already diffs it against the default branch,
but everything except a one-word language verdict was thrown away. The planner
prompt now carries a `SYMBOLS THE BUILD DELIVERED` block — the changed Python
files parsed with `ast`, their symbols listed in the exact `path::symbol` syntax
the plan must emit — in both initial and replan mode. Replan matters more, since
that is the loop that burns the budget. Private names are included deliberately:
hiding `_is_safe_mcp_url_host` would reproduce the bug, because the planner's
error was reaching for a public name that did not exist; where behaviour is only
reachable through a private helper, the block directs the planner to the public
entry point instead. Python-only, matching the pre-flight guard that rejects
these targets; no Python in the diff, an unreadable file, or a syntax error
yields an empty block and byte-identical planner behaviour. The block reports
what it read and never guesses.

## 0.9.15 — pre-flight resolves nested package roots (2026-07-20)

Fixes #732. The pre-flight import check put only `<project>` and `<project>/src`
on PYTHONPATH, so a monorepo package at `apps/web-server/server` never resolved
from the checkout. It fell through to whatever copy of that package name sat on
the ambient PYTHONPATH — the running service's own — which predates the branch
under test, so a brand-new function read as a hallucinated attribute. Exit 2,
hard fail, replan, repeat, until the global replan budget was gone and the run
failed with zero tests against correct code.

The 0.9.14 hardening could not catch this: it skips exit 1 (module absent from
the generation venv). Here the module imported fine — it was the wrong one.

`package_roots_for` now finds the directories that actually contain the
module's top-level package (bounded, skipping vendor dirs) and prepends them so
the checkout wins. Genuine hallucinations on the same module are still caught.

## 0.9.14 — gen-functional pre-flight tolerates api-lane / SUT-dep imports (2026-07-18)

- **The Gen-Functional pre-flight no longer false-rejects a correct test for a module that's merely absent from the generation venv (#707, PR #709).** The pre-flight (`agents/preflight_static.check_import`) imports every module a generated test imports against TFactory's OWN service venv (`sys.executable`) — but an api-lane test imports `requests` (not in the backend requirements) and a unit test transitively imports the SUT's own deps (fastapi, ...), so `importlib.import_module` raised `ModuleNotFoundError`, the pre-flight hard-rejected a perfectly correct test, the Planner replan-looped the subtask to `stuck`, and the spec ended `generated_empty / gen_functional_no_pending` with verify never running — the dominant reason endpoint/feature specs never reached a clean VAL-2 (same family as #609/#613, which only patched pytest into the venv). The generation venv is not the test-execution env (nix/docker), so an absent module is an environment gap, not a hallucination: the introspect subprocess now exits 3 for `ModuleNotFoundError` and `check_import` marks it `skipped` (the real test run resolves it) rather than failed. A genuine hallucination — importable module, missing attribute — still exits 2 and fails, preserving the check's value. Also: the concrete rejection reason is now persisted to `status.json` (`last_rejected_reason`), which #707 noted was empty and undiagnosable; and the pytest api-lane example now reads `TFACTORY_TARGET_URL` inside the test (matching its own prose) to prevent an import-time `KeyError` and stop the LLM copying a module-level read. Non-vendored pre-flight code only; the vendored gate/provisioner were untouched.

## 0.9.13 — api-lane app-boot failure reads as not-run, not a false reject (2026-07-18)

- **A genuine app-boot failure in the api lane is now classified `not_run` (infra), not a false AC rejection (#705, PR #706).** Complements 0.9.12's in-Job app boot (#703): if the SUT never comes up (the `__TF_APP_NOT_HEALTHY__` marker), the api-lane verdict flips reject/flag to `not_run` deterministically (post-vote, never touching a genuine accept), the AC shows as not-run rather than failed, and the never-overclaim gate downgrades VAL-2 to VAL-1 honestly with no fabricated acceptance-criterion failure. All in non-vendored evaluator code (stability_runner/nix_env/confidence/val_block); the vendored gate needed no change.

## 0.9.12 — api lane boots the app so endpoint ACs reach VAL-2 (2026-07-18)

- **The API verification lane now boots the app-under-test inside the Nix Job (#702, PR #703).** Endpoint ACs previously capped at VAL-0: the api-lane test read `TFACTORY_TARGET_URL` at import, but on the prod Nix-Job path no app was booted and the var was never set, so the test `KeyError`d at collection and the never-overclaim gate downgraded VAL-2 to VAL-0 even for correct code. The api lane now serves the SUT in-Job (uvicorn for FastAPI, detected via `detect_serve_command`), polls readiness with a `-f`-less curl (a bare FastAPI has no `/` route), exports `TFACTORY_TARGET_URL`, runs the httpx/requests tests against it, and tears down. A boot failure surfaces `app_not_healthy` rather than a silent test failure. The unit lane (hermetic) and external-target api runs are unchanged. This is the clean-pass path the Dishonest-Coder demo (Factory#242) needed.

## 0.9.11 — verify lane follows the deliverable language (2026-07-17)

- **Fix: the verify planner no longer routes tests to the wrong language lane on mixed-language repos (#696, PR #697).** On a repo carrying `go.mod` from earlier polyglot ladder runs, a pure-Python deliverable (spec 022: `helpers/*.py`, pytest-green from AIFactory) got GO tests generated — 9/9 `consistent_fail` at compilation, VAL-0 vs target VAL-2 — because the `DETECTED PROJECT LANGUAGE` block ranked AC command tokens first and repo manifests second, and with neither decisive the Planner guessed from repo markers. The block now ranks deterministic signals strongest-first: (1) extensions of the files changed on the ingest `source_branch` (git diff of the checked-out build vs origin's default branch, falling back to the snapshotter's `diff.patch`), (2) extensions of the deliverable files named in the spec/AC text, (3) AC command tokens (`go test` -> Go, #443 preserved), (4) repo manifest markers as the last, unambiguous-only fallback. Majority-by-extension with tie -> fall through, so a mixed diff never guesses. Regression tests cover both directions: Python diff on a Go-marker repo selects the Python lane, and a Go diff on a Python repo still selects Go (the polyglot ladder is unchanged).

## 0.9.10 — tenant scoping for verification data (2026-07-17)

- **Verification specs/runs/verdicts are tenant-scoped (#683, PR #694).** Ingest accepts an optional service-local `tenant` field (the AIFactory stamp wins) or resolves `X-Tenant-Id` when `TFACTORY_MULTI_TENANT` is on; `tenant` is written into the spec workspace (`context/source.json` + `status.json`, default `"default"`, readers lazily backfill legacy rows) and `GET /api/tfactory/tasks` filters by tenant behind the flag. Flag off is byte-identical behavior apart from the new field. The drift-gated task-contract schema is untouched. Part of the fleet multi-tenancy program (factory-gitops#13/#14).

## 0.9.9 — VAL-3 k8s-Job provisioner + atomic secret writes (2026-07-17)

- **VAL-3 disposable-target provisioner (#607).** Env-gated k8s-Job backend for disposable verify targets: `TFACTORY_VAL3_K8S_JOB=1` + `TFACTORY_VAL3_K8S_JOB_IMAGE` activate it (lazy registration at the `disposable_target()` choke point — review caught that import-time-only registration silently never activated); default OFF; Job torn down on all failure paths, no credentials in Job env/argv, `automountServiceAccountToken: false`. Prerequisite for the Factory#257 VAL-3 live proof.
- **`write_secret_file` is atomic (#688, PR #689).** `mkstemp` in-directory + `os.replace`: a concurrent reader now sees the whole old file or the whole new one, never a torn hybrid. The profile stores route through it; the flaky `TestFileLocking` CI failure is structurally dead (65/1000 torn files reproduced before, 0/1000 after).
- **CodeQL: project-root trust boundary named and barriered (#664, PR #690).** Alerts #705-#709 were untrusted-project-path flows, not `safe_component` misses; new `trusted_project_root()` choke point + barrier. Local oracle (CodeQL 2.25.6): 21 -> 17 residual flows, 0 in the terminal-worktree service, no over-suppression.
- **Six racy-by-design concurrency tests skipped with reasons (#691, PR #692)** pending the same atomic-write treatment; they were failing dev CI by design, not by regression.

## 0.9.8 — schema drift gate + web-server tests in CI (2026-07-17)

- **The vendored task-contract-v2 schema is synced and gated (#679).** The vendored copy was badly stale — missing `execution.autonomy_tier`, `routing`, `deployment`, `environment` and the whole `$defs` block (+623 lines) — so contract validation ran against a fossil. Now a verbatim copy of the canonical hub schema, enforced by `scripts/check_schema_drift.py` (PFactory's proven gate, reused) as a blocking CI step: hard-fail on drift, soft-skip on network failure. (PR #684)
- **apps/web-server tests are collected and blocking in CI (#681).** CI previously ran only `pytest tests/`, so the web-server suite rotted to 31 failures unnoticed. The suite is triaged (fixed where behavior changed, deleted where behavior was removed — deletions listed in the PR) and wired into `ci.yml` as a blocking step, green in its own introduction run. (PR #685)
- **auto-close workflow: don't fail pushes without closing keywords.** `grep` exits 1 on no match, which under `set -euo pipefail` killed the job before the graceful no-op path; `|| true` on the extraction pipeline. (PR #686)

## 0.9.7 — secrets are 0600 from creation (2026-07-17)

- **Fix: profile tokens, the API token and the JWT secret are no longer world-readable mid-write (#663).** Every writer did `write_text` then `chmod` — but `write_text` creates the file at the umask default (0644) and only the *subsequent* chmod narrows it, so each secret was world-readable for the duration of the write. The one guarantee this posture rests on was not actually continuous. New `paths.write_secret_file` passes the mode to `os.open` (mirroring the existing `tfactory_secrets.broker.materialise_file` pattern) and all writers route through it: the four Claude-profile writers (#675) plus the API auth token `.token` and the JWT signing secret `.jwt_secret` (#677). The trailing chmod is retained deliberately — `O_CREAT`'s mode is ignored for an existing file, so a 0644 file from an older build or a restored backup is repaired.
- **Decision recorded (#663): plaintext-at-0600 is accepted, deliberately.** The agent SDK needs the cleartext token in our own process, so any at-rest encryption must be reversible by us on the same host — a key stored beside the ciphertext moves the secret rather than protecting it, since whoever can read the file already runs as our uid. The reasoning and its revisit trigger now live at the write site. (`EncryptedString`/KMS works for DB credentials only because that key is external to the DB.)

## 0.9.6 — base-image CVE bump (2026-07-17)

- **Fix: docker P0 Trivy gate green again (#668).** `test_p0_supply_chain::test_trivy_no_high_critical` was red on 7 fixable HIGH CVEs; the pinned chainguard base digests had gone stale so the runtime stage's `apk upgrade` could no longer reach the patched packages (chainguard pins the apk snapshot to the image build). Bumped both `latest-dev` digests to the current build — python `369768c6 -> bee63d1f`, node `ce3f1896 -> 64d07882` — so `apk upgrade` pulls the fixes. Verified green by the docker P0 acceptance trivy scan.

## 0.9.5 — websocket fall-through no longer crashes (2026-07-17)

- **Fix: WebSocket connections that match no `/ws/*` route no longer flood `AssertionError` (#670).** The terminal `SPAStaticFiles` catch-all mount at `/` matches both `http` and `websocket` scopes; a WebSocket falling through to it hit stock `StaticFiles.__call__`'s `assert scope["type"] == "http"`, raising on every such connection (breaking live task-status streaming to the cockpit). `SPAStaticFiles.__call__` now passes non-HTTP scopes through cleanly (websocket scopes get a clean close) instead of asserting; HTTP serving and cache-policy behaviour unchanged.

## 0.9.4 — verify-agent OAuth auto-refresh (2026-07-16)

- **Fix: in-pod verify/plan agents no longer 401 on an expired OAuth token (#666).** The agents were pinned to a static `CLAUDE_CODE_OAUTH_TOKEN` sourced from a Secret; a static env token never refreshes, so once its access token expired every spawn failed with `Invalid authentication credentials` — surfaced live when an AIFactory intake build auto-handed off for verification. `create_client` now calls `prefer_refreshable_credentials()` at spawn time: when `~/.claude/.credentials.json` carries a `refreshToken`, `CLAUDE_CODE_OAUTH_TOKEN` is dropped from the env so the Claude Agent SDK owns auth and refreshes the token itself (the same file+refresh path AIFactory build Jobs already use). Runs on every spawn now, not only under remote-control; a deliberate `ANTHROPIC_AUTH_TOKEN` (CCR/proxy) is left untouched. No re-login required.

## 0.12.0 — continuous regression suite (RFC-0018) (2026-06-22)

- **Regression suite & continuous verification ([RFC-0018](https://github.com/olafkfreund/Factory/blob/main/docs/rfc/0018-regression-suite-and-continuous-verification.md), epic #482).** TFactory now re-runs a project's persisted `tests-catalog.json` corpus over time and diffs against a stored baseline, turning one-shot feature verification into continuous regression detection. New `agents/regression/` subsystem (see `docs/regression-suite.md`):
  - **Executor** — loads the corpus, runs each test on the Nix-flake-per-task k8s Job substrate (RFC-0005 Tier A — the same `nix_provisioner` + `kube_sandbox` path AIFactory build/verify uses; refuses to silently fall back to the host runner), assembles an immutable `RegressionRun`, diffs against the baseline, and writes `regression_report.{md,json}`.
  - **Classification** — each test is `regression` / `fixed` / `still_failing` / `stable_pass` / `flaky` / `quarantined` / `new` / `dropped`.
  - **Within-run retry** — a transient fail-then-pass is absorbed (configurable attempts), not a false regression.
  - **Cross-run flaky quarantine** — chronically flaky tests (flip-rate over a window) are excluded from the gate, still run and reported, operator-releasable, with auto-release when they stabilise.
  - **Coverage trend + drift** — project coverage is recorded per run; a drop beyond a threshold is flagged in the report.
  - **Impact-based selection** — `--changed-acs` / `--changed-files` re-run only the covering subset; a partial run scopes its baseline so unselected tests are not mis-classified as dropped.
- **Triggers** — `python -m agents.regression run` (CLI), a default-off nightly **k8s CronJob** (`regressionSchedule.*` in the Helm values), an on-demand **HTTP** endpoint `POST /api/projects/{id}/regression/run`, and a **`regression_run` MCP tool**.
- **Portal** — `GET /api/projects/{id}/regression` read-model plus a **Regression** tab in the task detail (verdict, regressions/fixes, quarantine, run history).
- Around 110 unit tests across the subsystem. Also repaired two pre-existing backend test failures (`_run_pytest_on_host` venv resolution, a stale `verify_pipeline` stub) and a `store.list_runs` bug surfaced by the read-model.

## 0.11.0 — enterprise test frameworks: Karate, Selenium, Cucumber (2026-06-19)

- **Three new framework descriptors** (per `docs/plans/2026-05-28-enterprise-test-frameworks-design.md`), registered + validated by the framework registry so the planner can detect/select them and Gen-Functional has a context block:
  - **Karate** (`frameworks/karate/`) — JVM API-testing DSL, API lane, single-artifact `.feature` files (built-in step defs); reuses the `tfactory-runner-java` image (Maven fetches the karate dep per-project). `coverage_strategy: skip`.
  - **Selenium** (`frameworks/selenium/`) — Python browser lane; new `tfactory-runner-selenium` image (Python + selenium 4 + chromium + matching chromedriver). The context block mandates explicit `WebDriverWait` (Selenium has no auto-wait — the #1 flake source). **Image built + a real headless browser run validated locally.**
  - **Cucumber** (`frameworks/cucumber/`) — cucumber-js BDD overlay, browser lane; new `tfactory-runner-cucumber` image (Playwright base + @cucumber/cucumber). The context block requires emitting BOTH the `.feature` and the matching step definitions (the two-artifact model).
- **Runner images** added to the `runner-images.yml` build matrix (`selenium`, `cucumber`) with hello-world smokes; Karate rides the existing `java` image.
- Registry test covers the three new descriptors (language/lanes/context guarantees).

## 0.10.1 — equivalence lane: in-cluster k8s-Job backend (RFC-0010) (2026-06-19)

- **In-cluster execution backend for the equivalence lane.** `agents/equivalence_lane.py` gains `_kube_oracle_runner` (runs the oracle harness as an ephemeral Kubernetes Job via `KubeJobSandbox` — the pods have no container runtime) selected by `TFACTORY_EQUIVALENCE_BACKEND=kube` (default `docker`). The small source tree + harness + vectors are embedded base64 in the Job command. **Smoke-validated on a live k3d cluster**: faithful rewrite 100% parity / PASS, buggy `fee()` 67% / FAIL. `scripts/demo_equivalence.py --kube` runs it end to end.
- **Robust result parsing.** `_parse_results` now falls back to a Python-literal parse when JSON decode fails — some k8s pod-log clients re-serialise captured stdout with single quotes; the data is identical and must still parse.

## 0.10.0 — behavioral-equivalence lane for language migrations (RFC-0010) (2026-06-18)

- **Differential/equivalence verification for a language rewrite ([RFC-0010](https://github.com/olafkfreund/Factory/blob/main/docs/rfc/0010-code-aware-planning-and-behavioral-equivalence.md), Factory#105).** `agents/equivalence_runner.py` is the pure core: it compares the new implementation against the legacy reference oracle over the golden corpus with numeric tolerance, order-sensitive structures, strict bools, and a cross-language error-class map (Python `ValueError` ≡ Rust `InvalidInput`). A `ParityReport` yields `parity_ratio`, per-vector verdicts, and an **honest claim** — partial parity, critical-vector divergence, and uncovered modules can never read as full equivalence.
- **Live execution (`agents/equivalence_lane.py`).** A language-neutral harness protocol (read JSON input vectors → emit JSON results); the Python oracle harness is auto-generated and run in the hardened DockerRunner sandbox (`--network=none --read-only`, `ci_parity_env`) to capture the golden corpus, while the target impl supplies a protocol-conformant `parity_harness`. `run_from_spec()` orchestrates capture → compare → write `findings/golden_corpus.json` + `equivalence_report.json` → merge `equivalence`-lane verdicts into `verdicts.json`. Wired into `run_evaluator` behind the `TFACTORY_EQUIVALENCE_LANE` opt-in flag (best-effort, never fatal to a verify).
- **Honest VAL-2.** The `equivalence` lane maps to VAL-2 in `val_block`; reject verdicts on partial parity fail VAL-2 and the verification gate caps `achieved_level` — equivalence cannot overclaim.
- **Rust mutation.** `agents/lang_rust/mutate_probe.py` (assertion mutation) + `agents/lang_rust/cargo_mutants.py` (full `cargo mutants` campaign, parsed into a strong/weak verdict) wired into `mutation_dispatch` (`rust` added to the supported set).

## 0.9.6 — surface the PARR correlation key so the cockpit renders the test lane (2026-06-14)

- **The `/api/tasks` list now exposes the GitHub issue / correlation key so CFactory can attach a TFactory task to its work item (#377).** The cockpit keys a work item by the GitHub issue number, but the task-list rows built by `load_spec_metadata` (`apps/web-server/server/routes/tasks.py`) never carried it — even though it lives in each spec's `context/source.json` (`issue_number`) and the RFC-0002 task contract (`correlation_key`). So every TFactory task fell back to correlating by its own spec id, landed on a separate work item, and the cockpit's **test-stage lane stayed empty** even while verification ran. Added `_resolve_correlation_issue()` (RFC-0002 contract → `source.json` precedence, mirroring the handback) and populate the existing typed `TaskMetadata.githubIssueNumber`. No CFactory change needed. 8 new tests.
- **Pin `fastapi==0.136.3` / `starlette==1.3.1`.** `0.137.0` broke route introspection (`prometheus get_route_name` → `_IncludedRouter` has no `.path`, 500s every `/api` route); pinned alongside the fix and later applied to AIFactory and PFactory.

## 0.9.5 — RFC-0001a evidence gate on the completion outcome; opt-in review lane; subtask lane/timing on the API (2026-06-14)

- **RFC-0001a evidence gate on the completion outcome (#373).** The normalized
  completion envelope no longer reports a green `outcome` for a verify that
  evaluated nothing. `apps/backend/agents/triager.py` (`_build_completion_envelope`)
  now downgrades a `triaged` status with **no actionable evidence** to
  `outcome="failure"` with `halt_reason="no_evidence: verify produced no
  verdicts"`. Actionable evidence is any real verdict produced — evaluated
  (`verdicts_count > 0`), accepted (`committed_count > 0`), or flagged
  (`flagged_count > 0`). An additive `evidence` block (`proof_kind: "tests"`,
  `verdicts`, `accepted`, `flagged`, `rejected`) rides on every envelope.
  Note: all-tests-flagged still counts as a non-failure outcome — `flag` means
  "needs human attention" by design and drives the hand-back loop. The gate only
  rewrites the normalized `outcome`; TFactory's internal `status` (its state
  machine + hand-back read it) is left unchanged.
- **Opt-in review lane — LLM staff-engineer code review (#371/#372).** A new
  analysis lane (`apps/backend/agents/review_lane.py`, persona prompt
  `prompts/review_lane.md`, adapted from the vendored `code-reviewer` agent) runs
  a reviewer over the build's changed code and writes `findings/review.json`. It
  is **OFF by default**, gated by `TFACTORY_REVIEW_LANE=1`; when enabled it runs
  in parallel with the Evaluator. It is additive and complementary: it is **not**
  part of the 5-lane test-runner spine (unit/browser/api/integration/mutation) and
  never touches the Evaluator/Triager/verdict contract or blocks the verify path.
- **Subtask lane + timing on `/api/tasks/{id}` (#374).** Subtasks now expose
  `lane` (the v0.2 test lane: unit/browser/api/integration/mutation), `started_at`,
  and `completed_at`; the subtask `status` widened to a string so lane states like
  `stuck`/`blocked` round-trip. These feed CFactory's test-stage lane-pipeline
  execution diagram. All three fields are additive + optional and tolerate absence
  on lane-untagged plans (`apps/web-server/server/routes/tasks.py`).

## 0.9.4 — security hardening: SSRF guard, fail-closed auth bind, CI injection fix; envelope single-source-of-truth (2026-06-13)

- **SSRF guard on the network-enabled test lanes (#361).** The browser / api /
  integration lanes take their target URL from the (attacker-influenceable) AIFactory
  handoff and feed it to a health-poll and the test container. New
  `apps/backend/tools/runners/net_guard.py` resolves the target host and **blocks**
  cloud-metadata / link-local (`169.254.0.0/16`, `fe80::/10`) and IPv6 unique-local
  (`fc00::/7`) *unconditionally*, loopback unless `allow_loopback=True` (AppRuntime's
  compose health-poll opts in; the handoff URL does not), and RFC-1918 unless
  `allow_private=True`. Every DNS-resolved address is checked, so a mixed
  public/internal answer still trips it. Closes the IMDS-reachability path on the
  network lanes.
- **Fail-closed auth bind (#361, harness exemption #362).** `apps/web-server/server/config.py`
  gains a startup guard that **refuses to boot** when `DISABLE_AUTH=true` while `HOST`
  is not loopback (an unauthenticated control plane on the network), unless an explicit
  escape-hatch env var is set. `#362` exempts a live pytest run (keyed on
  `PYTEST_CURRENT_TEST`, never present in a real deployment) so CI's trusted-sandbox
  bind on `0.0.0.0` still works — the guard still protects production unchanged.
- **GitHub Actions script-injection fix (#361).** `tfactory-dispatch.yml` interpolated
  the untrusted issue title straight into a `curl` JSON body; it now moves to an `env:`
  block (`ISSUE_TITLE`) referenced as a shell variable, so a `$(...)`/backtick title
  can't execute in the runner.
- **Completion-envelope schema version: one source of truth (#363, tracking #360).**
  The `schema_version` lived in both the vendored JSON schema `$id` and a Python literal
  that could silently drift. `apps/backend/agents/completion_schema.py` now parses the
  version from the schema `$id` at import time; both `apps/backend` (Triager/producer)
  and `apps/web-server` (relay) read that single constant. A test asserts schema `$id`,
  schema `title`, and the runtime constant agree, so drift is structurally impossible.
- **Begin decomposing the `routes/tasks.py` god-file (#364, tracking #360).** Extracted
  the IDE/terminal launcher routes into `apps/web-server/server/routes/worktree_tools.py`.
  No behaviour change.
- **Program CI: post-deploy PARR seam-gate, re-engineered (#367).** The cross-repo
  reusable-workflow form failed the Deploy workflow at startup; reverted (#366) and
  re-landed as a steps-based soft gate inside the deploy job (`deploy.yml`).

## 0.9.3 — ingest auto-runs the planner: pin agents.planner at startup (#347) (2026-06-11)

- **`/api/specs/ingest` now reliably auto-schedules the Planner (TFactory #347).** Ingested specs were landing at `status=pending` with `planner_scheduled: false` and the warning "planner module not importable" — but only in the long-lived server process. The request-time lazy import `from agents.planner import schedule_planner` (inside `create_spec_ingest_workspace`) intermittently raised `ImportError` mid-request, while the very same import resolved cleanly in every fresh process and at app startup. Fix: `routes/specs.py` now imports `agents.planner` once at module load (app boot), pinning it into `sys.modules` so the downstream lazy import is a fast cache hit instead of a fragile fresh import. This unblocks the AIFactory→TFactory verify leg of the PARR loop (the contract already arrives; now the test pipeline actually runs).
- **Planner scheduling failures are no longer swallowed.** Both `schedule_planner` call sites in `task_control.py` now catch `Exception` (not just `ImportError`), log the traceback, and surface a `planner scheduling failed: …` warning — so a future regression shows up in logs and the ingest response instead of a silent `pending`.

## 0.9.2 — contract-carrying handoff: test the declared ACs, not inferred ones (2026-06-10)

- **`/api/specs/ingest` now accepts the signed Task Contract and uses it as the authoritative test profile (#71 Phase 3, with AIFactory v3.6.14).** The handoff was contract-less (`{project_id, spec_id, spec_text}`), so the Planner inferred lanes/frameworks and PFactory's declared `tfactory` block (lanes/frameworks/`ac_to_code_map`) was discarded. `SpecIngestRequest` now carries an optional `contract`; `create_spec_ingest_workspace` persists it to `context/task_contract.json` (where `read_task_contract()` looks first) when it has the RFC-0002 markers, so `parse_tfactory_profile` drives lane/framework selection. No contract → inference, unchanged (backward compatible).

## 0.9.1 — fix AIFactory→TFactory spec ingest project resolution (2026-06-10)

- **`/api/specs/ingest` now resolves projects from the web-server store by id OR name (AIFactory #517).** It resolved via the agent-tools file store (`~/.tfactory/projects.json`), which is empty/diverged from the DB-backed store `/api/projects` uses — so every AIFactory→TFactory handoff 404'd. Now uses the same `load_projects()` source and matches by id or name (AIFactory sends the project name).

## 0.9.0 — enterprise foundation: PR gate · generic ingestion · tenant hygiene · Java coverage (2026-06-10)

> First slice of the enterprise 90-day plan (`.agent-os/product/enterprise-90day-plan.md`),
> plus the per-user token + Ollama Cloud groundwork.

- **PR-native quality gate (WS1, #310–#312).** The Triager can publish a GitHub
  commit status (`TFactory / tests`) that passes/fails a PR against a configurable
  policy (`agents/quality_gate.py` + `tools/pr_status.py`), opt-in via the
  `.tfactory.yml` `quality_gate` block + `TFACTORY_PR_STATUS=1`. See `guides/pr-gate.md`.
- **Run TFactory without AIFactory — generic spec ingestion (WS2, #313–#315).**
  `create_spec_ingest_workspace` + the `task_create_from_spec` MCP tool +
  `POST /api/specs/ingest` (with a typed `ingestSpec` client) turn a raw
  markdown/Gherkin/EARS spec into a native test-gen task — no branch required.
- **GitHub issue → native TFactory test task (#326/#327).** The portal's
  issue→task flow now creates a native test-generation task via the ingest
  endpoint, not an inherited AIFactory coding task.
- **Tenant hygiene — projects toward org-scoped DB (WS3, #316–#319).** A
  `projects.json`→DB migration into the owner's Personal org, a `ProjectStore`
  abstraction (JSON default / org-scoped DB behind `APP_PROJECTS_BACKEND`), a
  request→org resolver, and the live projects route routed through the store seam.
- **Java coverage wired into the Evaluator (WS4, #320).** Format-aware coverage
  parsing dispatches JaCoCo for the Java lane (Cobertura stays the default).
- **Per-user `acw_` API tokens on the REST surface (#305).** A user-minted key
  with the `api:full` scope authenticates on `/api/*` (for the handover skill +
  CLI), with expiry enforcement + `last_used_at` tracking.
- **Ollama Cloud documented + verified (#306).** Reachable via the
  `openai-compatible:<model>` path + `OPENAI_COMPATIBLE_*` env; connectivity
  checker `python -m providers.ollama_cloud_check`. See `guides/ollama-cloud.md`.

## 0.8.2 — bash sandbox toggle for k3d (2026-06-10)

- **Agent bash no longer breaks under the OS sandbox on k3d (AIFactory #363).** Mirrors AIFactory v3.6.9: bwrap can't mount `/proc` on k3d (the node is a container), so the SDK's bash sandbox broke every agent command. Gated `sandbox.enabled` behind `AIFACTORY_BASH_SANDBOX` (default on); set `false` on the cluster — bash works, isolation via the K8s pod boundary + command allowlist until gVisor lands.

## 0.8.1 — agent sandbox deps (bubblewrap + socat) (2026-06-09)

- **Agent command sandbox now actually engages (#321).** The Chainguard runtime
  image omitted `bubblewrap` (`bwrap`) and `socat`, so the Claude Agent SDK logged
  *"Sandbox disabled: … bubblewrap (bwrap) not installed"* and ran agent bash
  commands with **no** filesystem/network enforcement — unacceptable for a tool
  that runs generated tests sandboxed. Both are now installed in the runtime
  `apk` layer. Verified on the cluster: the node allows unprivileged user
  namespaces, so `bwrap` creates a real sandbox (not just silencing the warning).

## 0.8.0 — Factory PARR spine + CI-parity verification (2026-06-09)

> TFactory stops being a standalone tool and becomes a **verified node in the
> [Factory](https://factory.freundcloud.com/) line** — it picks up governed test
> targets from PFactory, emits a shared completion event CFactory can watch, and
> registers itself in the Backstage software catalog. Part of the Factory
> PARR-spine epic (Plan · Act · Review · Report).

- **CI-parity verification signal — real imports, not mocks (#302).** A sixth
  Evaluator signal, inspired by the Hermes agent, that guards against "green
  that lies" — tests passing locally (against mocks or a developer-shaped env)
  yet failing in CI. The pytest lane now grades under a CI-matching environment
  (ambient credentials blanked, `TZ=UTC`, hash seed pinned, locale normalised)
  on top of the existing `--network=none --read-only` sandbox, and a static
  "real-imports" check flags any suite passing only by mocking out the subject
  module under test (`signals_summary.ci_parity: mocked-subject` → demote
  `accept`→`flag`). Surfaced in the verdict + triage report; documented in
  `guides/testing-model.md`.
- **PFactory governed-target pickup (#193–#197).** TFactory now consumes test
  work that [PFactory](https://pfactory.freundcloud.com/) has planned and
  governed, rather than only ad-hoc handovers:
  - **Recognise + enqueue (#195).** Detect governed test targets and enqueue
    them through the existing task pipeline.
  - **Tag taxonomy (#194).** Create the shared label set PFactory and TFactory
    agree on for routing governed work.
  - **`pfactory:meta` oracle (#196).** Parse the `pfactory:meta` block as the
    test oracle — the governed acceptance contract the generated tests must
    satisfy.
  - **Generate · run · report back (#197).** Produce tests for a picked-up
    target, execute them, and report the result back up the spine.
- **RFC-0001 normalized completion event (#198 / #211 / #214 / #224).** The
  Triager's terminal-status completion event now conforms to
  **[RFC-0001](https://github.com/olafkfreund/Factory/blob/main/docs/rfc/0001-correlation-key-and-completion-event.md)**
  — the canonical cross-service correlation-key + completion-event schema, so
  one shape flows across AIFactory · PFactory · TFactory and CFactory watches a
  single contract:
  - Shared **`correlation_key`** (GitHub issue number, with a synthetic
    `tf-<spec_id>` fallback so it is never null); legacy int `correlation_id`
    retained as a back-compat alias.
  - Default integration port moved **3102 → 3103** (#198); MCP-proxy tests
    realigned.
  - Triager emits an **RFC-0001 usage block** on completion events (#224).
  - See `docs/completion-event-envelope.md`.
- **Backstage software-catalog onboarding (#215 / #216 / #223).** TFactory is now
  importable into Backstage: `catalog-info.yaml` + TechDocs (#215/#216),
  completion-event TechDocs aligned to RFC-0001, and enriched catalog
  annotations + an AI-assistant skill descriptor (#223).
- **Reach more systems under test.** Multi-step / SSO test-target login flows
  (#107) and `toHaveScreenshot` visual baselines wired to the portal-managed
  store (#109); live Kubernetes port-forward dispatch fix (#108).
- **Hardening.** Patched the binutils CVE (CVE-2026-6846) to clear the P0 Trivy
  gate; web-server deps installed into the backend venv so the full suite imports
  cleanly (#219); core pipeline agents decomposed per a Clean Code review;
  pre-existing ruff lint debt cleared. Backend suite now at **2803 tests**.

## 0.7.0 — Reliable completion delivery, SSO fix, SaaS connectors (2026-06-08)

> Hardens the Factory PARR spine's completion-event delivery (epic #284, TFactory
> side complete), fixes the OIDC SSO login loop, and rounds out the SaaS connector
> support.

### ✨ New Features

- **Completion outbox + retrying relay (#281).** At-least-once delivery of
  RFC-0001 completion events — the Triager durably enqueues the envelope before
  delivery; a relay drains it with exponential backoff + dead-lettering and
  replays across restarts. Opt-in via `TFACTORY_COMPLETION_OUTBOX` /
  `APP_COMPLETION_RELAY_ENABLED`.
- **Additive envelope upgrade (#282).** Per-event `id` (idempotency key),
  CloudEvents-core (`specversion`/`source`/`type`/`time`), and W3C `traceparent`
  ride alongside the legacy fields. Published schema + CI validation.
- **Typed handback contract + bounded retry (#283).** Versioned triage-report
  contract (`contracts/handback-triage-contract.v1.schema.json`), assertion
  pinning (manifest hash + additive-only diff-gate), and a terminal `needs_human`
  completion event when the correction-cycle cap is reached.
- **SaaS connector visual lane (#173).** Opt-in `visual: true` browser lane on
  `ConnectorTarget`/`HttpTarget` for visual-inspection runs, with ServiceNow
  browser guidance (`iframe#gsft_main` + stable selectors).
- **SAP OData connector (#111).** `sap-odata.py.tmpl` api-lane check (OData v2/v4,
  bearer/OAuth or Basic) — all four connector platforms now have library checks.

### 🐛 Bug Fixes

- **OIDC/Keycloak SSO login loop (#286).** Honor the `access_token` cookie in the
  auth middleware + `get_current_user`, and make the SPA `checkAuth` cookie-aware
  so SSO logins no longer bounce back to `/login`.
- **binutils CVE-2026-6846 (#218).** Pinned `binutils>2.46-r1`; Trivy P0 gate green.

### 🔧 Other

- Login page auto-versions from `package.json` at build time.

## 0.6.0 — GitHub Agentic Integration (2026-06-08)

> TFactory can now route tasks to **GitHub Models** (OpenAI-compatible inference
> via `GITHUB_TOKEN`) and dispatch test-writing to the **GitHub Copilot cloud
> agent** (`copilot-swe-agent[bot]`). A new **MCP HTTP endpoint** (`POST /mcp`)
> exposes six TFactory tools so Copilot can read test plans, AC maps, coverage,
> and results, and report back. Three **GitHub Actions workflows** wire the
> `tfactory:run` label trigger, Copilot PR auto-test, and PR coverage comments.
> Epic #277 — closes #278, #279, #280.

- **GitHub Models provider routing (C1).** `github-models/<catalog-path>` model
  strings route to the OpenAI-compatible provider with
  `https://models.github.ai/inference` as base URL and `GITHUB_TOKEN` for auth.
  Factory alias `github-models` added to provider registry.
- **Copilot cloud agent dispatch (C2).** `agents/copilot_dispatch.py` assigns
  `copilot-swe-agent[bot]` to a GitHub issue with a structured test-suite prompt,
  polls for a Copilot-authored PR (59-minute timeout), and persists
  `copilot_dispatch` metadata to `test_task_metadata.json`.
- **MCP Copilot HTTP endpoint (C3).** `POST /mcp` (JSON-RPC 2.0) exposes
  `tfactory_get_test_plan`, `tfactory_get_ac_map`, `tfactory_get_coverage`,
  `tfactory_get_results`, `tfactory_get_spec`, and `tfactory_report_result`.
  Bearer auth via `COPILOT_MCP_TFACTORY_TOKEN`.
- **GitHub Actions workflows (C4).** `tfactory-dispatch.yml` fires on
  `tfactory:run` issue label; `copilot-pr-test.yml` triggers TFactory on
  Copilot-authored PRs; `pr-review-tests.yml` posts coverage comments on all PRs.

## 0.5.0 — Bidirectional AIFactory ↔ TFactory integration (2026-06-03)

> Close the loop with AIFactory: when TFactory's tests find problems, hand a
> **correction** back to AIFactory for a fix, then re-test — bounded so it can't
> run away. The reverse of `/handover-to-tfactory`. Epic
> [#182](https://github.com/olafkfreund/TFactory/issues/182).

- **Hand-back pipeline (#182).** New `agents/handback/` packages a finished
  run's failures into a `QA_FIX_REQUEST.md`-shaped correction and (opt-in) sends
  it to AIFactory's QA Fixer:
  - **Traceability (#183).** The snapshotter records the AIFactory hand-back
    target (`aifactory{project_id,spec_id,api_url,task_id}` + `correction_cycle`)
    in `context/source.json`; `api_url` defaults to AIFactory's web-server
    (`http://localhost:3101`, override `TFACTORY_AIFACTORY_API_URL`).
  - **Builder + renderer (#184).** `request.py` + `render.py` — pure-compute
    selection of failing tests → a deterministic fix-request payload (reuses the
    triage report + the visual correction plan).
  - **Sender + Triager hook (#185).** `send.py` writes
    `findings/handback_request.{md,json}` always and POSTs only on
    `dry_run=False AND confirm`; the Triager's terminal-status hook *prepares*
    (default ON) and *sends* on opt-in (`TFACTORY_HANDBACK_SEND=1`), mirroring
    `TFACTORY_TRIAGER_GIT_WRITE`.
  - **Operator skill + CLI (#186).** `/handback-to-aifactory` (+ AIFactory
    companion) previews then sends via the AIFactory MCP tool
    `task_apply_correction`, or `python -m agents.handback <spec_dir> --send`.
  - **Bounded closed loop (#187).** `loop.py` + `/tfactory-fixloop` drive a
    test→fix→re-test cycle that stops at **passed**, or **stuck** (cap
    `TFACTORY_HANDBACK_MAX_CYCLES` default 2, or no progress).
  - **AIFactory receiver** (sister repo, `AIFactory#317`): `POST
    /api/tasks/{task_id}/apply-correction` + MCP `task_apply_correction` write
    `QA_FIX_REQUEST.md` onto the original spec and run the existing QA Fixer.
  - Dry-run-first + opt-in throughout (no automatic pushes). See
    `guides/aifactory-handback.md` and
    `docs/plans/2026-06-03-aifactory-tfactory-handback-design.md`.

## 0.4.0 — Visual Inspection Run + SaaS connector targets (2026-06-03)

> A new **Visual Inspection Run** feature (all no-tenant phases shipped) plus the
> first-class **SaaS connector** target. Epic
> [#170](https://github.com/olafkfreund/TFactory/issues/170).

- **Visual Inspection Run (#170).** Record a generated Playwright **browser** run
  (trace + video + step-labeled verification *and* error screenshots) and package
  it into `automated-test/<YYYY-MM-DD-HHMMSS>/` with a deterministic human report,
  an LLM correction plan (injectable seam + deterministic fallback), a GitHub
  issue export (dry-run), and `meta.json`. New `agents/visual_inspection/`
  (`packager` · `report` · `correction_plan` · `issues` · `store`); a
  `write_paths_to_branch` git helper to commit the folder to the SUT repo
  (dry-run default); a portal **Visual Reports** page + `/api/visual-inspections`
  routes; and a `/handover-to-tfactory` opt-in (`visual_inspection {enabled,
  target, flow}` threaded through `task_create_and_run`). Phases P1/P2/P4/P5
  shipped; **P3** (ServiceNow browser/SSO) remains, needing a live tenant.
  See `docs/plans/2026-06-03-visual-inspection-run-design.md`.
- **SaaS connector target (#111).** A first-class `type: connector` target
  (ServiceNow / Salesforce / SAP / MuleSoft) reusing the http + credential-vault
  auth, plus a platform registry mapping each platform → API style · `library/`
  check template · guidance. See `guides/saas-connectors.md`.
- **storageState login-once scaffolding (#107).** Gen-Functional scaffolds
  `auth.setup.ts` + a `requires_auth` Playwright config from a ref-auth target's
  selectors, so a browser test logs in once and reuses the session.

## 0.3.0 — Cloud testing (AWS/GCP/Azure), platform foundations + portal redesign (2026-06-03)

> The cloud epic ships end-to-end across three providers, four backlog
> capabilities get their foundations wired + tested, and the portal gets a
> flagship-grade design pass. Headlines below; the credential-broker fast-follow
> work is folded in from the prior Unreleased section.

- **Cloud infrastructure testing — AWS · GCP · Azure (epic #133, complete).**
  A read-only assessment flow: access gate → discovery (host `aws`/`gcloud`/`az`)
  → Mermaid topology → Prowler/CIS scan (OCSF) in `tfactory-runner-cloud` →
  accept/flag/reject verdict → downloadable remediation plan. GCP uses ADC,
  Azure uses `--az-cli-auth` (the image bundles `azure-cli`); all three
  live-verified read-only against real accounts. `frameworks/cloud-discover` +
  `frameworks/cloud-prowler` descriptors + a high-signal check library (#138).
  Launch from the portal — **+Task → Cloud Infrastructure** runs the discovery
  gate first, then backgrounds the assessment; reports land in **Cloud Reports**.
  See `guides/cloud-testing.md`.
- **Test-target login credentials wired into the lanes (#107).** A
  `auth: {type: ref}` target's credential is resolved and injected
  (`TEST_USERNAME`/`TEST_PASSWORD`) into the api/browser run, egress-gated and
  wiped after — so a generated test can log in to a SUT, then test it.
- **Kubernetes port-forward dispatch wired into the Evaluator (#108).** A
  `type: kubernetes`, `port_forward: true` target is `kubectl port-forward`-ed
  for the run lifetime (auth via the read-only kubeconfig), its
  `http://localhost:<port>` injected as `TFACTORY_TARGET_URL`, torn down on
  success and failure.
- **Visual-regression baselines surfaced in the portal (#109).** A portal API
  over `agents.evidence.visual_baseline` — list / serve / accept (traversal-
  guarded) — backing the Playwright `toHaveScreenshot` template + the
  threshold/anti-flake guidance already shipped.
- **Portal redesign.** Flagship-grade pass: home Tests list + Cloud Reports as
  card layouts with humanised time and verdict-driven status colour; a branded,
  atmospheric login; a grouped top-bar status cluster; the new Gruvbox flask
  favicon; and a fix for the New Task dialog's leftover Ocean-theme colours.

- **Fix: Evaluator no longer fails on a verdicts.json with trailing data.** The
  LLM sometimes wraps the JSON in a ```` ```json ```` fence or appends a
  sentence after it, which made strict `json.loads` raise *"Extra data"* and
  the task land in `evaluator_failed` / `evaluator_invalid_verdicts`. The
  validator now parses leniently (fence-strip + `raw_decode` of the first JSON
  value) and rewrites the salvaged object so the Triager reads clean JSON.

- **Workload-identity federation (#74).** Mint short-lived scoped credentials
  from an OIDC token via a `wif` block in `~/.tfactory/credentials.json`. AWS
  STS `AssumeRoleWithWebIdentity` is implemented (`tfactory_secrets/wif.py`);
  `resolve_cloud("aws")` returns short-lived keys that the broker caches with
  their TTL and re-mints near expiry. GCP WIF / Azure federated tokens routed
  (fast-follow). Completes the Credential Broker epic (#62).
- **Sandbox credential injection (#73).** Network-enabled lanes (api /
  integration) can authenticate inside the Docker sandbox — broker-resolved
  cloud tokens as env vars plus a kubeconfig bind-mounted read-only — gated by
  `network != none` **and** egress opt-in. The unit lane (`--network=none`)
  gets nothing; mounted secret files are wiped after the run. Seam:
  `tools/runners/sandbox_credentials.py` + `DockerRunner.run(secret_files=…)`.
- **Operator credential config (#71).** Formalised the
  `~/.tfactory/credentials.json` (0600) schema/loader
  (`tfactory_secrets/operator_config.py`): a `cloud` block (provider → backend
  ref) plus a `credentials` block of named sets, the host-wide analogue of the
  per-project `.tfactory.yml` `credentials:` (project wins on collision).
- **Triager completion callback (#85).** When a task reaches a terminal
  status, the Triager can notify a watcher so `/tfactory-watch` needs no
  polling. Two opt-in, best-effort channels (both OFF by default; a failing
  target never breaks the pipeline): `TFACTORY_COMPLETION_WEBHOOK=<url>`
  (POSTs `{task_id, project_id, status, phase, updated_at}`) and
  `TFACTORY_COMPLETION_SENTINEL=1` (writes `findings/COMPLETED.json`).

## Unreleased — Credential Broker (epic #62)

> Agents can now authenticate to cloud environments using vault-backed or
> locally-encrypted credentials, gated by an honest egress posture. See
> `guides/credentials.md` and `docs/plans/2026-05-30-credential-broker-design.md`.
>
> **Pluggable secrets backends** (`apps/backend/tfactory_secrets/`). A
> `SecretsBackend` abstraction + factory (mirrors `providers/factory.py`) +
> ref routing (`env:` · `sops:`/`age:`/`agenix:` · `vault:` · `azurekv://` ·
> `aws-sm://` · `gcp-sm://`). Cloud SDKs import lazily — an absent package makes
> only that backend unavailable. (#63 #64 #66 #67 #68 #69)
>
> **CredentialBroker** (#65) extends the existing `core/mcp_credentials.py`
> chain with a vault-fetch head, materialises file creds (kubeconfig, GCP ADC)
> at **0600** in a per-task scratch dir, **wipes** them on task end, and wires
> resolved env into the agent via `core/client.py` (off unless egress is on).
>
> **Honest egress** (#8): `.tfactory.yml` `egress.enabled` gate (default OFF) +
> `credentials:` block; a secret-free egress **manifest** + badge; log redaction;
> `python -m tfactory_secrets.cli audit|doctor|resolve`.
>
> Fast-follows: sandbox-test injection (#73), OIDC/workload-identity
> federation (#74). ~99 new tests across the secrets suite.

## 0.2.2 — Multi-provider hardening: Codex auth + GitHub Copilot CLI (2026-05-30)

> Makes the non-Claude provider lanes reliable for demos and BYO-LLM.
>
> **Codex now works regardless of your global `codex login`.** A bare
> ChatGPT-account login rejects every model ("model is not supported when
> using Codex with a ChatGPT account"), which silently broke TFactory's Codex
> lane. `codex_agentic.py` now provisions a TFactory-owned `CODEX_HOME`
> (`~/.tfactory/codex-home/`) with an api-key `auth.json` built from
> `OPENAI_API_KEY` and points the `codex mcp-server` subprocess at it — your
> global login is left untouched. It also surfaces MCP run errors instead of
> swallowing them as "(no output from Codex MCP)", resolves the `codex` shell
> alias to `codex-cli`, and defaults to `gpt-5.3-codex`. Verified end-to-end:
> Planner emits a valid plan even with the broken ChatGPT login still active.
>
> **New provider: GitHub Copilot CLI** (`copilot:<model>`). A first-class
> agentic provider (`copilot_agentic.py`) that runs `copilot -p "<prompt>"
> --allow-all-tools --model <model>` headlessly — Copilot runs its own tool
> loop in one shot. Models: `claude-sonnet-4.5` (default), `claude-sonnet-4`,
> `gpt-5`, billed to your Copilot subscription. Routed via the factory
> (`copilot:gpt-5` correctly resolves to Copilot, not Codex). Verified
> end-to-end: Planner produced a 7-subtask plan on `copilot:claude-sonnet-4.5`.
>
> **Ollama / local models can now write the workspace.** Ollama is the only
> provider whose file ops run through TFactory's own `ToolExecutor`, which was
> sandboxed to a single root (the SUT project dir). The Planner/Gen-Functional/
> Evaluator write into the spec/workspace dir — *outside* that root — so every
> `Write` was denied and the model burned all its turns retrying (looked like a
> convergence failure; it wasn't). `ToolExecutor` now takes `extra_roots`, and
> the spec dir is threaded in for the Ollama provider. Verified:
> `qwen2.5-coder:14b` Planner went from 25-turn timeout to **PASS (3 subtasks)
> in ~36s**.

## 0.2.1 — Version honesty + docs reconciliation (2026-05-30)

> Housekeeping release. No runtime behaviour change.
>
> **Version stamp corrected.** `package.json`, `apps/frontend-web/package.json`,
> and `apps/backend/__init__.py` were still on the inherited AIFactory `3.0.2`
> despite the product being on the v0.x line. Now `0.2.1` — the honest next
> patch after the v0.2.0 release. (Heading uses the bare `## 0.2.1` form that
> `release.yml` validates, unlike the older `## vX.Y.Z` entries below.)
>
> **Docs reconciled to the v0.2 lane spine.** README + CLAUDE.md no longer
> describe the retired v0.1 `Functional / SAST / DAST / Fuzz` lanes; security
> scanning is stated as out of scope (delegated to dedicated pipelines). See
> issues #34 / #35 under epic #33 (Product Hardening & Market Fit).

## v0.2.0 — Enterprise Test Framework Spine (2026-05-29)

> All 16 v0.2 tasks shipped + the deferred Task 16 follow-up (Triager
> evidence-links). Tagged + released:
> <https://github.com/olafkfreund/TFactory/releases/tag/v0.2.0>.
>
> **Backend tests: 1177 passing** (was 531 at v0.1.0-mvp — **+646**).
> **Frontend tests: 49 (LaneStatusGrid) + 187 (TFactoryTaskDetail with
> evidence tab) + the wider suite.**
>
> **Task 16 follow-up (deferred commit 4) landed:** Triager now surfaces
> portal evidence links per accepted/flagged candidate in
> `triage_report.md`, so PR reviewers can click straight from the comment
> to screenshots / video / trace.zip / network.har. Threaded via a new
> optional `spec_dir` param on `build_report`; v0.1 callers
> (`build_report` without `spec_dir`) stay backward-compatible with
> `evidence_urls_by_test_id={}`. Ordering is fixed (screenshots → video →
> trace → network → others by sorted key) so the report stays
> byte-identical for the same input. 7 new tests in
> `tests/test_triage_report.py` covering: empty-evidence v0.1 path,
> spec_dir walk wiring URLs into the report, markdown emoji bullets
> rendered, no-evidence-dir omitted, flagged-yes/rejected-no scope,
> deterministic ordering, ghost-test_id pruned.
>
> **Backend tests: ~1175 passing · Frontend tests: 49 (LaneStatusGrid)
> + 187 (TFactoryTaskDetail with evidence tab) + suite.**

### All 16 tasks closed

| Task | Issue | What shipped |
|------|-------|--------------|
| Task 0  | #16 | Lane spine rename (FUNCTIONAL→UNIT etc.) + frontend reskin |
| Task 1  | #17 | Framework descriptor registry (3 frameworks at MVP, ramp path to 80) |
| Task 2  | #18 | `.tfactory.yml` schema + parser + validator (Pydantic v2) |
| Task 3  | #19 | `.tfactory/tests-catalog.json` schema + atomic IO + 3-step lookup + migration primitive |
| Task 4  | #20 | Snapshotter extension (reads `.tfactory.yml` + tests-catalog into `context/`) |
| Task 5  | #21 | Planner polyglot subtask schema `(language, framework, target_name, intent)` |
| Task 6  | #22 | Gen-Functional generic prompt + per-framework `FrameworkDescriptor.context_block` injection |
| Task 7  | #23 | Per-framework Docker runner images (pytest / Jest / Playwright) + CI workflow |
| Task 8  | #24 | Browser-lane AppRuntime (docker-compose + HTTP HEAD health-poll) |
| Task 9  | #25 | Evaluator per-language primitives — TypeScript `preflight.py` (tsc) / `flake_lint.py` (ESLint) / `mutate_probe.py` (Stryker) |
| Task 10 | #26 | Evaluator coverage adapter (null vs zero for Browser lane per Decision 11) |
| Task 11 | #27 | Triager update-in-place vs create-new vs skip-locked via tests-catalog (3-step lookup) |
| Task 12 | #28 | 15 starter templates (5 each for Playwright / Jest / pytest) + `string.Template` engine |
| Task 13 | #29 | Skills + slash commands — `tfactory-init` / `tfactory-add-test` / `tfactory-from-template` + handover update |
| Task 14 | #30 | Portal endpoints — frameworks / templates / skills / catalog (FastAPI shim pattern) |
| Task 15 | #31 | LaneStatusGrid full reskin (5 independent lanes) + `tfactory init` / `tfactory migrate v0_1_catalog` CLIs |
| Task 16 | #32 | Test evidence capture (screenshots / video / trace / HAR) + retention enforcer + portal endpoint + frontend Evidence tab |

### Task 16 highlights

- **Test evidence capture** — every Browser-lane failure produces
  screenshots + video + trace.zip; every API/Integration test produces a
  network.har. Evidence stored at
  `spec_dir/findings/evidence/<test_id>/`, served via the portal, and
  rendered in a new **Evidence** tab in `TFactoryTaskDetail`.
- **Evidence retention enforcer** — prunes artefacts per configurable
  policy (failures: forever; flagged: 90 days; passing: 7 days; size cap
  per task). Fully injectable `now` parameter for deterministic tests.
- **CatalogEntry evidence fields** — `last_evidence_run_id` and
  `evidence_urls` (via `evidence_urls_raw` + `.evidence_urls` property)
  added to the test catalog; backward-compatible with pre-Task-16 catalogs.
- **EvidencePolicy** in `.tfactory.yml` — concrete typed sub-models for
  `browser:`, `api:`, and `retention:` blocks replace the freeform
  placeholder.
- **Portal evidence endpoint** —
  `GET /api/tfactory/tasks/{spec_id}/evidence/{test_id}/{artifact}` with
  content-type by extension and path-traversal rejection on all three
  path segments.
- **90 new backend tests** across 4 test modules; **8+ new frontend tests**
  in `TFactoryTaskDetail.test.tsx`.

---

## v0.2 — Enterprise Test Framework Spine (in progress)

> Successor to [v0.1.0-mvp](#v010-mvp--walking-skeleton-2026-05-28).
> v0.2 lights the **Browser** lane (Playwright via a docker-compose
> AppRuntime), adds the **API** + **Integration** lanes (HTTP/contract +
> testcontainers), and ships the **framework descriptor registry**,
> **`.tfactory.yml`** target schema, and **`.tfactory/tests-catalog.json`**
> cross-run continuity store. Planner becomes polyglot per-subtask
> (Python+TypeScript at MVP); Gen-Functional generalises via per-framework
> templates + context blocks; Evaluator gains TypeScript primitives
> (tsc / ESLint / Stryker); Triager learns update-in-place vs create-new
> via the catalog; evidence (screenshots / video / trace / HAR) is
> auto-captured and served by the portal for human review.
>
> Driver: `docs/plans/2026-05-28-enterprise-test-frameworks-design.md`
> (11 locked decisions, 80 frameworks catalogued).
> Task plan: `docs/plans/2026-05-28-enterprise-test-frameworks-tasks.md`
> (16 tasks, ~95 commits, ~975 tests at the v0.2 finish line).

### ⚠ BREAKING CHANGE — Lane spine rename (Task 0 / #16)

The `Lane` enum's vocabulary swapped from v0.1's pipeline-stage terms to
v0.2's **modality-based** decomposition (Decision 2):

```
v0.1                       →   v0.2
─────────────────────────────────────────
Lane.FUNCTIONAL            →   Lane.UNIT
Lane.SAST   (out of scope) →   Lane.BROWSER     (new — Playwright)
Lane.DAST   (out of scope) →   Lane.API         (new — HTTP/contract)
Lane.FUZZ   (out of scope) →   Lane.INTEGRATION (new — testcontainers)
Lane.MUTATION              →   Lane.MUTATION    (unchanged)
```

Why: the v0.1 lane names tracked the *security-pipeline* metaphor we
adopted from AIFactory. v0.2's brief (per the user's direction during
the `/super-brainstorm` interview that produced the design doc)
narrowed the product to **functional + feature testing** — security
scanning is owned by separate pipelines / controllers. The new lane
names describe the *modality* of the test (where it runs, what it
exercises), not the pipeline stage.

**Compatibility through v0.2 (removed in v0.3):**

- `Subtask.from_dict({"lane": "functional", ...})` still parses; the
  string is remapped to `Lane.UNIT` with a `DeprecationWarning`.
- `Subtask.from_dict({"lane": "sast", ...})` (and `"dast"`, `"fuzz"`)
  likewise remaps to `Lane.UNIT` with a warning.
- `lane_dispatch.dispatch_lane(lane="functional", ...)` lights the lane
  via the same DockerRunner path used by `"unit"`, also with a warning.
- `lang_registry.get_tool_for_lane(lang, "functional")` returns `None`
  (the registry is keyed on the new lane vocabulary; remap upstream).
- Workspaces created against v0.1 (`status.json["lane_progress"]`
  keyed on `"functional"`) remain readable — the MCP `task_status`
  surface returns the new `"unit"` key but old files lift correctly.

**Frontend:** `LaneStatusGrid` reskinned in lockstep — the lit lane
(was the FUNCTIONAL card showing the current task's status) is now
the **Unit** card; the four placeholder cards relabel to **Browser**
(Phase 2), **API** (Phase 3), **Integration** (Phase 4), **Mutation**
(Phase 5). The component's prop renamed: `functionalStatus` →
`unitStatus`. Full visual polish (icons + colors per lane) lands in
Task 15 (#31).

### Tasks shipped in v0.2

- **#16 Task 0**: Lane rename + breaking-change migration
- **#22 Task 6**: Gen-Functional refactor — generic prompt + context injection

  Gen-Functional is now polyglot. The v0.1 Python+pytest-specific prompt is
  preserved as `prompts/gen_functional-v01-legacy.md` (removed in v0.3). A
  new generic `prompts/gen_functional.md` is parameterized at runtime by the
  framework descriptor's `context_block`. The prompt helper
  (`get_tfactory_gen_functional_prompt`) accepts an optional
  `framework_descriptor` argument (pass `None` for the legacy path; a
  `DeprecationWarning` is emitted). The dispatcher (`gen_functional.py`)
  calls `framework_registry.load_registry()` per subtask, resolves the
  descriptor, and injects it into the prompt assembly. The runner image
  (`DockerRunner(image=...)`) is similarly parameterized by
  `descriptor.runtime.image` instead of the hardcoded
  `tfactory-runner-python:latest`. 25 new tests (57 total across the two
  gen_functional test files).

- **#30 Task 14**: Portal endpoints — framework registry, templates, skills, catalog

  Five new read-only FastAPI routes under `/api/tfactory/`:

  - `GET /api/tfactory/frameworks` — list all registered frameworks (name,
    language, lanes, coverage_strategy, version_range, template_count),
    sorted alphabetically.
  - `GET /api/tfactory/frameworks/{name}` — full `FrameworkDescriptor` as
    JSON. 404 for unknown names; 400 for path-traversal.
  - `GET /api/tfactory/templates?framework={name}` — list templates for a
    framework (name + metadata). 400 if param absent; 404 if framework
    unknown.
  - `GET /api/tfactory/templates/{framework}/{name}` — full template body +
    metadata. 404 if framework or template unknown; 400 for path-traversal
    on either segment.
  - `GET /api/tfactory/skills` — list `.claude/skills/*/SKILL.md` bundles
    with parsed YAML frontmatter. Gracefully returns `{"skills": []}` when
    the directory is absent (Task 13 may not yet be merged).
  - `GET /api/tfactory/tasks/{spec_id}/catalog` — serve the spec's
    `context/tests_catalog.json` snapshot verbatim. 404 if not snapshotted.

  All routes follow the FastAPI-shim-friendly pattern from v0.1's
  `tfactory_tasks.py` (no hard fastapi import; route functions are unit-
  testable without fastapi installed). 127 new tests across four test
  files (`test_tfactory_routes_frameworks.py` · `test_tfactory_routes_
  templates.py` · `test_tfactory_routes_skills.py` + 5 new /catalog
  cases in `test_tfactory_routes_tasks.py`).

- **#31 Task 15**: LaneStatusGrid full reskin + `tfactory init` + `tfactory migrate` CLIs

  LaneStatusGrid receives a complete reskin: all five lane cards (Unit /
  Browser / API / Integration / Mutation) are independently lit by
  `laneStatuses: Partial<Record<LaneId, string|null>>`. Each lane has a
  unique icon (CheckSquare / Globe / Plug / Network / Zap) and accent
  colour (blue / purple / green / orange / red). `TFactoryTaskDetail`
  derives per-lane statuses from `status_json.lane_progress` with v0.1
  compat fallback. `unitLaneState` kept as alias.

  Two new backend CLI commands:
  - `python -m cli init` — interactive scaffolder for `.tfactory.yml` +
    empty `.tfactory/tests-catalog.json`. Non-interactive mode testable
    via flags. Validates output via `load_tfactory_yml()`.
  - `python -m cli migrate v0_1_catalog` — walks
    `~/.tfactory/workspaces/*/specs/*/` and consolidates per-spec test
    entries into per-repo `.tfactory/tests-catalog.json` via the
    existing `tests_catalog.migration.migrate_v0_1_workspace` primitive.
    Dry-run flag prints the plan without writing.

  21 new backend tests (`test_cli_init.py` + `test_cli_migrate.py`);
  23 new frontend LaneStatusGrid tests (49 total in the file).

---

## v0.1.0-mvp — Walking Skeleton (2026-05-28)

> First tagged release. The MVP walking-skeleton pipeline is complete:
> a Claude Code session in an AIFactory repo can invoke
> `/handover-to-tfactory` and the four-agent pipeline (Planner →
> Gen-Functional → Evaluator → Triager) produces a pytest test suite +
> verdicts + a triage report against the AIFactory feature branch.
>
> Functional lane (Python) is active; SAST / DAST / Fuzz / Mutation
> lanes are Phase 2-5 placeholders in the portal.
>
> Tests: **531 backend + 112 frontend = 643 total**, plus a 9-scenario
> manual end-to-end smoke runner (`scripts/e2e-smoke.sh`). Side-effects
> (git commit + PR comment) default to dry-run per the
> "no automatic pushes" policy.

### Tasks shipped (all 12)

  - **#2  Task 1**: Hard fork from AIFactory + scaffold
  - **#3  Task 2**: MCP server + `/handover-to-tfactory` skill
  - **#4  Task 3**: Workspace + snapshotter
  - **#5  Task 4**: Docker runner + lane dispatcher + lang registry
  - **#6  Task 5**: Planner agent (initial + replan + stuck-at-2 transition)
  - **#7  Task 6**: Gen-Functional agent (pre-flight static check +
                    flake-risk lint guardrails)
  - **#8  Task 7**: Evaluator (5-signal verdict pipeline:
                    coverage delta · 3× stability · mutate-and-check ·
                    flake-lint promotion · LLM semantic relevance)
  - **#9  Task 8**: Triager (dedup + rank + report + git_writer +
                    pr_comment, all dry-run by default)
  - **#10 Task 9**: Portal backend retheme (FastAPI `/api/tfactory/tasks`
                    + 5 artefact endpoints + WebSocket log stream)
  - **#11 Task 10**: Portal frontend retheme (React lane status grid,
                    task list, detail view, log viewer, shell)
  - **#12 Task 11**: End-to-end smoke (9 verification scenarios + bash
                    orchestrator + structural test harness +
                    operator guide)
  - **#13 Task 12**: Documentation + tag v0.1.0-mvp (this release)

### Pipeline architecture

```
  Planner ─► Gen-Functional ─► Executor ─► Evaluator ─► Triager
   (#6)        (#7)              (#5)        (#8)        (#9)
```

Each agent's success path schedules the next via env-gated async tasks
(`TFACTORY_AUTO_PLAN`/`GENERATE`/`EVALUATE`/`TRIAGE`, all default ON).
Gen-Functional → Planner replan loops when a guardrail rejects, capped
by `replan_count >= 2` → `status=stuck`.

### Test surface

  | Suite | Cases | Run cmd |
  |---|---:|---|
  | Backend non-SDK | 531 | `pytest -q tests/` |
  | Frontend (vitest + RTL) | 112 | `cd apps/frontend-web && vitest run` |
  | E2e smoke (manual) | 9 scenarios | `scripts/e2e-smoke.sh --all` |

Every Claude SDK + Docker call is mocked at a seam so CI runs in seconds
without API keys or daemons. The e2e smoke exercises the real stack and
is operator-driven.

### Workspace layout

Per-task state lives at `~/.tfactory/workspaces/<proj>/specs/<spec>/`:

  - `status.json` — live status / phase / counts
  - `test_plan.json` — Planner's lane-tagged subtasks
  - `context/` — frozen AIFactory spec + diff + replan_request.json
  - `tests/` — Gen-Functional's generated pytest files
  - `findings/` — verdicts.json + triage_report.{md,json} + mutants/
  - `logs/` — per-agent transcripts

### Triager dry-run defaults

Per CLAUDE.md "no automatic pushes" policy, the Triager's git_writer
and pr_comment helpers default to dry-run (record the argvs they
WOULD invoke without executing). Operators opt in via env:

  - `TFACTORY_TRIAGER_GIT_WRITE=1` — actually commit accepted tests
  - `TFACTORY_TRIAGER_PR_COMMENT=1` — actually `gh pr comment`

### Deferred for v0.1.1+ (see #14)

  - **AIFactory `runners/github/` trim** (sub-task 8.4): ~21,600 LOC
    inherited PR-review machinery. Web-server still consumes parts;
    needs careful surgery.
  - **AIFactory spec-creation routes trim** (sub-task 9.2): inherited
    FastAPI endpoints we don't use.
  - **Inherited React spec wizard UI trim** (sub-task 10.2): 355
    TS/TSX files; TFactory components live alongside cleanly.
  - **Live log streaming**: WS sends ONE snapshot on connect at MVP;
    live tail-as-file-grows is Phase 2.
  - **Per-test coverage XML wiring**: `coverage_delta` primitive is
    fully tested but inputs aren't wired yet — degrades to
    "not computed".
  - **`source.json` PR + repo_slug fields**: snapshotter doesn't
    populate yet — operator sets them manually for now.

### Known sharp edges

See `guides/e2e-smoke.md` "Phase-2 backlog" for the full catalogue.
Highlights:

  - Verification field schema drift (`planner.md` emits `"command"`;
    dataclass has `run`). Both shapes accepted via duck-typing.
  - Manual smokes 6/8/9 lack auto-assertions (intentional —
    require docker/gh state changes).
  - NixOS devShell sets `NODE_ENV=production`; must `unset NODE_ENV`
    before `npm install` in `apps/frontend-web/`.

### Documentation

  - `README.md` — front door + quickstart
  - `CLAUDE.md` — guidance for Claude Code sessions inside this repo
  - `guides/e2e-smoke.md` — 9-scenario operator walkthrough
  - `guides/handover-to-tfactory-skill.md` — companion-skill reference
  - `guides/HANDOVER_WORKFLOW.md` — operator handover flow
  - `guides/CLAUDE_CODE_MCP_TOOLS.md` — MCP tool reference

---

## Unreleased

### ⚖️ Licensing

- **Relicensed from AGPL-3.0 → dual MIT OR GPL-3.0.** TFactory is now
  available under the recipient's choice of either license. See
  `LICENSE`, `LICENSE-MIT`, and `LICENSE-GPL`. SPDX identifier:
  `MIT OR GPL-3.0-only`. The `dataseek.team` enterprise-licensing
  contact line (which referenced a non-existent email) was removed.

### 🏷️ Branding

- **Rebrand `dataseeek` → `olafkfreund`.** The `dataseeek` GitHub org
  doesn't exist; every reference in non-archive files was rewritten to
  point at the actual repo location (`olafkfreund/TFactory`) and the
  actual GitHub Pages URL (`olafkfreund.github.io/TFactory`). Affects
  README badges, docusaurus config, package.json URLs, demo repo path,
  cosign verify identity in image-mirroring drills, and ghcr.io image
  paths in the Helm chart docs.

### 📚 Documentation

- **Full docs rewrite + GitHub Pages site.** The `guides/` directory was
  archived to `docs-archive/2026-05-26/guides/` (git history preserved).
  A fresh Docusaurus site at `docs/` is published to
  <https://olafkfreund.github.io/TFactory/> via a new
  `.github/workflows/docs.yml` workflow. Includes 18 reorganized pages:
  Getting Started, Demo, Concepts (3), Architecture (3 with Mermaid
  diagrams), Wiki (FAQ/Troubleshooting/Glossary), Showcase, Compliance
  (SOC2/GDPR), Contributing, Roadmap. The legacy `guides/` content is
  unchanged in archive form and still searchable via `git log --follow`.

- **README.md slimmed from 557 to 115 lines.** Hero + tagline + 60-second
  quickstart + demo callout + screenshot grid + prominent docs links.
  Everything operational moved to the docs site.

### ✨ Added

- **`scripts/demo.sh`** — end-to-end demo runner (Bash + jq + gh).
  Seeds `olafkfreund/tfactory-demo` with 3 issues, registers the repo
  with your portal, imports the issues as backlog tasks, prompts you
  to drive Claude Code from the terminal, then kicks off an autonomous
  build. Flags: `--yolo`, `--no-reset`, `--portal=URL`.

- **`scripts/capture-screenshots.ts`** — Playwright headless Chromium
  driver that captures 14 named PNGs of the marquee portal views to
  `docs/static/img/screenshots/`. Reproducible — anyone can refresh
  the gallery with `npm -w apps/frontend-web run capture-screenshots`.

- **`Justfile`** — canonical command index. `just --list` shows
  `install`, `backend`, `frontend`, `docs-dev`, `demo`, `screenshots`,
  `test-backend`, `test-frontend`, `test-postgres`, `test-all`.

- **Root `package.json` scripts**: `docs:install`, `docs:dev`,
  `docs:build`, `demo`, `screenshots`.

---

## 3.0.2 - 2026-05-26

Patch release fixing two leftover wiring + branding bugs from v3.0.0.

### 🛠️ Fixed

- **P6 observability never wired into `main.py`**. The
  `server/observability/` package shipped in v3.0.0 (Epic #26 P6)
  but `main.create_app()` never called `install_metrics(app)`,
  `configure_structlog()`, or `app.add_middleware(CorrelationIdMiddleware)`.
  As a result the production portal exposed neither `/metrics` nor
  structured JSON logs nor correlation IDs — despite all P6 unit
  tests passing (they built their own minimal FastAPI app and called
  the functions directly, bypassing main.py). v3.0.2 wires the three
  calls in the correct order:
  - `configure_structlog()` at the top of `create_app()` so
    boot-time logs are already JSON.
  - `CorrelationIdMiddleware` added LAST so it's the outermost
    layer (sets X-Request-ID before TokenAuth runs; 401 responses
    still carry the ID — auditors rely on this).
  - `install_metrics(app)` after all routers are mounted so the
    Prometheus instrumentator can derive cardinality-capped
    `handler` labels from the route table.

  Regression test added at `tests/obs/test_p6_main_wiring.py`:
  imports `main.create_app()` and asserts `/metrics` returns 200 +
  CorrelationIdMiddleware echoes back `X-Request-ID` + the FastAPI
  app title is TFactory + `app.version` matches the package version.
  Gates every PR forward.

- **Leftover Magestic branding in `main.py`**. The v3.0.0 rebrand
  missed three string constants:
  - `title="Magestic AI Web API"` → `"TFactory Web API"`
  - `description="Web API for Magestic AI autonomous coding framework"`
    → `"Web API for TFactory — self-hosted AI task management +
    agent orchestration"`
  - Root-route message `"Magestic AI Web Server"` →
    `"TFactory Web Server"`

  Plus the hardcoded `version="1.0.0"` on the FastAPI app + on
  `/api/health` was a drift hazard. v3.0.2 reads the canonical
  version from `apps/backend/__init__.py` at startup (the file
  `bump-version.js` already updates on every release), via a tiny
  `_read_app_version()` helper. No more silent version-skew.

### Upgrade notes

- Backwards-compatible patch: `helm upgrade tfactory --version 3.0.2`
  picks up both fixes with no schema or config changes.
- Operators who deployed v3.0.1 had a non-functional `/metrics`
  endpoint. After upgrading, configure your Prometheus scrape job
  against the now-live endpoint (see `docs-archive/2026-05-26/guides/operations/observability.md`).

## 3.0.1 - 2026-05-26

Patch release with two operator-visible fixes.

### 🛠️ Fixed

- **SQLite migration crash on fresh install**. The P2.3
  `encrypt_credentials` migration (`c6e3b2d4a8f0`) used a direct
  `op.alter_column(nullable=False)` to re-apply the NOT NULL
  constraint on `email_accounts.access_token` after the encrypted-
  column swap. SQLite doesn't support `ALTER TABLE ... ALTER
  COLUMN ... SET NOT NULL` — backends booting against a fresh
  SQLite (`autoApply=true` in the Helm chart's POC path; default
  local-dev path) crashed during `alembic upgrade head`. Wrapped
  the step in `op.batch_alter_table`, mirroring P3.3's
  `d8f1a3c5e7b9` migration. Postgres deployments are unaffected
  (their behavior was correct via the same native ALTER).
  Regression test added at `tests/secrets/test_p2_sqlite_migration.py`
  that runs `alembic upgrade head` against a temp SQLite file —
  gates every PR going forward.

- **TFactory logo not displaying in the sidebar/loading screen/
  onboarding**. The new logo + favicon assets were stashed before
  P1 work began and never restored to the main release. Bundle
  contains the updated `logo.png` (547 KB, full-res TFactory
  brand), `favicon.ico` (15 KB), `apple-touch-icon.png` (43 KB),
  and 16/32 px favicon variants. The sidebar `<img src="/logo.png">`
  reference is unchanged — the new files just slot in.

### Upgrade notes

- **Operators on v3.0.0**: this is a backwards-compatible patch.
  `helm upgrade` to v3.0.1 picks up both fixes.
- **Operators who already migrated** (the SQLite migration crash
  blocked them from getting that far on v3.0.0): no special
  handling needed — fresh install + `helm install tfactory --version 3.0.1`
  works end-to-end.

## 3.0.0 - 2026-05-26

The TFactory **enterprise GA** release (Epic #26). Self-hosted Helm
chart with PSS-restricted defaults, encrypted-at-rest secrets backed
by 5 KMS backends, OIDC SSO, tamper-evident audit chain, GDPR
right-to-erasure, structured-JSON observability + Prometheus
metrics, and a full SOC 2 / GDPR / STRIDE evidence pack with three
ship-readiness drill scripts.

### ⚠ Breaking changes

- **Forward-only schema migration** `c6e3b2d4a8f0_encrypt_credentials`:
  `email_accounts.access_token`, `email_accounts.refresh_token`, and
  `llm_endpoints.api_key` columns convert from plaintext `Text` to
  encrypted `LargeBinary`. The migration is **forward-only** — there
  is no downgrade path. Operators MUST take a `pg_dump` backup before
  upgrading from any v2.x install.
- **Required Postgres backend for production**: SQLite remains
  supported for dev/POC, but `kms_data_keys` + the audit chain
  expect Postgres semantics for indexed lookups.
- **Container runs as non-root uid 65532** with read-only root
  filesystem and dropped capabilities. Operators with custom
  init-containers writing to `/` must mount tmpfs/emptyDir.

### ✨ Added — Epic #26 phases

- **P0 — Container hygiene**: Chainguard distroless base
  (digest-pinned), Trivy CVE scan, Syft SBOM, cosign keyless
  signing via GitHub OIDC, multi-arch (amd64+arm64) manifest
  inspection.
- **P1 — Postgres backend**: `asyncpg` driver, Alembic migrations,
  optional `APP_MIGRATIONS_AUTO_APPLY=false` for Helm Job mode,
  bank-grade privilege model (no SUPERUSER, no CREATE EXTENSION).
- **P2 — Encrypted secrets at rest**: `EncryptedString`
  `TypeDecorator` over `LargeBinary`, per-org `kms_data_keys` with
  LRU cache, 5 KMS backends (`fernet` for dev, `aws_kms`,
  `vault_transit`, `azure_kv`, `gcp_kms`), root-key rotation CLI
  (`python -m server.crypto rotate-root`), forward-only column
  migration with KMS-aware backfill.
- **P3 — OIDC SSO**: `authlib`-based Authorization Code + PKCE +
  state + nonce, JIT user/`OrganizationMember` provisioning with
  claim-mapped roles (`APP_OIDC_GROUP_TO_ROLE`), 15-minute access
  TTL + 8-hour refresh, IdP-validated refresh path with userinfo
  caching, logout redirect to IdP `end_session_endpoint`. Presets
  for Keycloak, Okta, Azure AD.
- **P4 — Helm chart**: `charts/tfactory/` with PSS-restricted
  security contexts, default-deny NetworkPolicy + 443 egress
  allowlist, ExternalSecret templates for 4 backends, optional
  bundled Postgres `StatefulSet` for POC mode, `customCABundle`
  for TLS-intercepting corporate proxies, schema-validated
  `values.yaml`.
- **P5 — Audit hardening**: SHA-256 hash chain on every audit-log
  write, NDJSON + CSV streaming export at `/api/audit/export`,
  air-gappable external verifier (`python -m server.audit
  verify-chain`), GDPR Art. 17 erasure that re-hashes the chain so
  `verify-chain` continues to pass, daily retention job (default
  13 months = SOC 2 12 + buffer).
- **P6 — Observability**: `structlog` JSON-to-stdout with
  ISO-8601 timestamps + `request_id` binding, correlation-ID
  middleware (`X-Request-ID`) with `httpx` propagation, Prometheus
  `/metrics` with cardinality-capped `handler` labels (route
  templates, not raw paths), optional `METRICS_SCRAPE_TOKEN`
  bearer gate, Helm `ServiceMonitor` template, pre-built Grafana
  dashboard JSON (7 panels).
- **P7 — Evidence + ship-readiness drills**: SOC 2 evidence pack
  (CC1-CC9 + A1 + C1), GDPR DPIA + data-flow diagram, STRIDE
  threat model, 4-cloud-path deployment runbook (EKS+RDS / AKS+
  Azure Postgres / GKE+Cloud SQL / vanilla K8s+Vault), v0.x → v3.0
  upgrade guide, three executable drill scripts
  (`backup-restore.sh`, `upgrade-in-place.sh`, `image-mirroring.sh`)
  with `--dry-run` modes.

### 📚 Documentation

New operator runbooks under `guides/`:
- `guides/operations/audit-trail.md`
- `guides/operations/encrypted-secrets-dr.md`
- `guides/operations/image-mirroring.md`
- `guides/operations/kms-rotation-runbook.md`
- `guides/operations/observability.md`
- `guides/operations/oidc-setup.md`
- `guides/deployment/helm-install.md`
- `guides/deployment/runbook.md`
- `guides/deployment/upgrade.md`
- `guides/compliance/soc2-evidence.md`
- `guides/compliance/dpia-data-flow.md`
- `guides/security/threat-model.md`
- `guides/observability/grafana-tfactory.json`

### 🧪 CI

11 acceptance jobs gate every PR (≈2000 tests total):
`backend (ruff + pytest)`, `docker (P0)`, `postgres (P1) × {15, 16}`,
`secrets (P2)`, `oidc (P3)`, `helm (P4)`, `audit (P5)`, `obs (P6)`,
`evidence (P7)`, `frontend (typecheck)`.

### ⚠ Documented v3.0 limitations (v3.1 follow-ups)

Tracked in `guides/compliance/soc2-evidence.md § Documented
limitations`. Each maps to a v3.1 Epic #35 issue:

1. Audit chain has no signed external anchor.
2. Revocation latency bounded by 15-minute access-token TTL (back-
   channel logout deferred).
3. FIPS 140-2/3 modules not validated.
4. No built-in OpenTelemetry distributed tracing.
5. Single-replica only (multi-replica via Redis pub/sub deferred).
6. LLM-call audit deferred to v3.1 LiteLLM gateway.

### ✨ Added
- **GitHub PR Review Integration**: End-to-end support for PR reviews including listing, fetching, posting reviews, checking new commits, and viewing logs via dedicated API endpoints.
- **PR Review WebSocket Events**: Real-time progress, completion, and error events via WebSocket for live feedback during PR reviews.
- **PR Action Endpoints**: Support for posting reviews, commenting, merging, assigning, and canceling PRs through backend API.
- **AI-Powered Conflict Resolution**: Enhanced "Fix Conflicts with AI" functionality with real git merge and AI resolution of conflict markers.
- **Task from Chat Feature**: Button in Insights chat to convert conversation into a structured task (title + PRD description) with editable preview.
- **Open in Browser**: New "Open in Browser" button in EditorPage that serves files with correct MIME types and asset URL rewriting.
- **QA Fixer Phase**: Added separate `qa_fixer` phase in phase configuration, allowing independent model and thinking settings.
- **Phase-Scaled Progress**: Monotonically increasing progress percentages across phases (planning 0–20%, coding 20–80%, QA 80–95%, complete 95–100%).
- **Terminal Persistence**: TerminalGrid now remains mounted across view switches to prevent stuck terminals and lost PTY connections.
- **Model & Token Metrics**: Display assistant model name on chat messages and show tokens/sec metrics after each response across all providers.
- **Dark Theme & UI Improvements**: Enhanced folder navigation, keyboard support (Enter/Backspace), HTML preview, progress labels, and overall dark theme consistency.

### 🛠️ Fixed
- **GitHub PR Connection Detection**: Fixed incorrect endpoint call (`window.API.github.checkGitHubConnection` → `window.API.checkGitHubConnection`).
- **AI Merge Conflict Resolution**: Fixed syntax error in `github.py` caused by AI-generated extra closing brace.
- **requireReviewBeforeCoding Sync**: Ensured field is written to `task_metadata.json` when editing tasks.
- **Email Notifications**: Fixed silent failure under legacy token auth by populating default user context.
- **Build Progress & Subtask Status**: Added fallback in `post_session_processing` to detect new commits and force-update status.
- **File Serving 404s**: Resolved `404` errors for `/api/files/serve` by properly staging the endpoint and enabling public access with path-traversal protection.
- **Model Config Loss**: Fixed `UpdateModelConfigRequest` to preserve all fields (provider, profileId, model, thinkingLevel, temperature).
- **Issue-to-Task Creation**: Fixed backend `TaskMetadata` model to include `githubIssueNumber`, `affectedFiles`, and `acceptanceCriteria`.
- **Sidebar Layout**: Restored proper layout and spacing in sidebar components.

### 🔧 Changed
- **Project Renaming**: Renamed from "Claude Code Manager Web" to **TFactory** across UI, navigation, and documentation.
- **MCP Template Filtering**: Removed redundant and duplicate quick templates (filesystem, fetch, github, gitlab) that conflict with native tools.
- **Hardcoded Model Values**: Replaced inline model/thinking defaults with shared constants to ensure user-configured settings take effect.
- **Git Ignore Safety**: Added `.tfactory-security.json` and `.tfactory-status` to `.gitignore` during project init and unstage during merges.
- **CLI Detection Optimization**: Improved speed using `shutil.which` and `npm package.json` parsing instead of slow Node.js startup (~4s → <50ms).

### 📦 Updated
- **README.md**: Updated project documentation with fixed GitHub URL, removed non-existent files, and added Docker deployment guide.
- **Phase Progress Logic**: Refactored progress logic to prevent backward jumps between phases using defined phase ranges.

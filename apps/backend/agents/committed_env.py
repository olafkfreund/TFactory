"""Test an app with the environment that the app committed (Factory#4091).

With ``environment.provisioning.committed: true`` in the contract TFactory writes no
flake and repairs no lock: it checks the committed files, then uses them unchanged.
Without it nothing in this module does anything.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from agents.handback.loop import NOT_RUN
from agents.task_contract import read_task_contract
from agents.workspace_status import read_status, write_status_patch
from core.file_utils import write_json_atomic
from tools.runners.kube_sandbox import lane_not_collected
from tools.runners.nix_provisioner import DEFAULT_NIXPKGS, ProvisionError

if TYPE_CHECKING:
    from collections.abc import Iterator

_log = logging.getLogger(__name__)

PHASE = "committed_env"
# TFactory's own places inside the Job, outside the app's files.
APP_ENV = "/tmp/tf_app_env"  # noqa: S108 - a path inside the Job
_RECORD = "committed_env.json"
_FLAKE_FILES = ("flake.nix", "flake.lock")
_SKIPPED_FOLDERS = frozenset({"node_modules", "vendor", "target", "dist", "build"})
_TEST_GROUPS = ("test", "tests", "testing")


@dataclass(frozen=True)
class _Language:
    manifest: str
    lock: str
    install: str


_LANGUAGES = {
    "python": _Language(
        "pyproject.toml", "uv.lock", "uv sync --locked --all-extras{groups}"
    ),
    "javascript": _Language("package.json", "package-lock.json", "npm ci"),
    # One after the other: a go.sum that is missing must be named, not downloaded.
    "go": _Language("go.mod", "go.mod", "go mod tidy -diff && go mod verify"),
    "rust": _Language("Cargo.toml", "Cargo.lock", "cargo fetch --locked"),
}
_ALIASES = {
    **dict.fromkeys(("typescript", "node", "nodejs", "js", "ts"), "javascript"),
    "golang": "go",
}
# What each package manager says when the lock does not match the project file.
_OUTDATED_RE = re.compile(
    r"lockfile at .* needs to be updated|Unable to find lockfile"
    r"|npm error code EUSAGE|diff current/go\.(?:mod|sum)"
    r"|cannot (?:update|create) the lock file",
    re.I,
)
_FLAKE_LOCK_RE = re.compile(
    r"no-update-lock-file|lock file.*(?:not allowed|out of date)", re.I
)
_UNREACHABLE_RE = re.compile(
    r"could not resolve|couldn't resolve|name resolution|dns error|no such host"
    r"|failed to fetch|unable to download|connection (?:refused|reset|timed out)"
    r"|network is unreachable|i/o timeout|timed? ?out|ENOTFOUND|EAI_AGAIN"
    r"|ECONNREFUSED|ECONNRESET|ETIMEDOUT|spurious network error",
    re.I,
)
# TFactory's pytest and its friends, beside the app's packages and never instead of
# them: what the app locked is a constraint. The date fixes the rest.
_APP_LIST = "/tmp/tf_app.txt"  # noqa: S108 - a path inside the Job
_PYTHON_HELPERS = (
    f"uv pip freeze -q --python {APP_ENV} --exclude-editable >{_APP_LIST} && "
    f"uv pip install --python {APP_ENV} -c {_APP_LIST} --exclude-newer 2026-12-01 "
    "pytest pytest-cov requests httpx"
)
_ENTERED = "__TF_ENV_ENTERED__"
_TOOLS_FAILED = "__TF_ENV_TOOLS_FAILED__"
_EXIT = "__TF_ENV_EXIT="


class CommittedEnvError(ProvisionError):
    """The committed environment cannot be used; the message names the file."""


@dataclass
class CommittedEnv:
    """The files of one commit that fix the app's environment."""

    commit: str
    language: str
    folder: str  # of the language lock, relative to the repository
    files: dict[str, str]  # path -> SHA-256
    not_locked: list[str]  # project files of other languages


def _environment(spec_dir: Path) -> dict[str, Any] | None:
    env = (read_task_contract(spec_dir) or {}).get("environment")
    if not isinstance(env, dict):
        return None
    provisioning = env.get("provisioning")
    if isinstance(provisioning, dict) and provisioning.get("committed") is True:
        return env
    return None


def is_committed(spec_dir: Path) -> bool:
    """Whether the contract says that the app brings its own environment."""
    return _environment(Path(spec_dir)) is not None


def language_of(name: object) -> str | None:
    """The language of the lock table that ``name`` stands for, else None."""
    lang = str(name or "python").lower()
    lang = _ALIASES.get(lang, lang)
    return lang if lang in _LANGUAGES else None


def _git(repo: Path, *args: str) -> bytes:
    try:
        return subprocess.run(  # noqa: S603 - fixed git argv, paths after the revision
            ["git", "-c", "safe.directory=*", "-C", str(repo), *args],  # noqa: S607
            check=True,
            capture_output=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise CommittedEnvError(f"git failed on the commit under test: {exc}") from exc


def _tree(repo: Path, commit: str) -> dict[str, str]:
    """path -> git mode of every file in the commit."""
    rows = _git(repo, "ls-tree", "-r", "-z", commit).decode("utf-8", "replace")
    return {
        path: info.split()[0]
        for info, _, path in (row.partition("\t") for row in rows.split("\0") if row)
    }


def _topmost(tree: dict[str, str], name: str) -> str | None:
    """The project file with the fewest folders, then the first by name."""
    found = [
        path
        for path in tree
        if PurePosixPath(path).name == name
        and not any(
            part in _SKIPPED_FOLDERS or part.startswith(".")
            for part in PurePosixPath(path).parts[:-1]
        )
    ]
    return min(found, key=lambda path: (path.count("/"), path), default=None)


def _digest(
    repo: Path, checkout: Path, tree: dict[str, str], commit: str, path: str
) -> str:
    """SHA-256 of a committed file that is the same in the checkout."""
    here = checkout / path
    if tree.get(path) == "120000" or here.is_symlink():
        raise CommittedEnvError(f"{path} is a symbolic link; it must be a regular file")
    if path not in tree:
        state = "is not in git" if here.exists() else "is missing"
        raise CommittedEnvError(f"{path} {state}; the app's commit must contain it")
    if here.resolve() != checkout.resolve() / path:
        raise CommittedEnvError(f"{path} is a symbolic link; it must be a regular file")
    blob = _git(repo, "cat-file", "blob", f"{commit}:./{path}")
    try:
        same = here.read_bytes() == blob
    except OSError:
        same = False
    if not same:
        raise CommittedEnvError(f"{path} differs from the commit {commit[:12]}")
    return hashlib.sha256(blob).hexdigest()


def verify_files(
    spec_dir: Path, project_dir: Path, owner_dir: Path | None = None
) -> CommittedEnv:
    """The flake and the locks are in the commit and unchanged in ``project_dir``.

    ``owner_dir`` is the git checkout to ask when ``project_dir`` is a copy without it.
    """
    env = _environment(Path(spec_dir)) or {}
    language = language_of(env.get("language"))
    if language is None:
        raise CommittedEnvError(
            f"the packages of {env.get('language')} cannot be locked. "
            f"Possible languages: {', '.join(_LANGUAGES)}"
        )
    method = env["provisioning"].get("method", "nix")
    if method != "nix":
        raise CommittedEnvError(
            f"provisioning.committed needs method nix, not {method}"
        )
    repo, checkout = Path(owner_dir or project_dir), Path(project_dir)
    commit = _git(repo, "rev-parse", "HEAD").decode().strip()
    tree = _tree(repo, commit)
    lang = _LANGUAGES[language]
    manifest = _topmost(tree, lang.manifest) or lang.manifest
    folder = PurePosixPath(manifest).parent
    names = [*_FLAKE_FILES, (folder / lang.lock).as_posix()]
    if language == "go":
        # `go mod tidy -diff` says whether it is needed; what is there must be in git.
        go_sum = (folder / "go.sum").as_posix()
        if go_sum in tree or os.path.lexists(checkout / go_sum):
            names.append(go_sum)
    files = {
        name: _digest(repo, checkout, tree, commit, name)
        for name in dict.fromkeys([*names, manifest])
    }
    others = (
        _topmost(tree, o.manifest) for k, o in _LANGUAGES.items() if k != language
    )
    return CommittedEnv(
        commit=commit,
        language=language,
        folder=folder.as_posix(),
        files={name: files[name] for name in names},
        not_locked=sorted(path for path in others if path),
    )


def lane_env(
    spec_dir: Path, project_dir: Path, owner_dir: Path | None = None
) -> CommittedEnv | None:
    """:func:`verify_files` for a lane, None without a committed environment.

    The message says "not run": a refusal is not a failed test.
    """
    if not is_committed(spec_dir):
        return None
    try:
        return verify_files(spec_dir, project_dir, owner_dir)
    except CommittedEnvError as exc:
        raise CommittedEnvError(f"{NOT_RUN}{exc}") from exc


def refuse_other_runner(spec_dir: Path | None, runner: str) -> None:
    """Called where a lane falls back to a runner that is not the app's shell."""
    if spec_dir is not None and is_committed(spec_dir):
        raise CommittedEnvError(
            f"{NOT_RUN}{runner} does not use the app's flake.nix, "
            "and the Nix job gave no result"
        )


def require_folder(
    env: CommittedEnv | None, project_dir: Path, language: str, folder: str
) -> None:
    """Refuse a module of the contract's language that the checked lock is not for."""
    if env is None or env.language != language or folder == env.folder:
        return
    lock = PurePosixPath(env.folder) / _LANGUAGES[language].lock
    if language == "javascript":
        try:
            packages = json.loads((Path(project_dir) / lock).read_text("utf-8"))
            named = {
                (PurePosixPath(env.folder) / path).as_posix()
                for path in packages.get("packages") or {}
            }
        except (OSError, ValueError, AttributeError):
            named = set()
        if folder in named:  # a workspace
            return
    raise CommittedEnvError(
        f"{NOT_RUN}the {language} module in {folder} is outside {env.folder}, "
        f"the folder of {lock}"
    )


@contextmanager
def verified_checkout(
    spec_dir: Path, project_dir: Path, commit: str | None = None
) -> Iterator[Path]:
    """A temporary worktree of the commit that was checked, for the lanes.

    ``project_dir`` itself when the app has no committed environment.
    """
    if not is_committed(spec_dir):
        yield project_dir
        return
    commit = commit or (read_record(spec_dir) or {}).get("commit") or "HEAD"
    # The name that the sweep for old copies removes when this process is killed.
    folder = Path(project_dir).resolve().parent / f"_nixrun-{uuid.uuid4().hex[:12]}"
    try:
        _git(project_dir, "worktree", "add", "--detach", str(folder), commit)
        yield folder
    finally:
        try:
            _git(project_dir, "worktree", "remove", "--force", str(folder))
        except CommittedEnvError as exc:
            _log.warning("the temporary worktree was not removed: %s", exc)
        shutil.rmtree(folder, ignore_errors=True)


def locked_install(env: CommittedEnv, project_dir: Path, mount: str) -> str:
    """Shell lines that install the app's packages exactly as its lock says."""
    from agents.nix_env import _shquote  # noqa: PLC0415 - nix_env imports this module

    groups = ""
    if env.language == "python":
        try:
            text = (Path(project_dir) / env.folder / "pyproject.toml").read_text(
                "utf-8"
            )
            declared = tomllib.loads(text).get("dependency-groups") or {}
        except (OSError, ValueError) as exc:
            raise CommittedEnvError(f"pyproject.toml cannot be read: {exc}") from exc
        groups = "".join(
            f" --group {name}" for name in _TEST_GROUPS if name in declared
        )
    folder = mount if env.folder == "." else f"{mount}/{env.folder}"
    install = _LANGUAGES[env.language].install.format(groups=groups)
    return (
        f"export UV_PROJECT_ENVIRONMENT={APP_ENV}\n" if env.language == "python" else ""
    ) + f"cd {_shquote(folder)} && {install}\n"


def enter_lane(
    env: CommittedEnv | None,
    project_dir: Path,
    mount: str,
    *,
    helpers: str = "",
    package: str = "",
) -> str:
    """Shell lines before a lane's tests: the app's packages, then TFactory's own.

    When one of them fails the script ends here, see :func:`require_installed`.
    ``package`` is the folder of a workspace whose tools come first.
    """
    from agents.nix_env import _shquote  # noqa: PLC0415 - nix_env imports this module

    if env is None:
        return ""

    def step(lines: str, mark: str = "") -> str:
        return (
            f"(\n{lines}\n) >/tmp/tf_install.log 2>&1 || "
            f'{{ rc=$?; {mark}cat /tmp/tf_install.log; echo "{_EXIT}$rc"; exit 0; }}\n'
        )

    folder = _shquote(PurePosixPath(mount, env.folder).as_posix())
    install = (
        # A generated test may need a module that go.mod lacks. That is its fault, not
        # the lock's: the check before the lanes did the tidy on the commit alone.
        f"cd {folder} && go mod download && go mod verify\n"
        if env.language == "go"
        else locked_install(env, project_dir, mount)
    )
    path = {
        "python": f"{APP_ENV}/bin",
        "javascript": ":".join(
            f"{PurePosixPath(mount, place)}/node_modules/.bin"
            for place in dict.fromkeys([package or env.folder, env.folder])
        ),
    }.get(env.language)
    return (
        f"echo {_ENTERED}\n"
        # Root's files would stay behind when the folder is removed.
        f"[ \"$(id -u)\" != 0 ] || trap 'chmod -R a+rwX {mount}' EXIT\n"
        + {
            "go": "export GOFLAGS=-mod=readonly\n",
            # Also for `uv run` in the app's own start command.
            "python": f"export UV_PROJECT_ENVIRONMENT={APP_ENV}\n",
        }.get(env.language, "")
        + step(install.rstrip())
        + (step(helpers, f"echo {_TOOLS_FAILED}; ") if helpers else "")
        + (f'export PATH={_shquote(path)}:"$PATH"\n' if path else "")
    )


def python_helpers(env: CommittedEnv | None) -> str:
    """The install of TFactory's test tools into a Python app's environment."""
    return _PYTHON_HELPERS if env is not None and env.language == "python" else ""


def for_language(env: CommittedEnv | None, *languages: str) -> CommittedEnv | None:
    """``env`` when its lock is for one of ``languages``; others install as today."""
    return env if env is not None and env.language in languages else None


def has_package(env: CommittedEnv, project_dir: Path, folder: str, name: str) -> bool:
    """Whether npm installs ``name`` where a test in ``folder`` finds it."""
    lock = Path(project_dir) / env.folder / "package-lock.json"
    try:
        packages = json.loads(lock.read_text("utf-8")).get("packages") or {}
    except (OSError, ValueError, AttributeError):
        return False
    inner = os.path.relpath(folder, env.folder)
    return f"node_modules/{name}" in packages or (
        f"{inner}/node_modules/{name}" in packages
    )


def job_command(env: CommittedEnv | None, command: str, *tools: str) -> str:
    """The lane's ``nix develop``: no lock is written, TFactory's tools are outside."""
    if env is None:
        return command
    command = command.replace("#default ", "#default --no-update-lock-file ", 1)
    if not tools:
        return command
    return f"nix shell {' '.join(f'{DEFAULT_NIXPKGS}#{t}' for t in tools)} --command {command}"


def require_installed(env: CommittedEnv | None, output: str | None, ran: bool) -> None:
    """Raise "not run: ..." when the tests did not start because of the environment."""
    output = output or ""
    if env is None or ran or lane_not_collected(output):
        return
    _before, entered, said = output.partition(_ENTERED)
    if not entered:
        raise CommittedEnvError(f"{NOT_RUN}{_shell_failure(output)}")
    if _EXIT in said:
        why = install_failure(env, said.rpartition(_EXIT)[0])
        raise CommittedEnvError(f"{NOT_RUN}{why}")


def install_failure(env: CommittedEnv, output: str) -> str:
    """Why the locked install failed, with the file that it is about."""
    lock = (PurePosixPath(env.folder) / _LANGUAGES[env.language].lock).as_posix()
    if env.language == "go" and "diff current/go.mod" not in output:
        lock = (PurePosixPath(env.folder) / "go.sum").as_posix()
    tail = " ".join(output.split())[-400:]
    if _TOOLS_FAILED in output:
        return f"TFactory's own test tools could not be installed: {tail}"
    if said := _OUTDATED_RE.search(output):
        why = " ".join(output[said.start() :].split())[:400]
        return f"{lock} is out of date, the locked install refuses it: {why}"
    if _UNREACHABLE_RE.search(output):
        return f"the package index could not be reached, {lock} was not checked: {tail}"
    return f"the locked install from {lock} failed: {tail}"


def _shell_failure(output: str) -> str:
    """Why the shell of the committed flake did not start."""
    tail = " ".join(output.split())[-400:]
    if lane_not_collected(output):
        return f"the check of flake.nix and the locks did not run: {tail}"
    if _FLAKE_LOCK_RE.search(output):
        return f"flake.lock is out of date: {tail}"
    if _UNREACHABLE_RE.search(output):
        return f"the Nix cache could not be reached, flake.nix was not checked: {tail}"
    return f"the shell of flake.nix does not start: {tail}"


def _try_install(env: CommittedEnv, project_dir: Path) -> None:
    """Install from the locks once, in a Job with a fresh copy of the commit."""
    from agents import nix_env  # noqa: PLC0415 - nix_env imports this module

    sandbox = nix_env.nix_runner_from_env()
    if sandbox is None:
        raise CommittedEnvError(
            "flake.nix needs a Nix runner and TFACTORY_NIX_RUNNER_IMAGE is not set"
        )
    mount = nix_env._NIX_MOUNT
    # A sibling, as for every lane: the sweep for old copies knows the name.
    scratch = Path(project_dir).parent / f"_nixrun-{uuid.uuid4().hex[:12]}"
    try:
        with tempfile.TemporaryFile() as archive:
            archive.write(_git(project_dir, "archive", env.commit))
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tree:
                tree.extractall(scratch, filter="data")
        (scratch / nix_env._JOB_SCRIPT).write_text(
            "#!/usr/bin/env bash\nset +e\n"
            + nix_env.TEST_USER_PREAMBLE
            + f"echo {_ENTERED}\n(\n{locked_install(env, scratch, mount)}) 2>&1\n"
            + f"echo {_EXIT}$?\n",
            encoding="utf-8",
        )
        command = (
            f"nix develop path:{mount}#default --no-update-lock-file "
            f"--command bash {mount}/{nix_env._JOB_SCRIPT}"
        )
        with nix_env._nix_dispatch_gate():
            res = sandbox.run([command], workdir=str(scratch), timeout=900)
    except (OSError, tarfile.TarError) as exc:
        raise CommittedEnvError(f"the commit cannot be unpacked: {exc}") from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    output = res.stdout or ""
    _before, entered, said = output.partition(_ENTERED)
    if not entered or lane_not_collected(output):
        raise CommittedEnvError(_shell_failure(output))
    if nix_env._parse_exit_marker(said, _EXIT) != 0:
        raise CommittedEnvError(install_failure(env, said.rpartition(_EXIT)[0] or said))


def _check_settings(spec_dir: Path) -> None:
    """Nothing of this run may happen outside the shell of the committed flake."""
    backend = os.environ.get("TFACTORY_VERIFY_BACKEND", "").strip().lower()
    if backend in ("host", "docker"):
        raise CommittedEnvError(
            f"TFACTORY_VERIFY_BACKEND={backend} does not use the app's flake.nix"
        )
    from agents.evaluator_targets import (  # noqa: PLC0415 - avoids a cycle
        _load_tfactory_cfg,
    )

    settings = _load_tfactory_cfg(spec_dir)
    if isinstance(settings, dict) and settings.get("build"):
        raise CommittedEnvError(
            ".tfactory.yml has build steps; they run outside the shell of flake.nix, "
            "so an app with a committed environment cannot use them"
        )


def read_record(spec_dir: Path) -> dict[str, Any] | None:
    """What the last successful check saw: the reports use this, never a later commit."""
    try:
        record = json.loads((Path(spec_dir) / "context" / _RECORD).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def report_block(spec_dir: Path) -> dict[str, Any] | None:
    """What the reports say about the app's environment; None without the switch."""
    record = read_record(spec_dir) if is_committed(spec_dir) else None
    if record is None:
        return None
    image = str(record.get("image") or "")
    return {
        "commit": record.get("commit"),
        "files": record.get("files") or {},
        "image": image,
        "image_digest": image.partition("@")[2] or "no digest",
        "not_locked": record.get("not_locked") or [],
    }


def _check(spec_dir: Path, project_dir: Path) -> None:
    path = spec_dir / "context" / _RECORD
    earlier = read_record(spec_dir)
    path.unlink(missing_ok=True)  # an old success must not outlive a failure
    _check_settings(spec_dir)
    env = verify_files(spec_dir, project_dir)
    image = os.environ.get("TFACTORY_NIX_RUNNER_IMAGE") or ""
    record = {**asdict(env), "image": image}
    if record != earlier:
        _try_install(env, project_dir)
    write_json_atomic(path, record)


def stop(spec_dir: Path, message: str) -> None:
    """End the task: no later stage may test, deploy or triage it."""
    _log.error("committed environment: %s", message)
    write_status_patch(
        spec_dir, PHASE, status="failed", phase=PHASE, planner_error=message[:800]
    )


def halt_if_not_reproducible(spec_dir: Path, project_dir: Path) -> bool:
    """Stop the task when its committed environment is incomplete or out of date.

    It waits for a Job: a stage calls it in a thread.
    """
    if not is_committed(spec_dir):
        return False
    try:
        _check(Path(spec_dir), Path(project_dir))
    except ProvisionError as exc:
        stop(spec_dir, str(exc))
        return True
    if read_status(spec_dir).get("phase") == PHASE:
        write_status_patch(spec_dir, PHASE, planner_error=None)
    return False


def stopped_reason(spec_dir: Path) -> str | None:
    """The message, when the check ended this task."""
    if not is_committed(spec_dir):
        return None
    status = read_status(spec_dir)
    if (status.get("status"), status.get("phase")) != ("failed", PHASE):
        return None
    return str(status.get("planner_error") or "the committed environment was refused")

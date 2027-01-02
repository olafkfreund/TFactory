"""Test an app with the environment that the app committed (Factory#4091).

With ``environment.provisioning.committed: true`` in the contract TFactory writes no
flake and repairs no lock: it checks the committed files, then uses them unchanged.
Without it nothing in this module does anything.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar, cast

from agents.handback.loop import NOT_RUN
from agents.source_suite import commit_tree, exact_git, write_commit
from agents.task_contract import read_task_contract
from agents.workspace_status import read_status, write_status_patch
from core.child_env import git_env
from core.file_utils import write_json_atomic
from tools.runners.kube_sandbox import lane_never_ran, lane_not_collected
from tools.runners.nix_provisioner import DEFAULT_NIXPKGS, ProvisionError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

_log = logging.getLogger(__name__)
P = ParamSpec("P")
R = TypeVar("R")

PHASE = "committed_env"
# TFactory's own places inside the Job, outside the app's files.
APP_ENV = "/tmp/tf_app_env"  # noqa: S108 - a path inside the Job
# What a lane may be told. A second net for callers that did not ask the target.
PLAIN_ENV = frozenset(
    {"PYTHONHASHSEED", "PYTHONPATH", "TFACTORY_TARGET_URL", "APP_URL"}
)
_RECORD = "committed_env.json"
_MAX_LOCK = 64 << 20  # it is read whole; real ones are a few megabytes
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
_READY = "__TF_ENV_READY__"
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


# Folder of a snapshot -> (git checkout, commit) it was made from. In this process only:
# the one that makes a snapshot also runs its lanes and removes it.
_SNAPSHOTS: dict[Path, tuple[Path, str]] = {}


def origin(folder: Path) -> tuple[Path, str | None]:
    """(the git checkout to ask, the commit) for a snapshot, else (folder, None)."""
    return _SNAPSHOTS.get(Path(folder).resolve(), (Path(folder), None))


def _git(repo: Path, *args: str) -> bytes:
    try:
        return subprocess.run(  # noqa: S603 - fixed git argv, paths after the revision
            [*exact_git(repo), *args],
            check=True,
            capture_output=True,
            timeout=60,
            env=git_env(),
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise CommittedEnvError(f"git failed on the commit under test: {exc}") from exc


def _tree(repo: Path, commit: str) -> dict[str, str]:
    """path -> git mode of every file in the commit."""
    try:
        return {path: mode for path, (mode, _) in commit_tree(repo, commit).items()}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise CommittedEnvError(f"git failed on the commit under test: {exc}") from exc


def tracks(folder: Path, name: str) -> bool | None:
    """Whether the commit of a snapshot has ``name``; None when it is no snapshot."""
    repo, commit = origin(folder)
    return None if commit is None else name in _tree(repo, commit)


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
    size = int(_git(repo, "cat-file", "-s", f"{commit}:./{path}"))
    if size > _MAX_LOCK:
        raise CommittedEnvError(f"{path} is too large ({size} bytes)")
    blob = _git(repo, "cat-file", "blob", f"{commit}:./{path}")
    try:
        same = here.stat().st_size == size and here.read_bytes() == blob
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
    checkout = Path(project_dir)
    repo, commit = origin(owner_dir or project_dir)
    commit = commit or _git(repo, "rev-parse", "HEAD").decode().strip()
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
    other = (folder / "npm-shrinkwrap.json").as_posix()
    if language == "javascript" and (
        other in tree or os.path.lexists(checkout / other)
    ):
        raise CommittedEnvError(
            f"both {other} and {names[-1]} can lock the packages, and npm reads only "
            f"the first; keep {names[-1]}"
        )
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


def _is_workspace(lock: Path, folder: str, env: CommittedEnv) -> bool:
    """Whether npm linked ``folder`` as a workspace: a dependency has a path too."""
    try:
        packages = json.loads(lock.read_text("utf-8"))["packages"]
        declared = packages[""].get("workspaces") or []
        if isinstance(declared, dict):
            declared = declared.get("packages") or []
        linked = {p.get("resolved") for p in packages.values() if p.get("link") is True}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    inner = os.path.relpath(folder, env.folder)
    named = False
    for pattern in map(str, declared):
        # shortcut: `*`, `**` and `!`; a pattern with braces or [] is refused.
        glob = PurePosixPath(pattern.removeprefix("!")).as_posix()
        text = re.escape(glob).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
        if re.fullmatch(text.replace(r"\*", "[^/]*"), inner):
            named = not pattern.startswith("!")
    return named and inner in linked


def refuse_credentials(spec_dir: Path, names: Iterable[str]) -> None:
    """A lane that installs the app's packages gets no credentials of a target.

    ``names`` are the variables that would hold them, whatever they are called.
    """
    if (given := sorted(names)) and is_committed(spec_dir):
        raise CommittedEnvError(
            f"{NOT_RUN}this lane needs credentials ({', '.join(given)}), and a lane "
            "that installs packages from the app's locks runs without credentials"
        )


def refuse_target(spec_dir: Path, target: Mapping[str, Any]) -> None:
    """Refuse a target by what .tfactory.yml declares, before anything is started."""
    if not is_committed(spec_dir):
        return
    if target.get("type") == "docker_run":
        raise CommittedEnvError(
            f"{NOT_RUN}a docker_run target does not use the app's flake.nix"
        )
    auth = target.get("auth") or {}
    if auth.get("type") == "ref":  # the only one whose login reaches a lane
        refuse_credentials(spec_dir, [f"test_credentials {auth.get('ref')}"])


def require_inside(spec_dir: Path, checkout: Path, path: Path) -> None:
    """A test of the app itself must be a file of the snapshot."""
    if is_committed(spec_dir) and not (
        path.is_file() and path.resolve().is_relative_to(checkout.resolve())
    ):
        raise CommittedEnvError(f"{NOT_RUN}{path.name} is not in the commit")


def require_folder(
    env: CommittedEnv | None, project_dir: Path, language: str, folder: str
) -> None:
    """Refuse a module of the contract's language that the checked lock is not for."""
    if env is None or env.language != language or folder == env.folder:
        return
    lock = PurePosixPath(env.folder) / _LANGUAGES[language].lock
    if language == "javascript" and _is_workspace(
        Path(project_dir) / lock, folder, env
    ):
        return
    raise CommittedEnvError(
        f"{NOT_RUN}the {language} module in {folder} is outside {env.folder}, "
        f"the folder of {lock}"
    )


def _beside(folder: Path) -> Path:
    """A sibling, so a Job can mount it. The sweep for old copies knows the name."""
    return Path(folder).resolve().parent / f"_nixrun-{uuid.uuid4().hex[:12]}"


def write_snapshot(project_dir: Path, commit: str, folder: Path) -> None:
    """Write the exact files of ``commit`` to ``folder`` and remember their origin."""
    repo, _commit = origin(project_dir)
    try:
        write_commit(repo, commit, folder)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise CommittedEnvError(f"the commit cannot be written: {exc}") from exc
    _SNAPSHOTS[folder.resolve()] = (repo, commit)


def drop_snapshot(folder: Path) -> None:
    _SNAPSHOTS.pop(folder.resolve(), None)
    shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def verified_checkout(
    spec_dir: Path, project_dir: Path, commit: str | None = None
) -> Iterator[Path]:
    """A snapshot of the commit that was checked, for the lanes.

    ``project_dir`` itself when the app has no committed environment.
    """
    if not is_committed(spec_dir):
        yield project_dir
        return
    name = commit or (read_record(spec_dir) or {}).get("commit") or "HEAD"
    sha = _git(project_dir, "rev-parse", "--verify", f"{name}^{{commit}}")
    folder = _beside(project_dir)
    try:
        write_snapshot(project_dir, sha.decode().strip(), folder)
        yield folder
    finally:
        drop_snapshot(folder)


def clear(path: Path) -> None:
    """Make a name of TFactory's free. The commit can have it, also as a link."""
    if path.is_symlink():
        path.unlink()
    else:
        shutil.rmtree(path, ignore_errors=True)


def copy_for_lane(source: Path, folder: Path) -> None:
    """Copy the files of the commit, without what has a name of TFactory's."""
    from agents.nix_env import OWN_NAMES  # noqa: PLC0415 - nix_env imports this module

    def skip(where: str, _names: list[str]) -> set[str]:
        return {".git", *OWN_NAMES} if Path(where) == source else {".git"}

    shutil.copytree(source, folder, symlinks=True, ignore=skip)


def in_own_copy(lane: Callable[P, R]) -> Callable[P, R]:
    """Every run of ``lane`` gets a copy of ``project_dir``, staged tests included.

    So no run sees what an earlier one did to the files. Nothing changes without a
    committed environment, or when the caller brought a copy (``owner_dir``).
    """
    signature = inspect.signature(lane)

    @functools.wraps(lane)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        call = signature.bind(*args, **kwargs)
        given = call.arguments
        if not is_committed(given["spec_dir"]) or given.get("owner_dir"):
            return lane(*args, **kwargs)
        source = Path(given["project_dir"]).resolve()
        folder = _beside(source)

        def moved(path: Path) -> Path:
            inside = Path(path).resolve()
            if not inside.is_relative_to(source):
                return path
            return folder / inside.relative_to(source)

        try:
            try:
                copy_for_lane(source, folder)
            except OSError as exc:
                raise CommittedEnvError(
                    f"{NOT_RUN}no copy for the lane: {exc}"
                ) from exc
            repo, commit = origin(source)
            commit = commit or _git(repo, "rev-parse", "HEAD").decode().strip()
            _SNAPSHOTS[folder] = (repo, commit)
            given["project_dir"] = folder
            for name in ("hint", "test_file"):
                if given.get(name) is not None and Path(given[name]).is_absolute():
                    given[name] = moved(given[name])
            if given.get("generated"):
                given["generated"] = [moved(path) for path in given["generated"]]
            result = lane(*call.args, **call.kwargs)
            return cast("R", _keep_reports(result, folder))
        finally:
            drop_snapshot(folder)

    return run


def _keep_reports(result: Any, folder: Path) -> Any:
    """Move the report files of a result to a folder of this run alone."""
    from agents.nix_env import (  # noqa: PLC0415 - nix_env imports this module
        _new_junit_artifacts_dir,
    )

    place: Path | None = None
    kept: dict[str, Path | None] = {}
    for name in ("junit_xml_path", "coverage_xml_path"):
        path = getattr(result, name, None)
        if path is None or not path.is_relative_to(folder):
            continue
        # The app's code ran there: a link could lead anywhere on this computer.
        kept[name] = None
        if path.is_file() and path.resolve() == path:
            place = place or _new_junit_artifacts_dir()
            kept[name] = Path(shutil.copyfile(path, place / path.name))
    return replace(result, **kept) if kept else result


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
        + f"echo {_READY}\n"
    )


def python_helpers(env: CommittedEnv | None) -> str:
    """The install of TFactory's test tools into a Python app's environment."""
    return _PYTHON_HELPERS if env is not None and env.language == "python" else ""


def for_language(env: CommittedEnv | None, *languages: str) -> CommittedEnv | None:
    """``env`` when its lock is for one of ``languages``; others install as today."""
    return env if env is not None and env.language in languages else None


def find_package(
    env: CommittedEnv, project_dir: Path, folder: str, name: str
) -> str | None:
    """Where npm installs ``name`` for a package in ``folder``, None when it does not."""
    lock = Path(project_dir) / env.folder / "package-lock.json"
    try:
        packages = json.loads(lock.read_text("utf-8")).get("packages") or {}
    except (OSError, ValueError, AttributeError):
        return None
    inner = os.path.relpath(folder, env.folder)
    for place in (f"{inner}/node_modules/{name}", f"node_modules/{name}"):
        if place in packages:
            return PurePosixPath(env.folder, place).as_posix()
    return None


def job_command(env: CommittedEnv | None, command: str, *tools: str) -> str:
    """The lane's ``nix develop``: no lock is written, TFactory's tools are outside."""
    if env is None:
        return command
    command = command.replace("#default ", "#default --no-update-lock-file ", 1)
    if not tools:
        return command
    return f"nix shell {' '.join(f'{DEFAULT_NIXPKGS}#{t}' for t in tools)} --command {command}"


def require_installed(env: CommittedEnv | None, output: str | None, ran: bool) -> None:
    """Raise "not run: ..." unless the job said that the install finished.

    Only then does a missing test result say something about the app.
    """
    output = output or ""
    if env is None or ran or lane_never_ran(output):
        return
    _before, entered, said = output.partition(_ENTERED)
    if _READY in output:
        return
    if not entered:
        raise CommittedEnvError(f"{NOT_RUN}{_shell_failure(output)}")
    if _EXIT in said:
        why = install_failure(env, said.rpartition(_EXIT)[0])
        raise CommittedEnvError(f"{NOT_RUN}{why}")
    tail = " ".join(said.split())[-400:]
    raise CommittedEnvError(f"{NOT_RUN}the locked install did not finish: {tail}")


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


def _try_install(spec_dir: Path, env: CommittedEnv, project_dir: Path) -> None:
    """Install from the locks once, in a Job with a fresh copy of the commit."""
    from agents import nix_env  # noqa: PLC0415 - nix_env imports this module

    sandbox = nix_env.lane_runner(Path(spec_dir))
    if sandbox is None:
        raise CommittedEnvError(
            "flake.nix needs a Nix runner and TFACTORY_NIX_RUNNER_IMAGE is not set"
        )
    mount = nix_env._NIX_MOUNT
    scratch = _beside(project_dir)
    try:
        write_snapshot(project_dir, env.commit, scratch)
        script = nix_env.write_job_script(
            scratch,
            "#!/usr/bin/env bash\nset +e\n"
            + nix_env.TEST_USER_PREAMBLE
            + f"echo {_ENTERED}\n(\n{locked_install(env, scratch, mount)}) 2>&1\n"
            + f"echo {_EXIT}$?\n",
            fresh=True,
        )
        command = (
            f"nix develop path:{mount}#default --no-update-lock-file "
            f"--command bash {mount}/{script}"
        )
        with nix_env._nix_dispatch_gate():
            res = sandbox.run([command], workdir=str(scratch), timeout=900)
    except OSError as exc:
        raise CommittedEnvError(f"the check could not start: {exc}") from exc
    finally:
        drop_snapshot(scratch)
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
        _try_install(spec_dir, env, project_dir)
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

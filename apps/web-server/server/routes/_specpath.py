"""Safe filesystem-path construction from request-supplied identifiers.

Spec and task identifiers arrive from request URLs and are attacker-controlled.
Joining one straight onto a base directory lets a value like ``../../etc``
escape the intended root -- a path-traversal vulnerability (CodeQL
``py/path-injection``). ``safe_spec_dir`` validates the identifier before it ever
reaches the filesystem, so every caller that routes through it is safe by
construction.

The value that actually reaches the filesystem is the result of
``os.path.basename`` -- a normalization CodeQL recognizes as stripping every
directory component, so the taint is cleared at the source and propagates to
callers. We additionally *reject* (rather than silently strip) any input that
isn't already a bare component, so a traversal attempt fails loudly with HTTP
400 instead of being quietly rewritten.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Iterable
from pathlib import Path

from fastapi import HTTPException

# The slug charset shared by every request-supplied id in this app (project_id,
# spec_id, test_id, framework/template name). Kept here rather than re-declared
# per route: it was copy-pasted into seven modules, and each copy carried the
# same hole (#866).
_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def is_safe_slug(value: str) -> bool:
    """True when *value* is a slug that is also a real single path component.

    The charset alone does not guard. ``.`` and ``..`` are both full matches and
    both traverse once interpolated into a path -- ``<root>/..`` is the parent
    of the root -- so they are excluded explicitly. Multi-segment traversal is
    already impossible without ``/``, which the charset omits.

    This is a predicate, not a raiser, because the callers do not share a
    failure mode: most answer HTTP 400 (:func:`safe_slug`), the badge endpoint
    answers a grey "no data" image, and the MCP lookup answers ``None``.
    """
    return value not in (".", "..") and bool(_SLUG_RE.match(value))


def safe_slug(value: str, detail: str) -> str:
    """Return *value* when :func:`is_safe_slug`, else HTTP 400 with *detail*.

    Returns the validated slug rather than ``None`` so callers assign it back
    and the value that reaches the filesystem is the checked one. The custom
    CodeQL pack (``.github/codeql/custom-queries``) registers this function as a
    path-injection barrier, so that assignment is also what clears the taint --
    no ``os.path.basename`` round-trip is needed, the charset already excludes
    every separator.
    """
    if not is_safe_slug(value):
        raise HTTPException(status_code=400, detail=detail)
    return value


def safe_component(name: str) -> str:
    """Return ``name`` if it is a single, literal path component, else raise.

    ``os.path.basename`` strips any directory portion; if the result differs
    from the input (or is empty / ``.`` / ``..``), the input was a traversal
    attempt and is refused with HTTP 400. The returned value is what callers
    must feed to the filesystem -- it is provably a bare component, which clears
    the path-injection taint.
    """
    base = os.path.basename(name)
    if (
        not base
        or base in (".", "..")
        or base != name
        or "\\" in base
        or "\x00" in base
    ):
        raise HTTPException(status_code=400, detail="Invalid spec identifier")
    return base


def safe_join(base: Path, *parts: str, expand_user: bool = False) -> Path:
    """Join request-controlled ``parts`` onto ``base``, staying within ``base``.

    Unlike :func:`safe_component`, each part may legitimately contain separators
    (e.g. a relative file path). The joined path is resolved and confirmed to be
    inside ``base``; anything that escapes (via ``..`` or an absolute component)
    is refused with HTTP 400. Optional home expansion occurs inside this guard.
    Returns the validated absolute path.
    """
    base_real = os.path.realpath(base)
    expanded_parts = []
    for part in parts:
        expanded = part
        if expand_user:
            with contextlib.suppress(RuntimeError):
                expanded = str(Path(part).expanduser())
        expanded_parts.append(expanded)
    joined_real = os.path.realpath(base.joinpath(*expanded_parts))
    if joined_real != base_real and not joined_real.startswith(base_real + os.sep):
        raise HTTPException(status_code=400, detail="Invalid path")
    return Path(joined_real)


def trusted_project_root(path: str, *, must_exist: bool = True) -> Path:
    """Resolve a request-supplied local project root, or raise ``ValueError``.

    Under the local-install trust model an authenticated client may point the
    server at any local directory it can access (like an editor opening a
    folder) -- the *whole path* is user-chosen by design, so containment checks
    do not apply. This helper is the single named choke point for that trust
    decision: it resolves the path and requires an existing directory, and the
    custom CodeQL pack (``.github/codeql/custom-queries``) recognises it as a
    path-injection barrier so deliberately-accepted project roots stop firing
    ``py/path-injection-sanitized`` at every derived filesystem access.

    ``must_exist=False`` is for a new project path being checked for conflicting
    claims before creation. Raises ``ValueError`` (not ``HTTPException``) so
    service-layer callers keep their existing error contracts.
    """
    try:
        root = Path(path).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Project path does not exist: {path}") from exc
    if must_exist and not root.is_dir():
        raise ValueError(f"Project path does not exist: {path}")
    return root


def safe_spec_dir(base: Path, spec_id: str) -> Path:
    """Return ``<base>/.tfactory/specs/<spec_id>``, rejecting path traversal.

    ``spec_id`` is request-controlled; a value containing a path separator or
    ``..`` is refused with HTTP 400 before it can escape the specs root. A
    valid-but-absent id is returned as-is (callers probe ``.exists()``); only a
    malicious component raises.
    """
    return base / ".tfactory" / "specs" / safe_component(spec_id)


def contained_path(
    candidate: object, roots: Iterable[object], what: str, expand_user: bool = False
) -> Path:
    """Return *candidate*, resolved, if it lands inside one of *roots*.

    For a request that supplies a whole PATH while the server owns the permitted
    roots. Resolves first, then tests containment on the resolved form, so ``..``
    and symlinks cannot escape. Raises ``ValueError`` on a miss. ``exists()`` /
    ``is_dir()`` do not satisfy it: they say a path is THERE, not ALLOWED.
    ``expand_user`` expands ``~`` inside the barrier, not before it.
    """
    raw = Path(str(candidate))
    try:
        resolved = (raw.expanduser() if expand_user else raw).resolve()
    except RuntimeError as e:  # unknown ~user, symlink loop: fail closed
        raise ValueError(f"path is outside the {what}") from e
    for root in roots:
        try:
            root_resolved = Path(str(root)).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    raise ValueError(f"path is outside the {what}")


def within_roots(
    candidate: object, roots: Iterable[object], what: str, expand_user: bool = False
) -> Path:
    """:func:`contained_path`, but HTTP 403 (no path echoed) instead of ValueError."""
    try:
        return contained_path(candidate, roots, what, expand_user)
    except ValueError:
        raise HTTPException(
            status_code=403, detail=f"Access denied: path is outside the {what}"
        ) from None


def browse_roots() -> list[Path]:
    """``$HOME`` + ``APP_FILE_BROWSE_ROOTS`` (os.pathsep list).

    Registered projects are deliberately NOT roots: ``POST /projects`` accepts any
    directory, so registering ``/`` would widen the browse set to the whole disk.
    """
    roots: list[Path] = []
    with contextlib.suppress(OSError, RuntimeError):
        roots.append(Path.home().resolve())
    for raw_extra in os.environ.get("APP_FILE_BROWSE_ROOTS", "").split(os.pathsep):
        extra = raw_extra.strip()
        if extra:
            # A typo in the env var must not stop the server starting.
            with contextlib.suppress(OSError):
                roots.append(Path(extra).resolve())
    return roots


def project_roots() -> list[str]:
    """``APP_PROJECT_ROOTS`` (comma list); empty means no allowlist. Entries stay
    unresolved so an unresolvable value fails closed in :func:`contained_path`."""
    return [
        e.strip()
        for e in os.environ.get("APP_PROJECT_ROOTS", "").split(",")
        if e.strip()
    ]


def allowed_project_path(path: str) -> str:
    """The canonical *path* when ``APP_PROJECT_ROOTS`` is set and it lies inside;
    HTTP 403 when outside; *path* unchanged when unset.

    Callers must register the returned path, not the one they passed in.
    """
    roots = project_roots()
    if not roots:
        return path
    return str(within_roots(path, roots, "allowed project roots", expand_user=True))


# Allow-list for request-supplied values (branches, tags, versions, dates) that
# flow into a git/gh subprocess argv as a positional. Rejecting option-like
# (leading ``-``) and out-of-charset values stops a request-controlled value from
# being interpreted as a CLI option or otherwise injected (py/command-line-injection).
_GIT_REF_RE = re.compile(r"[\w./@+-]+")
_GIT_DATE_RE = re.compile(r"[\w.:+/\s-]+")


def _require_safe_git_ref(value: str, label: str = "git ref") -> str:
    """Validate a request-supplied git ref/branch/tag/version against an
    allow-list before it becomes a subprocess argv element. Raises HTTP 400 on
    a leading-dash (option-like) or out-of-charset value.
    """
    if (
        not isinstance(value, str)
        or value.startswith("-")
        or not _GIT_REF_RE.fullmatch(value)
    ):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return value


def _require_safe_git_date(value: str, label: str) -> str:
    """Validate a request-supplied git date string against an allow-list."""
    if (
        not isinstance(value, str)
        or value.startswith("-")
        or not _GIT_DATE_RE.fullmatch(value)
    ):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return value

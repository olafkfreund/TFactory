"""A lost connection to the git server is tried again, a refusal is not (#2062)."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.source_identity import normalize_remote
from agents.tools_pkg.tools import task_control
from tools import git_retry, git_writer
from tools.git_retry import retry_network
from tools.git_writer import GitWriteRequest, write_tests_to_branch


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr(
        git_retry, "time", SimpleNamespace(sleep=seen.append, monotonic=time.monotonic)
    )
    return seen


def _answers(*results):
    left = [SimpleNamespace(returncode=c, stderr=e) for c, e in results]
    return lambda: left.pop(0)


_HOST = "https://github.com/o/r/': "


@pytest.mark.parametrize(
    "said",
    [
        f"fatal: unable to access '{_HOST}Could not resolve host: github.com",
        f"fatal: unable to access '{_HOST}Failed to connect to github.com port 443 "
        "after 130 ms: Couldn't connect to server",
        f"fatal: unable to access '{_HOST}Recv failure: Connection reset by peer",
        f"fatal: unable to access '{_HOST}The requested URL returned error: 503",
        "client_loop: send disconnect: Broken pipe",
        "ssh: connect to host github.com port 22: Connection timed out",
        "error: RPC failed; curl 56 GnuTLS recv error (-110)\nfatal: early EOF",
    ],
)
def test_a_network_failure_is_tried_again(waits, said):
    assert retry_network(_answers((128, said), (128, said), (0, ""))).returncode == 0
    assert waits == [2, 5]


@pytest.mark.parametrize(
    "said",
    [
        f"fatal: unable to access '{_HOST}The requested URL returned error: 403",
        "remote: Repository not found.\nfatal: repository 'x' not found",
        "fatal: couldn't find remote ref aifactory/1",
        "fatal: could not read Username for 'https://github.com': No such device",
        " ! [rejected] HEAD -> b (fetch first)\nerror: failed to push some refs",
        None,
    ],
)
def test_a_refusal_is_reported_at_once(waits, said):
    result = retry_network(_answers((128, said)))  # a second call would fail
    assert (result.returncode, result.stderr, waits) == (128, said, [])


def test_it_gives_up_after_three_tries(waits):
    down = (128, "fatal: Connection refused")
    left = [down] * 4
    result = retry_network(
        lambda: SimpleNamespace(returncode=128, stderr=left.pop()[1])
    )
    assert result.returncode == 128
    assert len(left) == 1


def test_no_new_try_after_a_slow_one(monkeypatch, waits):
    clock = iter([0, 110])  # ssh gives up after about two minutes
    monkeypatch.setattr(git_retry.time, "monotonic", lambda: next(clock))
    result = retry_network(_answers((255, "ssh: connect: Connection timed out")))
    assert (result.returncode, waits) == (255, [])


def test_the_push_target_is_checked_before_every_try(monkeypatch, waits):
    checked: list[str] = []
    monkeypatch.setattr(
        git_writer, "check_push_target", lambda *a: checked.append(a[1])
    )
    request = GitWriteRequest(
        repo_dir=Path("/r"), branch="b", files=(), commit_msg="m", expected_origin="o"
    )
    down = SimpleNamespace(returncode=128, stdout="", stderr="Connection refused")
    retry_network(
        lambda: git_writer._run_remote(
            ("git", "-C", "/r", "push"), request, lambda *_a, **_k: down
        )
    )
    assert checked == ["o"] * 3


def _git(*args, cwd=None, **env):
    return subprocess.run(
        ["git", *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull, **env},
    )


@pytest.fixture
def flaky_server(tmp_path):
    """A real git server over HTTP that answers 503 while ``refuse[0]`` is above 0."""
    bare = tmp_path / "srv" / "r.git"
    work = tmp_path / "work"
    assert _git("init", "-q", "--bare", "-b", "main", bare).returncode == 0
    _git("-C", bare, "config", "http.receivepack", "true")
    _git("init", "-q", "-b", "main", work)
    (work / "app.py").write_text("app = 1\n")
    _git("add", "app.py", cwd=work)
    who = ("-c", "user.name=t", "-c", "user.email=t@example.test")
    assert _git(*who, "commit", "-qm", "app", cwd=work).returncode == 0
    assert _git("push", "-q", bare, "main", cwd=work).returncode == 0
    refuse = [0, ""]  # how many requests, and what their address must contain

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if refuse[0] > 0 and refuse[1] in self.path:
                refuse[0] -= 1
                self.send_error(503)
                return
            path, _, query = self.path.partition("?")
            out = subprocess.run(
                ["git", "http-backend"],
                input=body,
                capture_output=True,
                check=False,
                env={
                    **os.environ,
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_PROJECT_ROOT": str(bare.parent),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": path,
                    "QUERY_STRING": query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)),
                    "REMOTE_ADDR": "127.0.0.1",
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                },
            ).stdout
            head, _, data = out.partition(b"\r\n\r\n")
            self.send_response(200)
            for line in head.decode().splitlines():
                name, _, value = line.partition(": ")
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _serve  # noqa: N815 - the names http.server calls

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/r.git"
    clone = tmp_path / "clone"
    assert _git("clone", "-q", url, clone).returncode == 0
    yield SimpleNamespace(clone=clone, bare=bare, url=url, refuse=refuse)
    server.shutdown()
    server.server_close()


def test_the_build_is_fetched_from_a_server_that_was_down(flaky_server, tmp_path):
    flaky_server.refuse[0] = 2
    warning, name = task_control._default_branch(flaky_server.clone)
    assert (warning, name) == (None, "main")
    flaky_server.refuse[0] = 2
    warning, sha = task_control._add_spec_worktree(
        flaky_server.clone, tmp_path / "spec" / ".worktree", "main", "spec1"
    )
    assert warning is None and len(sha) == 40
    assert (tmp_path / "spec" / ".worktree" / "app.py").is_file()


def test_the_tests_are_pushed_to_a_server_that_was_down(flaky_server, monkeypatch):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.test")
    flaky_server.refuse[:] = [2, "service=git-receive-pack"]  # only the push
    request = GitWriteRequest(
        repo_dir=flaky_server.clone,
        branch="main",
        files=(("tests/test_a.py", "def test_a(): pass\n"),),
        commit_msg="add a test",
        expected_origin=normalize_remote(flaky_server.url),
    )
    result = write_tests_to_branch(request, dry_run=False, push=True)
    assert result.ok, result.error
    assert flaky_server.refuse[0] == 0
    tree = _git("-C", flaky_server.bare, "ls-tree", "-r", "--name-only", "main").stdout
    assert "tests/test_a.py" in tree.split()


def test_a_server_that_stays_down_fails_with_its_message(flaky_server, tmp_path):
    flaky_server.refuse[0] = 99
    warning, sha = task_control._add_spec_worktree(
        flaky_server.clone, tmp_path / "spec" / ".worktree", "main", "spec1"
    )
    assert "503" in warning and sha == ""
    assert flaky_server.refuse[0] == 96  # three tries

import json
import logging
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from src.tools import git as git_module
from src.tools.git import GitAlmaLinux, GitRepository

# git.py imports the retry module as tools.retry or autopatch.tools.retry
# depending on the path; patch the copy it actually uses.
retry = sys.modules[git_module.gitea_session.__module__]

SSH_TIMEOUT = (
    "ssh: connect to host git.almalinux.org port 22: Connection timed out\n"
    "fatal: Could not read from remote repository.\n\n"
    "Please make sure you have the correct access rights\n"
    "and the repository exists."
)
REPO_NOT_FOUND = (
    "Gitea: Cannot find repository: rpms/nope\n"
    "fatal: Could not read from remote repository.\n\n"
    "Please make sure you have the correct access rights\n"
    "and the repository exists."
)


def _our_warnings(caplog):
    """Retry warnings of the tool's logger (urllib3 logs some of its own)."""
    return [
        r for r in caplog.records
        if r.levelno == logging.WARNING and r.name == retry.logger.name
    ]


def _proc(returncode, stderr=""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout="", stderr=stderr,
    )


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    """Keep the exponential backoff out of the test run time."""
    monkeypatch.setattr(retry, "GITEA_BACKOFF_SEC", 0)
    sleeps = []
    monkeypatch.setattr(retry.time, "sleep", sleeps.append)
    return sleeps


class _Server:
    """Local HTTP server answering requests from a script.

    Each script entry is (status, body) or ("sleep", seconds, status, body);
    the last entry is repeated once the script runs out.
    """

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                server.requests.append((self.command, self.path))
                index = min(len(server.requests), len(server.script)) - 1
                entry = server.script[index]
                if entry[0] == "sleep":
                    # Not time.sleep: the tests stub it out to skip backoff.
                    threading.Event().wait(entry[1])
                    entry = entry[2:]
                status, body = entry
                data = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestGiteaSession:

    @pytest.mark.parametrize("status", [429, 502, 503, 504])
    def test_get_retries_transient_status(self, status, caplog):
        with _Server([(status, {}), (status, {}), (200, {"ok": 1})]) as srv:
            with retry.gitea_session() as session:
                resp = session.get(srv.url + "/x", timeout=retry.GITEA_TIMEOUT)
        assert resp.status_code == 200
        assert len(srv.requests) == 3
        warnings = _our_warnings(caplog)
        assert len(warnings) == 2
        assert f"HTTP {status}" in warnings[0].getMessage()
        assert "retry 1 of 3" in warnings[0].getMessage()

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
    def test_get_does_not_retry_permanent_status(self, status):
        with _Server([(status, {}), (200, {})]) as srv:
            with retry.gitea_session() as session:
                resp = session.get(srv.url + "/x", timeout=retry.GITEA_TIMEOUT)
        assert resp.status_code == status
        assert len(srv.requests) == 1

    def test_get_returns_last_response_when_retries_run_out(self):
        with _Server([(503, {})]) as srv:
            with retry.gitea_session() as session:
                resp = session.get(srv.url + "/x", timeout=retry.GITEA_TIMEOUT)
        assert resp.status_code == 503
        assert len(srv.requests) == retry.GITEA_RETRIES + 1

    def test_get_retries_read_timeout(self, caplog):
        script = [("sleep", 1.5, 200, {"slow": 1}), (200, {"ok": 1})]
        with _Server(script) as srv:
            with retry.gitea_session() as session:
                resp = session.get(srv.url + "/x", timeout=(1, 0.5))
        assert resp.json() == {"ok": 1}
        assert len(srv.requests) == 2
        [warning] = _our_warnings(caplog)
        assert "Read timed out" in warning.getMessage()
        assert warning.getMessage().startswith("GET http://127.0.0.1/x failed")

    def test_get_gives_up_on_persistent_read_timeout(self):
        with _Server([("sleep", 1.5, 200, {})]) as srv:
            with retry.gitea_session() as session:
                with pytest.raises(requests.ConnectionError):
                    session.get(srv.url + "/x", timeout=(1, 0.3))
        assert len(srv.requests) == retry.GITEA_RETRIES + 1

    def test_connection_refused_is_retried(self, caplog):
        with _Server([(200, {})]) as srv:
            url = srv.url
        # The server is closed now: every connection is refused.
        with retry.gitea_session() as session:
            with pytest.raises(requests.ConnectionError):
                session.get(url + "/x", timeout=retry.GITEA_TIMEOUT)
        warnings = _our_warnings(caplog)
        assert len(warnings) == retry.GITEA_RETRIES

    def test_backoff_is_exponential_from_the_first_retry(self, monkeypatch):
        monkeypatch.setattr(retry, "GITEA_BACKOFF_SEC", 2)
        r = retry.gitea_session().get_adapter("https://x").max_retries
        delays = []
        for _ in range(retry.GITEA_RETRIES):
            r = r.increment(method="GET", url="/x", error=ConnectionError())
            delays.append(r.get_backoff_time())
        assert delays == [2, 4, 8]

    @pytest.mark.parametrize("status", [429, 502, 503])
    def test_post_retries_status_that_was_not_processed(self, status):
        with _Server([(status, {}), (201, {"html_url": "u"})]) as srv:
            with retry.gitea_session(post=True) as session:
                resp = session.post(srv.url + "/p", json={}, timeout=retry.GITEA_TIMEOUT)
        assert resp.status_code == 201
        assert [m for m, _ in srv.requests] == ["POST", "POST"]

    @pytest.mark.parametrize("status", [504, 409, 422, 500])
    def test_post_does_not_retry_status_that_may_be_processed(self, status):
        with _Server([(status, {}), (201, {})]) as srv:
            with retry.gitea_session(post=True) as session:
                resp = session.post(srv.url + "/p", json={}, timeout=retry.GITEA_TIMEOUT)
        assert resp.status_code == status
        assert len(srv.requests) == 1

    def test_post_does_not_retry_read_timeout(self):
        with _Server([("sleep", 1.5, 201, {}), (201, {})]) as srv:
            with retry.gitea_session(post=True) as session:
                with pytest.raises(requests.Timeout):
                    session.post(srv.url + "/p", json={}, timeout=(1, 0.5))
        assert len(srv.requests) == 1

    def test_default_session_does_not_retry_post(self):
        with _Server([(503, {}), (201, {})]) as srv:
            with retry.gitea_session() as session:
                resp = session.post(srv.url + "/p", json={}, timeout=retry.GITEA_TIMEOUT)
        assert resp.status_code == 503
        assert len(srv.requests) == 1


class TestIterateOverPages:

    def test_page_is_retried_after_timeout_and_503(self, monkeypatch):
        script = [
            ("sleep", 1.5, 200, [{"name": "slow"}]),  # page 1, times out
            (503, {}),                                  # page 1 again
            (200, [{"name": "a"}, {"name": "b"}]),      # page 1
            (200, []),                                  # page 2: end
        ]
        monkeypatch.setattr(git_module, "GITEA_TIMEOUT", (1, 0.5))
        with _Server(script) as srv:
            result = GitAlmaLinux._iterate_over_pages(srv.url + "/repos")
        assert result == [{"name": "a"}, {"name": "b"}]
        assert [p for _, p in srv.requests] == [
            "/repos?page=1&limit=30",
            "/repos?page=1&limit=30",
            "/repos?page=1&limit=30",
            "/repos?page=2&limit=30",
        ]

    def test_404_fails_at_once(self):
        with _Server([(404, {"message": "not found"})]) as srv:
            with pytest.raises(requests.HTTPError):
                GitAlmaLinux._iterate_over_pages(srv.url + "/repos")
        assert len(srv.requests) == 1


class TestTransientGitError:

    @pytest.mark.parametrize("stderr", [
        SSH_TIMEOUT,
        "kex_exchange_identification: read: Connection reset by peer",
        "Connection closed by 1.2.3.4 port 22\nfatal: Could not read from remote repository.",
        "ssh: Could not resolve hostname git.almalinux.org: Temporary failure in name resolution",
        "error: RPC failed; curl 56 GnuTLS recv error (-9)\nfatal: early EOF",
        "fetch-pack: unexpected disconnect while reading sideband packet",
        "fatal: the remote end hung up unexpectedly",
        "fatal: unable to access 'https://git.almalinux.org/rpms/x.git/': "
        "The requested URL returned error: 502",
    ])
    def test_network_errors(self, stderr):
        assert retry.transient_git_error(stderr)

    @pytest.mark.parametrize("stderr", [
        REPO_NOT_FOUND,
        "git@git.almalinux.org: Permission denied (publickey).\n"
        "fatal: Could not read from remote repository.",
        " ! [rejected]        a10 -> a10 (non-fast-forward)\n"
        "error: failed to push some refs",
        " ! [rejected]        changed/a10/x-1 -> changed/a10/x-1 (already exists)",
        "CONFLICT (content): Merge conflict in x.spec",
        "fatal: unable to access 'https://git.almalinux.org/rpms/x.git/': "
        "The requested URL returned error: 404",
        "",
    ])
    def test_permanent_errors(self, stderr):
        assert retry.transient_git_error(stderr) == ""


class TestRetryGitCommand:

    def test_retries_network_error_then_succeeds(self, no_backoff, caplog):
        results = [_proc(128, SSH_TIMEOUT), _proc(128, SSH_TIMEOUT), _proc(0)]
        before = []
        result = retry.retry_git_command(
            lambda: results.pop(0), "git clone x",
            before_retry=lambda: before.append(1),
        )
        assert result.returncode == 0
        assert before == [1, 1]
        assert no_backoff == [5, 10]
        assert "git clone x failed with a network error (attempt 1 of 4)" in caplog.text
        assert "Connection timed out" in caplog.text

    def test_permanent_error_is_returned_at_once(self, no_backoff):
        calls = []

        def run():
            calls.append(1)
            return _proc(128, REPO_NOT_FOUND)

        result = retry.retry_git_command(run, "git clone x")
        assert result.returncode == 128
        assert len(calls) == 1
        assert no_backoff == []

    def test_gives_up_after_all_attempts(self, no_backoff):
        calls = []

        def run():
            calls.append(1)
            return _proc(128, SSH_TIMEOUT)

        result = retry.retry_git_command(run, "git clone x")
        assert result.returncode == 128
        assert len(calls) == retry.GIT_ATTEMPTS
        assert no_backoff == [5, 10, 20]

    def test_raised_network_error_is_retried(self):
        outcomes = [RuntimeError(f"Command failed: git pull\n{SSH_TIMEOUT}"), _proc(0)]

        def run():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        assert retry.retry_git_command(run, "git pull").returncode == 0

    def test_raised_permanent_error_is_reraised_at_once(self):
        calls = []

        def run():
            calls.append(1)
            raise RuntimeError("Command failed: git push origin a10\n ! [rejected] (non-fast-forward)")

        with pytest.raises(RuntimeError, match="non-fast-forward"):
            retry.retry_git_command(run, "git push")
        assert len(calls) == 1

    def test_raised_network_error_is_reraised_after_all_attempts(self):
        calls = []

        def run():
            calls.append(1)
            raise RuntimeError(f"Command failed: git push\n{SSH_TIMEOUT}")

        with pytest.raises(RuntimeError, match="Connection timed out"):
            retry.retry_git_command(run, "git push")
        assert len(calls) == retry.GIT_ATTEMPTS

    def test_none_result_is_not_retried(self):
        calls = []

        def run():
            calls.append(1)

        assert retry.retry_git_command(run, "git clone x") is None
        assert len(calls) == 1


class TestGitRepositoryRetries:

    def test_clone_removes_partial_clone_before_retry(self, mocker, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        seen_partial = []

        def fake_run(command, **kwargs):
            if (tmp_path / "pkg").exists():
                seen_partial.append(True)
            if not fake_run.failed:
                fake_run.failed = True
                (tmp_path / "pkg" / ".git").mkdir(parents=True)
                raise RuntimeError(f"Command failed: {' '.join(command)}\nfatal: early EOF")
            (tmp_path / "pkg").mkdir()
            return _proc(0)

        fake_run.failed = False
        run = mocker.patch.object(git_module, "run_command", side_effect=fake_run)

        GitRepository("git@git.almalinux.org:rpms/pkg.git")

        assert run.call_count == 2
        assert seen_partial == []

    def test_pull_and_push_retry_network_errors(self, mocker, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pkg").mkdir()
        outcomes = {}

        def fake_run(command, **kwargs):
            key = " ".join(command)
            if key not in outcomes:
                outcomes[key] = 1
                raise RuntimeError(f"Command failed: {key}\n{SSH_TIMEOUT}")
            outcomes[key] += 1
            return _proc(0)

        mocker.patch.object(git_module, "run_command", side_effect=fake_run)
        repo = GitRepository("git@git.almalinux.org:rpms/pkg.git", clone=False)

        repo.pull()
        repo.push("a10")

        assert outcomes == {
            "git pull": 2,
            "git push origin a10": 2,
            "git push --tags": 2,
        }

    def test_local_commands_are_not_retried(self, mocker, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pkg").mkdir()
        run = mocker.patch.object(
            git_module, "run_command",
            side_effect=RuntimeError(f"Command failed: git tag x\n{SSH_TIMEOUT}"),
        )
        repo = GitRepository("git@git.almalinux.org:rpms/pkg.git", clone=False)

        with pytest.raises(RuntimeError):
            repo.create_tag("x")
        assert run.call_count == 1

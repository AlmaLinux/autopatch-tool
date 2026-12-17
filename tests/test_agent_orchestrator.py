"""Tests for the host-side agent orchestrator pipeline."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
from freezegun import freeze_time

from src.agent_orchestrator import (
    AUTO_DEPRECATE_ENV,
    DEFAULT_DEPRECATE_MIN_CONFIDENCE,
    DEPRECATE_MIN_CONFIDENCE_ENV,
    OAUTH_TOKEN_ENV,
    _add_token_env,
    _auto_deprecate,
    _auto_deprecate_blocker,
    _checkout_branches,
    _checkout_reference_branch,
    _clone_repos,
    _commit_and_push,
    _create_pull_request,
    _ensure_remote_branch,
    _format_pr_body,
    _local_branch_sha,
    _normalize_analysis,
    _rename_config_branch,
    _run_container,
    _write_log,
    _send_auth_slack,
    _send_deprecate_slack,
    _send_slack,
    auto_deprecate_enabled,
    check_auth,
    deprecate_min_confidence,
    is_auth_failure,
    oauth_token,
    parse_confidence,
    run_pipeline,
    token_file_path,
)
from src.tools.branch import (
    resolve_config_branch,
    resolve_upstream_branch,
    strip_beta,
    get_sibling_branches,
    is_config_branch,
)


def _ok(**kwargs):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="", **kwargs)


def _fail(**kwargs):
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="error", **kwargs)


class TestCloneRepos:

    def test_clones_both_repos(self, mocker, tmp_path):
        mock_run = mocker.patch("src.agent_orchestrator.run_command", return_value=_ok())

        result = _clone_repos(str(tmp_path), "httpd")

        assert result is True
        assert mock_run.call_count == 2
        calls = [c[0][0] for c in mock_run.call_args_list]
        assert any("autopatch/httpd" in " ".join(c) for c in calls)
        assert any("rpms/httpd" in " ".join(c) for c in calls)

    def test_returns_false_on_failure(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.run_command", return_value=_fail())

        result = _clone_repos(str(tmp_path), "httpd")
        assert result is False

    def test_uses_ssh_urls(self, mocker, tmp_path):
        mock_run = mocker.patch("src.agent_orchestrator.run_command", return_value=_ok())

        _clone_repos(str(tmp_path), "httpd")

        for c in mock_run.call_args_list:
            cmd = c[0][0]
            url = cmd[2]  # git clone <url> <dest>
            assert url.startswith("git@"), f"Expected SSH URL, got: {url}"


class TestResolveConfigBranch:

    def test_c9_becomes_a9(self):
        assert resolve_config_branch("c9") == "a9"

    def test_c9_beta_becomes_a9_beta(self):
        assert resolve_config_branch("c9-beta") == "a9-beta"

    def test_c10s_becomes_a10s(self):
        assert resolve_config_branch("c10s") == "a10s"

    def test_c8_becomes_a8(self):
        assert resolve_config_branch("c8") == "a8"

    def test_target_branch_override(self):
        assert resolve_config_branch("c9", target_branch="custom") == "custom"

    def test_strip_beta(self):
        assert strip_beta("a9-beta") == "a9"

    def test_strip_beta_noop(self):
        assert strip_beta("a9") == "a9"


class TestResolveUpstreamBranch:

    def test_a9_becomes_c9(self):
        assert resolve_upstream_branch("a9") == "c9"

    def test_a9_beta_becomes_c9_beta(self):
        assert resolve_upstream_branch("a9-beta") == "c9-beta"

    def test_a10s_becomes_c10s(self):
        assert resolve_upstream_branch("a10s") == "c10s"

    def test_a8_becomes_c8(self):
        assert resolve_upstream_branch("a8") == "c8"

    def test_stream_branch_maps_to_upstream(self):
        assert resolve_upstream_branch("a9-stream-nodejs-18") == "c9-stream-nodejs-18"

    def test_roundtrip_with_resolve_config_branch(self):
        for upstream in ("c8", "c9", "c10s", "c9-beta", "c10-beta",
                         "c9-stream-nodejs-18"):
            assert resolve_upstream_branch(resolve_config_branch(upstream)) == upstream


class TestGetSiblingBranches:

    def test_a10_returns_stream_and_beta(self):
        assert get_sibling_branches("a10") == ["a10s", "a10-beta"]

    def test_a10_beta_returns_stream_and_stable(self):
        assert get_sibling_branches("a10-beta") == ["a10s", "a10"]

    def test_a10s_returns_stable_and_beta(self):
        assert get_sibling_branches("a10s") == ["a10", "a10-beta"]

    def test_a9_returns_stream_and_beta(self):
        assert get_sibling_branches("a9") == ["a9s", "a9-beta"]

    def test_a9_beta_returns_stream_and_stable(self):
        assert get_sibling_branches("a9-beta") == ["a9s", "a9"]

    def test_a8_returns_stream_and_beta(self):
        assert get_sibling_branches("a8") == ["a8s", "a8-beta"]


class TestIsConfigBranch:

    @pytest.mark.parametrize("branch", [
        "a8", "a9", "a9s", "a9-beta", "a9s-beta", "a10", "a10s", "a10-beta",
        # modular / stream branches
        "a9-stream", "a9-stream-nodejs-18", "a8s-stream-virt-rhel",
        "a9-stream-php-8.1",
    ])
    def test_accepts_config_branches(self, branch):
        assert is_config_branch(branch) is True

    @pytest.mark.parametrize("branch", [
        "c9",                            # upstream import branch
        "c9-beta",
        "c9-stream-nodejs-18",           # upstream module branch
        "agent-fix/a9-beta-20260601",    # agent working branch
        "feature/manual",
        "main",
        "a",                             # no version number
        "abc",
        "a9-streaming",                  # not a real -stream branch
        "a9-stream-",                    # trailing separator
        "",
        "9",
    ])
    def test_rejects_non_config_branches(self, branch):
        assert is_config_branch(branch) is False

    def test_unrecognized_returns_empty(self):
        assert get_sibling_branches("custom-branch") == []

    def test_module_stream_branches_ignored(self):
        assert get_sibling_branches("a9-stream-nodejs-20") == []
        assert get_sibling_branches("a8-stream-ruby-3.1") == []
        assert get_sibling_branches("a9-stream-php-8.2") == []


class TestCheckoutReferenceBranch:

    def test_returns_first_available_sibling(self, mocker, tmp_path):
        branch_list = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="  remotes/origin/a10s\n  remotes/origin/a10-beta\n", stderr="",
        )
        mock_run = mocker.patch(
            "src.agent_orchestrator.run_command",
            side_effect=lambda cmd, **kw: branch_list
            if "branch" in cmd
            else _ok(),
        )

        result = _checkout_reference_branch(str(tmp_path), "httpd", "a10")
        assert result == "a10s"
        worktree_calls = [
            c for c in mock_run.call_args_list
            if "worktree" in c[0][0]
        ]
        assert len(worktree_calls) == 1
        assert "a10s" in worktree_calls[0][0][0]

    def test_falls_back_to_second_sibling(self, mocker, tmp_path):
        """If a10s doesn't exist, fall back to a10-beta."""
        branch_list = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="  remotes/origin/a10-beta\n", stderr="",
        )
        mocker.patch(
            "src.agent_orchestrator.run_command",
            side_effect=lambda cmd, **kw: branch_list
            if "branch" in cmd
            else _ok(),
        )

        result = _checkout_reference_branch(str(tmp_path), "httpd", "a10")
        assert result == "a10-beta"

    def test_a10_beta_can_use_a10_as_reference(self, mocker, tmp_path):
        """When running for a10-beta and a10s is absent, use a10."""
        branch_list = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="  remotes/origin/a10\n", stderr="",
        )
        mocker.patch(
            "src.agent_orchestrator.run_command",
            side_effect=lambda cmd, **kw: branch_list
            if "branch" in cmd
            else _ok(),
        )

        result = _checkout_reference_branch(str(tmp_path), "httpd", "a10-beta")
        assert result == "a10"

    def test_a10s_can_use_a10_as_reference(self, mocker, tmp_path):
        branch_list = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="  remotes/origin/a10\n  remotes/origin/a10-beta\n", stderr="",
        )
        mocker.patch(
            "src.agent_orchestrator.run_command",
            side_effect=lambda cmd, **kw: branch_list
            if "branch" in cmd
            else _ok(),
        )

        result = _checkout_reference_branch(str(tmp_path), "httpd", "a10s")
        assert result == "a10"

    def test_returns_none_when_no_siblings_exist(self, mocker, tmp_path):
        branch_list = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="  remotes/origin/a10\n", stderr="",
        )
        mocker.patch(
            "src.agent_orchestrator.run_command",
            return_value=branch_list,
        )
        result = _checkout_reference_branch(str(tmp_path), "httpd", "a10")
        assert result is None

    def test_returns_none_for_unrecognized_branch(self, mocker, tmp_path):
        result = _checkout_reference_branch(str(tmp_path), "httpd", "custom")
        assert result is None

    def test_returns_none_when_worktree_fails(self, mocker, tmp_path):
        branch_list = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="  remotes/origin/a10s\n", stderr="",
        )

        def side_effect(cmd, **kw):
            if "branch" in cmd:
                return branch_list
            if "worktree" in cmd:
                return _fail()
            return _ok()

        mocker.patch("src.agent_orchestrator.run_command", side_effect=side_effect)
        result = _checkout_reference_branch(str(tmp_path), "httpd", "a10")
        assert result is None


class TestCheckoutBranches:

    def test_checks_out_both_branches(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.run_command", return_value=_ok())

        result = _checkout_branches(str(tmp_path), "httpd", "c9", "a9")
        assert result == "a9"

    def test_falls_back_without_beta(self, mocker, tmp_path):
        call_count = [0]

        def side_effect(cmd, **kwargs):
            call_count[0] += 1
            if cmd[1] == "checkout" and "a9-beta" in cmd:
                return _fail()
            return _ok()

        mocker.patch("src.agent_orchestrator.run_command", side_effect=side_effect)

        result = _checkout_branches(str(tmp_path), "httpd", "c9-beta", "a9-beta")
        assert result == "a9"

    def test_returns_none_when_no_branch_exists(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.run_command", return_value=_fail())

        result = _checkout_branches(str(tmp_path), "httpd", "c9", "a9")
        assert result is None

    def test_returns_none_when_rpms_branch_missing(self, mocker, tmp_path):
        call_count = [0]

        def side_effect(cmd, **kwargs):
            if "rpms" in kwargs.get("cwd", ""):
                return _fail()
            return _ok()

        mocker.patch("src.agent_orchestrator.run_command", side_effect=side_effect)

        result = _checkout_branches(str(tmp_path), "httpd", "c9", "a9")
        assert result is None


TOKEN = "sk-ant-oat01-test-token"


@pytest.fixture
def no_token(monkeypatch, tmp_path):
    """Neither env var nor token file — the auth-volume fallback."""
    monkeypatch.delenv(OAUTH_TOKEN_ENV, raising=False)
    monkeypatch.setenv("AGENT_TOKEN_FILE", str(tmp_path / "absent.env"))


@pytest.fixture
def token_in_env(monkeypatch, tmp_path):
    monkeypatch.setenv(OAUTH_TOKEN_ENV, TOKEN)
    monkeypatch.setenv("AGENT_TOKEN_FILE", str(tmp_path / "absent.env"))


class TestOAuthToken:

    def test_env_var_wins(self, monkeypatch, tmp_path):
        env_file = tmp_path / "token.env"
        env_file.write_text(f"{OAUTH_TOKEN_ENV}=from-file\n")
        monkeypatch.setenv("AGENT_TOKEN_FILE", str(env_file))
        monkeypatch.setenv(OAUTH_TOKEN_ENV, TOKEN)

        assert oauth_token() == TOKEN

    def test_falls_back_to_the_file(self, monkeypatch, tmp_path):
        """Needed for hand-started runs, which get no systemd environment."""
        env_file = tmp_path / "token.env"
        env_file.write_text(
            "# generated by ansible\n"
            "SOMETHING_ELSE=ignored\n"
            f'{OAUTH_TOKEN_ENV}="{TOKEN}"\n'
        )
        monkeypatch.setenv("AGENT_TOKEN_FILE", str(env_file))
        monkeypatch.delenv(OAUTH_TOKEN_ENV, raising=False)

        assert oauth_token() == TOKEN

    def test_missing_file_is_not_an_error(self, no_token):
        assert oauth_token() is None

    def test_empty_value_counts_as_no_token(self, monkeypatch, tmp_path):
        """An unset vault variable renders as an empty assignment."""
        env_file = tmp_path / "token.env"
        env_file.write_text(f"{OAUTH_TOKEN_ENV}=\n")
        monkeypatch.setenv("AGENT_TOKEN_FILE", str(env_file))
        monkeypatch.setenv(OAUTH_TOKEN_ENV, "   ")

        assert oauth_token() is None

    def test_token_file_path_honours_override(self, monkeypatch):
        monkeypatch.setenv("AGENT_TOKEN_FILE", "~/custom/token.env")
        assert token_file_path() == os.path.expanduser("~/custom/token.env")

    def test_default_path_is_readable_by_systemd(self, monkeypatch):
        """systemd (PID 1) cannot read an EnvironmentFile out of /root, and the
        "-" prefix makes that failure silent -- the service would simply run
        without a token."""
        monkeypatch.delenv("AGENT_TOKEN_FILE", raising=False)
        assert token_file_path().startswith("/etc/")


class TestAddTokenEnv:

    def test_passes_the_token_by_name_only(self, token_in_env):
        """The value must never reach argv — `ps` would show it."""
        cmd = ["podman", "run"]
        env = _add_token_env(cmd)

        assert cmd == ["podman", "run", "-e", OAUTH_TOKEN_ENV]
        assert env[OAUTH_TOKEN_ENV] == TOKEN
        assert TOKEN not in " ".join(cmd)

    def test_no_token_leaves_the_command_alone(self, no_token):
        cmd = ["podman", "run"]
        env = _add_token_env(cmd)

        assert cmd == ["podman", "run"]
        assert OAUTH_TOKEN_ENV not in env


class TestRunContainer:

    def _mock_popen(self, mocker, returncode=0, stdout_data=""):
        """Create a mock Popen that simulates streaming stdout/stderr."""
        import io
        mock_proc = mocker.MagicMock()
        mock_proc.stdout = io.StringIO(stdout_data)
        mock_proc.stderr = io.StringIO("")
        mock_proc.returncode = returncode
        mock_proc.wait = mocker.MagicMock()
        mock_popen = mocker.patch("src.agent_orchestrator.subprocess.Popen",
                                  return_value=mock_proc)
        return mock_popen

    def test_passes_only_safe_env_vars(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.AGENT_LOG_DIR", str(tmp_path))
        mock_popen = self._mock_popen(mocker)

        _run_container("/tmp/work", "httpd", "c9", "a9", "false",
                       "my-image:v1", "test-auth", 600)

        cmd = mock_popen.call_args[1].get("args") or mock_popen.call_args[0][0]
        cmd_str = " ".join(cmd)
        assert "PACKAGE=httpd" in cmd_str
        assert "BRANCH=c9" in cmd_str
        assert "CONFIG_BRANCH=a9" in cmd_str
        assert "DRY_RUN=false" in cmd_str
        assert "GITEA_TOKEN" not in cmd_str
        assert "SLACK_TOKEN" not in cmd_str

    def test_mounts_volumes(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.AGENT_LOG_DIR", str(tmp_path))
        mock_popen = self._mock_popen(mocker)

        _run_container("/work", "httpd", "c9", "a9", "false",
                       "img:v1", "auth-vol", 600)

        cmd = mock_popen.call_args[1].get("args") or mock_popen.call_args[0][0]
        cmd_str = " ".join(cmd)
        assert "auth-vol:/home/agent/.claude" in cmd_str
        assert "/work/autopatch/httpd:/workspace/autopatch/httpd" in cmd_str
        assert "/work/rpms/httpd:/workspace/rpms/httpd" in cmd_str
        assert "/work/error_context.json:/workspace/error_context.json:ro" in cmd_str
        assert "/work/result:/workspace/result" in cmd_str

    def test_forwards_the_oauth_token(self, mocker, tmp_path, token_in_env):
        mocker.patch("src.agent_orchestrator.AGENT_LOG_DIR", str(tmp_path))
        mock_popen = self._mock_popen(mocker)

        _run_container("/work", "httpd", "c9", "a9", "false",
                       "img:v1", "auth-vol", 600)

        cmd = mock_popen.call_args[1].get("args") or mock_popen.call_args[0][0]
        assert OAUTH_TOKEN_ENV in cmd
        assert TOKEN not in " ".join(cmd)
        env = mock_popen.call_args[1]["env"]
        assert env[OAUTH_TOKEN_ENV] == TOKEN
        # Env flags are only honoured before the image argument.
        assert cmd.index(OAUTH_TOKEN_ENV) < cmd.index("img:v1")

    def test_without_a_token_the_container_relies_on_the_volume(
        self, mocker, tmp_path, no_token,
    ):
        mocker.patch("src.agent_orchestrator.AGENT_LOG_DIR", str(tmp_path))
        mock_popen = self._mock_popen(mocker)

        _run_container("/work", "httpd", "c9", "a9", "false",
                       "img:v1", "auth-vol", 600)

        cmd = mock_popen.call_args[1].get("args") or mock_popen.call_args[0][0]
        assert OAUTH_TOKEN_ENV not in cmd
        assert "auth-vol:/home/agent/.claude" in " ".join(cmd)

    def test_returns_exit_code_and_stdout(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.AGENT_LOG_DIR", str(tmp_path))
        self._mock_popen(mocker, returncode=42, stdout_data="some output\n")

        code, stdout = _run_container("/work", "pkg", "c9", "a9", "false", "img", "vol", 60)
        assert code == 42
        assert "some output" in stdout


class TestCommitAndPush:

    def test_creates_branch_commits_pushes(self, mocker, tmp_path):
        autopatch_dir = tmp_path / "autopatch" / "httpd"
        autopatch_dir.mkdir(parents=True)

        mock_run = mocker.patch("src.agent_orchestrator.run_command", return_value=_ok())

        branch_name = _commit_and_push(
            str(tmp_path), "httpd", "c9-beta", "a9",
            {"summary": "fixed replace action"},
        )

        assert branch_name is not None
        assert branch_name.startswith("agent-fix/a9-")
        git_calls = [c[0][0] for c in mock_run.call_args_list]
        ops = [c[1] for c in git_calls]
        assert "checkout" in ops
        assert "add" in ops
        assert "commit" in ops
        assert "push" in ops

    def test_pr_target_branch_overrides_name(self, mocker, tmp_path):
        autopatch_dir = tmp_path / "autopatch" / "httpd"
        autopatch_dir.mkdir(parents=True)
        mocker.patch("src.agent_orchestrator.run_command", return_value=_ok())

        branch_name = _commit_and_push(
            str(tmp_path), "httpd", "c9-beta", "a9",
            {"summary": "fix"}, pr_target_branch="a9-beta",
        )

        assert branch_name.startswith("agent-fix/a9-beta-")

    def test_returns_none_on_commit_failure(self, mocker, tmp_path):
        autopatch_dir = tmp_path / "autopatch" / "httpd"
        autopatch_dir.mkdir(parents=True)

        def side_effect(cmd, **kwargs):
            if cmd[1] == "commit":
                return _fail()
            return _ok()

        mocker.patch("src.agent_orchestrator.run_command", side_effect=side_effect)

        result = _commit_and_push(str(tmp_path), "httpd", "c9", "a9", {"summary": "x"})
        assert result is None

    def test_returns_none_on_push_failure(self, mocker, tmp_path):
        autopatch_dir = tmp_path / "autopatch" / "httpd"
        autopatch_dir.mkdir(parents=True)

        def side_effect(cmd, **kwargs):
            if cmd[1] == "push":
                return _fail()
            return _ok()

        mocker.patch("src.agent_orchestrator.run_command", side_effect=side_effect)

        result = _commit_and_push(str(tmp_path), "httpd", "c9", "a9", {"summary": "x"})
        assert result is None


class TestFormatPrBody:

    def test_minimal_body(self):
        body = _format_pr_body("httpd", "c9", {"summary": "fix"}, {})
        assert "**Summary:** fix" in body
        assert "Root cause" not in body
        assert "Original error" not in body

    def test_includes_analysis(self):
        result = {
            "summary": "Updated find string",
            "analysis": "Upstream changed 'Requires: foo' to 'Requires: foo-libs'",
        }
        body = _format_pr_body("httpd", "c9", result, {})
        assert "### Root cause" in body
        assert "Requires: foo-libs" in body

    def test_includes_error_context(self):
        ctx = {
            "error_type": "ReplaceActionError",
            "traceback": "Traceback (most recent call last):\n  File ...\nValueError: x",
        }
        body = _format_pr_body("httpd", "c9", {"summary": "fix"}, ctx)
        assert "### Original error" in body
        assert "`ReplaceActionError`" in body
        assert "ValueError: x" in body

    def test_truncates_long_traceback(self):
        ctx = {"traceback": "x" * 5000}
        body = _format_pr_body("httpd", "c9", {"summary": "fix"}, ctx)
        assert len(ctx["traceback"]) > 2000
        assert "x" * 2000 in body

    def test_footer_has_package_and_branch(self):
        body = _format_pr_body("kernel", "c10s", {"summary": "fix"}, {})
        assert "Package: `kernel`" in body
        assert "Webhook branch: `c10s`" in body

    def test_inline_enumeration_becomes_list_in_body(self):
        result = {
            "summary": "fix",
            "analysis": "Spec refactored: (1) race moved to top, (2) block wrapped.",
        }
        body = _format_pr_body("httpd", "c9", result, {})
        assert "1. race moved to top" in body
        assert "2. block wrapped." in body


class TestNormalizeAnalysis:

    def test_inline_enumeration_split_into_numbered_list(self):
        text = (
            "The upstream spec was refactored: (1) race moved to the top, "
            "(2) the build block is wrapped, (3) the call changed to v1, "
            "(4) export lines replaced."
        )
        out = _normalize_analysis(text)
        assert out == (
            "The upstream spec was refactored:\n"
            "\n"
            "1. race moved to the top\n"
            "2. the build block is wrapped\n"
            "3. the call changed to v1\n"
            "4. export lines replaced."
        )

    def test_existing_markdown_list_untouched(self):
        text = "Root cause:\n\n- first point\n- second point"
        assert _normalize_analysis(text) == text

    def test_existing_numbered_markdown_list_untouched(self):
        text = "1. first point\n2. second point"
        assert _normalize_analysis(text) == text

    def test_plain_prose_untouched(self):
        text = "Upstream changed 'Requires: foo' to 'Requires: foo-libs'."
        assert _normalize_analysis(text) == text

    def test_single_parenthetical_not_treated_as_list(self):
        text = "The build (1) failed because of a missing dependency."
        assert _normalize_analysis(text) == text

    def test_strips_surrounding_whitespace(self):
        assert _normalize_analysis("  hello  ") == "hello"

    def test_empty_string(self):
        assert _normalize_analysis("") == ""

    def test_enumeration_not_starting_at_one_untouched(self):
        text = "See refs (2) and (3) for details."
        assert _normalize_analysis(text) == text


def _mock_post(mocker):
    """Mock the POST of the retrying Gitea session used for PR creation."""
    session = mocker.patch("src.agent_orchestrator.gitea_session").return_value
    session.__enter__.return_value = session
    return session.post


class TestCreatePullRequest:

    def test_creates_pr_on_success(self, mocker, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "test-token-123")
        mock_post = _mock_post(mocker)
        mock_post.return_value.status_code = 201
        mock_post.return_value.json.return_value = {
            "html_url": "https://git.almalinux.org/autopatch/httpd/pulls/42",
        }

        result = _create_pull_request(
            "httpd", "agent-fix/a9-123", "a9",
            {"summary": "fixed replace action"},
        )

        assert result == "https://git.almalinux.org/autopatch/httpd/pulls/42"
        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        payload = call_kwargs[1]["json"]
        assert payload["head"] == "agent-fix/a9-123"
        assert payload["base"] == "a9"
        assert "httpd" in call_kwargs[1]["json"]["title"] or "httpd" in call_kwargs[0][0]

    def test_body_includes_analysis_and_error(self, mocker, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "tok")
        mock_post = _mock_post(mocker)
        mock_post.return_value.status_code = 201
        mock_post.return_value.json.return_value = {"html_url": "http://x"}

        _create_pull_request(
            "kernel", "agent-fix/a10s-123", "a10s",
            {"summary": "fix nvidia", "analysis": "Source107 conflict"},
            error_context={"error_type": "ReplaceActionError"},
            webhook_branch="c10s",
        )

        body = mock_post.call_args[1]["json"]["body"]
        assert "Source107 conflict" in body
        assert "`ReplaceActionError`" in body
        assert "Webhook branch: `c10s`" in body

    def test_returns_none_without_token(self, monkeypatch):
        monkeypatch.delenv("GITEA_TOKEN", raising=False)
        result = _create_pull_request(
            "httpd", "agent-fix/a9-123", "a9", {"summary": "fix"},
        )
        assert result is None

    def test_returns_none_on_api_error(self, mocker, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "test-token")
        mock_post = _mock_post(mocker)
        mock_post.return_value.status_code = 422
        mock_post.return_value.text = "branch already exists"

        result = _create_pull_request(
            "httpd", "agent-fix/a9-123", "a9", {"summary": "fix"},
        )
        assert result is None

    def test_returns_none_on_network_error(self, mocker, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "test-token")
        import requests as req
        _mock_post(mocker).side_effect = req.ConnectionError("timeout")

        result = _create_pull_request(
            "httpd", "agent-fix/a9-123", "a9", {"summary": "fix"},
        )
        assert result is None

    def test_uses_post_retry_policy(self, mocker, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "tok")
        mock_post = _mock_post(mocker)
        mock_post.return_value.status_code = 201
        mock_post.return_value.json.return_value = {"html_url": "http://x"}

        _create_pull_request("pkg", "branch", "a9", {"summary": "fix"})

        from src.agent_orchestrator import gitea_session
        gitea_session.assert_called_once_with(post=True)

    def test_sends_auth_header(self, mocker, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "my-secret-token")
        mock_post = _mock_post(mocker)
        mock_post.return_value.status_code = 201
        mock_post.return_value.json.return_value = {"html_url": "http://x"}

        _create_pull_request("pkg", "branch", "a9", {"summary": "fix"})

        headers = mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "token my-secret-token"


class TestAutoDeprecateSettings:

    def test_enabled_by_default(self, monkeypatch):
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        assert auto_deprecate_enabled() is True

    @pytest.mark.parametrize("value", ["false", "False", "0", "no", "off", " OFF "])
    def test_disabled_by_false_values(self, monkeypatch, value):
        monkeypatch.setenv(AUTO_DEPRECATE_ENV, value)
        assert auto_deprecate_enabled() is False

    @pytest.mark.parametrize("value", ["true", "1", "yes", ""])
    def test_enabled_by_other_values(self, monkeypatch, value):
        monkeypatch.setenv(AUTO_DEPRECATE_ENV, value)
        assert auto_deprecate_enabled() is True

    def test_threshold_default(self, monkeypatch):
        monkeypatch.delenv(DEPRECATE_MIN_CONFIDENCE_ENV, raising=False)
        assert deprecate_min_confidence() == DEFAULT_DEPRECATE_MIN_CONFIDENCE == 0.9

    def test_threshold_from_env(self, monkeypatch):
        monkeypatch.setenv(DEPRECATE_MIN_CONFIDENCE_ENV, "0.75")
        assert deprecate_min_confidence() == 0.75

    @pytest.mark.parametrize("value", ["abc", "-0.1", "1.5", "nan"])
    def test_invalid_threshold_falls_back_to_default(self, monkeypatch, value):
        monkeypatch.setenv(DEPRECATE_MIN_CONFIDENCE_ENV, value)
        assert deprecate_min_confidence() == DEFAULT_DEPRECATE_MIN_CONFIDENCE


class TestParseConfidence:

    @pytest.mark.parametrize("value, expected", [
        (0.95, 0.95), (1, 1.0), (0, 0.0), ("0.9", 0.9), (" 1 ", 1.0),
    ])
    def test_valid(self, value, expected):
        assert parse_confidence(value) == expected

    @pytest.mark.parametrize("value", [
        None, True, False, "high", "", 1.2, -0.5, 95, [0.9], {"v": 1},
    ])
    def test_invalid(self, value):
        assert parse_confidence(value) is None


class TestAutoDeprecateBlocker:

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        monkeypatch.delenv(DEPRECATE_MIN_CONFIDENCE_ENV, raising=False)

    def test_confident_result_passes(self):
        assert _auto_deprecate_blocker(
            {"deprecate": True, "confidence": 0.95}, "a10s", "a10s") is None

    def test_exactly_at_threshold_passes(self):
        assert _auto_deprecate_blocker(
            {"confidence": 0.9}, "a10s", "a10s") is None

    def test_disabled(self, monkeypatch):
        monkeypatch.setenv(AUTO_DEPRECATE_ENV, "false")
        reason = _auto_deprecate_blocker({"confidence": 1.0}, "a10s", "a10s")
        assert AUTO_DEPRECATE_ENV in reason

    def test_beta_fallback_config_is_not_renamed(self):
        """a9 is used for c9-beta only because a9-beta is missing; it also
        serves c9, which the agent did not judge."""
        reason = _auto_deprecate_blocker({"confidence": 1.0}, "a9", "a9-beta")
        assert "fallback" in reason

    @pytest.mark.parametrize("branch", ["agent-fix/a9-1", "c9", "a9-deprecated"])
    def test_only_config_branch_names(self, branch):
        reason = _auto_deprecate_blocker({"confidence": 1.0}, branch, branch)
        assert "not an autopatch config branch" in reason

    def test_missing_confidence(self):
        reason = _auto_deprecate_blocker({"deprecate": True}, "a10s", "a10s")
        assert reason == "the agent reported no confidence"

    def test_below_threshold(self):
        reason = _auto_deprecate_blocker({"confidence": 0.8}, "a10s", "a10s")
        assert "0.80" in reason and "0.90" in reason

    def test_custom_threshold(self, monkeypatch):
        monkeypatch.setenv(DEPRECATE_MIN_CONFIDENCE_ENV, "0.7")
        assert _auto_deprecate_blocker(
            {"confidence": 0.8}, "a10s", "a10s") is None


def _gitea(mocker, get_responses, patch_status=204, patch_body=None):
    """Mock the retrying Gitea session: GETs answer in order, PATCH once."""
    session = mocker.patch("src.agent_orchestrator.gitea_session").return_value
    session.__enter__.return_value = session

    gets = []
    for status, body in get_responses:
        resp = mocker.Mock(status_code=status, text=json.dumps(body or {}))
        resp.json.return_value = body
        gets.append(resp)
    session.get.side_effect = gets

    patch_resp = mocker.Mock(status_code=patch_status,
                             text=json.dumps(patch_body or {}))
    patch_resp.json.return_value = patch_body
    session.patch.return_value = patch_resp
    return session


API = "https://git.almalinux.org/api/v1/repos/autopatch/mysql8.4/branches"


class TestRenameConfigBranch:

    @pytest.fixture(autouse=True)
    def _token(self, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "bot-token")

    def test_renames_after_checks(self, mocker):
        session = _gitea(mocker, [
            (200, {"name": "a10s", "commit": {"id": "abc123"}}),
            (404, {"message": "branch not found"}),
        ])

        assert _rename_config_branch("mysql8.4", "a10s", "abc123") is None

        assert [c[0][0] for c in session.get.call_args_list] == [
            f"{API}/a10s", f"{API}/a10s-deprecated",
        ]
        session.patch.assert_called_once()
        assert session.patch.call_args[0][0] == f"{API}/a10s"
        assert session.patch.call_args[1]["json"] == {"name": "a10s-deprecated"}
        assert (session.patch.call_args[1]["headers"]["Authorization"]
                == "token bot-token")

    def test_uses_default_retry_policy(self, mocker):
        """GETs retry; PATCH is not retried (no post=True policy)."""
        _gitea(mocker, [(200, {"commit": {"id": "abc"}}), (404, {})])
        _rename_config_branch("mysql8.4", "a10s", "abc")
        from src.agent_orchestrator import gitea_session
        gitea_session.assert_called_once_with()

    def test_existing_deprecated_branch_blocks(self, mocker):
        session = _gitea(mocker, [
            (200, {"commit": {"id": "abc"}}),
            (200, {"name": "a10s-deprecated"}),
        ])
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert reason == "`a10s-deprecated` already exists"
        session.patch.assert_not_called()

    def test_branch_moved_since_clone_blocks(self, mocker):
        session = _gitea(mocker, [(200, {"commit": {"id": "def456"}})])
        reason = _rename_config_branch("mysql8.4", "a10s", "abc123")
        assert "changed since the agent analysed it" in reason
        session.patch.assert_not_called()

    def test_missing_branch(self, mocker):
        session = _gitea(mocker, [(404, {"message": "branch does not exist"})])
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert "HTTP 404: branch does not exist" in reason
        session.patch.assert_not_called()

    def test_unexpected_status_checking_new_name(self, mocker):
        session = _gitea(mocker, [(200, {"commit": {"id": "abc"}}),
                                  (500, {"message": "boom"})])
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert "checking `a10s-deprecated` failed: HTTP 500: boom" == reason
        session.patch.assert_not_called()

    @pytest.mark.parametrize("status, message", [
        (403, "user should be an owner or a collaborator with admin write"),
        (404, "branch not found"),
        (409, "branch already exists"),
        (422, "branch is protected"),
    ])
    def test_api_error_is_reported(self, mocker, status, message):
        _gitea(mocker, [(200, {"commit": {"id": "abc"}}), (404, {})],
               patch_status=status, patch_body={"message": message})
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert reason == f"rename failed: HTTP {status}: {message}"

    def test_error_without_json_body(self, mocker):
        session = _gitea(mocker, [(200, {"commit": {"id": "abc"}}), (404, {})],
                         patch_status=502)
        session.patch.return_value.json.side_effect = ValueError("no json")
        session.patch.return_value.text = "Bad Gateway"
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert reason == "rename failed: HTTP 502: Bad Gateway"

    def test_network_error(self, mocker):
        import requests as req
        session = _gitea(mocker, [])
        session.get.side_effect = req.ConnectionError("connection reset")
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert reason.startswith("Gitea request failed:")

    def test_non_json_branch_answer(self, mocker):
        session = _gitea(mocker, [(200, None)])
        session.get.side_effect = None
        session.get.return_value.status_code = 200
        session.get.return_value.json.side_effect = ValueError("not json")
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert reason.startswith("Gitea request failed:")
        session.patch.assert_not_called()

    def test_branch_answer_without_commit(self, mocker):
        session = _gitea(mocker, [(200, ["unexpected"])])
        reason = _rename_config_branch("mysql8.4", "a10s", "abc")
        assert "changed since the agent analysed it" in reason
        session.patch.assert_not_called()

    def test_no_token(self, mocker, monkeypatch):
        monkeypatch.delenv("GITEA_TOKEN")
        session = _gitea(mocker, [])
        assert _rename_config_branch("mysql8.4", "a10s", "abc") == (
            "GITEA_TOKEN is not set")
        session.get.assert_not_called()

    def test_no_cloned_commit(self, mocker):
        session = _gitea(mocker, [])
        reason = _rename_config_branch("mysql8.4", "a10s", None)
        assert "cloned commit" in reason
        session.get.assert_not_called()

    def test_package_name_is_quoted(self, mocker):
        session = _gitea(mocker, [(200, {"commit": {"id": "a"}}), (404, {})])
        _rename_config_branch("libsigc++20", "a9", "a")
        assert session.patch.call_args[0][0].endswith(
            "/repos/autopatch/libsigc%2B%2B20/branches/a9")


class TestLocalBranchSha:

    def test_reads_the_remote_tracking_ref(self, mocker, tmp_path):
        mock_run = mocker.patch("src.agent_orchestrator.run_command",
                                return_value=subprocess.CompletedProcess(
                                    [], 0, stdout="abc123\n", stderr=""))
        assert _local_branch_sha(str(tmp_path), "mysql8.4", "a10s") == "abc123"
        assert mock_run.call_args[0][0] == [
            "git", "rev-parse", "refs/remotes/origin/a10s"]
        assert mock_run.call_args[1]["cwd"] == str(
            tmp_path / "autopatch" / "mysql8.4")

    def test_none_on_failure(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.run_command",
                     return_value=_fail())
        assert _local_branch_sha(str(tmp_path), "p", "a9") is None


class TestAutoDeprecate:

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        monkeypatch.delenv(DEPRECATE_MIN_CONFIDENCE_ENV, raising=False)

    def test_renames_when_allowed(self, mocker):
        mocker.patch("src.agent_orchestrator._local_branch_sha",
                     return_value="abc")
        rename = mocker.patch("src.agent_orchestrator._rename_config_branch",
                              return_value=None)
        assert _auto_deprecate("/w", "mysql8.4", "a10s", "a10s",
                               {"confidence": 0.95}, False) == (True, None)
        rename.assert_called_once_with("mysql8.4", "a10s", "abc")

    def test_blocked_locally_skips_gitea(self, mocker):
        rename = mocker.patch("src.agent_orchestrator._rename_config_branch")
        renamed, reason = _auto_deprecate("/w", "p", "a10s", "a10s",
                                          {"confidence": 0.5}, False)
        assert renamed is False and "below" in reason
        rename.assert_not_called()

    def test_gitea_refusal_is_returned(self, mocker):
        mocker.patch("src.agent_orchestrator._local_branch_sha",
                     return_value="abc")
        mocker.patch("src.agent_orchestrator._rename_config_branch",
                     return_value="`a10s-deprecated` already exists")
        assert _auto_deprecate("/w", "p", "a10s", "a10s",
                               {"confidence": 1}, False) == (
            False, "`a10s-deprecated` already exists")

    def test_dry_run(self, mocker):
        rename = mocker.patch("src.agent_orchestrator._rename_config_branch")
        assert _auto_deprecate("/w", "p", "a10s", "a10s",
                               {"confidence": 1}, True) == (False, None)
        rename.assert_not_called()


class TestSendDeprecateSlack:

    def test_renamed_sends_the_done_message(self, mocker):
        slack = mocker.patch("src.agent_orchestrator.tools_slack")
        _send_deprecate_slack("mysql8.4", "c10s", "a10s",
                              {"summary": "why", "confidence": 0.95}, False,
                              renamed=True)
        slack.agent_deprecated_message.assert_called_once_with(
            package="mysql8.4", branch="c10s", config_branch="a10s",
            summary="why", confidence=0.95,
        )
        slack.agent_deprecate_message.assert_not_called()

    def test_not_renamed_sends_the_proposal_with_reason(self, mocker):
        slack = mocker.patch("src.agent_orchestrator.tools_slack")
        _send_deprecate_slack("mysql8.4", "c10s", "a10s", {"summary": "why"},
                              False, not_renamed_reason="HTTP 403")
        slack.agent_deprecate_message.assert_called_once_with(
            package="mysql8.4", branch="c10s", config_branch="a10s",
            summary="why", dry_run=False, not_renamed_reason="HTTP 403",
        )
        slack.agent_deprecated_message.assert_not_called()


class TestEnsureRemoteBranch:

    def test_noop_when_branches_match(self, mocker, tmp_path):
        mock_run = mocker.patch("src.agent_orchestrator.run_command")
        result = _ensure_remote_branch(str(tmp_path), "httpd", "a9", "a9")
        assert result is True
        mock_run.assert_not_called()

    def test_creates_and_pushes_new_branch(self, mocker, tmp_path):
        mock_run = mocker.patch("src.agent_orchestrator.run_command", return_value=_ok())

        result = _ensure_remote_branch(str(tmp_path), "httpd", "a9-beta", "a9")

        assert result is True
        calls = [c[0][0] for c in mock_run.call_args_list]
        assert ["git", "checkout", "a9"] in calls
        assert ["git", "checkout", "-b", "a9-beta"] in calls
        push_calls = [c for c in calls if c[1] == "push"]
        assert any("a9-beta" in c for c in push_calls)

    def test_returns_false_on_checkout_failure(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator.run_command", return_value=_fail())
        result = _ensure_remote_branch(str(tmp_path), "httpd", "a9-beta", "a9")
        assert result is False

    def test_returns_false_on_push_failure(self, mocker, tmp_path):
        call_count = [0]

        def side_effect(cmd, **kwargs):
            call_count[0] += 1
            if cmd[1] == "push":
                return _fail()
            return _ok()

        mocker.patch("src.agent_orchestrator.run_command", side_effect=side_effect)
        result = _ensure_remote_branch(str(tmp_path), "httpd", "a9-beta", "a9")
        assert result is False


class TestWriteLog:

    @freeze_time("2026-03-25T14:05:00+00:00")
    def test_writes_jsonl_entry(self, tmp_path):
        log_path = str(tmp_path / "logs" / "agent_runs.jsonl")

        _write_log(
            log_path, "httpd", "c9",
            {"success": True, "summary": "Fixed"},
            {"error_type": "ActionNotAppliedError"},
            "agent-fix/c9-20260325-140000",
            False,
            "2026-03-25T14:00:00+00:00",
        )

        log_file = Path(log_path)
        assert log_file.exists()
        entry = json.loads(log_file.read_text().strip())
        assert entry["package"] == "httpd"
        assert entry["branch"] == "c9"
        assert entry["success"] is True
        assert entry["branch_name"] == "agent-fix/c9-20260325-140000"
        assert entry["duration_sec"] == 300
        assert entry["dry_run"] is False

    def test_records_confidence_and_deprecated_branch(self, tmp_path):
        log_path = str(tmp_path / "agent_runs.jsonl")
        _write_log(
            log_path, "mysql8.4", "c10s",
            {"success": False, "deprecate": True, "confidence": 0.95},
            {}, None, False, "",
            deprecated_branch="a10s-deprecated",
        )
        entry = json.loads(Path(log_path).read_text().strip())
        assert entry["deprecate"] is True
        assert entry["confidence"] == 0.95
        assert entry["deprecated_branch"] == "a10s-deprecated"

    def test_deprecated_branch_defaults_to_none(self, tmp_path):
        log_path = str(tmp_path / "agent_runs.jsonl")
        _write_log(log_path, "pkg", "c9", {"success": True}, {}, None, False, "")
        entry = json.loads(Path(log_path).read_text().strip())
        assert entry["deprecated_branch"] is None
        assert entry["confidence"] is None

    @freeze_time("2026-03-25T14:05:00+00:00")
    def test_handles_missing_start_ts(self, tmp_path):
        log_path = str(tmp_path / "logs" / "agent_runs.jsonl")
        _write_log(log_path, "pkg", "c9", {"success": False}, {}, None, False, "")
        entry = json.loads(Path(log_path).read_text().strip())
        assert entry["duration_sec"] == 0


class TestSendSlack:

    def test_calls_tools_slack(self, mocker):
        mock_slack = mocker.patch("src.agent_orchestrator.tools_slack")

        _send_slack("httpd", "c9-beta", {"success": True, "summary": "ok"},
                    "agent-fix/a9-123", False, "a9",
                    pr_url="https://git.almalinux.org/autopatch/httpd/pulls/42")

        mock_slack.agent_result_message.assert_called_once_with(
            package="httpd",
            branch="c9-beta",
            success=True,
            summary="ok",
            branch_name="agent-fix/a9-123",
            dry_run=False,
            config_branch="a9",
            pr_url="https://git.almalinux.org/autopatch/httpd/pulls/42",
            pr_blocked=None,
        )

    def test_passes_pr_blocked_through(self, mocker):
        mock_slack = mocker.patch("src.agent_orchestrator.tools_slack")

        _send_slack("qemu-kvm", "c9-beta", {"success": True, "summary": "ok"},
                    "agent-fix/a9-beta-123", False, "a9-beta",
                    pr_url=None, pr_blocked="a9-beta")

        kwargs = mock_slack.agent_result_message.call_args[1]
        assert kwargs["pr_blocked"] == "a9-beta"

    def test_no_crash_when_tools_slack_missing(self, mocker):
        mocker.patch("src.agent_orchestrator.tools_slack", None)
        _send_slack("httpd", "c9", {"success": True}, None, False)

    def test_no_crash_on_slack_error(self, mocker):
        mock_slack = mocker.patch("src.agent_orchestrator.tools_slack")
        mock_slack.agent_result_message.side_effect = Exception("network error")
        _send_slack("httpd", "c9", {"success": True}, None, False)


def _fake_container(result_payload=None):
    """Return a fake _run_container side_effect that writes agent_result.json."""
    payload = result_payload or {"success": True, "summary": "fixed"}

    def _side_effect(work_dir, *_args, **_kwargs):
        result_dir = os.path.join(work_dir, "result")
        os.makedirs(result_dir, exist_ok=True)
        with open(os.path.join(result_dir, "agent_result.json"), "w") as f:
            json.dump(payload, f)
        return 0, ""

    return _side_effect


class TestRunPipeline:

    def test_full_pipeline_success(self, mocker, tmp_path):
        mock_clone = mocker.patch("src.agent_orchestrator._clone_repos",
                                  return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container(
                         {"success": True, "summary": "fixed", "analysis": "root cause"},
                     ))
        mock_push = mocker.patch("src.agent_orchestrator._commit_and_push",
                                 return_value="agent-fix/a9-123")
        mock_ensure = mocker.patch("src.agent_orchestrator._ensure_remote_branch",
                                   return_value=True)
        mock_pr = mocker.patch(
            "src.agent_orchestrator._create_pull_request",
            return_value="https://git.almalinux.org/autopatch/httpd/pulls/1",
        )
        mock_log = mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "httpd", "c9",
            {"error_type": "RuntimeError", "message": "test"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_clone.assert_called_once()
        mock_push.assert_called_once()
        mock_ensure.assert_not_called()
        mock_pr.assert_called_once_with(
            "httpd", "agent-fix/a9-123", "a9",
            {"success": True, "summary": "fixed", "analysis": "root cause"},
            error_context={"error_type": "RuntimeError", "message": "test"},
            webhook_branch="c9",
        )
        mock_log.assert_called_once()

    def test_beta_branch_created_for_pr(self, mocker, tmp_path):
        """When c9-beta falls back to a9, PR should target a9-beta after creating it."""
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container())
        mock_push = mocker.patch("src.agent_orchestrator._commit_and_push",
                                 return_value="agent-fix/a9-beta-123")
        mock_ensure = mocker.patch("src.agent_orchestrator._ensure_remote_branch",
                                   return_value=True)
        mock_pr = mocker.patch("src.agent_orchestrator._create_pull_request",
                               return_value="https://git.almalinux.org/autopatch/qemu-kvm/pulls/1")
        mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "qemu-kvm", "c9-beta",
            {"error_type": "RuntimeError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_push.assert_called_once()
        push_kwargs = mock_push.call_args
        assert push_kwargs[1]["pr_target_branch"] == "a9-beta"

        mock_ensure.assert_called_once_with(
            mocker.ANY, "qemu-kvm", "a9-beta", "a9",
        )
        mock_pr.assert_called_once()
        pr_args = mock_pr.call_args[0]
        assert pr_args[2] == "a9-beta"

    def test_no_pr_when_beta_target_cannot_be_created(self, mocker, tmp_path):
        """If creating a9-beta fails, no PR is opened (never falls back to a9)."""
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container())
        mocker.patch("src.agent_orchestrator._commit_and_push",
                     return_value="agent-fix/a9-beta-123")
        mocker.patch("src.agent_orchestrator._ensure_remote_branch",
                     return_value=False)
        mock_pr = mocker.patch("src.agent_orchestrator._create_pull_request",
                               return_value=None)
        mock_log = mocker.patch("src.agent_orchestrator._write_log")
        mock_slack = mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "qemu-kvm", "c9-beta",
            {"error_type": "RuntimeError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        # PR must NOT be opened into the stable a9 config branch.
        mock_pr.assert_not_called()
        # Pipeline still records the run, with no PR URL.
        assert mock_log.call_args[0][8] is None
        # Maintainers are told the PR was blocked on the beta target branch.
        assert mock_slack.call_args[1]["pr_blocked"] == "a9-beta"

    def test_deprecate_proposal_goes_to_slack_without_a_pr(self, mocker, tmp_path):
        """A config with nothing left to patch is proposed for a rename, not PR'd."""
        result = {"success": False, "deprecate": True,
                  "summary": "upstream ships both changes"}
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container(result))
        mock_push = mocker.patch("src.agent_orchestrator._commit_and_push")
        mock_pr = mocker.patch("src.agent_orchestrator._create_pull_request")
        mock_log = mocker.patch("src.agent_orchestrator._write_log")
        mock_slack = mocker.patch("src.agent_orchestrator._send_slack")
        mock_deprecate = mocker.patch(
            "src.agent_orchestrator._send_deprecate_slack")

        run_pipeline(
            "firefox", "c9",
            {"error_type": "ActionNotAppliedError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_push.assert_not_called()
        mock_pr.assert_not_called()
        mock_slack.assert_not_called()
        # No confidence in the result: proposed, not renamed.
        mock_deprecate.assert_called_once_with(
            "firefox", "c9", "a9", result, False,
            renamed=False,
            not_renamed_reason="the agent reported no confidence",
        )
        assert mock_log.call_args[0][3]["deprecate"] is True
        assert mock_log.call_args[1]["deprecated_branch"] is None

    def test_deprecate_wins_over_success(self, mocker, tmp_path):
        """Even with success set, a deprecation proposal pushes nothing."""
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container(
                         {"success": True, "deprecate": True, "summary": "x"}))
        mock_push = mocker.patch("src.agent_orchestrator._commit_and_push")
        mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")
        mock_deprecate = mocker.patch(
            "src.agent_orchestrator._send_deprecate_slack")

        run_pipeline(
            "firefox", "c9",
            {"error_type": "ActionNotAppliedError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_push.assert_not_called()
        mock_deprecate.assert_called_once()

    def _deprecate_pipeline(self, mocker, result):
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a10s")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container(result))
        mocker.patch("src.agent_orchestrator._local_branch_sha",
                     return_value="abc123")
        mocks = {
            "push": mocker.patch("src.agent_orchestrator._commit_and_push"),
            "pr": mocker.patch("src.agent_orchestrator._create_pull_request"),
            "log": mocker.patch("src.agent_orchestrator._write_log"),
            "slack": mocker.patch("src.agent_orchestrator._send_slack"),
            "deprecate": mocker.patch(
                "src.agent_orchestrator._send_deprecate_slack"),
            "rename": mocker.patch(
                "src.agent_orchestrator._rename_config_branch",
                return_value=None),
        }
        return mocks

    def test_confident_deprecation_renames_the_branch(
            self, mocker, tmp_path, monkeypatch):
        """mysql8.4 c10s: upstream ships riscv64 support, a10s is retired."""
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        monkeypatch.delenv(DEPRECATE_MIN_CONFIDENCE_ENV, raising=False)
        result = {"success": False, "deprecate": True, "confidence": 0.95,
                  "summary": "upstream added riscv64 support itself"}
        m = self._deprecate_pipeline(mocker, result)

        run_pipeline("mysql8.4", "c10s", {"error_type": "ReplaceActionError"},
                     log_path=str(tmp_path / "agent_runs.jsonl"))

        m["rename"].assert_called_once_with("mysql8.4", "a10s", "abc123")
        m["push"].assert_not_called()
        m["pr"].assert_not_called()
        m["slack"].assert_not_called()
        m["deprecate"].assert_called_once_with(
            "mysql8.4", "c10s", "a10s", result, False,
            renamed=True, not_renamed_reason=None,
        )
        assert m["log"].call_args[1]["deprecated_branch"] == "a10s-deprecated"

    def test_failed_rename_falls_back_to_the_proposal(
            self, mocker, tmp_path, monkeypatch):
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        result = {"success": False, "deprecate": True, "confidence": 0.95,
                  "summary": "x"}
        m = self._deprecate_pipeline(mocker, result)
        m["rename"].return_value = "rename failed: HTTP 403: forbidden"

        run_pipeline("mysql8.4", "c10s", {"error_type": "ReplaceActionError"},
                     log_path=str(tmp_path / "agent_runs.jsonl"))

        m["deprecate"].assert_called_once_with(
            "mysql8.4", "c10s", "a10s", result, False,
            renamed=False,
            not_renamed_reason="rename failed: HTTP 403: forbidden",
        )
        assert m["log"].call_args[1]["deprecated_branch"] is None

    def test_dry_run_never_renames(self, mocker, tmp_path, monkeypatch):
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        result = {"success": False, "deprecate": True, "confidence": 1.0,
                  "summary": "x"}
        m = self._deprecate_pipeline(mocker, result)

        run_pipeline("mysql8.4", "c10s", {"error_type": "ReplaceActionError"},
                     dry_run="true",
                     log_path=str(tmp_path / "agent_runs.jsonl"))

        m["rename"].assert_not_called()
        m["deprecate"].assert_called_once_with(
            "mysql8.4", "c10s", "a10s", result, True,
            renamed=False, not_renamed_reason=None,
        )

    def test_success_without_deprecate_never_renames(
            self, mocker, tmp_path, monkeypatch):
        result = {"success": True, "confidence": 1.0, "summary": "fixed"}
        m = self._deprecate_pipeline(mocker, result)
        m["push"].return_value = None

        run_pipeline("mysql8.4", "c10s", {"error_type": "ReplaceActionError"},
                     log_path=str(tmp_path / "agent_runs.jsonl"))

        m["rename"].assert_not_called()
        m["deprecate"].assert_not_called()

    def test_clone_failure_logs_and_returns(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=False)
        mock_log = mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "httpd", "c9",
            {"error_type": "RuntimeError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_log.assert_called_once()
        result_data = mock_log.call_args[0][3]
        assert result_data["success"] is False

    def test_dry_run_skips_push(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container({"success": True, "summary": "analysis"}))
        mock_push = mocker.patch("src.agent_orchestrator._commit_and_push")
        mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "httpd", "c9",
            {"error_type": "RuntimeError"},
            dry_run="true",
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_push.assert_not_called()

    def test_checkout_failure_logs_and_returns(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value=None)
        mock_log = mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "httpd", "c9-beta",
            {"error_type": "RuntimeError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        mock_log.assert_called_once()
        result_data = mock_log.call_args[0][3]
        assert result_data["success"] is False
        assert "checkout failed" in result_data["summary"].lower()

    def test_rate_limit_detected_in_slack(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a9")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     return_value=(0, "You've hit your limit · resets 2pm (UTC)"))
        mock_log = mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "httpd", "c9",
            {"error_type": "RuntimeError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        result_data = mock_log.call_args[0][3]
        assert result_data["success"] is False
        assert "rate limit" in result_data["summary"].lower()

    def test_work_dir_kept_for_postmortem(self, mocker, tmp_path):
        """Work dir is NOT deleted immediately — kept for post-mortem inspection."""
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=False)
        mocker.patch("src.agent_orchestrator._write_log")
        mocker.patch("src.agent_orchestrator._send_slack")

        run_pipeline(
            "httpd", "c9",
            {"error_type": "RuntimeError"},
            log_path=str(tmp_path / "agent_runs.jsonl"),
        )

        import glob
        work_dirs = glob.glob(os.path.join(tempfile.gettempdir(), "agent-work-*"))
        assert len(work_dirs) >= 1


class TestDeprecationEndToEnd:
    """run_pipeline from agent_result.json to Gitea, Slack and the JSONL log.

    Only the boundaries are mocked: clone/checkout and the container, every
    git command (run_command), the Gitea HTTP session and the Slack client.
    The decision, the Gitea calls, the Slack text and the log are real.
    Example: mysql8.4, webhook c10s, config a10s (2026-12-17).
    """

    SHA = "abc123"

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        monkeypatch.setenv("GITEA_TOKEN", "bot-token")
        monkeypatch.delenv(AUTO_DEPRECATE_ENV, raising=False)
        monkeypatch.delenv(DEPRECATE_MIN_CONFIDENCE_ENV, raising=False)

    def _run(self, mocker, tmp_path, result, patch_status=204,
             patch_body=None, dry_run="false"):
        import src.agent_orchestrator as orch

        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a10s")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_container(result))
        # Every git command; rev-parse of origin/a10s answers SHA.
        git = mocker.patch(
            "src.agent_orchestrator.run_command",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout=f"{self.SHA}\n", stderr=""),
        )
        session = _gitea(mocker, [
            (200, {"name": "a10s", "commit": {"id": self.SHA}}),
            (404, {"message": "branch does not exist"}),
        ], patch_status=patch_status, patch_body=patch_body)
        push = mocker.patch("src.agent_orchestrator._commit_and_push")
        pr = mocker.patch("src.agent_orchestrator._create_pull_request")
        post = mocker.patch.object(orch.tools_slack.client, "chat_postMessage")

        log_path = tmp_path / "agent_runs.jsonl"
        run_pipeline("mysql8.4", "c10s",
                     {"error_type": "ReplaceActionError"},
                     dry_run=dry_run, log_path=str(log_path))

        # A deprecation never pushes a fix branch or opens a PR.
        push.assert_not_called()
        pr.assert_not_called()
        session.post.assert_not_called()

        assert post.call_count == 1
        text = post.call_args[1]["text"]
        entry = json.loads(log_path.read_text().strip())
        return session, git, text, entry

    def test_confident_deprecation_renames_and_reports(self, mocker, tmp_path):
        session, git, text, entry = self._run(mocker, tmp_path, {
            "success": False, "deprecate": True, "confidence": 0.95,
            "summary": "upstream c10s 8.4.13.1-2 added riscv64 support itself",
        })

        git_cmds = [c[0][0] for c in git.call_args_list]
        assert ["git", "rev-parse", "refs/remotes/origin/a10s"] in git_cmds
        session.patch.assert_called_once()
        assert session.patch.call_args[0][0] == f"{API}/a10s"
        assert session.patch.call_args[1]["json"] == {"name": "a10s-deprecated"}

        assert text.startswith(
            "Agent deprecated the autopatch config of `mysql8.4`: renamed "
            "`a10s` to `a10s-deprecated` (agent confidence 0.95).")
        assert "Why: upstream c10s 8.4.13.1-2 added riscv64 support itself" in text
        assert "https://git.almalinux.org/autopatch/mysql8.4/branches" in text

        assert entry["deprecate"] is True
        assert entry["confidence"] == 0.95
        assert entry["deprecated_branch"] == "a10s-deprecated"
        assert entry["pr_url"] is None and entry["branch_name"] is None

    def test_low_confidence_only_proposes(self, mocker, tmp_path):
        session, _git, text, entry = self._run(mocker, tmp_path, {
            "success": False, "deprecate": True, "confidence": 0.7,
            "summary": "x",
        })

        session.get.assert_not_called()
        session.patch.assert_not_called()
        assert text.startswith("Agent proposes deprecating the autopatch "
                               "config of `mysql8.4`")
        assert ("Not renamed automatically: agent confidence 0.70 is below "
                "the 0.90 threshold") in text
        assert entry["confidence"] == 0.7
        assert entry["deprecated_branch"] is None

    def test_rename_refused_by_gitea_proposes_with_the_error(
            self, mocker, tmp_path):
        session, _git, text, entry = self._run(
            mocker, tmp_path,
            {"success": False, "deprecate": True, "confidence": 0.95,
             "summary": "x"},
            patch_status=403,
            patch_body={"message": "user should be an owner or a "
                                   "collaborator with admin write"},
        )

        session.patch.assert_called_once()
        assert text.startswith("Agent proposes deprecating")
        assert ("Not renamed automatically: rename failed: HTTP 403: user "
                "should be an owner or a collaborator with admin write") in text
        assert entry["deprecated_branch"] is None

    def test_disabled_by_env_only_proposes(self, mocker, tmp_path,
                                           monkeypatch):
        monkeypatch.setenv(AUTO_DEPRECATE_ENV, "false")
        session, _git, text, entry = self._run(mocker, tmp_path, {
            "success": False, "deprecate": True, "confidence": 0.99,
            "summary": "x",
        })

        session.get.assert_not_called()
        session.patch.assert_not_called()
        assert ("Not renamed automatically: automatic deprecation is "
                "disabled (AGENT_AUTO_DEPRECATE)") in text
        assert entry["deprecated_branch"] is None


# The exact line Claude Code prints when the stored session is dead.
AUTH_401 = (
    'Failed to authenticate. API Error: 401 {"type":"error","error":'
    '{"type":"authentication_error","message":"OAuth access token has '
    'expired. Re-authenticate to continue."},"request_id":null}'
)


class TestIsAuthFailure:

    def test_detects_expired_oauth_token(self):
        assert is_auth_failure(AUTH_401)

    def test_detects_login_prompt(self):
        assert is_auth_failure("Not logged in, please run /login to continue")

    def test_is_case_insensitive(self):
        assert is_auth_failure("OAUTH ACCESS TOKEN HAS EXPIRED")

    def test_rate_limit_is_not_an_auth_failure(self):
        """A rate limit must not raise a re-login alert -- different fix."""
        assert not is_auth_failure("You've hit your limit, try again later")

    def test_ordinary_output_is_not_an_auth_failure(self):
        assert not is_auth_failure(
            "Action 'ReplaceAction' was not applied successfully"
        )

    def test_empty_output(self):
        assert not is_auth_failure("")


class TestCheckAuth:

    def test_healthy_session(self, mocker):
        mocker.patch("subprocess.run", return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout="OK", stderr="",
        ))
        assert check_auth() is True

    def test_dead_session(self, mocker):
        mocker.patch("subprocess.run", return_value=subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr=AUTH_401,
        ))
        assert check_auth() is False

    def test_probe_uses_auth_volume_and_image(self, mocker):
        mock_run = mocker.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout="OK", stderr="",
            ),
        )

        check_auth(image="localhost/custom:1", auth_volume="my-auth")

        cmd = mock_run.call_args[0][0]
        assert "my-auth:/home/agent/.claude" in cmd
        assert "localhost/custom:1" in cmd

    def test_probe_forwards_the_oauth_token(self, mocker, token_in_env):
        """A probe without the token would report a working agent as dead."""
        mock_run = mocker.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout="OK", stderr="",
            ),
        )

        check_auth(image="img:v1")

        cmd = mock_run.call_args[0][0]
        assert OAUTH_TOKEN_ENV in cmd
        assert cmd.index(OAUTH_TOKEN_ENV) < cmd.index("img:v1")
        assert mock_run.call_args[1]["env"][OAUTH_TOKEN_ENV] == TOKEN

    def test_unrelated_failure_reported_healthy(self, mocker):
        """A non-auth error must not trigger a re-login alert."""
        mocker.patch("subprocess.run", return_value=subprocess.CompletedProcess(
            args=[], returncode=125, stdout="", stderr="image not known",
        ))
        assert check_auth() is True

    def test_timeout_reported_healthy(self, mocker):
        mocker.patch("subprocess.run",
                     side_effect=subprocess.TimeoutExpired(cmd="podman", timeout=1))
        assert check_auth() is True

    def test_podman_missing_reported_healthy(self, mocker):
        mocker.patch("subprocess.run", side_effect=OSError("no podman"))
        assert check_auth() is True


class TestSendAuthSlack:

    def test_passes_relogin_details(self, mocker, no_token):
        mock_slack = mocker.patch("src.agent_orchestrator.tools_slack")

        _send_auth_slack("claude-auth", "localhost/autopatch-agent:latest",
                         "glibc", "c10s")

        mock_slack.agent_auth_failed_message.assert_called_once_with(
            auth_volume="claude-auth",
            image="localhost/autopatch-agent:latest",
            package="glibc",
            branch="c10s",
            token_file=None,
        )

    def test_reports_the_token_file_when_token_auth_is_used(
        self, mocker, token_in_env,
    ):
        """Renewing a token is a different procedure from re-logging in."""
        mock_slack = mocker.patch("src.agent_orchestrator.tools_slack")

        _send_auth_slack("claude-auth", "img")

        kwargs = mock_slack.agent_auth_failed_message.call_args[1]
        assert kwargs["token_file"] == token_file_path()

    def test_survives_slack_outage(self, mocker):
        mock_slack = mocker.patch("src.agent_orchestrator.tools_slack")
        mock_slack.agent_auth_failed_message.side_effect = Exception("slack down")

        _send_auth_slack("claude-auth", "img")  # must not raise


def _fake_auth_failed_container():
    """Fake container that fails auth but still writes a fallback result.

    This is what production does: entrypoint.sh writes agent_result.json from
    stdout even when Claude Code never ran, so the auth failure is only
    visible in the output.
    """
    def _side_effect(work_dir, *_args, **_kwargs):
        result_dir = os.path.join(work_dir, "result")
        os.makedirs(result_dir, exist_ok=True)
        with open(os.path.join(result_dir, "agent_result.json"), "w") as f:
            json.dump({
                "success": False,
                "summary": "agent_result.json not written by Claude Code (exit code 1)",
            }, f)
        return 1, AUTH_401

    return _side_effect


class TestAuthFailureInPipeline:

    def _run(self, mocker, tmp_path):
        mocker.patch("src.agent_orchestrator._clone_repos", return_value=True)
        mocker.patch("src.agent_orchestrator._checkout_branches",
                     return_value="a10s")
        mocker.patch("src.agent_orchestrator._checkout_reference_branch",
                     return_value=None)
        mocker.patch("src.agent_orchestrator._run_container",
                     side_effect=_fake_auth_failed_container())
        self.mock_push = mocker.patch("src.agent_orchestrator._commit_and_push")
        self.mock_generic = mocker.patch("src.agent_orchestrator._send_slack")
        self.mock_auth = mocker.patch("src.agent_orchestrator._send_auth_slack")
        self.log_path = tmp_path / "agent_runs.jsonl"

        run_pipeline(
            "glibc", "c10s",
            {"error_type": "ActionNotAppliedError", "message": "test"},
            log_path=str(self.log_path),
        )

    def test_sends_relogin_alert_instead_of_generic(self, mocker, tmp_path):
        self._run(mocker, tmp_path)

        self.mock_auth.assert_called_once()
        self.mock_generic.assert_not_called()

    def test_alert_names_the_package(self, mocker, tmp_path):
        self._run(mocker, tmp_path)

        args = self.mock_auth.call_args[0]
        assert args[2] == "glibc"
        assert args[3] == "c10s"

    def test_fallback_result_does_not_mask_auth_failure(self, mocker, tmp_path):
        """The logged summary must say re-login, not the entrypoint fallback."""
        self._run(mocker, tmp_path)

        record = json.loads(self.log_path.read_text().strip())
        assert record["success"] is False
        assert "not authenticated" in record["summary"]
        assert "re-login" in record["summary"].lower()

    def test_nothing_is_pushed(self, mocker, tmp_path):
        self._run(mocker, tmp_path)

        self.mock_push.assert_not_called()

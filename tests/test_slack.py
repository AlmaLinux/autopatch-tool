"""Tests for Slack message rendering (src/tools/slack.py).

The module-level ``client`` is a WebClient built with no token (the token
file is absent in CI), so we just patch ``chat_postMessage`` and inspect the
rendered ``text`` — no network calls happen.
"""

from src.tools import slack


def _capture(mocker):
    return mocker.patch.object(slack.client, "chat_postMessage")


class TestAgentResultMessage:

    def test_pr_blocked_message(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_result_message(
            "qemu-kvm", "c9-beta", success=True, summary="fixed",
            branch_name="agent-fix/a9-beta-123", config_branch="a9-beta",
            pr_url=None, pr_blocked="a9-beta",
        )

        text = mock_post.call_args[1]["text"]
        assert "could NOT create" in text
        assert "`a9-beta`" in text
        assert "agent-fix/a9-beta-123" in text
        # Must not emit a (broken) compare link to the non-existent branch.
        assert "compare" not in text

    def test_success_with_pr_url(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_result_message(
            "httpd", "c9", success=True, summary="ok",
            branch_name="agent-fix/a9-1", pr_url="http://pr",
        )

        text = mock_post.call_args[1]["text"]
        assert "PR: http://pr" in text

    def test_success_without_pr_falls_back_to_compare(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_result_message(
            "httpd", "c9", success=True, summary="ok",
            branch_name="agent-fix/a9-1", config_branch="a9",
        )

        text = mock_post.call_args[1]["text"]
        assert "Create PR:" in text
        assert "compare/a9...agent-fix/a9-1" in text


class TestAgentDeprecateMessage:

    def test_proposes_the_rename(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_deprecate_message(
            "firefox", "c9", "a9", summary="upstream ships both changes",
        )

        text = mock_post.call_args[1]["text"]
        assert "rename `a9` to `a9-deprecated`" in text
        assert "upstream ships both changes" in text
        assert "No PR was opened" in text
        assert "autopatch/firefox/branches" in text
        assert "dry-run" not in text

    def test_dry_run_is_marked(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_deprecate_message(
            "firefox", "c9", "a9", summary="x", dry_run=True,
        )

        assert mock_post.call_args[1]["text"].startswith("[dry-run] ")


    def test_reason_for_not_renaming_is_shown(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_deprecate_message(
            "mysql8.4", "c10s", "a10s", summary="x",
            not_renamed_reason="rename failed: HTTP 403: forbidden",
        )

        text = mock_post.call_args[1]["text"]
        assert "rename `a10s` to `a10s-deprecated`" in text
        assert "Not renamed automatically: rename failed: HTTP 403: forbidden" in text

    def test_no_reason_line_without_reason(self, mocker):
        mock_post = _capture(mocker)
        slack.agent_deprecate_message("firefox", "c9", "a9", summary="x")
        assert "Not renamed automatically" not in mock_post.call_args[1]["text"]


class TestAgentDeprecatedMessage:

    def test_reports_the_rename(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_deprecated_message(
            "mysql8.4", "c10s", "a10s",
            summary="upstream added riscv64 support itself", confidence=0.95,
        )

        text = mock_post.call_args[1]["text"]
        assert text.startswith(
            "Agent deprecated the autopatch config of `mysql8.4`: renamed "
            "`a10s` to `a10s-deprecated`")
        assert "(agent confidence 0.95)" in text
        assert "Why: upstream added riscv64 support itself" in text
        assert "triggers no webhook" in text
        assert "https://git.almalinux.org/autopatch/mysql8.4/branches" in text
        assert "proposes" not in text

    def test_without_confidence(self, mocker):
        mock_post = _capture(mocker)
        slack.agent_deprecated_message("p", "c9", "a9", summary="x")
        assert "confidence" not in mock_post.call_args[1]["text"]


class TestAgentAuthFailedMessage:
    """The alert must name the remedy for the credential actually in use."""

    def test_token_auth_asks_for_a_new_setup_token(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_auth_failed_message(
            auth_volume="claude-auth",
            image="localhost/autopatch-agent:latest",
            package="glibc",
            branch="c10s",
            token_file="/etc/sysconfig/almalinux-autopatch-claude",
        )

        text = mock_post.call_args[1]["text"]
        assert "glibc" in text
        assert "claude setup-token" in text
        assert "claude_code_oauth_token" in text
        assert "/etc/sysconfig/almalinux-autopatch-claude" in text
        # The volume login is the wrong instruction here.
        assert "podman run -it" not in text

    def test_volume_session_asks_for_a_relogin(self, mocker):
        mock_post = _capture(mocker)

        slack.agent_auth_failed_message(
            auth_volume="claude-auth",
            image="localhost/autopatch-agent:latest",
        )

        text = mock_post.call_args[1]["text"]
        assert "podman run -it -v claude-auth:/home/agent/.claude" in text
        assert "login" in text
        assert "setup-token" not in text

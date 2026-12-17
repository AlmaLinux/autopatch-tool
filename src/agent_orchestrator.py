"""
Host-side agent orchestrator.

Runs as a background process spawned by fire_agent().  Handles the full
pipeline: clone repos via SSH, run the container (blocking), read the
result, commit and push the fix branch (SSH), write JSONL log, send
Slack notification via the existing tools.slack module.

The container gets no autopatch credentials — only the Claude Code
authentication (a `claude setup-token` token, or the auth volume as a
fallback) and the mounted work directory.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

AGENT_LOG_DIR = "/var/log/autopatch/agent"
WORK_DIR_TTL_SEC = 3600
# Large dist-git repos (rpms/kernel) take 1.5-3 minutes to clone on the server,
# longer while debranding runs clone the same repo in parallel.
CLONE_TIMEOUT_SEC = 900

# What Claude Code prints when the stored OAuth session can no longer be used.
# Matched against container output because the entrypoint still writes a
# fallback agent_result.json in that case, which otherwise hides the cause
# behind a generic "agent_result.json not written" summary.
#
# The access token is short-lived by design (it is refreshed silently on use),
# so its expiry timestamp says nothing about health — only a real API call
# distinguishes a session that still refreshes from one that is dead.
AUTH_FAILURE_MARKERS = (
    "oauth access token has expired",
    "failed to authenticate. api error: 401",
    "please run /login",
    "invalid api key",
)

# Long-lived token produced by `claude setup-token`. Claude Code reads it from
# the environment, so with it the container needs neither an interactive
# `claude login` nor a session in the auth volume.
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

# The same file the systemd units load with EnvironmentFile=, so a hand-started
# orchestrator authenticates exactly like the service does.
DEFAULT_TOKEN_FILE = "/etc/sysconfig/almalinux-autopatch-claude"

try:
    from autopatch.tools.logger import logger
    from autopatch.tools.tools import run_command
    from autopatch.tools.retry import (
        GITEA_TIMEOUT,
        gitea_session,
        retry_git_command,
    )
    from autopatch.tools.branch import (
        resolve_config_branch,
        strip_beta,
        get_sibling_branches,
        is_config_branch,
        AGENT_FIX_BRANCH_PREFIX,
    )
    import autopatch.tools.slack as tools_slack
except ImportError:
    import logging

    logger = logging.getLogger("agent_orchestrator")
    logging.basicConfig(level=logging.INFO)
    try:
        from tools.tools import run_command
    except ImportError:
        run_command = None
    try:
        from tools.retry import (
            GITEA_TIMEOUT,
            gitea_session,
            retry_git_command,
        )
    except ImportError:
        # Without the retry helpers: one attempt, as before they existed.
        GITEA_TIMEOUT = 30

        def gitea_session(post: bool = False) -> requests.Session:
            return requests.Session()

        def retry_git_command(run, *args, **kwargs):
            return run()
    try:
        from tools.branch import (
            resolve_config_branch,
            strip_beta,
            get_sibling_branches,
            is_config_branch,
            AGENT_FIX_BRANCH_PREFIX,
        )
    except ImportError:
        resolve_config_branch = None
        strip_beta = None
        get_sibling_branches = None
        is_config_branch = None
        AGENT_FIX_BRANCH_PREFIX = "agent-fix/"
    try:
        import tools.slack as tools_slack
    except ImportError:
        tools_slack = None


def token_file_path() -> str:
    """Absolute path of the file holding the setup-token value."""
    return os.path.expanduser(
        os.environ.get("AGENT_TOKEN_FILE") or DEFAULT_TOKEN_FILE
    )


def oauth_token() -> str | None:
    """The setup-token value, or None when only the volume session exists.

    Environment first — that is how systemd passes it in — with the file as a
    fallback for manual runs.
    """
    token = os.environ.get(OAUTH_TOKEN_ENV, "").strip()
    if token:
        return token

    try:
        with open(token_file_path(), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return None

    for line in lines:
        line = line.strip()
        if line.startswith(f"{OAUTH_TOKEN_ENV}="):
            return line.split("=", 1)[1].strip().strip("\"'") or None
    return None


def _add_token_env(cmd: list[str]) -> dict[str, str]:
    """Append the token pass-through to cmd, return the env to run it with.

    The token is passed by name only (`-e VAR`, not `-e VAR=value`): the value
    would otherwise be visible in `ps` output and in podman's own logging.
    """
    env = dict(os.environ)
    token = oauth_token()
    if token:
        cmd += ["-e", OAUTH_TOKEN_ENV]
        env[OAUTH_TOKEN_ENV] = token
    return env



def _clone_repos(work_dir: str, package: str) -> bool:
    """Clone autopatch and rpms repos via SSH into work_dir."""
    for ns in ("autopatch", "rpms"):
        dest = os.path.join(work_dir, ns, package)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        url = f"git@git.almalinux.org:{ns}/{package}.git"
        result = retry_git_command(
            lambda: run_command(
                ["git", "clone", url, dest],
                raise_on_failure=False,
                timeout=CLONE_TIMEOUT_SEC,
            ),
            f"git clone {url}",
            # git refuses to clone into a non-empty directory.
            before_retry=lambda: shutil.rmtree(dest, ignore_errors=True),
        )
        if result is None:
            # run_command swallows the exception (a timeout, most often) and
            # returns None, so name it here or the run log has no reason.
            logger.error(
                "Cloning %s failed or timed out after %ss", url, CLONE_TIMEOUT_SEC,
            )
            return False
        if result.returncode != 0:
            logger.error("Cloning %s failed: %s", url, result.stderr.strip())
            return False
    return True


def _fix_volume_permissions(work_dir: str, package: str) -> None:
    """Make all mounted dirs writable by the container's agent user (UID 1000)."""
    for path in (
        os.path.join(work_dir, "autopatch", package),
        os.path.join(work_dir, "rpms", package),
        os.path.join(work_dir, "autopatch_ref", package),
        os.path.join(work_dir, "result"),
    ):
        if os.path.exists(path):
            run_command(
                ["chown", "-R", "1000:1000", path],
                raise_on_failure=False,
            )


def _checkout_branches(
    work_dir: str, package: str, branch: str, config_branch: str,
) -> str | None:
    """Checkout the correct branches after cloning.

    Returns the resolved config_branch on success, None on failure.
    For autopatch repo: tries config_branch, falls back to stripping '-beta'.
    For rpms repo: checks out the original webhook branch.
    """
    autopatch_dir = os.path.join(work_dir, "autopatch", package)
    rpms_dir = os.path.join(work_dir, "rpms", package)

    result = run_command(
        ["git", "checkout", config_branch],
        cwd=autopatch_dir, raise_on_failure=False,
    )
    if result is None or result.returncode != 0:
        if "-beta" in config_branch:
            fallback = strip_beta(config_branch)
            logger.info(
                "Branch %s not found in autopatch repo, trying %s",
                config_branch, fallback,
            )
            result = run_command(
                ["git", "checkout", fallback],
                cwd=autopatch_dir, raise_on_failure=False,
            )
            if result is None or result.returncode != 0:
                logger.error("Branch %s also not found", fallback)
                return None
            config_branch = fallback
        else:
            logger.error("Branch %s not found in autopatch repo", config_branch)
            return None

    result = run_command(
        ["git", "checkout", branch],
        cwd=rpms_dir, raise_on_failure=False,
    )
    if result is None or result.returncode != 0:
        logger.error("Branch %s not found in rpms repo", branch)
        return None

    return config_branch


def _checkout_reference_branch(
    work_dir: str, package: str, config_branch: str,
) -> str | None:
    """Prepare a sibling branch as read-only reference for the agent.

    The orchestrator only makes the data available — the actual comparison
    and fix detection happens inside the agent container (Claude Code).
    Tries siblings in priority order (stream first, then stable/beta) and
    returns the first one that exists in the repo.
    """
    siblings = get_sibling_branches(config_branch)
    if not siblings:
        return None

    autopatch_dir = os.path.join(work_dir, "autopatch", package)

    result = run_command(
        ["git", "branch", "-a"],
        cwd=autopatch_dir, raise_on_failure=False,
    )
    if result is None or result.returncode != 0:
        return None
    remote_branches = result.stdout

    for sibling in siblings:
        if sibling not in remote_branches:
            logger.info(
                "Sibling branch %s not found in autopatch repo, trying next",
                sibling,
            )
            continue

        ref_dir = os.path.join(work_dir, "autopatch_ref", package)
        os.makedirs(os.path.dirname(ref_dir), exist_ok=True)
        wt_result = run_command(
            ["git", "worktree", "add", ref_dir, sibling],
            cwd=autopatch_dir, raise_on_failure=False,
        )
        if wt_result is None or wt_result.returncode != 0:
            logger.warning("Failed to create worktree for reference branch %s", sibling)
            continue

        logger.info("Checked out reference branch %s into %s", sibling, ref_dir)
        return sibling

    logger.info("No sibling branches found for %s", config_branch)
    return None


def _stream_to_logger_and_file(stream, log_file, prefix=""):
    """Read a stream line-by-line, writing to both logger and a file."""
    try:
        for line in stream:
            line_stripped = line.rstrip("\n")
            if prefix:
                logger.info("%s %s", prefix, line_stripped)
            else:
                logger.info(line_stripped)
            log_file.write(line)
            log_file.flush()
    except Exception:
        pass


def _run_container(
    work_dir: str,
    package: str,
    branch: str,
    config_branch: str,
    dry_run: str,
    image: str,
    auth_volume: str,
    timeout: int,
    reference_branch: str | None = None,
) -> tuple[int, str]:
    """Run the agent container (blocking), streaming output to logger and file.

    Returns (exit_code, full_stdout).
    """
    cmd = [
        "podman", "run", "--rm",
        "--security-opt", "label=disable",
        "-e", f"PACKAGE={package}",
        "-e", f"BRANCH={branch}",
        "-e", f"CONFIG_BRANCH={config_branch}",
        "-e", f"DRY_RUN={dry_run}",
        "-v", f"{auth_volume}:/home/agent/.claude",
        "-v", f"{work_dir}/autopatch/{package}:/workspace/autopatch/{package}:z",
        "-v", f"{work_dir}/rpms/{package}:/workspace/rpms/{package}:z",
        "-v", f"{work_dir}/error_context.json:/workspace/error_context.json:ro,z",
        "-v", f"{work_dir}/result:/workspace/result:z",
    ]

    if reference_branch:
        ref_dir = os.path.join(work_dir, "autopatch_ref", package)
        if os.path.isdir(ref_dir):
            cmd += [
                "-e", f"REFERENCE_BRANCH={reference_branch}",
                "-v", f"{ref_dir}:/workspace/autopatch_ref/{package}:ro,z",
            ]

    run_env = _add_token_env(cmd)
    cmd.append(image)

    log_dir = os.path.join(AGENT_LOG_DIR, package)
    os.makedirs(log_dir, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_branch = branch.replace("/", "_")
    stdout_path = os.path.join(log_dir, f"{timestamp}_{safe_branch}_stdout.log")
    stderr_path = os.path.join(log_dir, f"{timestamp}_{safe_branch}_stderr.log")

    logger.info("Container stdout log: %s", stdout_path)

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=run_env,
    )

    with open(stdout_path, "w", encoding="utf-8") as out_f, \
         open(stderr_path, "w", encoding="utf-8") as err_f:
        out_thread = threading.Thread(
            target=_stream_to_logger_and_file,
            args=(proc.stdout, out_f, f"[{package}]"),
        )
        err_thread = threading.Thread(
            target=_stream_to_logger_and_file,
            args=(proc.stderr, err_f, f"[{package} stderr]"),
        )
        out_thread.start()
        err_thread.start()

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.error("Container timed out after %ds, killing", timeout)
            proc.kill()
            proc.wait()

        out_thread.join(timeout=5)
        err_thread.join(timeout=5)

    with open(stdout_path, encoding="utf-8") as f:
        full_stdout = f.read()

    return proc.returncode, full_stdout


def is_auth_failure(output: str) -> bool:
    """True if container output shows the Claude Code session is unusable.

    Deliberately narrow: a rate limit or a network error is not an auth
    problem and must not trigger a re-login alert.
    """
    lowered = output.lower()
    return any(marker in lowered for marker in AUTH_FAILURE_MARKERS)


def check_auth(
    image: str = "localhost/autopatch-agent:latest",
    auth_volume: str = "claude-auth",
    timeout: int = 120,
) -> bool:
    """Probe whether the stored Claude Code session still works.

    Runs the smallest possible real request through the container, since the
    stored expiry timestamp cannot tell an idle-but-refreshable session apart
    from a dead one. Returns True when authentication succeeds.

    Anything that is not recognisably an auth failure (rate limit, network,
    missing image) is reported as healthy: this feeds an alert, and crying
    "re-login" over an unrelated outage would train people to ignore it.
    """
    cmd = [
        "podman", "run", "--rm",
        "--security-opt", "label=disable",
        "-v", f"{auth_volume}:/home/agent/.claude",
    ]
    run_env = _add_token_env(cmd)
    cmd += [
        "--entrypoint", "claude",
        image,
        "-p", "Reply with the single word OK.",
    ]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env=run_env,
        )
    except subprocess.TimeoutExpired:
        logger.error("Auth probe timed out after %ds", timeout)
        return True
    except OSError as exc:
        logger.error("Auth probe could not run: %s", exc)
        return True

    output = (proc.stdout or "") + (proc.stderr or "")
    if is_auth_failure(output):
        logger.error("Auth probe failed: session needs re-login")
        return False

    if proc.returncode != 0:
        logger.warning(
            "Auth probe exited %d without an auth error, treating as healthy: %s",
            proc.returncode, output.strip()[:200],
        )
    else:
        logger.info("Auth probe OK")
    return True


def _commit_and_push(
    work_dir: str,
    package: str,
    branch: str,
    config_branch: str,
    result_data: dict,
    pr_target_branch: str | None = None,
) -> str | None:
    """Commit changes and push a fix branch via SSH. Returns the branch name."""
    autopatch_dir = os.path.join(work_dir, "autopatch", package)

    run_command(
        ["git", "config", "--global", "--add",
         "safe.directory", autopatch_dir],
        raise_on_failure=False,
    )

    target = pr_target_branch or config_branch
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    branch_name = f"{AGENT_FIX_BRANCH_PREFIX}{target}-{timestamp}"

    run_command(["git", "checkout", "-b", branch_name], cwd=autopatch_dir)
    run_command(["git", "add", "-A"], cwd=autopatch_dir)

    summary = result_data.get("summary", "auto-fix")[:200]
    commit_msg = (
        f"fix(autopatch): auto-fix for {package} on {branch}\n\n{summary}"
    )
    commit_result = run_command(
        ["git", "commit", "-m", commit_msg],
        cwd=autopatch_dir, raise_on_failure=False,
    )
    if commit_result is None or commit_result.returncode != 0:
        return None

    push_result = retry_git_command(
        lambda: run_command(
            ["git", "push", "origin", branch_name],
            cwd=autopatch_dir, raise_on_failure=False, timeout=60,
        ),
        f"git push origin {branch_name}",
    )
    if push_result is None or push_result.returncode != 0:
        return None

    return branch_name


def _ensure_remote_branch(
    work_dir: str, package: str, target_branch: str, source_branch: str,
) -> bool:
    """Create target_branch from source_branch on remote if they differ.

    Used when e.g. a9-beta doesn't exist — creates it from a9 so the PR
    can target a9-beta.
    """
    if target_branch == source_branch:
        return True

    autopatch_dir = os.path.join(work_dir, "autopatch", package)

    result = run_command(
        ["git", "checkout", source_branch],
        cwd=autopatch_dir, raise_on_failure=False,
    )
    if result is None or result.returncode != 0:
        logger.error("Cannot checkout %s to create %s", source_branch, target_branch)
        return False

    result = run_command(
        ["git", "checkout", "-b", target_branch],
        cwd=autopatch_dir, raise_on_failure=False,
    )
    if result is None or result.returncode != 0:
        logger.error("Cannot create branch %s", target_branch)
        return False

    push_result = retry_git_command(
        lambda: run_command(
            ["git", "push", "origin", target_branch],
            cwd=autopatch_dir, raise_on_failure=False, timeout=60,
        ),
        f"git push origin {target_branch}",
    )
    if push_result is None or push_result.returncode != 0:
        logger.error("Cannot push branch %s", target_branch)
        return False

    logger.info("Created remote branch %s from %s", target_branch, source_branch)
    return True


GITEA_API_BASE = "https://git.almalinux.org/api/v1"


# Matches inline enumerations like " (1) ", "(2) ", " (3)\n" inside prose.
_INLINE_ENUM_RE = re.compile(r"\s*\((\d+)\)\s+")


def _normalize_analysis(text: str) -> str:
    """Render the agent's `analysis` as clean Markdown.

    The agent is asked to format `analysis` as a Markdown list, but older runs
    (and occasional lapses) emit a single prose paragraph with inline numbering
    like ``... refactored: (1) foo, (2) bar, (3) baz``. Markdown shows that as
    one run-on line, so we turn such enumerations into a numbered list. Text
    that already uses list markers, or has no enumeration, is left untouched.
    """
    stripped = text.strip()
    if not stripped:
        return stripped
    # Already a Markdown list -> leave as-is.
    if re.search(r"(?m)^\s*([-*]|\d+\.)\s+", stripped):
        return stripped
    # parts = [intro, '1', item1, '2', item2, ...]
    parts = _INLINE_ENUM_RE.split(stripped)
    # Need an intro plus at least two numbered items to be confident.
    if len(parts) < 5 or parts[1] != "1":
        return stripped
    intro = parts[0].rstrip()
    items = [
        f"{parts[i]}. {parts[i + 1].strip().rstrip(',;').strip()}"
        for i in range(1, len(parts) - 1, 2)
        if parts[i + 1].strip()
    ]
    out = [intro, ""] if intro else []
    out.extend(items)
    return "\n".join(out)


def _format_pr_body(
    package: str,
    branch: str,
    result_data: dict,
    error_context: dict,
) -> str:
    """Build a detailed PR body from agent result and error context."""
    lines = ["Automated fix by autopatch agent.", ""]

    summary = result_data.get("summary", "N/A")
    lines.append(f"**Summary:** {summary}")

    analysis = result_data.get("analysis")
    if analysis:
        lines += ["", "### Root cause", _normalize_analysis(analysis)]

    error_type = error_context.get("error_type")
    traceback_str = error_context.get("traceback")
    if error_type or traceback_str:
        lines += ["", "### Original error"]
        if error_type:
            lines.append(f"**Type:** `{error_type}`")
        if traceback_str:
            tb = traceback_str.strip()
            if len(tb) > 2000:
                tb = tb[-2000:]
            lines += ["", "```", tb, "```"]

    lines += [
        "",
        "---",
        f"Package: `{package}` | Webhook branch: `{branch}`",
    ]

    return "\n".join(lines)


def _create_pull_request(
    package: str,
    branch_name: str,
    config_branch: str,
    result_data: dict,
    *,
    error_context: dict | None = None,
    webhook_branch: str | None = None,
) -> str | None:
    """Create a pull request on Gitea via API. Returns the PR URL or None."""
    token = os.environ.get("GITEA_TOKEN")
    if not token:
        logger.warning("GITEA_TOKEN not set, skipping PR creation")
        return None

    title = f"fix(autopatch): {result_data.get('summary', 'auto-fix')[:120]}"
    body = _format_pr_body(
        package,
        webhook_branch or config_branch,
        result_data,
        error_context or {},
    )

    url = f"{GITEA_API_BASE}/repos/autopatch/{package}/pulls"
    payload = {
        "title": title,
        "head": branch_name,
        "base": config_branch,
        "body": body,
    }
    headers = {
        "Authorization": f"token {token}",
        "Content-Type": "application/json",
    }

    try:
        # Retries a POST only when Gitea surely did not act on it; see
        # tools.retry.gitea_session.
        with gitea_session(post=True) as session:
            resp = session.post(
                url, json=payload, headers=headers, timeout=GITEA_TIMEOUT,
            )
        if resp.status_code == 201:
            pr_url = resp.json().get("html_url", "")
            logger.info("Created PR: %s", pr_url)
            return pr_url
        logger.error(
            "Gitea PR creation failed: %s %s", resp.status_code, resp.text[:500],
        )
    except requests.RequestException as exc:
        logger.error("Gitea PR request failed: %s", exc)

    return None


# Automatic deprecation of a config branch with nothing left to patch.
#
# When the agent returns ``"deprecate": true``, the orchestrator renames the
# config branch (a10s -> a10s-deprecated) itself through the Gitea API, instead
# of only proposing the rename in Slack. find_config_branch() then no longer
# finds a config for the webhook branch, so later imports are left unpatched.
# A rename is easy to undo (rename it back), and Gitea fires no webhook for it,
# so nothing is debranded or rebuilt as a side effect, either way.
#
# The rename only happens when every guard in _auto_deprecate_blocker() and
# _rename_config_branch() passes; otherwise the Slack proposal is sent as
# before, with the reason the branch was not renamed.
AUTO_DEPRECATE_ENV = "AGENT_AUTO_DEPRECATE"
DEPRECATE_MIN_CONFIDENCE_ENV = "AGENT_DEPRECATE_MIN_CONFIDENCE"
DEFAULT_DEPRECATE_MIN_CONFIDENCE = 0.9
DEPRECATED_SUFFIX = "-deprecated"

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def auto_deprecate_enabled() -> bool:
    """True unless AGENT_AUTO_DEPRECATE is set to a false value.

    On by default: the confidence threshold is the real gate, and an agent
    that reports no confidence never renames anything.
    """
    value = os.environ.get(AUTO_DEPRECATE_ENV, "true").strip().lower()
    return value not in _FALSE_VALUES


def deprecate_min_confidence() -> float:
    """Lowest agent confidence that allows an automatic rename.

    A value that is not a number in [0, 1] falls back to the default rather
    than to 0, which would rename on any confidence at all.
    """
    raw = os.environ.get(DEPRECATE_MIN_CONFIDENCE_ENV, "").strip()
    if not raw:
        return DEFAULT_DEPRECATE_MIN_CONFIDENCE
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 0.0 <= value <= 1.0:
        logger.warning(
            "Ignoring %s=%r: not a number between 0 and 1, using %s",
            DEPRECATE_MIN_CONFIDENCE_ENV, raw, DEFAULT_DEPRECATE_MIN_CONFIDENCE,
        )
        return DEFAULT_DEPRECATE_MIN_CONFIDENCE
    return value


def parse_confidence(value) -> float | None:
    """The agent's ``confidence`` as a float in [0, 1], or None if unusable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not 0.0 <= value <= 1.0:
        return None
    return value


def _auto_deprecate_blocker(
    result_data: dict,
    config_branch: str,
    pr_target_branch: str,
) -> str | None:
    """Why the config branch must not be renamed automatically, or None.

    Checks only what is known locally; the Gitea-side checks are in
    _rename_config_branch().
    """
    if not auto_deprecate_enabled():
        return f"automatic deprecation is disabled ({AUTO_DEPRECATE_ENV})"

    # Only the config branch this webhook maps to. When a9-beta is missing,
    # the run falls back to a9, which also serves c9: the agent judged the
    # c9-beta import only, so retiring a9 could drop patches c9 still needs.
    if config_branch != pr_target_branch:
        return (
            f"`{config_branch}` is the fallback config for `{pr_target_branch}` "
            f"and also serves other branches"
        )
    if is_config_branch is None or not is_config_branch(config_branch):
        return f"`{config_branch}` is not an autopatch config branch name"

    confidence = parse_confidence(result_data.get("confidence"))
    if confidence is None:
        return "the agent reported no confidence"
    threshold = deprecate_min_confidence()
    if confidence < threshold:
        return (
            f"agent confidence {confidence:.2f} is below the "
            f"{threshold:.2f} threshold"
        )
    return None


def _local_branch_sha(
    work_dir: str, package: str, config_branch: str,
) -> str | None:
    """Commit of config_branch as cloned, i.e. the config the agent judged."""
    autopatch_dir = os.path.join(work_dir, "autopatch", package)
    result = run_command(
        ["git", "rev-parse", f"refs/remotes/origin/{config_branch}"],
        cwd=autopatch_dir, raise_on_failure=False,
    )
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _gitea_error(resp: requests.Response) -> str:
    """Short "HTTP <status>: <message>" text of a failed Gitea answer."""
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = str(body.get("message") or "")
    except ValueError:
        pass
    if not detail:
        detail = (resp.text or "").strip()
    detail = detail[:300]
    return f"HTTP {resp.status_code}: {detail}" if detail else f"HTTP {resp.status_code}"


def _rename_config_branch(
    package: str,
    config_branch: str,
    expected_sha: str | None,
) -> str | None:
    """Rename config_branch to its -deprecated name via the Gitea API.

    Returns None on success, or the reason the branch was not renamed. Refuses
    when the -deprecated name is taken, and when the branch moved since it was
    cloned (someone pushed a fix while the agent was deciding).
    """
    token = os.environ.get("GITEA_TOKEN")
    if not token:
        return "GITEA_TOKEN is not set"
    if not expected_sha:
        return f"could not read the cloned commit of `{config_branch}`"

    new_name = f"{config_branch}{DEPRECATED_SUFFIX}"
    base = f"{GITEA_API_BASE}/repos/autopatch/{quote(package, safe='')}/branches"
    headers = {
        "Authorization": f"token {token}",
        "Content-Type": "application/json",
    }

    try:
        # GETs retry transient failures. The PATCH is not retried
        # (urllib3 does not retry PATCH by default): after a timeout it may
        # have been applied, and a retry would then fail with 404 anyway.
        with gitea_session() as session:
            resp = session.get(
                f"{base}/{quote(config_branch, safe='')}",
                headers=headers, timeout=GITEA_TIMEOUT,
            )
            if resp.status_code != 200:
                return f"reading `{config_branch}` failed: {_gitea_error(resp)}"
            body = resp.json()
            commit = body.get("commit") if isinstance(body, dict) else None
            remote_sha = commit.get("id") if isinstance(commit, dict) else None
            if remote_sha != expected_sha:
                return (
                    f"`{config_branch}` changed since the agent analysed it "
                    f"({str(expected_sha)[:12]} -> {str(remote_sha)[:12]})"
                )

            resp = session.get(
                f"{base}/{quote(new_name, safe='')}",
                headers=headers, timeout=GITEA_TIMEOUT,
            )
            if resp.status_code == 200:
                return f"`{new_name}` already exists"
            if resp.status_code != 404:
                return f"checking `{new_name}` failed: {_gitea_error(resp)}"

            resp = session.patch(
                f"{base}/{quote(config_branch, safe='')}",
                json={"name": new_name},
                headers=headers, timeout=GITEA_TIMEOUT,
            )
            if resp.status_code not in (200, 204):
                return f"rename failed: {_gitea_error(resp)}"
    except (requests.RequestException, ValueError) as exc:
        # ValueError: a 200 answer whose body is not JSON.
        return f"Gitea request failed: {exc}"

    logger.info(
        "Renamed autopatch/%s branch %s to %s", package, config_branch, new_name,
    )
    return None


def _auto_deprecate(
    work_dir: str,
    package: str,
    config_branch: str,
    pr_target_branch: str,
    result_data: dict,
    dry_run: bool,
) -> tuple[bool, str | None]:
    """Try to rename the config branch the agent wants deprecated.

    Returns ``(renamed, reason)``: reason says why the branch was not renamed,
    for the Slack proposal; it is None when renamed and on a dry run, where
    the "[dry-run]" mark already says it.
    """
    if dry_run:
        return False, None

    blocker = _auto_deprecate_blocker(result_data, config_branch,
                                      pr_target_branch)
    if blocker is None:
        expected_sha = _local_branch_sha(work_dir, package, config_branch)
        blocker = _rename_config_branch(package, config_branch, expected_sha)
    if blocker is None:
        return True, None

    logger.info(
        "Not renaming %s of %s automatically: %s",
        config_branch, package, blocker,
    )
    return False, blocker


def _write_log(
    log_path: str,
    package: str,
    branch: str,
    result_data: dict,
    error_context: dict,
    branch_name: str | None,
    dry_run: bool,
    start_ts: str,
    pr_url: str | None = None,
    deprecated_branch: str | None = None,
) -> None:
    """Append a JSONL log entry.

    ``deprecated_branch`` is the new name of a config branch the run renamed.
    """
    duration = 0
    if start_ts:
        try:
            start = datetime.fromisoformat(start_ts)
            duration = (datetime.now(timezone.utc) - start).total_seconds()
        except (ValueError, TypeError):
            pass

    entry = {
        "package": package,
        "branch": branch,
        "success": result_data.get("success", False),
        "deprecate": bool(result_data.get("deprecate")),
        "confidence": parse_confidence(result_data.get("confidence")),
        "deprecated_branch": deprecated_branch,
        "branch_name": branch_name,
        "pr_url": pr_url,
        "summary": result_data.get("summary", ""),
        "duration_sec": round(duration),
        "error_type": error_context.get("error_type"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
    }
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _send_slack(
    package: str,
    branch: str,
    result_data: dict,
    branch_name: str | None,
    dry_run: bool,
    config_branch: str | None = None,
    pr_url: str | None = None,
    pr_blocked: str | None = None,
) -> None:
    """Send Slack notification via the existing tools.slack module.

    ``pr_blocked`` is the intended PR target branch that could not be created
    (e.g. ``a9-beta``); when set, the message tells maintainers the fix was
    pushed but the PR was deliberately not opened.
    """
    if tools_slack is None:
        logger.warning("tools.slack not available, skipping notification")
        return

    try:
        tools_slack.agent_result_message(
            package=package,
            branch=branch,
            success=result_data.get("success", False),
            summary=result_data.get("summary", "unknown"),
            branch_name=branch_name,
            dry_run=dry_run,
            config_branch=config_branch,
            pr_url=pr_url,
            pr_blocked=pr_blocked,
        )
    except Exception as exc:
        logger.error("Slack notification failed: %s", exc)


def _send_deprecate_slack(
    package: str,
    branch: str,
    config_branch: str,
    result_data: dict,
    dry_run: bool,
    renamed: bool = False,
    not_renamed_reason: str | None = None,
) -> None:
    """Report the deprecation of *config_branch*, replacing the generic
    agent-result message.

    With ``renamed`` the branch was already renamed to its ``-deprecated``
    name; otherwise the message proposes the rename, with
    ``not_renamed_reason`` saying why it was not done automatically."""
    if tools_slack is None:
        logger.warning("tools.slack not available, skipping notification")
        return

    summary = result_data.get("summary", "unknown")
    try:
        if renamed:
            tools_slack.agent_deprecated_message(
                package=package,
                branch=branch,
                config_branch=config_branch,
                summary=summary,
                confidence=parse_confidence(result_data.get("confidence")),
            )
        else:
            tools_slack.agent_deprecate_message(
                package=package,
                branch=branch,
                config_branch=config_branch,
                summary=summary,
                dry_run=dry_run,
                not_renamed_reason=not_renamed_reason,
            )
    except Exception as exc:
        logger.error("Slack notification failed: %s", exc)


def _send_auth_slack(
    auth_volume: str,
    image: str,
    package: str | None = None,
    branch: str | None = None,
) -> None:
    """Send the re-login alert, replacing the generic agent-failed message."""
    if tools_slack is None:
        logger.warning("tools.slack not available, skipping notification")
        return

    # Which credential is in use decides what a human has to do about it:
    # renew the token, or log in against the volume.
    token_file = token_file_path() if oauth_token() else None

    try:
        tools_slack.agent_auth_failed_message(
            auth_volume=auth_volume,
            image=image,
            package=package,
            branch=branch,
            token_file=token_file,
        )
    except Exception as exc:
        logger.error("Slack notification failed: %s", exc)


def _remove_worktrees(work_dir: str) -> None:
    """Properly remove any git worktrees before deleting the work dir."""
    autopatch_dir_parent = os.path.join(work_dir, "autopatch")
    ref_dir_parent = os.path.join(work_dir, "autopatch_ref")
    if not os.path.isdir(ref_dir_parent):
        return
    for pkg in os.listdir(ref_dir_parent):
        ref_path = os.path.join(ref_dir_parent, pkg)
        main_repo = os.path.join(autopatch_dir_parent, pkg)
        if os.path.isdir(main_repo):
            run_command(
                ["git", "worktree", "remove", "--force", ref_path],
                cwd=main_repo, raise_on_failure=False,
            )


def _cleanup_old_workdirs() -> None:
    """Remove agent work dirs older than WORK_DIR_TTL_SEC from /tmp."""
    now = time.time()
    tmp = tempfile.gettempdir()
    for name in os.listdir(tmp):
        if not name.startswith("agent-work-"):
            continue
        path = os.path.join(tmp, name)
        try:
            age = now - os.path.getmtime(path)
            if age > WORK_DIR_TTL_SEC:
                _remove_worktrees(path)
                shutil.rmtree(path, ignore_errors=True)
                logger.info("Cleaned up old work dir %s (age=%ds)", path, int(age))
        except OSError:
            pass


def run_pipeline(
    package: str,
    branch: str,
    error_context: dict,
    image: str = "localhost/autopatch-agent:latest",
    auth_volume: str = "claude-auth",
    dry_run: str = "false",
    log_path: str = "/var/log/autopatch/agent_runs.jsonl",
    timeout: int = 600,
) -> None:
    """Full agent pipeline — intended to run in a background process."""
    _cleanup_old_workdirs()

    start_ts = datetime.now(timezone.utc).isoformat()
    is_dry_run = dry_run.lower() == "true"

    work_dir = tempfile.mkdtemp(prefix="agent-work-")
    result_dir = os.path.join(work_dir, "result")
    os.makedirs(result_dir, mode=0o777)

    try:
        with open(
            os.path.join(work_dir, "error_context.json"), "w", encoding="utf-8",
        ) as f:
            json.dump(error_context, f)

        logger.info("Cloning repos for %s/%s...", package, branch)
        if not _clone_repos(work_dir, package):
            result_data = {"success": False, "summary": "Failed to clone repos"}
            _write_log(log_path, package, branch, result_data, error_context,
                       None, is_dry_run, start_ts)
            _send_slack(package, branch, result_data, None, is_dry_run)
            return

        pr_target_branch = resolve_config_branch(branch)
        resolved = _checkout_branches(work_dir, package, branch, pr_target_branch)
        if resolved is None:
            result_data = {
                "success": False,
                "summary": f"Branch checkout failed (tried {pr_target_branch})",
            }
            _write_log(log_path, package, branch, result_data, error_context,
                       None, is_dry_run, start_ts)
            _send_slack(package, branch, result_data, None, is_dry_run)
            return
        config_branch = resolved
        logger.info(
            "Config branch: %s, PR target: %s (webhook: %s)",
            config_branch, pr_target_branch, branch,
        )

        reference_branch = _checkout_reference_branch(
            work_dir, package, config_branch,
        )
        if reference_branch:
            logger.info(
                "Reference branch %s available for comparison", reference_branch,
            )

        _fix_volume_permissions(work_dir, package)

        logger.info("Running agent container (work_dir=%s)...", work_dir)
        exit_code, container_stdout = _run_container(
            work_dir, package, branch, config_branch,
            dry_run, image, auth_volume, timeout,
            reference_branch=reference_branch,
        )
        logger.info("Container exited with code %d", exit_code)

        result_file = os.path.join(result_dir, "agent_result.json")
        # Checked before the result file: on an auth failure the entrypoint
        # still writes a fallback result, which would otherwise report this as
        # an ordinary "no fix produced" and hide that every run is now broken.
        auth_failed = exit_code != 0 and is_auth_failure(container_stdout)
        if auth_failed:
            result_data = {
                "success": False,
                "summary": (
                    "Claude Code session is not authenticated — re-login "
                    f"required (exit code {exit_code})"
                ),
            }
        elif os.path.exists(result_file):
            with open(result_file, encoding="utf-8") as f:
                result_data = json.load(f)
        elif "hit your limit" in container_stdout.lower():
            result_data = {
                "success": False,
                "summary": "Claude Code rate limit reached",
            }
        else:
            result_data = {
                "success": False,
                "summary": f"agent_result.json not found (exit code {exit_code})",
            }

        branch_name = None
        pr_url = None
        pr_blocked = None
        deprecated_branch = None
        deprecate_reason = None
        deprecate = bool(result_data.get("deprecate"))
        if deprecate:
            # Nothing is left to patch, and a PR cannot rename the config
            # branch: nothing is pushed. The branch is renamed here when the
            # guards allow it, otherwise a maintainer renames it from Slack.
            logger.info(
                "Agent proposes deprecating %s on %s — no PR opened",
                config_branch, package,
            )
            renamed, deprecate_reason = _auto_deprecate(
                work_dir, package, config_branch, pr_target_branch,
                result_data, is_dry_run,
            )
            if renamed:
                deprecated_branch = f"{config_branch}{DEPRECATED_SUFFIX}"
        elif result_data.get("success") and not is_dry_run:
            logger.info("Committing and pushing fix for %s/%s...", package, branch)
            branch_name = _commit_and_push(
                work_dir, package, branch, config_branch, result_data,
                pr_target_branch=pr_target_branch,
            )
            if branch_name:
                logger.info("Pushed branch %s", branch_name)
                pr_target_ready = True
                if pr_target_branch != config_branch:
                    if _ensure_remote_branch(
                        work_dir, package, pr_target_branch, config_branch,
                    ):
                        logger.info(
                            "Created branch %s for PR target",
                            pr_target_branch,
                        )
                    else:
                        # Refuse to open the PR into the stable config branch
                        # (e.g. a9) when the intended beta target (a9-beta)
                        # could not be created — that would debrand the wrong
                        # upstream content on restart. Leave the fix branch
                        # pushed and let a human open the PR into the right base.
                        logger.error(
                            "Could not create PR target %s — refusing to open "
                            "PR into %s; fix branch pushed: %s",
                            pr_target_branch, config_branch, branch_name,
                        )
                        pr_target_ready = False
                        pr_blocked = pr_target_branch

                if pr_target_ready:
                    pr_url = _create_pull_request(
                        package, branch_name, pr_target_branch, result_data,
                        error_context=error_context,
                        webhook_branch=branch,
                    )
                if not pr_url:
                    logger.warning(
                        "PR not created — manual link: "
                        "https://git.almalinux.org/autopatch/%s/compare/%s...%s",
                        package, pr_target_branch, branch_name,
                    )
            else:
                logger.error("Failed to push fix branch")
        elif result_data.get("success") and is_dry_run:
            logger.info("Dry-run succeeded for %s/%s", package, branch)
        else:
            logger.info("Agent did not produce a successful fix for %s/%s",
                        package, branch)

        _write_log(log_path, package, branch, result_data, error_context,
                   branch_name, is_dry_run, start_ts, pr_url,
                   deprecated_branch=deprecated_branch)
        if auth_failed:
            _send_auth_slack(auth_volume, image, package, branch)
        elif deprecate:
            _send_deprecate_slack(package, branch, config_branch, result_data,
                                  is_dry_run,
                                  renamed=deprecated_branch is not None,
                                  not_renamed_reason=deprecate_reason)
        else:
            _send_slack(package, branch, result_data, branch_name, is_dry_run,
                        pr_target_branch, pr_url, pr_blocked=pr_blocked)
    except Exception:
        logger.exception("Orchestrator pipeline failed")
    finally:
        logger.info(
            "Work dir kept for post-mortem: %s (package=%s, branch=%s)",
            work_dir, package, branch,
        )


def main() -> None:
    """CLI entry point — called by agent_handler via subprocess."""
    if len(sys.argv) < 2:
        print(
            "Usage: agent_orchestrator.py <json-args>\n"
            "       agent_orchestrator.py --check-auth",
            file=sys.stderr,
        )
        sys.exit(1)

    # Periodic health probe (systemd timer). Without it a dead session is only
    # noticed the next time a package actually fails, which can be days later.
    if sys.argv[1] == "--check-auth":
        image = os.environ.get("AGENT_IMAGE", "localhost/autopatch-agent:latest")
        auth_volume = os.environ.get("AGENT_AUTH_VOLUME", "claude-auth")
        if check_auth(image=image, auth_volume=auth_volume):
            return
        _send_auth_slack(auth_volume, image)
        sys.exit(1)

    args = json.loads(sys.argv[1])
    run_pipeline(
        package=args["package"],
        branch=args["branch"],
        error_context=args["error_context"],
        image=args.get("image", "localhost/autopatch-agent:latest"),
        auth_volume=args.get("auth_volume", "claude-auth"),
        dry_run=args.get("dry_run", "false"),
        log_path=args.get("log_path", "/var/log/autopatch/agent_runs.jsonl"),
        timeout=args.get("timeout", 600),
    )


if __name__ == "__main__":
    main()

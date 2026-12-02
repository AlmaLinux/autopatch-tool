"""
Retries for network operations against git.almalinux.org.

Gitea at git.almalinux.org sometimes answers slowly or drops a connection for
a few seconds, most often during a mass import, when every webhook queries it
at the same time. A single read timeout used to fail the whole debranding and
start the recovery agent for nothing. Both kinds of traffic now retry
transient failures:

* Gitea API calls use :func:`gitea_session`. urllib3 retries timeouts, dropped
  connections and 429/502/503/504 answers with exponential backoff.
* git clone/pull/push run through :func:`retry_git_command`, which reruns a
  failed command when its stderr shows a network error.

Permanent errors (404, 401, a rejected push, a merge conflict, a missing
repository) are not retried: another attempt would fail the same way.
Every retry is logged as a warning.
"""

from __future__ import annotations

import re
import time
from typing import Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# First try importing via site-packages path, then try directly from "src"
try:
    from autopatch.tools.logger import logger
except ImportError:
    from tools.logger import logger

# Retries after the first attempt, so 4 attempts in total.
GITEA_RETRIES = 3
# Exponential backoff between attempts: 2, 4, 8 seconds.
GITEA_BACKOFF_SEC = 2
# (connect, read) timeouts in seconds. Gitea normally answers in well under a
# second; the old 10 s read timeout was hit when it was overloaded. 20 s gives
# a slow answer a chance before retrying, and keeps the worst case of one call
# (4 x 20 s plus 14 s of backoff, about 95 s) well inside gunicorn's 240 s
# worker timeout, because the webhook makes these calls in the request itself.
GITEA_TIMEOUT = (10, 20)
# Answers that mean "try again later". 500 is left out: Gitea returns it for
# its own bugs, which a retry does not fix.
RETRY_STATUSES = frozenset({429, 502, 503, 504})
# Statuses retried for POST. A 504 or a read timeout may come after Gitea has
# already acted on the request, so a POST is retried only when it surely was
# not processed: the connection failed, or Gitea refused it with 429/502/503.
POST_RETRY_STATUSES = frozenset({429, 502, 503})

GIT_ATTEMPTS = 4
# Exponential backoff between git attempts: 5, 10, 20 seconds.
GIT_BACKOFF_SEC = 5

# stderr of git (over SSH or HTTPS) when the network, not the repository, is
# the problem. "Could not read from remote repository" is deliberately absent:
# git prints it for a missing repository or a rejected key as well.
_TRANSIENT_GIT_ERROR_RE = re.compile(
    r"could not resolve host"
    r"|temporary failure in name resolution"
    r"|name or service not known"
    r"|connection timed out"
    r"|operation timed out"
    r"|connection reset"
    r"|connection refused"
    r"|connection closed by"
    r"|broken pipe"
    r"|network is unreachable"
    r"|no route to host"
    r"|kex_exchange_identification"
    r"|ssh_exchange_identification"
    r"|the remote end hung up unexpectedly"
    r"|early eof"
    r"|unexpected disconnect"
    r"|rpc failed"
    r"|failed to connect to"
    r"|recv failure"
    r"|the requested url returned error: (?:429|502|503|504)",
    re.IGNORECASE,
)


class _LoggingRetry(Retry):
    """urllib3 Retry that logs every retry and always backs off.

    urllib3 1.x does not sleep before the first retry; an overloaded server
    needs the pause most of all, so the backoff here is
    ``backoff_factor * 2 ** (n - 1)`` from the first retry on.
    """

    def get_backoff_time(self):
        retries = len(self.history)
        if retries == 0:
            return 0
        return self.backoff_factor * 2 ** (retries - 1)

    def increment(self, method=None, url=None, response=None, error=None,
                  _pool=None, _stacktrace=None):
        new_retry = super().increment(
            method=method, url=url, response=response, error=error,
            _pool=_pool, _stacktrace=_stacktrace,
        )
        reason = error if error is not None else f"HTTP {response.status}"
        origin = (
            f"{_pool.scheme}://{_pool.host}" if _pool is not None else ""
        )
        retry_no = len(new_retry.history)
        logger.warning(
            "%s %s%s failed (%s), retry %d of %d in %ss",
            method, origin, url, reason, retry_no,
            retry_no + new_retry.total, new_retry.get_backoff_time(),
        )
        return new_retry


def gitea_session(post: bool = False) -> requests.Session:
    """Return a requests Session that retries transient Gitea failures.

    By default only idempotent methods (GET, HEAD, PUT, DELETE, ...) are
    retried, after timeouts, dropped connections and 429/502/503/504 answers.
    ``post=True`` also retries POST, but only when the request cannot have been
    processed (see :data:`POST_RETRY_STATUSES`). Gitea refuses to open a second
    pull request for the same branches, so even a wrong guess does not create a
    duplicate.

    When the retries run out on a status, the last response is returned, so the
    caller reports the status as before. Pass ``timeout=GITEA_TIMEOUT`` with
    every request: a Session has no default timeout.
    """
    if post:
        retry = _LoggingRetry(
            total=GITEA_RETRIES,
            read=False,
            backoff_factor=GITEA_BACKOFF_SEC,
            status_forcelist=POST_RETRY_STATUSES,
            allowed_methods=Retry.DEFAULT_ALLOWED_METHODS | {"POST"},
            raise_on_status=False,
        )
    else:
        retry = _LoggingRetry(
            total=GITEA_RETRIES,
            backoff_factor=GITEA_BACKOFF_SEC,
            status_forcelist=RETRY_STATUSES,
            raise_on_status=False,
        )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def transient_git_error(output: str) -> str:
    """Return the line of git output that shows a network error, or ''."""
    for line in (output or "").splitlines():
        if _TRANSIENT_GIT_ERROR_RE.search(line):
            return line.strip()
    return ""


def retry_git_command(
    run: Callable,
    description: str,
    before_retry: Callable | None = None,
    attempts: int = GIT_ATTEMPTS,
    backoff_sec: float = GIT_BACKOFF_SEC,
):
    """Run a git network command, rerunning it after network errors.

    ``run`` takes no arguments and wraps :func:`run_command`, so the caller
    keeps its choice of ``raise_on_failure``: a ``RuntimeError`` is inspected
    through its message, a failed ``CompletedProcess`` through its stderr. The
    command is rerun only when that text shows a network error; any other
    failure is returned or raised at once, exactly as without retries.

    A ``None`` result (run_command swallowed an exception, a timeout most
    often) is returned as is: a command that hit its timeout would most likely
    hit it again, and a retry would only double the wait.

    ``before_retry`` runs before every new attempt, e.g. to remove a partial
    clone.
    """
    attempt = 1
    while True:
        try:
            result = run()
        except RuntimeError as err:
            reason = transient_git_error(str(err))
            if not reason or attempt >= attempts:
                raise
        else:
            if result is None or result.returncode == 0:
                return result
            reason = transient_git_error(result.stderr)
            if not reason or attempt >= attempts:
                return result
        delay = backoff_sec * 2 ** (attempt - 1)
        logger.warning(
            "%s failed with a network error (attempt %d of %d), "
            "retrying in %ss: %s",
            description, attempt, attempts, delay, reason,
        )
        time.sleep(delay)
        if before_retry is not None:
            before_retry()
        attempt += 1

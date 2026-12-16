"""A minimal GitHub REST + GraphQL client, and the context of the run.

Ported from harness-action (src/github/api.mjs, src/github/context.mjs), on
``urllib`` from the standard library. Runs on the runner, with the token.

The token is a constructor argument. It is never read from the environment
here, never logged, never part of an exception message or a ``repr``, and it is
sent only to the origin of ``api_url`` / ``graphql_url``: a redirect to another
origin (an artifact download goes to blob storage) drops it, as ``fetch`` does.
"""

from __future__ import annotations

import http.client
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .contract import _js_truthy

_MAX_RESPONSE = 256 * 1024 * 1024


class GitHubError(Exception):
    """An error GitHub answered with (``status``), or no answer at all (``status`` is None)."""

    def __init__(self, status: int | None, message: str, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme.lower(), (parts.hostname or "").lower(), port


class _Redirect(urllib.request.HTTPRedirectHandler):
    """Follows redirects; the Authorization header only to the origin it was meant for."""

    def __init__(self, sign: Callable[[urllib.request.Request], None]) -> None:
        super().__init__()
        self._sign = sign

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        # (the header is "unredirected": urllib does not copy it to `new` by itself)
        if new is not None:
            self._sign(new)
        return new

    def __repr__(self) -> str:
        return "<_Redirect>"


class GitHub:
    """REST + GraphQL client. Reads are retried on a dropped connection; any request on a 5xx or
    429 answer. No request waits for ever (``timeout`` seconds; a download and a GraphQL call
    get five times that)."""

    def __init__(self, token: str | None, *, api_url: str = "https://api.github.com", graphql_url: str | None = None,
                 retry_delay: float = 1.0, timeout: float = 60.0) -> None:
        self.api_url = api_url.rstrip("/")
        self.graphql_url = graphql_url or f"{self.api_url}/graphql"
        self.retry_delay = retry_delay
        self.timeout = timeout
        origins = {_origin(self.api_url), _origin(self.graphql_url)}
        # (surrounding whitespace is dropped, as fetch does; what a header cannot carry is refused
        # here, with a message that does not repeat it)
        token = (token or "").strip(" \t\r\n") or None
        if token and any(not 0x21 <= ord(c) <= 0x7E for c in token):
            raise ValueError("the GitHub token holds characters an HTTP header cannot carry")

        # The token lives in this closure only: not in an attribute that a dump of the object
        # would show.
        def sign(req: urllib.request.Request) -> None:
            if token and _origin(req.full_url) in origins:
                req.add_unredirected_header("Authorization", f"Bearer {token}")

        self._sign = sign
        opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(),
                        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                        _Redirect(sign), urllib.request.HTTPDefaultErrorHandler(),
                        urllib.request.HTTPErrorProcessor()):
            opener.add_handler(handler)
        self._opener = opener

    def __repr__(self) -> str:
        return f"GitHub(api_url={self.api_url!r})"

    # -- transport --------------------------------------------------------------------------------

    def _send(self, method: str, url: str, body: bytes | None, headers: dict[str, str],
              timeout: float) -> tuple[int, str, bytes]:
        """(status, reason, body). Raises OSError / HTTPException when there is no answer."""
        req = urllib.request.Request(url, data=body, method=method)
        for name, value in headers.items():
            req.add_header(name, value)
        self._sign(req)
        deadline = time.monotonic() + timeout
        try:
            response = self._opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as err:
            response = err
        with response:
            chunks = []
            size = 0
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("timed out")
                chunk = response.read(1 << 16)
                if not chunk:
                    break
                size += len(chunk)
                if size > _MAX_RESPONSE:
                    raise OSError("response too large")
                chunks.append(chunk)
            return getattr(response, "status", None) or response.code, str(response.reason or ""), b"".join(chunks)

    @staticmethod
    def _no_answer(err: BaseException) -> str:
        """What went wrong, without anything of the request (a header could carry the token)."""
        if isinstance(err, urllib.error.URLError):
            reason = err.reason
            return str(reason) if isinstance(reason, (str, OSError)) else type(reason).__name__
        if isinstance(err, (OSError, http.client.RemoteDisconnected)):
            return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
        return type(err).__name__

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "harness-action", **(extra or {})}

    def _backoff(self, attempt: int) -> None:
        time.sleep(self.retry_delay * 2 ** attempt)

    # -- API --------------------------------------------------------------------------------------

    def request(self, method: str, path: str, body: Any = None, *, accept: str | None = None, raw: bool = False,
                binary: bool = False, retries: int = 2) -> Any:
        url = path if path.startswith("http") else f"{self.api_url}{path}"
        extra = {}
        if accept:
            extra["Accept"] = accept
        if body is not None:
            extra["Content-Type"] = "application/json"
        data = None if body is None else json.dumps(body).encode("utf-8")
        attempt = 0
        while True:
            try:
                status, _reason, content = self._send(method, url, data, self._headers(extra),
                                                      self.timeout * 5 if binary else self.timeout)
            except (OSError, http.client.HTTPException, ValueError) as err:
                # A dropped or stalled connection. Only a read is retried: a write may have
                # reached GitHub.
                if method != "GET" or attempt >= retries:
                    raise GitHubError(None, f"{method} {path}: {self._no_answer(err)}") from None
                self._backoff(attempt)
                attempt += 1
                continue
            if (status >= 500 or status == 429) and attempt < retries:
                self._backoff(attempt)
                attempt += 1
                continue
            ok = 200 <= status < 300
            if binary and ok:
                return content
            text = content.decode("utf-8", "replace")
            if not ok:
                message = text
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict) and parsed.get("message") is not None:
                        message = str(parsed["message"])
                except ValueError:
                    pass
                raise GitHubError(status, f"{method} {path} → {status}: {message}", text)
            if raw:
                return text
            if not text:
                return None
            try:
                return json.loads(text)
            except ValueError:
                raise GitHubError(status, f"{method} {path} → {status}: the answer is not JSON", text) from None

    def paginate(self, path: str, *, max: int = 1000, total: int = 0) -> list[Any]:  # noqa: A002
        """Every page of a list, up to ``max`` items. When the list is longer than ``max`` and
        ``total`` (its known length) is given, the NEWEST ``max`` items are returned instead of
        the oldest: the pages before them are not even requested."""
        out: list[Any] = []
        sep = "&" if "?" in path else "?"
        from_end = total > max
        page = (total - max) // 100 + 1 if from_end else 1
        while True:
            batch = self.request("GET", f"{path}{sep}per_page=100&page={page}")
            if isinstance(batch, list):
                items = batch
            elif isinstance(batch, dict):
                items = next((batch[k] for k in ("items", "check_runs", "workflow_runs") if batch.get(k) is not None), [])
            else:
                items = []
            out.extend(items)
            if len(items) < 100 or (not from_end and len(out) >= max):
                break
            page += 1
        return out[-max:] if from_end else out[:max]

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> Any:
        data = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
        try:
            # (a commit carries every changed file)
            status, reason, content = self._send("POST", self.graphql_url, data,
                                                 self._headers({"Content-Type": "application/json"}), self.timeout * 5)
        except (OSError, http.client.HTTPException, ValueError) as err:
            raise GitHubError(None, f"GraphQL: {self._no_answer(err)}") from None
        try:
            answer = json.loads(content.decode("utf-8", "replace"))
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        errors = answer.get("errors")
        if not 200 <= status < 300 or (isinstance(errors, list) and errors):
            messages = "; ".join(str(e.get("message") if isinstance(e, dict) else e) for e in errors) \
                if isinstance(errors, list) else ""
            raise GitHubError(status, f"GraphQL: {messages or reason}", answer)
        return answer.get("data")

    def get(self, path: str, **options: Any) -> Any:
        return self.request("GET", path, None, **options)

    def post(self, path: str, body: Any) -> Any:
        return self.request("POST", path, body)

    def patch(self, path: str, body: Any) -> Any:
        return self.request("PATCH", path, body)


# ---------------------------------------------------------------------------------------------
# What triggered this run, normalised (src/github/context.mjs).
# ---------------------------------------------------------------------------------------------

def _first(*values: Any) -> Any:
    """JavaScript's `a ?? b ?? c`."""
    for value in values:
        if value is not None:
            return value
    return None


def read_context(env: dict[str, str] | None = None) -> dict[str, Any]:
    """The event of the run, from the runner's GITHUB_* variables and event file. No token is
    read: the API URLs are returned for the caller to give to ``GitHub``."""
    env = os.environ if env is None else env
    payload: Any = {}
    event_path = env.get("GITHUB_EVENT_PATH")
    if event_path and os.path.exists(event_path):
        with open(event_path, encoding="utf-8") as file:
            payload = json.load(file)
    if not isinstance(payload, dict):
        payload = {}
    owner, _, repo = (env.get("GITHUB_REPOSITORY") or "").partition("/")
    repo = repo.split("/")[0]
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else None
    pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else None
    is_pr = _js_truthy(pr) or _js_truthy((issue or {}).get("pull_request"))
    number = _first((pr or {}).get("number"), (issue or {}).get("number"), payload.get("number"))
    server_url = env.get("GITHUB_SERVER_URL") or "https://github.com"
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    repository = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    run_id = env.get("GITHUB_RUN_ID") or ""
    api_url = env.get("GITHUB_API_URL") or "https://api.github.com"
    return {
        "event_name": env.get("GITHUB_EVENT_NAME") or "",
        "action": _first(payload.get("action"), ""),
        "payload": payload,
        "owner": owner,
        "repo": repo,
        "repo_full": f"{owner}/{repo}",
        "actor": env.get("GITHUB_ACTOR") or sender.get("login") or "",
        "sender_type": sender.get("type") or "",
        "number": number,
        "is_pr": is_pr,
        "entity": _first(pr, issue),
        "comment": _first(payload.get("comment")),
        "default_branch": repository.get("default_branch") or "",
        "sha": env.get("GITHUB_SHA") or "",
        "run_url": f"{server_url}/{owner}/{repo}/actions/runs/{run_id}",
        "server_url": server_url,
        "run_id": run_id,
        "api_url": api_url,
        "graphql_url": env.get("GITHUB_GRAPHQL_URL") or f"{api_url.rstrip('/')}/graphql",
    }

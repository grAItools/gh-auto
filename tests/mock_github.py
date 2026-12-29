"""In-memory mock of the GitHub REST + GraphQL endpoints the action uses. Records every call.

Port of upstream test/mock-github/server.mjs on ``http.server``: listens on an ephemeral
port of 127.0.0.1, in a thread, shut down by ``stop`` (or the ``with`` block).

Also a server on its own, for .github/workflows/e2e-action.yml::

    mock_github.py --port P --repo OWNER/NAME --fixture FILE --log FILE

``FILE`` is ``{"pr": …, "issue": …, "diff": "…"}``; every call is appended to the log
as one JSON line (method, path, body, authorization header).
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


def _now_iso(offset_ms: int = 0) -> str:
    moment = datetime.now(timezone.utc) + timedelta(milliseconds=offset_ms)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


class MockGitHub:
    def __init__(self, *, owner: str = "acme", repo: str = "demo", pr: dict[str, Any] | None = None,
                 issue: dict[str, Any] | None = None, diff: str = "", permission: str = "write") -> None:
        self.owner, self.repo, self.pr, self.issue, self.diff, self.permission = owner, repo, pr, issue, diff, permission
        self.calls: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.comments: dict[int, dict[str, Any]] = {}
        self._next_id = 1000
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        # Hooks for a test: (method, path, body) → (status, data) or None to fall through.
        self.override = None
        self.log_path: str | None = None

    # -- lifecycle --------------------------------------------------------------------------------

    def start(self, port: int = 0) -> "MockGitHub":
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                status, headers, data = mock._route(self.command, self.path, body, dict(self.headers.items()))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = do_PUT = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "MockGitHub":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def add_artifact(self, name: str, data: bytes, *, head_repository_id: int = 1) -> None:
        """``head_repository_id`` other than 1: uploaded by the run of a fork's pull request."""
        n = len(self.artifacts)
        self.artifacts.append({
            "id": n + 1, "name": name, "created_at": _now_iso(n), "expired": False,
            "workflow_run": {"id": 100 + n, "repository_id": 1, "head_repository_id": head_repository_id}, "data": data,
        })

    # -- routes -----------------------------------------------------------------------------------

    def _route(self, method: str, target: str, body: Any, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        url = urlsplit(target)
        p = url.path
        lower = {k.lower(): v for k, v in headers.items()}
        if p == "/healthz":
            return 200, {"Content-Type": "text/plain"}, b"ok"
        with self._lock:
            call = {"method": method, "path": p, "body": body, "auth": lower.get("authorization")}
            self.calls.append(call)
            if self.log_path:
                with open(self.log_path, "a", encoding="utf-8") as log:
                    log.write(json.dumps(call) + "\n")

        def json_(status: int, data: Any) -> tuple[int, dict[str, str], bytes]:
            return status, {"Content-Type": "application/json"}, json.dumps(data).encode("utf-8")

        if self.override is not None:
            answer = self.override(method, p, body)
            if answer is not None:
                return json_(*answer)
        owner, repo = self.owner, self.repo
        base = f"/repos/{owner}/{repo}"
        pr, issue = self.pr, self.issue

        if method == "POST" and p == "/graphql":
            query = (body or {}).get("query") or ""
            if "updateRefs(" in query:
                return json_(200, {"data": {"updateRefs": {"clientMutationId": None}}})
            if "repository(" in query:
                return json_(200, {"data": {"repository": {"id": "R_1"}}})
            input_ = ((body or {}).get("variables") or {}).get("input")
            # like GitHub: the job token cannot change workflow files
            fc = (input_ or {}).get("fileChanges") or {}
            if any(re.match(r"^\.github/workflows/", f["path"]) for f in [*(fc.get("additions") or []), *(fc.get("deletions") or [])]):
                return json_(200, {"data": None, "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}]})
            return json_(200, {"data": {"createCommitOnBranch": {"commit": {
                "oid": "c0ffee0000000000000000000000000000000001",
                "url": f"https://github.com/{owner}/{repo}/commit/c0ffee1", "input": input_}}}})
        if m := re.match(r"^/repos/[^/]+/[^/]+/collaborators/([^/]+)/permission$", p):
            return json_(200, {"permission": self.permission, "role_name": self.permission, "user": {"login": m.group(1)}})
        if re.search(r"/issues/(\d+)/comments$", p):
            if method == "POST":
                with self._lock:
                    comment = {"id": self._next_id, "body": body["body"], "user": {"login": "github-actions[bot]"}, "created_at": _now_iso()}
                    self._next_id += 1
                    self.comments[comment["id"]] = comment
                return json_(201, comment)
            return json_(200, list(self.comments.values()))
        if (m := re.search(r"/issues/comments/(\d+)$", p)) and method == "PATCH":
            cid = int(m.group(1))
            comment = self.comments.get(cid) or {"id": cid, "user": {"login": "github-actions[bot]"}}
            comment["body"] = body["body"]
            self.comments[cid] = comment
            return json_(200, comment)
        if re.search(r"/reactions$", p):
            return json_(201, {"id": 1, "content": (body or {}).get("content")})
        if re.search(r"/issues/(\d+)$", p):
            return json_(200, issue) if issue else json_(404, {"message": "Not Found"})
        if pr and p == f"{base}/pulls/{pr['number']}":
            if "diff" in lower.get("accept", ""):
                return 200, {"Content-Type": "text/plain"}, self.diff.encode("utf-8")
            return json_(200, pr)
        if pr and p == f"{base}/pulls/{pr['number']}/files":
            return json_(200, [{"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0}])
        if pr and p == f"{base}/pulls/{pr['number']}/comments":
            return json_(200, [])
        if pr and p == f"{base}/pulls/{pr['number']}/reviews" and method == "POST":
            return json_(200, {"id": 77, "state": "COMMENTED"})
        if re.search(r"/commits/[^/]+/check-runs$", p):
            return json_(200, {"total_count": 1, "check_runs": [{"name": "test", "status": "completed", "conclusion": "success", "html_url": "https://example/check"}]})
        if p == f"{base}/git/refs" and method == "POST":
            return json_(201, {"ref": body["ref"], "object": {"sha": body["sha"]}})
        if p == f"{base}/actions/artifacts" and method == "GET":
            name = (parse_qs(url.query).get("name") or [None])[0]
            host = lower.get("host", "")
            listed = [{**{k: v for k, v in a.items() if k != "data"}, "archive_download_url": f"http://{host}{base}/actions/artifacts/{a['id']}/zip"}
                      for a in self.artifacts if not name or a["name"] == name]
            return json_(200, {"total_count": len(self.artifacts), "artifacts": listed})
        if m := re.search(r"/actions/artifacts/(\d+)/zip$", p):
            found = next((a for a in self.artifacts if a["id"] == int(m.group(1))), None)
            if not found:
                return json_(404, {"message": "Not Found"})
            return 200, {"Content-Type": "application/zip"}, found["data"]
        if p == f"{base}/pulls" and method == "POST":
            return json_(201, {"number": 21, "html_url": f"https://github.com/{owner}/{repo}/pull/21", "head": {"ref": body["head"]}, "base": {"ref": body["base"]}})
        return json_(404, {"message": f"mock: no route for {method} {p}"})


def main() -> int:
    parser = argparse.ArgumentParser(description="Mock GitHub API, for the end-to-end workflow")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--log", required=True)
    args = parser.parse_args()
    owner, _, repo = args.repo.partition("/")
    with open(args.fixture, encoding="utf-8") as f:
        fixture = json.load(f)
    mock = MockGitHub(owner=owner, repo=repo, pr=fixture.get("pr"), issue=fixture.get("issue"), diff=fixture.get("diff") or "")
    mock.log_path = args.log
    mock.start(args.port)
    assert mock._thread is not None
    mock._thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

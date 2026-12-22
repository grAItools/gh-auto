"""Tests for gh_auto.github_api, against servers on 127.0.0.1 only.

Ported from upstream test/unit/harness.test.mjs ('GitHub client: a dropped
connection is retried for a read, never for a write', 'GitHub client: a long
list gives its newest items…; a stalled request ends'). Added: the retry rules
for 5xx / 429, where the token goes (never to another origin on a redirect, never
into an error message), GraphQL errors, and the run context.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import tests.support  # noqa: F401  # puts src/ on sys.path

from gh_auto.github_api import GitHub, GitHubError, read_context
from tests.mock_github import MockGitHub

TOKEN = "ghs_fake_token_for_tests"


class Server:
    """A throwaway HTTP server: ``handle(handler)`` answers each request."""

    def __init__(self, handle: Callable[[BaseHTTPRequestHandler], None]) -> None:
        self.release = threading.Event()  # set on stop: a handler that stalls waits on it

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                self.body = self.rfile.read(length) if length else b""
                handle(self)

            do_GET = do_POST = do_PATCH = do_DELETE = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> "Server":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def answer(handler: BaseHTTPRequestHandler, status: int, data: Any, headers: dict[str, str] | None = None) -> None:
    payload = data if isinstance(data, bytes) else json.dumps(data).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def drop(handler: BaseHTTPRequestHandler) -> None:
    """Cut the connection before any answer."""
    handler.close_connection = True
    handler.connection.shutdown(socket.SHUT_RDWR)


class ClientTest(unittest.TestCase):
    def test_a_dropped_connection_is_retried_for_a_read_never_for_a_write(self) -> None:
        seen: list[str] = []

        def handle(h: BaseHTTPRequestHandler) -> None:
            seen.append(h.command)
            # the first request of each method is cut before any answer
            if seen.count(h.command) == 1:
                return drop(h)
            answer(h, 200, {"ok": True})

        with Server(handle) as server:
            github = GitHub(TOKEN, api_url=server.url, retry_delay=0.001)
            self.assertEqual(github.get("/x"), {"ok": True})
            self.assertEqual(seen, ["GET", "GET"])
            with self.assertRaises(GitHubError) as caught:
                github.post("/x", {"a": 1})
            self.assertIsNone(caught.exception.status)
            self.assertEqual(seen, ["GET", "GET", "POST"])  # not sent twice

    def test_a_long_list_gives_its_newest_items_when_its_length_is_known_a_stalled_request_ends(self) -> None:
        pages: list[int] = []
        holder: dict[str, Server] = {}

        def handle(h: BaseHTTPRequestHandler) -> None:
            url = urlsplit(h.path)
            if url.path == "/stall":
                holder["server"].release.wait(30)  # never answers
                return drop(h)
            page = int(parse_qs(url.query)["page"][0])
            pages.append(page)
            answer(h, 200, [{"id": i} for i in range(730)][(page - 1) * 100: page * 100])

        with Server(handle) as server:
            holder["server"] = server
            github = GitHub(TOKEN, api_url=server.url, retry_delay=0.001)
            impatient = GitHub(TOKEN, api_url=server.url, retry_delay=0.001, timeout=0.1)
            newest = github.paginate("/comments", max=200, total=730)
            self.assertEqual([len(newest), newest[0]["id"], newest[-1]["id"]], [200, 530, 729])
            self.assertEqual(pages, [6, 7, 8])  # the five pages before them are not requested
            pages.clear()
            oldest = github.paginate("/comments", max=200)  # length unknown: as before
            self.assertEqual([len(oldest), oldest[0]["id"], oldest[-1]["id"]], [200, 0, 199])
            self.assertEqual(pages, [1, 2])
            self.assertEqual(len(github.paginate("/comments", max=1000, total=730)), 730)  # everything fits
            with self.assertRaisesRegex(GitHubError, "timed out|timeout"):
                impatient.post("/stall", {"a": 1})

    def test_a_server_error_or_429_is_retried_but_never_for_a_post_a_refusal_is_not(self) -> None:
        seen: list[tuple[str, str]] = []

        def handle(h: BaseHTTPRequestHandler) -> None:
            seen.append((h.command, h.path))
            n = sum(1 for s in seen if s == (h.command, h.path))
            if h.path == "/flaky" and n == 1:
                return answer(h, 502, {"message": "Bad Gateway"})
            if h.path == "/slow-down" and n < 3:
                return answer(h, 429, {"message": "rate limited"})
            if h.path == "/down":
                return answer(h, 503, {"message": "Unavailable"})
            if h.path == "/missing":
                return answer(h, 404, {"message": "Not Found"})
            if h.path == "/text":
                return answer(h, 200, b"plain text")
            answer(h, 200, {"ok": h.command})

        with Server(handle) as server:
            github = GitHub(TOKEN, api_url=server.url, retry_delay=0.001)
            self.assertEqual(github.get("/flaky"), {"ok": "GET"})
            self.assertEqual(github.get("/slow-down"), {"ok": "GET"})
            self.assertEqual(seen.count(("GET", "/slow-down")), 3)
            for path, status in (("/flaky", 502), ("/slow-down", 429), ("/down", 503)):
                with self.subTest(path=path), self.assertRaises(GitHubError) as caught:
                    github.post(path, {"a": 1})
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(seen.count(("POST", path)), 1)  # it may have created something: not sent twice
            self.assertEqual(github.patch("/flaky", {"a": 1}), {"ok": "PATCH"})  # the same result twice: sent again
            self.assertEqual(seen.count(("PATCH", "/flaky")), 2)
            with self.assertRaises(GitHubError) as caught:
                github.get("/down")
            self.assertEqual((caught.exception.status, str(caught.exception)), (503, "GET /down → 503: Unavailable"))
            self.assertEqual(seen.count(("GET", "/down")), 3)
            with self.assertRaises(GitHubError) as caught:
                github.get("/missing")
            self.assertEqual((caught.exception.status, str(caught.exception)), (404, "GET /missing → 404: Not Found"))
            self.assertEqual(seen.count(("GET", "/missing")), 1)
            self.assertEqual(github.get("/text", raw=True), "plain text")
            self.assertEqual(github.get("/text", binary=True), b"plain text")

    def test_the_token_goes_only_to_the_api_origin_and_into_no_message(self) -> None:
        auth: list[tuple[str, str | None]] = []

        def other(h: BaseHTTPRequestHandler) -> None:
            auth.append(("other" + h.path, h.headers.get("Authorization")))
            answer(h, 200, b"blob")

        with Server(other) as blob:
            def api(h: BaseHTTPRequestHandler) -> None:
                auth.append((h.path, h.headers.get("Authorization")))
                if h.path == "/download":  # as GitHub redirects an artifact download to blob storage
                    return answer(h, 302, b"", {"Location": f"{blob.url}/blob"})
                if h.path == "/moved":
                    return answer(h, 301, b"", {"Location": "/here"})
                if h.path == "/ftp":
                    return answer(h, 302, b"", {"Location": "ftp://127.0.0.1/x"})
                if h.path == "/echo":
                    return answer(h, 401, {"message": "Bad credentials"})
                answer(h, 200, {"ok": True})

            with Server(api) as server:
                github = GitHub(TOKEN, api_url=server.url, retry_delay=0.001)
                self.assertEqual(github.get("/download", binary=True), b"blob")
                self.assertEqual(github.get("/moved"), {"ok": True})
                self.assertEqual(auth, [("/download", f"Bearer {TOKEN}"), ("other/blob", None),
                                        ("/moved", f"Bearer {TOKEN}"), ("/here", f"Bearer {TOKEN}")])
                # an absolute URL elsewhere gets no token either
                auth.clear()
                github.get(f"{blob.url}/direct", binary=True)
                self.assertEqual(auth, [("other/direct", None)])
                with self.assertRaises(GitHubError):
                    github.get("/ftp")
                errors = []
                for call in (lambda: github.get("/echo"), lambda: GitHub(TOKEN, api_url="http://127.0.0.1:1", retry_delay=0.001).get("/x"),
                             lambda: GitHub(TOKEN, api_url="http://127.0.0.1:1", graphql_url="http://127.0.0.1:1/graphql").graphql("q")):
                    with self.assertRaises(GitHubError) as caught:
                        call()
                    errors.append(caught.exception)
                self.assertEqual(errors[0].status, 401)
                self.assertEqual([e.status for e in errors[1:]], [None, None])
                for err in errors:
                    self.assertNotIn(TOKEN, f"{err} {err!r} {err.body!r} {err.args!r}")
                self.assertNotIn(TOKEN, repr(github))
                self.assertNotIn(TOKEN, repr(vars(github)))

    def test_a_token_with_a_trailing_newline_is_trimmed_one_a_header_cannot_carry_is_refused_unsaid(self) -> None:
        auth: list[str | None] = []

        def handle(h: BaseHTTPRequestHandler) -> None:
            auth.append(h.headers.get("Authorization"))
            answer(h, 200, {})

        with Server(handle) as server:
            GitHub(f"{TOKEN}\n", api_url=server.url).get("/x")
        self.assertEqual(auth, [f"Bearer {TOKEN}"])
        for bad in (f"{TOKEN}\nx", f"{TOKEN}\x00", f"a {TOKEN}"):
            with self.assertRaises(ValueError) as caught:
                GitHub(bad, api_url="http://127.0.0.1:1")
            self.assertNotIn(TOKEN, f"{caught.exception} {caught.exception!r}")

    def test_no_token_no_authorization_header(self) -> None:
        auth: list[str | None] = []

        def handle(h: BaseHTTPRequestHandler) -> None:
            auth.append(h.headers.get("Authorization"))
            answer(h, 200, {})

        with Server(handle) as server:
            GitHub(None, api_url=server.url).get("/x")
        self.assertEqual(auth, [None])

    def test_graphql_errors_and_answers(self) -> None:
        calls = []

        def handle(h: BaseHTTPRequestHandler) -> None:
            body = json.loads(h.body)
            calls.append(body)
            if body["query"] == "refused":
                return answer(h, 200, {"data": None, "errors": [{"message": "Resource not accessible by integration"}, {"message": "two"}]})
            if body["query"] == "down":
                return answer(h, 502, b"<html>bad gateway</html>")
            answer(h, 200, {"data": {"viewer": {"login": "bot"}}})

        with Server(handle) as server:
            github = GitHub(TOKEN, api_url=server.url)
            self.assertEqual(github.graphql("ok", {"a": 1}), {"viewer": {"login": "bot"}})
            self.assertEqual(calls[0], {"query": "ok", "variables": {"a": 1}})
            with self.assertRaises(GitHubError) as caught:
                github.graphql("refused")
            self.assertEqual((caught.exception.status, str(caught.exception)), (200, "GraphQL: Resource not accessible by integration; two"))
            with self.assertRaises(GitHubError) as caught:
                github.graphql("down")
            self.assertEqual((caught.exception.status, str(caught.exception)), (502, "GraphQL: Bad Gateway"))
            self.assertEqual(len(calls), 3)  # never retried

    def test_against_the_mock_github(self) -> None:
        with MockGitHub(pr={"number": 5, "title": "t"}, diff="diff --git a/x b/x\n") as mock:
            github = GitHub(TOKEN, api_url=mock.url)
            self.assertEqual(github.get("/repos/acme/demo/pulls/5")["title"], "t")
            self.assertEqual(github.get("/repos/acme/demo/pulls/5", accept="application/vnd.github.diff", raw=True), "diff --git a/x b/x\n")
            commit = github.graphql("mutation", {"input": {"fileChanges": {"additions": [{"path": "a"}]}}})
            self.assertEqual(commit["createCommitOnBranch"]["commit"]["oid"][:7], "c0ffee0")
            with self.assertRaisesRegex(GitHubError, "Resource not accessible by integration"):
                github.graphql("mutation", {"input": {"fileChanges": {"additions": [{"path": ".github/workflows/ci.yml"}]}}})
            mock.add_artifact("a", b"zipdata")
            listed = github.get("/repos/acme/demo/actions/artifacts?name=a")["artifacts"]
            self.assertEqual(github.get(listed[0]["archive_download_url"], binary=True), b"zipdata")
            with self.assertRaisesRegex(GitHubError, "mock: no route for GET /nowhere"):
                github.get("/nowhere")
            self.assertEqual({c["auth"] for c in mock.calls}, {f"Bearer {TOKEN}"})


class ContextTest(unittest.TestCase):
    def test_the_run_context_is_normalised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event = os.path.join(tmp, "event.json")
            with open(event, "w", encoding="utf-8") as file:
                json.dump({"action": "created", "issue": {"number": 7, "pull_request": {}}, "comment": {"id": 1},
                           "sender": {"login": "bob", "type": "User"}, "repository": {"default_branch": "main"}}, file)
            ctx = read_context({"GITHUB_EVENT_PATH": event, "GITHUB_REPOSITORY": "acme/demo", "GITHUB_EVENT_NAME": "issue_comment",
                                "GITHUB_RUN_ID": "42", "GITHUB_SHA": "abc", "GITHUB_API_URL": "http://127.0.0.1:9"})
        self.assertEqual(
            {k: ctx[k] for k in ("event_name", "action", "owner", "repo", "repo_full", "actor", "sender_type", "number", "is_pr",
                                 "default_branch", "sha", "run_url", "server_url", "run_id", "api_url", "graphql_url")},
            {"event_name": "issue_comment", "action": "created", "owner": "acme", "repo": "demo", "repo_full": "acme/demo",
             "actor": "bob", "sender_type": "User", "number": 7, "is_pr": True, "default_branch": "main", "sha": "abc",
             "run_url": "https://github.com/acme/demo/actions/runs/42", "server_url": "https://github.com", "run_id": "42",
             "api_url": "http://127.0.0.1:9", "graphql_url": "http://127.0.0.1:9/graphql"})
        self.assertEqual(ctx["comment"], {"id": 1})
        empty = read_context({})
        self.assertEqual((empty["owner"], empty["repo"], empty["number"], empty["is_pr"], empty["entity"]), ("", "", None, False, None))


if __name__ == "__main__":
    unittest.main()

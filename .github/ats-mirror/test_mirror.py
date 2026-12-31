#!/usr/bin/env python3
"""Network-free tests for the ATS mirror helpers and gates."""

import contextlib
import dataclasses
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock
from urllib.request import Request

import mirror
from mirror import (
    FetchResult,
    HttpsRedirectHandler,
    Source,
    SummaryRow,
    existing_blob_matches,
    fetch_source,
    render_summary,
    run_headline,
    tag_name,
    validate_worktree_destination,
    write_summary,
)


GOOD_SOURCE = {
    "id": "aescts-cp-cps-test",
    "url": "https://example.test/cp-cps.md",
    "dest": "cp-cps/aescts-cp-cps.md",
}

BASE_URL = "https://www.amazontrust.com"
GIT_ISOLATION = mock.patch.dict(
    os.environ,
    {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
)
# Every main()-level test starts from these values so the outer environment
# (for example a GitHub Actions runner) cannot change the target branch.
RUN_ENV_DEFAULTS = {
    "GITHUB_ACTIONS": "",
    "GITHUB_REF_NAME": "",
    "GITHUB_REF_TYPE": "",
    "TARGET_BRANCH": "",
}


def setUpModule() -> None:
    GIT_ISOLATION.start()


def tearDownModule() -> None:
    GIT_ISOLATION.stop()


def response_headers(**values: str) -> Message:
    headers = Message()
    headers["Content-Type"] = values.pop("Content-Type", "text/markdown")
    for name, value in values.items():
        headers[name] = value
    return headers


def git(path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def make_repository(root: Path) -> tuple[Path, Path]:
    repository = root / "repository"
    remote = root / "remote.git"
    git(root, "init", str(repository))
    git(repository, "config", "user.name", "test")
    git(repository, "config", "user.email", "test@example.test")
    (repository / "README.md").write_text("base\n", encoding="utf-8")
    git(repository, "add", "README.md")
    git(repository, "commit", "-m", "base")
    git(root, "init", "--bare", str(remote))
    git(repository, "remote", "add", "origin", str(remote))
    return repository, remote


def seed_remote_branch(repository: Path, remote: Path, branch: str = "mirror-test") -> None:
    git(repository, "push", "origin", f"HEAD:refs/heads/{branch}")


def advance_remote(root: Path, repository: Path, remote: Path) -> None:
    racer = root / "racer"
    git(root, "clone", str(repository), str(racer))
    git(racer, "config", "user.name", "racer")
    git(racer, "config", "user.email", "racer@example.test")
    (racer / "README.md").write_text("race\n", encoding="utf-8")
    git(racer, "add", "README.md")
    git(racer, "commit", "-m", "race")
    git(racer, "remote", "set-url", "origin", str(remote))
    git(racer, "push", "origin", "HEAD:refs/heads/mirror-test")


def add_bot_source_commit(
    repository: Path,
    source: dict[str, str] = GOOD_SOURCE,
    body: bytes = b"published content\n",
    message: str | None = None,
) -> str:
    git(repository, "config", "user.name", mirror.BOT_NAME)
    git(repository, "config", "user.email", mirror.BOT_EMAIL)
    path = repository / source["dest"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    git(repository, "add", source["dest"])
    commit_message = message or f"mirror: update {source['id']} (sha256 {hashlib.sha256(body).hexdigest()[:12]})"
    git(repository, "commit", "-m", commit_message)
    return git(repository, "rev-parse", "HEAD").stdout.strip()


def manifest_for_sources(
    sources: list[dict[str, str]],
    archive_entries: tuple[mirror.ManifestEntry, ...] = (),
) -> mirror.Manifest:
    live_entries = tuple(
        mirror.ManifestEntry(
            source["id"],
            source.get("version", "1"),
            source.get("effective_date", "2026-01-01"),
            None,
            f"/{source['id']}.md",
            source.get("expected_sha256"),
        )
        for source in sources
    )
    return mirror.Manifest(
        "ats",
        live_entries,
        archive_entries,
        tuple(
            Source(
                source["id"],
                source["url"],
                source["dest"],
                source.get("expected_sha256"),
                source.get("version", "1"),
                source.get("effective_date", "2026-01-01"),
            )
            for source in sources
        ),
    )


class SourceValidationTests(unittest.TestCase):
    def test_good_source_is_validated(self) -> None:
        source = Source(
            GOOD_SOURCE["id"],
            GOOD_SOURCE["url"],
            GOOD_SOURCE["dest"],
        )
        mirror.validate_source_objects([source])

    def test_tag_name_uses_version(self) -> None:
        self.assertEqual("source/v2.7", tag_name("source", "2.7"))

    def test_bad_source_values_are_rejected(self) -> None:
        cases = {
            "bad id": (Source("-bad", GOOD_SOURCE["url"], GOOD_SOURCE["dest"]), "invalid source id"),
            "bad url": (Source(GOOD_SOURCE["id"], "http://example.test/root.md", GOOD_SOURCE["dest"]), "source URL is not HTTPS"),
            "missing host": (Source(GOOD_SOURCE["id"], "https:///root.md", GOOD_SOURCE["dest"]), "source URL has no hostname"),
            "user info": (Source(GOOD_SOURCE["id"], "https://user:pass@example.test/root.md", GOOD_SOURCE["dest"]), "source URL contains credentials"),
            "invalid port": (Source(GOOD_SOURCE["id"], "https://example.test:bad/root.md", GOOD_SOURCE["dest"]), "source URL is invalid"),
            "absolute destination": (Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], "/root.md"), "invalid source destination"),
            "dot destination": (Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], "cp-cps/./root.md"), "invalid source destination"),
            "parent destination": (Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], "cp-cps/../root.md"), "invalid source destination"),
            "empty destination segment": (Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], "cp-cps//root.md"), "invalid source destination"),
            "unapproved top-level": (Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], "web-pki/root.md"), "top-level folder is not allowed"),
            "git segment": (Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], "cp-cps/.GIT/config"), "contains a .git segment"),
        }
        for name, (source, message) in cases.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, message):
                    mirror.validate_source_objects([source])

    def test_duplicate_ids_and_destinations_are_rejected(self) -> None:
        duplicate_id = [
            Source("one", "https://example.test/one.md", "cp-cps/one.md"),
            Source("one", "https://example.test/other.md", "cp-cps/other.md"),
        ]
        duplicate_dest = [
            Source("one", "https://example.test/one.md", "cp-cps/one.md"),
            Source("other", "https://example.test/other.md", "cp-cps/one.md"),
        ]
        with self.assertRaisesRegex(ValueError, "duplicate source id"):
            mirror.validate_source_objects(duplicate_id)
        with self.assertRaisesRegex(ValueError, "duplicate source destination"):
            mirror.validate_source_objects(duplicate_dest)

    def test_worktree_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "cp-cps").mkdir()
            (worktree / "cp-cps" / "link").symlink_to(worktree / "outside")
            with self.assertRaisesRegex(ValueError, "traverses a symlink"):
                validate_worktree_destination(worktree, "cp-cps/link/file.md")


class FetchSafetyTests(unittest.TestCase):
    def fetch_with_headers(self, headers: Message, body: bytes, *, chunked: bool = False) -> FetchResult:
        class Response:
            status = 200

            def __init__(self):
                self.headers = headers
                self.body = body
                self.chunked = chunked

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size: int) -> bytes:
                value, self.body = self.body, b""
                return value

        class Opener:
            def open(self, _request, timeout: int):
                return Response()

        with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
            "mirror.urllib.request.build_opener", return_value=Opener()
        ):
            return fetch_source(Source("one", "https://example.test/one.md", "cp-cps/one.md"))

    def test_initial_off_origin_url_is_rejected_before_get(self) -> None:
        opener = mock.Mock()
        with mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch(
            "mirror.urllib.request.build_opener", return_value=opener
        ):
            result = fetch_source(
                Source("one", "https://evil.example/x", "cp-cps/one.md"),
                allowed_origin=("https", "www.amazontrust.com", 443),
            )
        self.assertEqual("request-error", result.status)
        self.assertIsNone(result.body)
        opener.open.assert_not_called()
        self.assertIn(
            "request error for one: source URL is outside the base URL origin",
            stderr.getvalue(),
        )

    def test_incomplete_content_length_is_rejected(self) -> None:
        result = self.fetch_with_headers(response_headers(**{"Content-Length": "10"}), b"abcd")
        self.assertEqual("incomplete-body", result.status)
        self.assertIsNone(result.body)

    def test_unframed_body_is_rejected(self) -> None:
        result = self.fetch_with_headers(response_headers(), b"body")
        self.assertEqual("unframed-body", result.status)
        self.assertIsNone(result.body)

    def test_chunked_body_without_content_length_is_accepted(self) -> None:
        result = self.fetch_with_headers(
            response_headers(**{"Transfer-Encoding": "chunked"}),
            b"body",
            chunked=True,
        )
        self.assertEqual("200", result.status)
        self.assertEqual(b"body", result.body)

    def test_non_exact_transfer_encoding_is_rejected(self) -> None:
        result = self.fetch_with_headers(
            response_headers(**{"Transfer-Encoding": "gzip, chunked"}),
            b"body",
        )
        self.assertEqual("unframed-body", result.status)
        self.assertIsNone(result.body)

    def test_invalid_content_lengths_are_rejected(self) -> None:
        for content_length in ("not-a-number", "-1"):
            with self.subTest(content_length=content_length):
                result = self.fetch_with_headers(
                    response_headers(**{"Content-Length": content_length}),
                    b"body",
                )
                self.assertEqual("invalid-content-length", result.status)
                self.assertIsNone(result.body)

    def test_html_content_type_is_rejected(self) -> None:
        result = self.fetch_with_headers(
            response_headers(**{"Content-Type": "text/html; charset=utf-8", "Content-Length": "4"}),
            b"body",
        )
        self.assertEqual("unexpected-content-type", result.status)
        self.assertIsNone(result.body)

    def test_empty_body_is_rejected(self) -> None:
        result = self.fetch_with_headers(response_headers(**{"Content-Length": "0"}), b"")
        self.assertEqual("empty-body", result.status)
        self.assertIsNone(result.body)

    def test_redirect_to_http_is_rejected(self) -> None:
        handler = HttpsRedirectHandler()
        request = Request("https://example.test/source.md")
        with self.assertRaisesRegex(ValueError, "not HTTPS"):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.test/source.md")

    def test_request_uses_identity_encoding(self) -> None:
        class Response:
            status = 200
            headers = response_headers(**{"Content-Length": "4"})

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size: int) -> bytes:
                if hasattr(self, "read_once"):
                    return b""
                self.read_once = True
                return b"body"

        class Opener:
            def open(self, request, timeout: int):
                self.request = request
                response = Response()
                return response

        opener = Opener()
        with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("mirror.urllib.request.build_opener", return_value=opener):
            result = fetch_source(Source("one", "https://example.test/one.md", "cp-cps/one.md"))
        self.assertEqual("200", result.status)
        self.assertEqual(b"body", result.body)
        self.assertEqual(mirror.USER_AGENT, opener.request.get_header("User-agent"))
        self.assertEqual("identity", opener.request.headers["Accept-encoding"])

    def test_response_body_failure_is_returned_as_one_entry_failure(self) -> None:
        class FailingResponse:
            status = 200
            headers = response_headers(**{"Content-Length": "4"})

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size: int) -> bytes:
                raise ConnectionError("body disconnected")

        class Opener:
            def open(self, _request, timeout: int):
                return FailingResponse()

        with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("mirror.urllib.request.build_opener", return_value=Opener()):
            result = fetch_source(Source("one", "https://example.test/one.md", "cp-cps/one.md"))
        self.assertEqual("request-error", result.status)
        self.assertIsNone(result.body)

    def test_unexpected_encoding_and_oversize_response_are_rejected(self) -> None:
        class Response:
            status = 200

            def __init__(self, headers, body):
                self.headers = headers
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size: int) -> bytes:
                body, self.body = self.body, b""
                return body

        class Opener:
            def __init__(self, response):
                self.response = response

            def open(self, _request, timeout: int):
                return self.response

        encoded = Response(response_headers(**{"Content-Encoding": "gzip", "Content-Length": "4"}), b"data")
        with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("mirror.urllib.request.build_opener", return_value=Opener(encoded)):
            result = fetch_source(Source("encoded", "https://example.test/encoded.md", "cp-cps/encoded.md"))
        self.assertEqual("unexpected-content-encoding", result.status)

        oversized = Response(response_headers(**{"Content-Length": str(mirror.MAX_RESPONSE_BYTES + 1)}), b"data")
        with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("mirror.urllib.request.build_opener", return_value=Opener(oversized)):
            result = fetch_source(Source("large", "https://example.test/large.md", "cp-cps/large.md"))
        self.assertEqual("response-too-large", result.status)


class ManifestAdapterTests(unittest.TestCase):
    def manifest(self) -> dict[str, object]:
        return {
            "schemaVersion": 1,
            "entities": {
                "ats": {
                    "artifacts": {
                        "unknown": {"live": [{"id": "ignored", "version": "1", "effectiveDate": "2026-01-01"}]},
                        "cpCps": {
                            "live": [
                                {
                                    "id": "ats-one",
                                    "version": "2.7",
                                    "effectiveDate": "2026-01-15",
                                    "md": {"path": "/assets/ats-one.md", "sha256": "a" * 64},
                                },
                                {
                                    "id": "ats-two",
                                    "version": "1.1",
                                    "effectiveDate": "2025-01-15",
                                    "pdf": "/assets/ats-two.pdf",
                                    "md": {"path": "/assets/ats-two.md", "sha256": "b" * 64},
                                },
                            ],
                            "archive": [],
                        },
                    }
                },
                "aescts": {
                    "artifacts": {
                        "cpCps": {
                            "live": [{"id": "eu-only", "version": "1", "effectiveDate": "2026-01-01", "md": {"path": "/eu.md", "sha256": "c" * 64}}],
                            "archive": [],
                        }
                    }
                },
            },
        }

    def test_host_mapping_and_unknown_host(self) -> None:
        self.assertEqual("ats", mirror.entity_for_base_url("https://www.amazontrust.com"))
        self.assertEqual("aescts", mirror.entity_for_base_url("https://amazontrustservices.eu"))
        self.assertEqual("aescts", mirror.entity_for_base_url("https://crht03wc4l.execute-api.us-east-1.amazonaws.com/prod/"))
        with self.assertRaisesRegex(ValueError, "not configured"):
            mirror.entity_for_base_url("https://unknown.example")

    def test_base_url_path_prefix_is_used_for_manifest_paths(self) -> None:
        manifest = mirror.parse_manifest(self.manifest(), "https://www.amazontrust.com/dev/")
        self.assertEqual(
            "https://www.amazontrust.com/dev/assets/ats-one.md",
            manifest.live_sources[0].url,
        )
        self.assertEqual("cp-cps/ats-one.md", manifest.live_sources[0].dest)

    def test_manifest_fetch_uses_base_path_and_origin(self) -> None:
        body = json.dumps(self.manifest()).encode("utf-8")
        with mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)) as fetch:
            manifest = mirror.fetch_manifest("https://www.amazontrust.com/dev/")
        requested_source = fetch.call_args.args[0]
        self.assertEqual(
            "https://www.amazontrust.com/dev/assets/repository/mirror-manifest.json",
            requested_source.url,
        )
        self.assertEqual(("https", "www.amazontrust.com", 443), fetch.call_args.kwargs["allowed_origin"])
        self.assertEqual(["ats-one", "ats-two"], [entry.id for entry in manifest.live_entries])
        self.assertEqual([], list(manifest.archive_entries))

    def test_manifest_selects_live_cp_cps_for_derived_entity_only(self) -> None:
        manifest = mirror.parse_manifest(self.manifest(), "https://www.amazontrust.com")
        self.assertEqual(["ats-one", "ats-two"], [entry.id for entry in manifest.live_entries])
        self.assertEqual(["ats-one", "ats-two"], [source.id for source in manifest.live_sources])
        self.assertEqual([], list(manifest.archive_entries))

        aescts_manifest = mirror.parse_manifest(self.manifest(), "https://amazontrustservices.eu/prod/")
        self.assertEqual(["eu-only"], [entry.id for entry in aescts_manifest.live_entries])
        self.assertEqual(
            "https://amazontrustservices.eu/prod/eu.md",
            aescts_manifest.live_sources[0].url,
        )

    def test_manifest_paths_cannot_change_origin(self) -> None:
        base_url = "https://www.amazontrust.com/prod/"
        for path in (".evil.example/x", ":8443/x", "@host/x", "assets/x"):
            with self.subTest(path=path):
                raw = self.manifest()
                raw["entities"]["ats"]["artifacts"]["cpCps"]["live"][0]["md"]["path"] = path
                manifest = mirror.parse_manifest(raw, base_url)
                source_url = manifest.live_sources[0].url
                self.assertEqual(
                    ("https", "www.amazontrust.com", 443),
                    mirror.url_origin(source_url),
                )
                self.assertTrue(source_url.startswith("https://www.amazontrust.com/prod/"))

        archive = mirror.ManifestEntry(
            "one", "1", "2026-01-01", ".evil.example/x", ":8443/x", "a" * 64
        )
        rendered = mirror.render_archive(
            mirror.Manifest("ats", (), (archive,), ()), base_url
        )
        archive_row = json.loads(rendered)["artifacts"]["cpCps"][0]
        self.assertEqual(
            ("https", "www.amazontrust.com", 443),
            mirror.url_origin(archive_row["pdf"]),
        )
        self.assertEqual(
            ("https", "www.amazontrust.com", 443),
            mirror.url_origin(archive_row["md"]),
        )

    def test_manifest_requires_live_markdown_hash(self) -> None:
        raw = self.manifest()
        raw["entities"]["ats"]["artifacts"]["cpCps"]["live"][0].pop("md")
        with self.assertRaisesRegex(ValueError, "must have md"):
            mirror.parse_manifest(raw, "https://www.amazontrust.com")


    def test_manifest_validation_errors_include_mutated_cases(self) -> None:
        cases = (
            ("entry object", lambda raw: raw["entities"]["ats"]["artifacts"]["cpCps"]["live"].__setitem__(0, "bad"), "live\\[0\\] entry must be an object"),
            ("entry strings", lambda raw: raw["entities"]["ats"]["artifacts"]["cpCps"]["live"][0].pop("version"), "must have string id, version, and effectiveDate"),
            ("pdf type", lambda raw: raw["entities"]["ats"]["artifacts"]["cpCps"]["live"][0].__setitem__("pdf", 1), "entry pdf must be a string"),
            ("md object", lambda raw: raw["entities"]["ats"]["artifacts"]["cpCps"]["live"][0].__setitem__("md", "bad"), "entry md must have string path and sha256"),
            ("live array", lambda raw: raw["entities"]["ats"]["artifacts"]["cpCps"].__setitem__("live", {}), "live and archive must be arrays"),
            ("archive array", lambda raw: raw["entities"]["ats"]["artifacts"]["cpCps"].__setitem__("archive", {}), "live and archive must be arrays"),
            ("entities object", lambda raw: raw.__setitem__("entities", []), "manifest entities must be an object"),
            ("artifacts object", lambda raw: raw["entities"]["ats"].__setitem__("artifacts", []), "artifacts must be an object"),
            ("cpCps object", lambda raw: raw["entities"]["ats"]["artifacts"].__setitem__("cpCps", []), "cpCps must be an object"),
            ("missing entity", lambda raw: raw["entities"].pop("ats"), "manifest entity ats is missing"),
            ("missing artifacts", lambda raw: raw["entities"]["ats"].pop("artifacts"), "manifest entity ats artifacts is missing"),
            ("missing cpCps", lambda raw: raw["entities"]["ats"]["artifacts"].pop("cpCps"), "manifest entity ats cpCps is missing"),
        )
        for name, mutate, message in cases:
            with self.subTest(name=name):
                raw = self.manifest()
                mutate(raw)
                with self.assertRaisesRegex(ValueError, message):
                    mirror.parse_manifest(raw, "https://www.amazontrust.com")

    def test_fetch_manifest_rejects_bad_responses(self) -> None:
        cases = (
            (FetchResult("404", None), "manifest GET .* returned 404"),
            (FetchResult("200", b"\\xff"), "manifest is not valid UTF-8 JSON"),
            (FetchResult("200", b"not-json"), "manifest is not valid UTF-8 JSON"),
        )
        for result, message in cases:
            with self.subTest(message=message), mock.patch(
                "mirror.fetch_source", return_value=result
            ):
                with self.assertRaisesRegex(ValueError, message):
                    mirror.fetch_manifest("https://www.amazontrust.com/prod/")

    def test_destination_and_archive_version_errors_are_contextual(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported artifact type"):
            mirror.destination_for("unknown", mirror.ManifestEntry("one", "1", "date", None, None, None))
        entry = mirror.ManifestEntry("one", "not.numeric", "date", None, None, None)
        with self.assertRaisesRegex(ValueError, "archive entry one.*not.numeric"):
            mirror.render_archive(mirror.Manifest("ats", (), (entry,), ()), "https://www.amazontrust.com")

    def test_cross_origin_redirect_is_rejected(self) -> None:
        handler = HttpsRedirectHandler(("https", "example.test", 443))
        request = Request("https://example.test/source.md", headers={"User-Agent": mirror.USER_AGENT})
        with self.assertRaisesRegex(ValueError, "outside the base URL origin"):
            handler.redirect_request(request, None, 302, "Found", {}, "https://other.test/source.md")

    def test_user_agent_is_sent_on_initial_and_redirected_requests(self) -> None:
        request = Request("https://example.test/source.md")
        handler = HttpsRedirectHandler(("https", "example.test", 443))
        redirected = handler.redirect_request(
            request, None, 302, "Found", {}, "https://example.test/redirected.md"
        )
        self.assertIsNotNone(redirected)
        self.assertIsNone(request.get_header("User-agent"))
        self.assertEqual(mirror.USER_AGENT, redirected.get_header("User-agent"))


class StubHttpsServer:
    """Serve canned HTTP responses through http.client without a network."""

    def __init__(self, routes: dict[tuple[str, str], bytes]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, str, str]] = []

    def connection_class(self) -> type:
        server = self

        class StubSocket:
            def __init__(self, host: str) -> None:
                self.host = host
                self.sent = b""

            def sendall(self, data: bytes) -> None:
                self.sent += data

            def makefile(self, _mode: str) -> io.BytesIO:
                head = self.sent.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
                method, path, _version = head[0].split(" ", 2)
                headers = dict(line.split(": ", 1) for line in head[1:])
                server.requests.append((self.host, path, headers.get("User-Agent", "")))
                return io.BytesIO(
                    server.routes.get(
                        (self.host, path),
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n",
                    )
                )

            def close(self) -> None:
                pass

        class StubHTTPSConnection(http.client.HTTPConnection):
            default_port = 443

            def __init__(self, host: str, port: int | None = None, **kwargs: object) -> None:
                super().__init__(host, port, timeout=kwargs.get("timeout", 15))

            def connect(self) -> None:
                self.sock = StubSocket(self.host)

        return StubHTTPSConnection


class FetchRedirectNetworkTests(unittest.TestCase):
    """Drive fetch_source through urllib and http.client with a stub server."""

    def fetch(self, routes: dict[tuple[str, str], bytes]) -> tuple[FetchResult, StubHttpsServer]:
        server = StubHttpsServer(routes)
        with (
            mock.patch("sys.stderr", new=io.StringIO()),
            mock.patch("urllib.request.getproxies", return_value={}),
            mock.patch("http.client.HTTPSConnection", server.connection_class()),
        ):
            result = fetch_source(
                Source("one", "https://example.test/one.md", "cp-cps/one.md"),
                allowed_origin=("https", "example.test", 443),
            )
        return result, server

    def test_redirect_to_other_origin_is_refused(self) -> None:
        result, server = self.fetch(
            {
                ("example.test", "/one.md"): (
                    b"HTTP/1.1 302 Found\r\nLocation: https://other.test/one.md\r\n"
                    b"Content-Length: 0\r\n\r\n"
                ),
                ("other.test", "/one.md"): (
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/markdown\r\n"
                    b"Content-Length: 6\r\n\r\nother\n"
                ),
            }
        )
        self.assertEqual(FetchResult("request-error", None), result)
        self.assertEqual(["example.test"], [host for host, _path, _agent in server.requests])

    def test_same_origin_redirect_is_followed(self) -> None:
        result, server = self.fetch(
            {
                ("example.test", "/one.md"): (
                    b"HTTP/1.1 301 Moved Permanently\r\nLocation: /moved.md\r\n"
                    b"Content-Length: 0\r\n\r\n"
                ),
                ("example.test", "/moved.md"): (
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/markdown\r\n"
                    b"Content-Length: 6\r\n\r\nmoved\n"
                ),
            }
        )
        self.assertEqual(FetchResult("200", b"moved\n"), result)
        self.assertEqual(
            [
                ("example.test", "/one.md", mirror.USER_AGENT),
                ("example.test", "/moved.md", mirror.USER_AGENT),
            ],
            server.requests,
        )


class RunValidationTests(unittest.TestCase):
    def test_unknown_base_url_host_aborts_before_fetch_and_writes_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": "https://unknown.example/",
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest") as fetch_manifest,
                mock.patch("mirror.fetch_source") as fetch_source,
            ):
                self.assertEqual(1, mirror.main())
            fetch_manifest.assert_not_called()
            fetch_source.assert_not_called()
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertIn(
                "Run aborted: base URL host is not configured: unknown.example",
                summary,
            )


def run_main(
    root: Path,
    repository: Path,
    manifest: mirror.Manifest | None,
    fetch_source: object,
    *,
    base_url: str = BASE_URL,
    manifest_error: Exception | None = None,
    extra_patches: tuple[object, ...] = (),
    target_branch: str = "mirror-test",
    running_branch: str | None = None,
    ref_type: str | None = None,
    github_actions: bool = False,
) -> tuple[int, str, str, str]:
    """Run mirror.main() and return its exit code, stdout, stderr, and summary."""

    summary_path = root / f"summary-{len(list(root.glob('summary-*.md')))}.md"
    fetch_manifest = (
        mock.patch("mirror.fetch_manifest", side_effect=manifest_error)
        if manifest_error is not None
        else mock.patch("mirror.fetch_manifest", return_value=manifest)
    )
    if ref_type is None:
        ref_type = "branch" if running_branch else ""
    with contextlib.ExitStack() as stack:
        stdout = stack.enter_context(mock.patch("sys.stdout", new=io.StringIO()))
        stderr = stack.enter_context(mock.patch("sys.stderr", new=io.StringIO()))
        stack.enter_context(
            mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": target_branch,
                    "GITHUB_REF_NAME": running_branch or "",
                    "GITHUB_REF_TYPE": ref_type,
                    "GITHUB_ACTIONS": "true" if github_actions else "",
                    "BASE_URL": base_url,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            )
        )
        stack.enter_context(mock.patch("mirror.repo_root", return_value=repository))
        stack.enter_context(fetch_manifest)
        stack.enter_context(mock.patch("mirror.fetch_source", side_effect=fetch_source))
        for patch in extra_patches:
            stack.enter_context(patch)
        code = mirror.main()
    summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    return code, stdout.getvalue(), stderr.getvalue(), summary


class ArchiveSummaryRunTests(unittest.TestCase):
    """archive.json summary states as produced by mirror.main()."""

    bodies = {"one": b"one content\n", "two": b"two content\n"}

    def manifest(self, archive_versions: tuple[str, ...] = ("2.6",)) -> mirror.Manifest:
        sources = tuple(
            Source(
                entry_id,
                f"{BASE_URL}/{entry_id}.md",
                f"cp-cps/{entry_id}.md",
                hashlib.sha256(body).hexdigest(),
                "2.7",
                "2026-01-15",
            )
            for entry_id, body in self.bodies.items()
        )
        live = tuple(
            mirror.ManifestEntry(source.id, "2.7", "2026-01-15", None, f"/{source.id}.md", source.expected_sha256)
            for source in sources
        )
        archive = tuple(
            mirror.ManifestEntry("one", version, "2025-01-15", f"/one-{version}.pdf", None, None)
            for version in archive_versions
        )
        return mirror.Manifest("ats", live, archive, sources)

    def fetch(self, source: Source, **_kwargs: object) -> FetchResult:
        return FetchResult("200", self.bodies[source.id])

    def assert_archive_line(self, expected: str, stdout: str, summary: str) -> None:
        self.assertIn(expected, stdout.splitlines())
        self.assertIn(expected, summary.splitlines())

    def archive_digest(self, manifest: mirror.Manifest) -> str:
        return hashlib.sha256(mirror.render_archive(manifest, BASE_URL)).hexdigest()[:12]

    def test_updated_reports_first_commit_of_two_changed_entries(self) -> None:
        manifest = self.manifest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            code, stdout, _stderr, summary = run_main(root, repository, manifest, self.fetch)
            self.assertEqual(0, code)
            head = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            first = git(remote, "rev-parse", f"{head}~1").stdout.strip()
            self.assertIn(mirror.ARCHIVE_DEST, git(remote, "diff-tree", "--no-commit-id", "--name-only", "-r", first).stdout.splitlines())
            self.assertNotIn(mirror.ARCHIVE_DEST, git(remote, "diff-tree", "--no-commit-id", "--name-only", "-r", head).stdout.splitlines())
            self.assertIn("Archive index: archive.json updated (1 rows)", git(remote, "show", "-s", "--format=%B", first).stdout)
            self.assertIn("Archive index: archive.json unchanged", git(remote, "show", "-s", "--format=%B", head).stdout)
            self.assert_archive_line(
                f"archive.json: UPDATED - 1 rows, sha256 {self.archive_digest(manifest)} - in commit {first[:12]}",
                stdout,
                summary,
            )

    def test_existing_local_file_on_new_target_is_updated(self) -> None:
        source = {
            "id": "one",
            "url": f"{BASE_URL}/one.md",
            "dest": "cp-cps/one.md",
            "expected_sha256": hashlib.sha256(b"one content\n").hexdigest(),
        }
        manifest = manifest_for_sources([source])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            add_bot_source_commit(repository, source, b"old content\n")
            self.assertEqual(
                "",
                git(
                    repository,
                    "ls-remote",
                    "--heads",
                    str(remote),
                    "refs/heads/mirror-test",
                ).stdout,
            )

            code, _stdout, _stderr, summary = run_main(
                root, repository, manifest, self.fetch
            )

            self.assertEqual(0, code)
            self.assertIn("| UPDATED | one |", summary)
            self.assertIn(
                "**Result: CHANGED** - 0 added, 1 updated, 0 skipped, "
                "0 retagged, 0 failed",
                summary,
            )

    def test_unchanged_on_rerun(self) -> None:
        manifest = self.manifest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, manifest, self.fetch)[0])
            before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout
            code, stdout, _stderr, summary = run_main(root, repository, manifest, self.fetch)
            self.assertEqual(0, code)
            self.assertEqual(before, git(remote, "rev-parse", "refs/heads/mirror-test").stdout)
            self.assertIn("**Result: NO CHANGE**", summary)
            self.assert_archive_line(
                f"archive.json: UNCHANGED - 1 rows, sha256 {self.archive_digest(manifest)}",
                stdout,
                summary,
            )

    def test_archive_only_change_creates_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, self.manifest(), self.fetch)[0])
            before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout
            changed_manifest = self.manifest(("2.5", "2.6"))
            code, stdout, _stderr, summary = run_main(
                root, repository, changed_manifest, self.fetch
            )
            self.assertEqual(0, code)
            after = git(remote, "rev-parse", "refs/heads/mirror-test").stdout
            self.assertNotEqual(before, after)
            self.assertIn("**Result: CHANGED**", summary)
            self.assert_archive_line(
                f"archive.json: UPDATED - 2 rows, sha256 {self.archive_digest(changed_manifest)} - "
                f"archive-only commit {after.strip()[:12]}",
                stdout,
                summary,
            )

    def test_not_updated_when_every_markdown_entry_failed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            code, stdout, _stderr, summary = run_main(
                root, repository, self.manifest(), lambda source, **_kwargs: FetchResult("404", None)
            )
            self.assertEqual(1, code)
            self.assertEqual("", git(repository, "ls-remote", "--heads", str(remote)).stdout)
            self.assert_archive_line(
                "archive.json: NOT UPDATED - 2 entries failed this run",
                stdout,
                summary,
            )

    def test_failed_entry_keeps_archive_out_of_successful_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, self.manifest(), self.fetch)[0])
            before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            archive_before = git(remote, "rev-parse", f"{before}:{mirror.ARCHIVE_DEST}").stdout

            self.bodies = {"one": b"one content v2\n", "two": b"two content\n"}
            manifest = self.manifest(("2.5", "2.6"))
            manifest = dataclasses.replace(
                manifest,
                live_sources=tuple(
                    dataclasses.replace(source, version="2.8") if source.id == "one" else source
                    for source in manifest.live_sources
                ),
            )

            def fetch(source: Source, **_kwargs: object) -> FetchResult:
                if source.id == "two":
                    return FetchResult("404", None)
                return FetchResult("200", self.bodies[source.id])

            code, stdout, stderr, summary = run_main(root, repository, manifest, fetch)

            self.assertEqual(1, code)
            head = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            self.assertEqual(before, git(remote, "rev-parse", f"{head}~1").stdout.strip())
            self.assertEqual(
                ["cp-cps/one.md"],
                git(remote, "diff-tree", "--no-commit-id", "--name-only", "-r", head).stdout.splitlines(),
            )
            self.assertEqual(
                archive_before,
                git(remote, "rev-parse", f"{head}:{mirror.ARCHIVE_DEST}").stdout,
            )
            self.assertIn(
                "Archive index: archive.json not updated (1 entry failed this run)",
                git(remote, "show", "-s", "--format=%B", head).stdout,
            )
            self.assertIn("| UPDATED | one |", summary)
            self.assertIn("| FAILED | two |", summary)
            self.assertIn("SKIP archive.json: not updated because 1 entry failed this run", stderr)
            self.assert_archive_line(
                "archive.json: NOT UPDATED - 1 entry failed this run",
                stdout,
                summary,
            )

    def test_failed_entry_with_unchanged_archive_reports_not_updated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            manifest = self.manifest()
            self.assertEqual(0, run_main(root, repository, manifest, self.fetch)[0])
            before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout

            def fetch(source: Source, **_kwargs: object) -> FetchResult:
                if source.id == "two":
                    return FetchResult("404", None)
                return FetchResult("200", self.bodies[source.id])

            code, stdout, _stderr, summary = run_main(root, repository, manifest, fetch)

            self.assertEqual(1, code)
            self.assertEqual(before, git(remote, "rev-parse", "refs/heads/mirror-test").stdout)
            self.assertIn("| FAILED | two |", summary)
            self.assert_archive_line(
                "archive.json: NOT UPDATED - 1 entry failed this run",
                stdout,
                summary,
            )

    def test_failed_entry_withholds_archive_only_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, self.manifest(), self.fetch)[0])
            before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout

            def fetch(source: Source, **_kwargs: object) -> FetchResult:
                if source.id == "two":
                    return FetchResult("404", None)
                return FetchResult("200", self.bodies[source.id])

            code, stdout, _stderr, summary = run_main(
                root, repository, self.manifest(("2.5", "2.6")), fetch
            )

            self.assertEqual(1, code)
            self.assertEqual(before, git(remote, "rev-parse", "refs/heads/mirror-test").stdout)
            self.assertIn("| SKIPPED | one |", summary)
            self.assertIn("| FAILED | two |", summary)
            self.assert_archive_line(
                "archive.json: NOT UPDATED - 1 entry failed this run",
                stdout,
                summary,
            )

    def test_not_evaluated_after_early_abort(self) -> None:
        cases = [
            {"base_url": "https://unknown.example/"},
            {"manifest_error": ValueError("manifest GET returned 404")},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, _remote = make_repository(root)
                code, stdout, _stderr, summary = run_main(
                    root, repository, self.manifest(), self.fetch, **kwargs
                )
                self.assertEqual(1, code)
                self.assertIn("**Result: FAILED**", summary)
                self.assert_archive_line("archive.json: NOT EVALUATED", stdout, summary)

    def test_push_failure_after_commit_reports_not_pushed(self) -> None:
        manifest = self.manifest()
        original_process_sources = mirror.process_sources
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)

            def process_and_advance(repo, worktree, sources, rows, **kwargs):
                result = original_process_sources(repo, worktree, sources, rows, **kwargs)
                advance_remote(root, repository, remote)
                return result

            code, stdout, stderr, summary = run_main(
                root,
                repository,
                manifest,
                self.fetch,
                extra_patches=(mock.patch("mirror.process_sources", side_effect=process_and_advance),),
            )
            self.assertEqual(1, code)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)
            first_commit = re.search(r"COMMIT one: \S+ at ([0-9a-f]{40})", stderr).group(1)
            self.assert_archive_line(
                f"archive.json: NOT PUSHED - 1 rows, sha256 {self.archive_digest(manifest)} - "
                f"committed locally in {first_commit[:12]}, push not verified",
                stdout,
                summary,
            )
            self.assertNotIn("PENDING", summary)


class FinalizerRunTests(unittest.TestCase):
    def manifest(self) -> mirror.Manifest:
        return manifest_for_sources([GOOD_SOURCE])

    def fetch(self, _source: Source, **_kwargs: object) -> FetchResult:
        return FetchResult("200", b"published content\n")

    def test_push_failure_and_summary_failure_preserve_push_error(self) -> None:
        manifest = self.manifest()
        original_process_sources = mirror.process_sources
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)

            def process_and_advance(repo, worktree, sources, rows, **kwargs):
                result = original_process_sources(repo, worktree, sources, rows, **kwargs)
                advance_remote(root, repository, remote)
                return result

            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                manifest,
                self.fetch,
                extra_patches=(
                    mock.patch(
                        "mirror.process_sources", side_effect=process_and_advance
                    ),
                    mock.patch(
                        "mirror.write_summary",
                        side_effect=OSError("summary unavailable"),
                    ),
                ),
            )
            self.assertEqual(1, code)
            self.assertRegex(stderr, r"ERROR: Command .*'push', 'origin'")
            self.assertIn("[rejected]", stderr)
            self.assertIn(
                "WARNING: could not write job summary: summary unavailable", stderr
            )

    def test_system_exit_preserves_message_and_prune_runs_after_remove_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            cleanup_calls: list[str] = []
            real_run_git = mirror.run_git

            def fail_remove(repo: Path, args, *, check: bool = True):
                if list(args[:3]) == ["worktree", "remove", "--force"]:
                    cleanup_calls.append("remove")
                    raise OSError("remove unavailable")
                if list(args[:2]) == ["worktree", "prune"]:
                    cleanup_calls.append("prune")
                return real_run_git(repo, args, check=check)

            with self.assertRaises(SystemExit) as raised:
                run_main(
                    root,
                    repository,
                    self.manifest(),
                    self.fetch,
                    extra_patches=(
                        mock.patch(
                            "mirror.process_sources", side_effect=SystemExit("boom")
                        ),
                        mock.patch("mirror.run_git", side_effect=fail_remove),
                    ),
                )
            self.assertEqual("boom", raised.exception.code)
            self.assertEqual(["remove", "prune"], cleanup_calls)

    def test_keyboard_interrupt_survives_summary_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            stderr = io.StringIO()
            with self.assertRaises(KeyboardInterrupt):
                run_main(
                    root,
                    repository,
                    self.manifest(),
                    self.fetch,
                    extra_patches=(
                        mock.patch(
                            "mirror.process_sources", side_effect=KeyboardInterrupt
                        ),
                        mock.patch(
                            "mirror.write_summary",
                            side_effect=OSError("summary unavailable"),
                        ),
                        mock.patch("mirror.log", side_effect=lambda message: print(message, file=stderr)),
                    ),
                )
            self.assertIn(
                "WARNING: could not write job summary: summary unavailable",
                stderr.getvalue(),
            )

    def test_archive_lookup_git_failure_reports_not_verified(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            real_run_git = mirror.run_git

            def fail_archive_log(repo: Path, args, *, check: bool = True):
                if list(args[:2]) == ["log", "--reverse"]:
                    return subprocess.CompletedProcess(
                        ["git", *args], 128, b"", b"fatal: bad revision"
                    )
                return real_run_git(repo, args, check=check)

            code, stdout, stderr, summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(mock.patch("mirror.run_git", side_effect=fail_archive_log),),
            )
            self.assertEqual(0, code)
            expected = (
                "archive.json: NOT VERIFIED - could not determine the archive commit"
            )
            self.assertIn(expected, stdout.splitlines())
            self.assertIn(expected, summary.splitlines())
            self.assertNotIn("PENDING", summary)
            self.assertNotIn("archive.json: UPDATED", summary)
            self.assertIn(
                "WARNING: could not determine archive commit: "
                "git log failed: fatal: bad revision",
                stderr,
            )

    def test_unchanged_archive_skips_commit_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, self.manifest(), self.fetch)[0])
            with mock.patch(
                "mirror.first_archive_commit", side_effect=AssertionError("called")
            ) as lookup:
                code, stdout, _stderr, _summary = run_main(
                    root, repository, self.manifest(), self.fetch
                )
            self.assertEqual(0, code)
            lookup.assert_not_called()
            self.assertTrue(
                any(line.startswith("archive.json: UNCHANGED") for line in stdout.splitlines())
            )

    def test_prune_failure_keeps_success_and_logs_both_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            real_run_git = mirror.run_git

            def fail_cleanup(repo: Path, args, *, check: bool = True):
                if list(args[:3]) == ["worktree", "remove", "--force"]:
                    raise OSError("remove unavailable")
                if list(args[:2]) == ["worktree", "prune"]:
                    raise OSError("prune unavailable")
                return real_run_git(repo, args, check=check)

            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(mock.patch("mirror.run_git", side_effect=fail_cleanup),),
            )
            self.assertEqual(0, code)
            self.assertIn(
                "WARNING: could not remove temporary worktree: remove unavailable",
                stderr,
            )
            self.assertIn(
                "WARNING: could not prune worktrees: prune unavailable", stderr
            )

    def test_temporary_directory_removal_failure_keeps_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(
                    mock.patch("mirror.shutil.rmtree", side_effect=OSError("rmtree failed")),
                ),
            )
            self.assertEqual(0, code)
            self.assertIn(
                "WARNING: could not remove temporary directory: rmtree failed", stderr
            )
            self.assertNotIn("ERROR:", stderr)

    def test_temporary_directory_removal_failure_keeps_primary_exception(self) -> None:
        for primary in (SystemExit("boom"), KeyboardInterrupt()):
            with self.subTest(primary=type(primary).__name__), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, _remote = make_repository(root)
                stderr = io.StringIO()
                with self.assertRaises(type(primary)) as raised:
                    run_main(
                        root,
                        repository,
                        self.manifest(),
                        self.fetch,
                        extra_patches=(
                            mock.patch("mirror.process_sources", side_effect=primary),
                            mock.patch(
                                "mirror.shutil.rmtree", side_effect=OSError("rmtree failed")
                            ),
                            mock.patch(
                                "mirror.log",
                                side_effect=lambda message: print(message, file=stderr),
                            ),
                        ),
                    )
                self.assertIs(primary, raised.exception)
                self.assertIn(
                    "WARNING: could not remove temporary directory: rmtree failed",
                    stderr.getvalue(),
                )

    def test_early_abort_summary_failure_keeps_original_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                base_url="",
                extra_patches=(
                    mock.patch(
                        "mirror.write_summary",
                        side_effect=OSError("summary unavailable"),
                    ),
                ),
            )
            self.assertEqual(1, code)
            self.assertIn("ERROR: BASE_URL is required", stderr)
            self.assertIn(
                "WARNING: could not write job summary: summary unavailable", stderr
            )

    def test_early_keyboard_interrupt_survives_summary_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            stderr = io.StringIO()
            with self.assertRaises(KeyboardInterrupt):
                run_main(
                    root,
                    repository,
                    self.manifest(),
                    self.fetch,
                    extra_patches=(
                        mock.patch("mirror.remote_base", side_effect=KeyboardInterrupt),
                        mock.patch(
                            "mirror.write_summary",
                            side_effect=OSError("summary unavailable"),
                        ),
                        mock.patch(
                            "mirror.log",
                            side_effect=lambda message: print(message, file=stderr),
                        ),
                    ),
                )
            self.assertIn("ERROR: KeyboardInterrupt", stderr.getvalue())
            self.assertIn(
                "WARNING: could not write job summary: summary unavailable",
                stderr.getvalue(),
            )

    def test_archive_lookup_failure_reports_not_verified(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            code, stdout, _stderr, summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(
                    mock.patch(
                        "mirror.first_archive_commit",
                        side_effect=OSError("log unavailable"),
                    ),
                ),
            )
            self.assertEqual(0, code)
            expected = (
                "archive.json: NOT VERIFIED - could not determine the archive commit"
            )
            self.assertIn(expected, stdout)
            self.assertIn(expected, summary)
            self.assertNotIn("PENDING", summary)
            self.assertNotIn("archive.json: UPDATED", summary)

    def test_summary_failure_makes_successful_run_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(
                    mock.patch(
                        "mirror.write_summary",
                        side_effect=OSError("summary unavailable"),
                    ),
                ),
            )
            self.assertEqual(1, code)
            self.assertIn(
                "WARNING: could not write job summary: summary unavailable", stderr
            )
            self.assertIn(
                "ERROR: run failed because the job summary could not be written",
                stderr,
            )

    def test_cleanup_failure_keeps_success_and_logs_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            real_run_git = mirror.run_git

            def fail_remove(repo: Path, args, *, check: bool = True):
                if list(args[:3]) == ["worktree", "remove", "--force"]:
                    raise OSError("remove unavailable")
                return real_run_git(repo, args, check=check)

            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(mock.patch("mirror.run_git", side_effect=fail_remove),),
            )
            self.assertEqual(0, code)
            self.assertIn(
                "WARNING: could not remove temporary worktree: remove unavailable",
                stderr,
            )

    @staticmethod
    def nonzero_cleanup(real_run_git):
        def run_git(repo: Path, args, *, check: bool = True):
            if list(args[:3]) == ["worktree", "remove", "--force"]:
                return subprocess.CompletedProcess(
                    ["git", *args], 1, b"", b"fatal: remove refused\n"
                )
            if list(args[:2]) == ["worktree", "prune"]:
                return subprocess.CompletedProcess(["git", *args], 1, b"", b"")
            return real_run_git(repo, args, check=check)

        return run_git

    def test_nonzero_cleanup_exit_keeps_success_and_logs_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(
                    mock.patch(
                        "mirror.run_git",
                        side_effect=self.nonzero_cleanup(mirror.run_git),
                    ),
                ),
            )
            self.assertEqual(0, code)
            self.assertIn(
                "WARNING: could not remove temporary worktree: fatal: remove refused",
                stderr,
            )
            self.assertIn(
                "WARNING: could not prune worktrees: git exited with status 1",
                stderr,
            )

    def test_nonzero_cleanup_exit_keeps_primary_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            code, _stdout, stderr, _summary = run_main(
                root,
                repository,
                self.manifest(),
                self.fetch,
                extra_patches=(
                    mock.patch(
                        "mirror.process_sources",
                        side_effect=RuntimeError("primary failure"),
                    ),
                    mock.patch(
                        "mirror.run_git",
                        side_effect=self.nonzero_cleanup(mirror.run_git),
                    ),
                ),
            )
            self.assertEqual(1, code)
            self.assertIn("ERROR: primary failure", stderr)
            self.assertIn(
                "WARNING: could not remove temporary worktree: fatal: remove refused",
                stderr,
            )
            self.assertIn(
                "WARNING: could not prune worktrees: git exited with status 1",
                stderr,
            )


class HashIntegrityTests(unittest.TestCase):
    def test_manifest_sha256_mismatch_fails_before_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            source = Source("one", "https://example.test/one.md", "cp-cps/one.md", "0" * 64)
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", b"body")
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=False,
                )
            self.assertTrue(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("sha256-mismatch", rows[0].status)
            self.assertEqual("base\n", (repository / "README.md").read_text(encoding="utf-8"))


class ArchiveTests(unittest.TestCase):
    def archive_manifest(self) -> mirror.Manifest:
        entries = (
            mirror.ManifestEntry("zeta", "2.7", "2026-01-15", "/zeta.pdf", "/zeta.md", "z" * 64),
            mirror.ManifestEntry("alpha", "2.10", "2026-02-15", None, "/alpha-2.10.md", "a" * 64),
            mirror.ManifestEntry("alpha", "2.7", "2026-01-01", "/alpha.pdf", None, None),
        )
        return mirror.Manifest("ats", (), entries, ())

    def test_archive_is_sorted_and_contains_full_urls_without_hashes(self) -> None:
        rendered = mirror.render_archive(self.archive_manifest(), "https://www.amazontrust.com/dev/")
        parsed = json.loads(rendered)
        self.assertEqual(1, parsed["schemaVersion"])
        self.assertEqual(
            [
                {"id": "alpha", "version": "2.7", "effectiveDate": "2026-01-01", "pdf": "https://www.amazontrust.com/dev/alpha.pdf"},
                {"id": "alpha", "version": "2.10", "effectiveDate": "2026-02-15", "md": "https://www.amazontrust.com/dev/alpha-2.10.md"},
                {"id": "zeta", "version": "2.7", "effectiveDate": "2026-01-15", "pdf": "https://www.amazontrust.com/dev/zeta.pdf", "md": "https://www.amazontrust.com/dev/zeta.md"},
            ],
            parsed["artifacts"]["cpCps"],
        )
        self.assertNotIn("sha256", rendered.decode("utf-8"))
        self.assertTrue(rendered.endswith(b"\n"))

    def test_archive_rejects_off_origin_urls(self) -> None:
        entry = mirror.ManifestEntry("one", "1", "2026-01-01", "/one.pdf", None, None)
        manifest = mirror.Manifest("ats", (), (entry,), ())
        with mock.patch("mirror.join_website_path", return_value="https://evil.example/one.pdf"):
            with self.assertRaisesRegex(ValueError, "outside the base URL origin"):
                mirror.render_archive(manifest, "https://www.amazontrust.com")

    def test_archive_rendering_is_deterministic(self) -> None:
        manifest = self.archive_manifest()
        reordered = mirror.Manifest(
            manifest.entity,
            manifest.live_entries,
            tuple(reversed(manifest.archive_entries)),
            manifest.live_sources,
        )
        first = mirror.render_archive(manifest, BASE_URL)
        second = mirror.render_archive(reordered, BASE_URL)
        self.assertEqual(first, second)

    def test_markdown_and_archive_are_verified_in_one_commit(self) -> None:
        body = b"published\n"
        archive = b'{"schemaVersion": 1}\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            source = Source(
                "one",
                "https://example.test/one.md",
                "cp-cps/one.md",
                hashlib.sha256(body).hexdigest(),
                "2.7",
                "2026-01-15",
            )
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=False,
                    archive_content=archive,
                    archive_row_count_value=0,
                )
            self.assertFalse(failed)
            self.assertEqual(1, len(changed))
            commit = git(repository, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(archive, git(repository, "show", f"{commit}:{mirror.ARCHIVE_DEST}").stdout.encode())
            self.assertIn("Archive index: archive.json updated (0 rows)", git(repository, "show", "-s", "--format=%B", commit).stdout)
            self.assertIn("Source: https://example.test/one.md", git(repository, "show", "-s", "--format=%B", commit).stdout)
            self.assertIn(f"SHA-256: {hashlib.sha256(body).hexdigest()}", git(repository, "show", "-s", "--format=%B", commit).stdout)
            self.assertIn("Version: 2.7", git(repository, "show", "-s", "--format=%B", commit).stdout)
            self.assertIn("Effective-Date: 2026-01-15", git(repository, "show", "-s", "--format=%B", commit).stdout)

    def test_mirror_commit_trailers_parse_with_git(self) -> None:
        body = b"published\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            source = Source(
                "one",
                "https://example.test/one.md",
                "cp-cps/one.md",
                hashlib.sha256(body).hexdigest(),
                "2.7",
                "2026-01-15",
            )
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, _retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    [],
                    remote=str(remote),
                    target_branch_exists=False,
                    archive_content=b'{"schemaVersion": 1}\n',
                    archive_row_count_value=0,
                )
            self.assertFalse(failed)
            self.assertEqual(1, len(changed))
            message = git(repository, "show", "-s", "--format=%B", "HEAD").stdout
            parsed = subprocess.run(
                ["git", "interpret-trailers", "--parse"],
                check=True,
                input=message,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ).stdout
            self.assertEqual("Version: 2.7\nEffective-Date: 2026-01-15\n", parsed)

    def test_commit_message_trailers_are_not_wrapped(self) -> None:
        version = "2." + "7" * 80
        effective_date = "2026-01-15 " + "x" * 80
        source = Source("one", "https://example.test/one.md", "cp-cps/one.md", None, version, effective_date)
        message = mirror.mirror_commit_message(
            source, "a" * 64, archive_updated=False, archive_row_count=0
        )
        lines = message.splitlines()
        self.assertEqual(f"Version: {version}", lines[-2])
        self.assertEqual(f"Effective-Date: {effective_date}", lines[-1])
        self.assertIn("Archive index: archive.json unchanged", lines)

    def test_control_characters_in_version_are_rejected_as_invalid_tags(self) -> None:
        body = b"published\n"
        source = Source(
            "one",
            "https://example.test/one.md",
            "cp-cps/one.md",
            hashlib.sha256(body).hexdigest(),
            "2.7\n::warning",
            "2026-01-15\r",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                with self.assertRaisesRegex(RuntimeError, "invalid ref"):
                    mirror.process_sources(
                        repository,
                        repository,
                        [source],
                        [],
                        remote=str(remote),
                        target_branch_exists=False,
                    )

    def test_workflow_commits_archive_with_changed_markdown(self) -> None:
        body = b"published\n"
        source = Source(
            "one",
            "https://www.amazontrust.com/one.md",
            "cp-cps/one.md",
            hashlib.sha256(body).hexdigest(),
            "2.7",
            "2026-01-15",
        )
        manifest = mirror.Manifest(
            "ats",
            (mirror.ManifestEntry("one", "2.7", "2026-01-15", None, "/one.md", source.expected_sha256),),
            (mirror.ManifestEntry("one", "2.6", "2025-01-15", "/one.pdf", None, None),),
            (source,),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)) as fetch_source_mock,
            ):
                self.assertEqual(0, mirror.main())
            self.assertEqual(
                [("https", "www.amazontrust.com", 443)],
                [call.kwargs["allowed_origin"] for call in fetch_source_mock.call_args_list],
            )
            commit = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout.split()[0]
            changed_files = git(repository, "diff-tree", "--no-commit-id", "--name-only", "-r", commit).stdout.splitlines()
            self.assertEqual([mirror.ARCHIVE_DEST, "cp-cps/one.md"], changed_files)
            tag = mirror.tag_name("one", "2.7")
            self.assertIn(f"{commit}\trefs/tags/{tag}^{{}}\n", git(repository, "ls-remote", "--tags", str(remote)).stdout)
            remote_body = git(remote, "show", f"{commit}:cp-cps/one.md").stdout.encode()
            self.assertEqual(source.expected_sha256, hashlib.sha256(remote_body).hexdigest())
            self.assertEqual(
                '{\n  "schemaVersion": 1,\n  "artifacts": {\n    "cpCps": [\n      {\n        "id": "one",\n        "version": "2.6",\n        "effectiveDate": "2025-01-15",\n        "pdf": "https://www.amazontrust.com/one.pdf"\n      }\n    ]\n  }\n}\n',
                git(repository, "show", f"{commit}:{mirror.ARCHIVE_DEST}").stdout,
            )

    def test_archive_destination_symlink_is_rejected(self) -> None:
        body = b"published\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            outside = root / "outside-archive.json"
            outside.write_bytes(b"old\n")
            (repository / mirror.ARCHIVE_DEST).symlink_to(outside)
            source = Source(
                "one",
                "https://example.test/one.md",
                "cp-cps/one.md",
                hashlib.sha256(body).hexdigest(),
            )
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                with self.assertRaisesRegex(ValueError, "traverses a symlink"):
                    mirror.process_sources(
                        repository,
                        repository,
                        [source],
                        [],
                        remote=str(remote),
                        target_branch_exists=False,
                        archive_content=b"new\n",
                    )
            self.assertEqual(b"old\n", outside.read_bytes())

    def test_commit_archive_blob_mismatch_stops_before_push(self) -> None:
        body = b"published\n"
        source = Source(
            "one",
            "https://www.amazontrust.com/one.md",
            "cp-cps/one.md",
            hashlib.sha256(body).hexdigest(),
            "2.7",
            "2026-01-15",
        )
        manifest = mirror.Manifest(
            "ats",
            (mirror.ManifestEntry("one", "2.7", "2026-01-15", None, "/one.md", source.expected_sha256),),
            (),
            (source,),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            real_sha256_blob = mirror.sha256_blob

            def wrong_archive_sha256(worktree: Path, ref: str, dest: str) -> str:
                if dest == mirror.ARCHIVE_DEST:
                    return "0" * 64
                return real_sha256_blob(worktree, ref, dest)

            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()) as stderr,
                mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "REMOTE": "origin", "TARGET_BRANCH": "mirror-test", "BASE_URL": BASE_URL, "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)),
                mock.patch("mirror.sha256_blob", side_effect=wrong_archive_sha256),
            ):
                self.assertEqual(1, mirror.main())
            self.assertIn(
                "one: committed archive.json sha256 " + "0" * 64,
                stderr.getvalue(),
            )
            self.assertIn("nothing pushed", stderr.getvalue())
            self.assertEqual("", git(repository, "ls-remote", "--heads", str(remote)).stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)
            self.assertFalse((repository / source.dest).exists())

    def test_remote_archive_blob_mismatch_creates_no_tag(self) -> None:
        body = b"published\n"
        source = Source(
            "one",
            "https://www.amazontrust.com/one.md",
            "cp-cps/one.md",
            hashlib.sha256(body).hexdigest(),
            "2.7",
            "2026-01-15",
        )
        manifest = mirror.Manifest(
            "ats",
            (mirror.ManifestEntry("one", "2.7", "2026-01-15", None, "/one.md", source.expected_sha256),),
            (),
            (source,),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            real_sha256_blob = mirror.sha256_blob

            def wrong_remote_archive_sha256(worktree: Path, ref: str, dest: str) -> str:
                # The local check reads HEAD; the remote check reads the fetched SHA.
                if dest == mirror.ARCHIVE_DEST and ref != "HEAD":
                    return "0" * 64
                return real_sha256_blob(worktree, ref, dest)

            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()) as stderr,
                mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "REMOTE": "origin", "TARGET_BRANCH": "mirror-test", "BASE_URL": BASE_URL, "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)),
                mock.patch("mirror.sha256_blob", side_effect=wrong_remote_archive_sha256),
            ):
                self.assertEqual(1, mirror.main())
            self.assertIn(
                "archive.json remote blob sha256 " + "0" * 64,
                stderr.getvalue(),
            )
            self.assertIn("no tags created", stderr.getvalue())
            self.assertNotEqual("", git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)

    def test_archive_only_change_does_not_create_a_commit(self) -> None:
        body = b"published\n"
        old_archive = b'{"schemaVersion": 1, "artifacts": {"cpCps": []}}\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            source = Source(
                "one",
                "https://example.test/one.md",
                "cp-cps/one.md",
                hashlib.sha256(body).hexdigest(),
            )
            add_bot_source_commit(repository, {"id": "one", "url": source.url, "dest": source.dest}, body)
            (repository / mirror.ARCHIVE_DEST).write_bytes(old_archive)
            git(repository, "add", mirror.ARCHIVE_DEST)
            git(repository, "commit", "--amend", "--no-edit")
            before = git(repository, "rev-parse", "HEAD").stdout
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=False,
                    archive_content=b"new archive\n",
                )
            self.assertFalse(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("SKIPPED", rows[0].outcome)
            self.assertEqual(before, git(repository, "rev-parse", "HEAD").stdout)
            self.assertEqual(old_archive, git(repository, "show", f"HEAD:{mirror.ARCHIVE_DEST}").stdout.encode())


class HashDecisionTests(unittest.TestCase):
    def test_matching_git_blob_is_skipped_even_when_worktree_file_differs(self) -> None:
        body = b"published CP/CPS content\n"
        digest = hashlib.sha256(body).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            git(repository, "init")
            git(repository, "config", "user.name", "test")
            git(repository, "config", "user.email", "test@example.test")
            path = repository / "cp-cps" / "root.md"
            path.parent.mkdir()
            path.write_bytes(body)
            git(repository, "add", "cp-cps/root.md")
            git(repository, "commit", "-m", "base")
            path.write_bytes(b"worktree-only change\n")
            self.assertTrue(existing_blob_matches(repository, "HEAD", "cp-cps/root.md", digest))
            self.assertFalse(existing_blob_matches(repository, "HEAD", "cp-cps/root.md", "0" * 64))
            self.assertFalse(existing_blob_matches(repository, "HEAD", "cp-cps/missing.md", digest))


class GateTests(unittest.TestCase):
    def test_incomplete_fetch_is_failed_without_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            rows: list[SummaryRow] = []
            source = Source(
                GOOD_SOURCE["id"],
                GOOD_SOURCE["url"],
                GOOD_SOURCE["dest"],
                version="1",
                effective_date="2026-01-01",
            )
            before = git(repository, "rev-parse", "HEAD").stdout.strip()
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("incomplete-body", None)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=False,
                )
            self.assertTrue(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("FAILED", rows[0].outcome)
            self.assertEqual(before, git(repository, "rev-parse", "HEAD").stdout.strip())

    def test_tag_check_failure_is_row_local(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            add_bot_source_commit(repository, body=body)
            seed_remote_branch(repository, remote)
            source = Source(
                GOOD_SOURCE["id"],
                GOOD_SOURCE["url"],
                GOOD_SOURCE["dest"],
                version="1",
                effective_date="2026-01-01",
            )
            rows: list[SummaryRow] = []
            real_run_git = mirror.run_git

            def fail_tag_check(repo: Path, args, *, check: bool = True):
                if list(args[:3]) == ["ls-remote", "--exit-code", "--tags"]:
                    return subprocess.CompletedProcess(args, 3, stdout=b"", stderr=b"tag lookup failed")
                return real_run_git(repo, args, check=check)

            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ), mock.patch("mirror.run_git", side_effect=fail_tag_check):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertTrue(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("FAILED", rows[0].outcome)
            self.assertEqual("tag-check-error", rows[0].status)
            self.assertEqual("-", rows[0].commit)
            self.assertEqual("-", rows[0].tag)

    def test_tag_inspection_failures_are_row_local_and_push_nothing(self) -> None:
        def fail_ls_remote(args) -> bool:
            return list(args[:3]) == ["ls-remote", "--exit-code", "--tags"]

        def fail_tag_fetch(args) -> bool:
            return list(args[:2]) == ["fetch", "--no-tags"] and str(args[-1]).startswith("refs/tags/")

        for name, should_fail in (("ls-remote", fail_ls_remote), ("fetch", fail_tag_fetch)):
            with self.subTest(failure=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, remote = make_repository(root)
                body = b"new content\n"
                source = {**GOOD_SOURCE, "version": "2.7", "effective_date": "2026-01-15"}
                seed_remote_branch(repository, remote)
                git(repository, "checkout", "-q", "-b", "side")
                tagged = add_bot_source_commit(repository, source, body)
                tag = tag_name(source["id"], "2.7")
                git(repository, "tag", "-a", tag, tagged, "-m", "existing")
                git(repository, "push", "origin", f"refs/tags/{tag}")
                git(repository, "checkout", "-q", "-")
                git(repository, "tag", "-d", tag)
                before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout
                real_run_git = mirror.run_git

                def failing_run_git(repo: Path, args, *, check: bool = True):
                    if should_fail(args):
                        if check:
                            raise subprocess.CalledProcessError(128, args, b"", b"remote hung up")
                        return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"remote hung up")
                    return real_run_git(repo, args, check=check)

                code, _stdout, stderr, summary = run_main(
                    root,
                    repository,
                    manifest_for_sources([source]),
                    lambda _source, **_kwargs: FetchResult("200", body),
                    extra_patches=(mock.patch("mirror.run_git", side_effect=failing_run_git),),
                )
                self.assertEqual(1, code)
                self.assertNotIn("Run aborted:", summary)
                self.assertIn(f"| FAILED | {source['id']} |", summary)
                self.assertIn("| tag-check-error |", summary)
                self.assertIn("| tag-check | - | - |", summary)
                self.assertIn("remote hung up", stderr)
                self.assertEqual(before, git(remote, "rev-parse", "refs/heads/mirror-test").stdout)

    def test_git_log_failure_is_row_local(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            add_bot_source_commit(repository, body=body)
            seed_remote_branch(repository, remote)
            source = Source(
                GOOD_SOURCE["id"],
                GOOD_SOURCE["url"],
                GOOD_SOURCE["dest"],
                version="1",
                effective_date="2026-01-01",
            )
            rows: list[SummaryRow] = []
            real_run_git = mirror.run_git

            def fail_destination_log(repo: Path, args, *, check: bool = True):
                if args and args[0] == "log":
                    return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"log failed")
                return real_run_git(repo, args, check=check)

            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ), mock.patch("mirror.run_git", side_effect=fail_destination_log):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertTrue(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("FAILED", rows[0].outcome)
            self.assertEqual("tag-recovery-error", rows[0].status)
            self.assertEqual("-", rows[0].commit)
            self.assertEqual("-", rows[0].tag)

    def test_human_author_with_mirror_commit_message_is_not_retagged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            path = repository / GOOD_SOURCE["dest"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            git(repository, "add", GOOD_SOURCE["dest"])
            subject = f"mirror: update {GOOD_SOURCE['id']} (sha256 {hashlib.sha256(body).hexdigest()[:12]})"
            git(
                repository,
                "-c",
                "user.name=human",
                "-c",
                "user.email=human@example.test",
                "commit",
                "--author=human <human@example.test>",
                "-m",
                subject,
            )
            seed_remote_branch(repository, remote)
            source = Source(
                GOOD_SOURCE["id"],
                GOOD_SOURCE["url"],
                GOOD_SOURCE["dest"],
                version="1",
                effective_date="2026-01-01",
            )
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertFalse(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("SKIPPED", rows[0].outcome)
            self.assertEqual("-", rows[0].tag)
            self.assertIn("SKIP", stderr.getvalue())

    def test_bot_author_with_human_committer_is_not_retagged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            path = repository / GOOD_SOURCE["dest"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            git(repository, "add", GOOD_SOURCE["dest"])
            subject = f"mirror: update {GOOD_SOURCE['id']} (sha256 {hashlib.sha256(body).hexdigest()[:12]})"
            git(
                repository,
                "-c",
                "user.name=human",
                "-c",
                "user.email=human@example.test",
                "commit",
                f"--author={mirror.BOT_NAME} <{mirror.BOT_EMAIL}>",
                "-m",
                subject,
            )
            seed_remote_branch(repository, remote)
            source = Source(
                GOOD_SOURCE["id"],
                GOOD_SOURCE["url"],
                GOOD_SOURCE["dest"],
                version="1",
                effective_date="2026-01-01",
            )
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertFalse(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("SKIPPED", rows[0].outcome)
            self.assertEqual("-", rows[0].tag)
            self.assertIn("SKIP", stderr.getvalue())

    def test_git_show_failure_is_row_local(self) -> None:
        first = {**GOOD_SOURCE, "id": "first", "url": "https://example.test/first.md", "dest": "cp-cps/first.md", "version": "1", "effective_date": "2026-01-01"}
        second = {**GOOD_SOURCE, "id": "second", "url": "https://example.test/second.md", "dest": "cp-cps/second.md", "version": "1", "effective_date": "2026-01-01"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            first_commit = add_bot_source_commit(repository, first, b"first content\n")
            second_commit = add_bot_source_commit(repository, second, b"second content\n")
            seed_remote_branch(repository, remote)
            sources = [Source(**first), Source(**second)]
            rows: list[SummaryRow] = []
            real_run_git = mirror.run_git

            def fail_first_show(repo: Path, args, *, check: bool = True):
                if args and args[0] == "show" and args[-1] == first_commit:
                    if check:
                        raise subprocess.CalledProcessError(1, args, output=b"", stderr=b"show failed")
                    return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"show failed")
                return real_run_git(repo, args, check=check)

            with mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch(
                "mirror.fetch_source", side_effect=[
                    FetchResult("200", b"first content\n"),
                    FetchResult("200", b"second content\n"),
                ]
            ), mock.patch("mirror.run_git", side_effect=fail_first_show):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    sources,
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertTrue(failed)
            self.assertEqual([], changed)
            self.assertEqual(1, len(retags))
            self.assertEqual("first", rows[0].id)
            self.assertEqual("FAILED", rows[0].outcome)
            self.assertEqual("-", rows[0].commit)
            self.assertEqual("-", rows[0].tag)
            self.assertEqual("second", rows[1].id)
            self.assertEqual("SKIPPED", rows[1].outcome)
            self.assertEqual(second_commit, retags[0].commit)
            self.assertIn("FAIL first: could not inspect destination commit", stderr.getvalue())

    def test_malformed_git_show_output_is_row_local(self) -> None:
        first = {**GOOD_SOURCE, "id": "first", "url": "https://example.test/first.md", "dest": "cp-cps/first.md", "version": "1", "effective_date": "2026-01-01"}
        second = {**GOOD_SOURCE, "id": "second", "url": "https://example.test/second.md", "dest": "cp-cps/second.md", "version": "1", "effective_date": "2026-01-01"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            first_commit = add_bot_source_commit(repository, first, b"first content\n")
            second_commit = add_bot_source_commit(repository, second, b"second content\n")
            seed_remote_branch(repository, remote)
            sources = [Source(**first), Source(**second)]
            rows: list[SummaryRow] = []
            real_run_git = mirror.run_git

            def return_malformed_show(repo: Path, args, *, check: bool = True):
                if args and args[0] == "show" and args[-1] == first_commit:
                    return subprocess.CompletedProcess(args, 0, stdout=b"malformed", stderr=b"")
                return real_run_git(repo, args, check=check)

            with mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch(
                "mirror.fetch_source", side_effect=[
                    FetchResult("200", b"first content\n"),
                    FetchResult("200", b"second content\n"),
                ]
            ), mock.patch("mirror.run_git", side_effect=return_malformed_show):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    sources,
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertTrue(failed)
            self.assertEqual([], changed)
            self.assertEqual(1, len(retags))
            self.assertEqual("FAILED", rows[0].outcome)
            self.assertEqual("-", rows[0].commit)
            self.assertEqual("-", rows[0].tag)
            self.assertEqual("SKIPPED", rows[1].outcome)
            self.assertEqual(second_commit, retags[0].commit)
            self.assertIn("FAIL first: could not parse destination commit", stderr.getvalue())

    def test_new_commit_subject_is_retagged_when_tag_is_missing(self) -> None:
        body = b"published content\n"
        source_data = dict(GOOD_SOURCE)
        source = Source(
            source_data["id"],
            source_data["url"],
            source_data["dest"],
            version="2.7",
            effective_date="2026-01-15",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            message = mirror.mirror_commit_message(
                source,
                hashlib.sha256(body).hexdigest(),
                archive_updated=False,
                archive_row_count=0,
            )
            add_bot_source_commit(repository, source_data, body, message)
            seed_remote_branch(repository, remote)
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertFalse(failed)
            self.assertEqual([], changed)
            self.assertEqual(1, len(retags))

    def test_bot_email_without_mirror_commit_message_is_not_retagged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            add_bot_source_commit(repository, body=body, message="published")
            seed_remote_branch(repository, remote)
            source = Source(
                GOOD_SOURCE["id"],
                GOOD_SOURCE["url"],
                GOOD_SOURCE["dest"],
                version="1",
                effective_date="2026-01-01",
            )
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertFalse(failed)
            self.assertEqual([], changed)
            self.assertEqual([], retags)
            self.assertEqual("SKIPPED", rows[0].outcome)

    def recover_versioned_source(
        self, message: str | None, *, human_committer: bool = False
    ) -> tuple[list[SummaryRow], list[mirror.RetagCandidate], bool]:
        body = b"published content\n"
        source = Source(
            GOOD_SOURCE["id"],
            GOOD_SOURCE["url"],
            GOOD_SOURCE["dest"],
            version="2.7",
            effective_date="2026-01-15",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            if human_committer:
                path = repository / GOOD_SOURCE["dest"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
                git(repository, "add", GOOD_SOURCE["dest"])
                git(
                    repository,
                    "-c",
                    "user.name=human",
                    "-c",
                    "user.email=human@example.test",
                    "commit",
                    f"--author={mirror.BOT_NAME} <{mirror.BOT_EMAIL}>",
                    "-m",
                    message or "",
                )
            else:
                add_bot_source_commit(repository, GOOD_SOURCE, body, message)
            seed_remote_branch(repository, remote)
            rows: list[SummaryRow] = []
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                changed, retags, failed = mirror.process_sources(
                    repository,
                    repository,
                    [source],
                    rows,
                    remote=str(remote),
                    target_branch_exists=True,
                )
            self.assertEqual([], changed)
            return rows, retags, failed

    def test_versioned_source_retags_legacy_subject_bot_commit(self) -> None:
        rows, retags, failed = self.recover_versioned_source(None)
        self.assertFalse(failed)
        self.assertEqual(1, len(retags))
        self.assertEqual("SKIPPED", rows[0].outcome)

    def test_versioned_source_does_not_retag_other_version_subject(self) -> None:
        digest = hashlib.sha256(b"published content\n").hexdigest()[:12]
        rows, retags, failed = self.recover_versioned_source(
            f"mirror: update {GOOD_SOURCE['id']} to v2.6 (sha256 {digest})"
        )
        self.assertFalse(failed)
        self.assertEqual([], retags)
        self.assertEqual("SKIPPED", rows[0].outcome)
        self.assertEqual("-", rows[0].tag)

    def test_new_subject_from_human_committer_is_not_retagged(self) -> None:
        digest = hashlib.sha256(b"published content\n").hexdigest()[:12]
        rows, retags, failed = self.recover_versioned_source(
            f"mirror: update {GOOD_SOURCE['id']} to v2.7 (sha256 {digest})",
            human_committer=True,
        )
        self.assertFalse(failed)
        self.assertEqual([], retags)
        self.assertEqual("SKIPPED", rows[0].outcome)
        self.assertEqual("-", rows[0].tag)

    def test_committed_blob_mismatch_does_not_push(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            before = git(repository, "rev-parse", "HEAD").stdout
            manifest = manifest_for_sources([GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "REMOTE": "origin", "TARGET_BRANCH": "mirror-test", "BASE_URL": BASE_URL, "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", b"new content\n")),
                mock.patch("mirror.sha256_blob", return_value="0" * 64),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| ADDED |", summary)
            self.assertNotIn("| UPDATED |", summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test", check=False)
            tags = git(repository, "ls-remote", "--tags", str(remote), check=False)
            self.assertEqual("", branch.stdout)
            self.assertEqual("", tags.stdout)
            self.assertEqual(before, git(repository, "rev-parse", "HEAD").stdout)
            self.assertFalse((repository / GOOD_SOURCE["dest"]).exists())

    # TODO(prod): Assert the racer SHA and git stderr for non-fast-forward failures.
    def test_non_fast_forward_push_is_rejected_without_tags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            original_process_sources = mirror.process_sources

            def process_and_advance(repo, worktree, sources, rows, **kwargs):
                result = original_process_sources(repo, worktree, sources, rows, **kwargs)
                advance_remote(root, repository, remote)
                return result

            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", b"new content\n")),
                mock.patch("mirror.process_sources", side_effect=process_and_advance),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| ADDED |", summary)
            self.assertNotIn("| UPDATED |", summary)
            self.assertIn("| FAILED |", summary)
            tags = git(repository, "ls-remote", "--tags", str(remote))
            self.assertEqual("", tags.stdout)

    def test_remote_sha_mismatch_creates_no_tag_then_recovers_our_commit(self) -> None:
        body = b"new content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            seed_remote_branch(repository, remote)
            hook = remote / "hooks" / "post-receive"
            hook.write_text(
                "#!/bin/sh\n"
                "while read old new ref; do\n"
                "  if [ \"$ref\" = refs/heads/mirror-test ]; then\n"
                "    advanced=$(GIT_AUTHOR_NAME=racer GIT_AUTHOR_EMAIL=racer@example.test "
                "GIT_COMMITTER_NAME=racer GIT_COMMITTER_EMAIL=racer@example.test "
                "git commit-tree \"$new^{tree}\" -p \"$new\" -m race)\n"
                "    git update-ref \"$ref\" \"$advanced\" \"$new\"\n"
                "  fi\n"
                "done\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            git(remote, "config", "core.hooksPath", str(remote / "hooks"))
            manifest = manifest_for_sources([GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)),
            ):
                self.assertEqual(1, mirror.main())
            first_summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", first_summary)
            self.assertNotIn("| ADDED |", first_summary)
            self.assertNotIn("| UPDATED |", first_summary)
            self.assertIn("| FAILED |", first_summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            advanced_sha = branch.stdout.split()[0]
            mirror_commit = git(remote, "rev-parse", f"{advanced_sha}^").stdout.strip()
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)

            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)),
            ):
                self.assertEqual(0, mirror.main())
            second_summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: RETAGGED**", second_summary)
            tag = tag_name(GOOD_SOURCE["id"], "1")
            tags = git(repository, "ls-remote", "--tags", str(remote)).stdout
            self.assertIn(f"{mirror_commit}\trefs/tags/{tag}^{{}}\n", tags)
            self.assertNotIn(f"{advanced_sha}\trefs/tags/{tag}\n", tags)

    def test_human_authored_identical_content_is_not_retagged(self) -> None:
        body = b"published content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            path = repository / GOOD_SOURCE["dest"]
            path.parent.mkdir(parents=True)
            path.write_bytes(body)
            git(repository, "add", GOOD_SOURCE["dest"])
            git(repository, "commit", "-m", "published")
            manifest = manifest_for_sources([GOOD_SOURCE])
            (repository / mirror.ARCHIVE_DEST).write_bytes(mirror.render_archive(manifest, BASE_URL))
            git(repository, "add", mirror.ARCHIVE_DEST)
            git(repository, "commit", "-m", "archive")
            seed_remote_branch(repository, remote)
            branch_before = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout
            hook = remote / "hooks" / "pre-receive"
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            git(remote, "config", "core.hooksPath", str(remote / "hooks"))
            manifest = manifest_for_sources([GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: NO CHANGE**", summary)
            self.assertNotIn("| RETAGGED |", summary)
            self.assertIn(
                f"| SKIPPED | {GOOD_SOURCE['id']} | https://example.test/cp-cps.md | 200 | {len(body)} |",
                summary,
            )
            self.assertIn(f"| skipped | {branch_before.split()[0][:12]} | - |", summary)
            self.assertIn("SKIP", stderr.getvalue())
            self.assertEqual(branch_before, git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)

    def test_skipped_source_with_existing_tag_does_not_push_tag(self) -> None:
        body = b"published content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            git(repository, "config", "user.name", mirror.BOT_NAME)
            git(repository, "config", "user.email", mirror.BOT_EMAIL)
            path = repository / GOOD_SOURCE["dest"]
            path.parent.mkdir(parents=True)
            path.write_bytes(body)
            git(repository, "add", GOOD_SOURCE["dest"])
            mirror_message = f"mirror: update {GOOD_SOURCE['id']} (sha256 {hashlib.sha256(body).hexdigest()[:12]})"
            git(repository, "commit", "-m", mirror_message)
            commit = git(repository, "rev-parse", "HEAD").stdout.strip()
            tag = tag_name(GOOD_SOURCE["id"], "1")
            git(repository, "tag", tag)
            archive_manifest = manifest_for_sources([GOOD_SOURCE])
            (repository / mirror.ARCHIVE_DEST).write_bytes(mirror.render_archive(archive_manifest, BASE_URL))
            git(repository, "add", mirror.ARCHIVE_DEST)
            git(repository, "commit", "-m", "archive")
            seed_remote_branch(repository, remote)
            git(repository, "push", "origin", f"refs/tags/{tag}")
            hooks = root / "hooks"
            hooks.mkdir()
            hook = hooks / "pre-receive"
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            git(remote, "config", "core.hooksPath", str(hooks))
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("| SKIPPED |", summary)
            self.assertNotIn("| RETAGGED |", summary)
            self.assertIn(f"{commit}\trefs/tags/{tag}\n", git(repository, "ls-remote", "--tags", str(remote)).stdout)

    def test_success_pushes_expected_tag(self) -> None:
        body = b"new content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            commit = branch.stdout.split()[0]
            tag = tag_name(GOOD_SOURCE["id"], "1")
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: CHANGED**", summary)
            self.assertNotIn("| FAILED |", summary)
            self.assertIn(f"| ADDED | {GOOD_SOURCE['id']} | https://example.test/cp-cps.md | 200 | {len(body)} |", summary)
            self.assertIn(f"| tagged | {commit[:12]} | {tag} |", summary)
            tags = git(repository, "ls-remote", "--tags", str(remote))
            self.assertIn(f"{commit}\trefs/tags/{tag}^{{}}\n", tags.stdout)

    def test_tag_push_failure_is_failed_then_retagged(self) -> None:
        body = b"new content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            hooks = root / "hooks"
            hooks.mkdir()
            hook = hooks / "pre-receive"
            marker = root / "tag-failed"
            hook.write_text(
                "#!/bin/sh\n"
                "while read old new ref; do\n"
                "  case \"$ref\" in\n"
                f"    refs/tags/*) if [ ! -f \"{marker}\" ]; then touch \"{marker}\"; exit 1; fi ;;\n"
                "  esac\n"
                "done\n"
                "exit 0\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            git(remote, "config", "core.hooksPath", str(hooks))
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| ADDED |", summary)
            self.assertNotIn("| UPDATED |", summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            commit = branch.stdout.split()[0]
            self.assertIn(f"| tag-push-error | {len(body)} |", summary)
            self.assertIn(f"| tag-push | {commit[:12]} | - |", summary)
            self.assertIn("could not push tag", stderr.getvalue())
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)
            self.assertTrue(marker.exists())
            tag = tag_name(GOOD_SOURCE["id"], "1")
            # The failed push leaves the local tag behind in this reused clone.
            self.assertEqual("tag", git(repository, "cat-file", "-t", f"refs/tags/{tag}").stdout.strip())
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            second_summary = summary_path.read_text(encoding="utf-8")
            second_summary = "### ATS mirror" + second_summary.rsplit("### ATS mirror", 1)[1]
            self.assertIn("**Result: RETAGGED**", second_summary)
            self.assertIn(f"| retagged | {commit[:12]} | {tag} |", second_summary)
            self.assertNotIn("Run aborted:", second_summary)
            self.assertEqual("tag", git(remote, "cat-file", "-t", f"refs/tags/{tag}").stdout.strip())
            self.assertEqual(commit, git(remote, "rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip())
            source = manifest.live_sources[0]
            expected_message = (
                f"{source.id} v{source.version}, effective {source.effective_date}\n\n"
                f"SHA-256: {hashlib.sha256(body).hexdigest()}\n"
                f"Source: {source.url}"
            )
            tag_object = git(remote, "cat-file", "-p", f"refs/tags/{tag}").stdout
            self.assertTrue(tag_object.endswith(f"\n\n{expected_message}\n"), tag_object)
            self.assertIn(f"\nobject {commit}\n", "\n" + tag_object)
            self.assertEqual(
                f"{mirror.BOT_NAME} <{mirror.BOT_EMAIL}>",
                git(remote, "for-each-ref", "--format=%(taggername) %(taggeremail)", f"refs/tags/{tag}").stdout.strip(),
            )

    def test_one_retag_failure_does_not_abort_later_retags(self) -> None:
        first = {**GOOD_SOURCE, "id": "first", "url": "https://example.test/first.md", "dest": "cp-cps/first.md", "version": "1", "effective_date": "2026-01-01"}
        second = {**GOOD_SOURCE, "id": "second", "url": "https://example.test/second.md", "dest": "cp-cps/second.md", "version": "1", "effective_date": "2026-01-01"}
        first_body = b"first content\n"
        second_body = b"second content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            first_commit = add_bot_source_commit(repository, first, first_body)
            second_commit = add_bot_source_commit(repository, second, second_body)
            seed_remote_branch(repository, remote)
            hooks = root / "hooks"
            hooks.mkdir()
            marker = root / "first-retag-failed"
            hook = hooks / "pre-receive"
            hook.write_text(
                "#!/bin/sh\n"
                "while read old new ref; do\n"
                "  case \"$ref\" in\n"
                f"    refs/tags/*) if [ ! -f \"{marker}\" ]; then touch \"{marker}\"; exit 1; fi ;;\n"
                "  esac\n"
                "done\n"
                "exit 0\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            git(remote, "config", "core.hooksPath", str(hooks))
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([first, second])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch(
                    "mirror.fetch_source",
                    side_effect=[FetchResult("200", first_body), FetchResult("200", second_body)],
                ),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 added, 0 updated, 0 skipped, 1 retagged, 1 failed", summary)
            self.assertIn("| FAILED | first |", summary)
            self.assertIn("| RETAGGED | second |", summary)
            self.assertNotIn("Run aborted:", summary)
            first_tag = tag_name(first["id"], "1")
            second_tag = tag_name(second["id"], "1")
            tags = git(repository, "ls-remote", "--tags", str(remote)).stdout
            self.assertNotIn(f"{first_commit}\trefs/tags/{first_tag}^{{}}\n", tags)
            self.assertIn(f"{second_commit}\trefs/tags/{second_tag}^{{}}\n", tags)

    def test_archive_only_change_creates_missing_remote_branch(self) -> None:
        body = b"published content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            git(repository, "config", "user.name", mirror.BOT_NAME)
            git(repository, "config", "user.email", mirror.BOT_EMAIL)
            path = repository / GOOD_SOURCE["dest"]
            path.parent.mkdir(parents=True)
            path.write_bytes(body)
            git(repository, "add", GOOD_SOURCE["dest"])
            git(repository, "commit", "-m", "published")
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: CHANGED**", summary)
            self.assertIn("archive-only commit", summary)
            self.assertNotEqual("", git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)

    def test_aborted_run_renders_failed_summary_and_logs_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            error = r"tag|name\bad"
            with mock.patch("sys.stdout", new=io.StringIO()) as stdout, mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch(
                "mirror.process_sources", side_effect=RuntimeError(error)
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            escaped_error = r"tag\|name\\bad"
            self.assertIn("**Result: FAILED** - 0 added, 0 updated, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn(f"Run aborted: {escaped_error}", summary)
            self.assertIn(f"Run aborted: {escaped_error}", stdout.getvalue())

    def test_remote_base_abort_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.remote_base", side_effect=RuntimeError("remote lookup failed")),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 added, 0 updated, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn("Run aborted: remote lookup failed", summary)

    def test_keyboard_interrupt_during_remote_base_propagates_after_failed_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.remote_base", side_effect=KeyboardInterrupt),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    mirror.main()
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 added, 0 updated, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn("Run aborted: KeyboardInterrupt", summary)

    def test_keyboard_interrupt_propagates_after_failed_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            manifest = manifest_for_sources([GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {**RUN_ENV_DEFAULTS,
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "BASE_URL": BASE_URL,
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
                mock.patch("mirror.fetch_source", side_effect=KeyboardInterrupt),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    mirror.main()
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 added, 0 updated, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn("Run aborted: KeyboardInterrupt", summary)

    def test_partial_failure_is_reported_after_other_entries_are_processed(self) -> None:
        second = {**GOOD_SOURCE, "id": "missing", "dest": "cp-cps/missing.md"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            manifest = manifest_for_sources([GOOD_SOURCE, second])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {**RUN_ENV_DEFAULTS,
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "BASE_URL": BASE_URL,
                    "GITHUB_STEP_SUMMARY": "",
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_manifest", return_value=manifest
            ), mock.patch("mirror.fetch_source",
                side_effect=[FetchResult("200", b"new content\n"), FetchResult("404", None)],
            ):
                self.assertEqual(1, mirror.main())
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            commit = branch.stdout.split()[0]
            tags = git(repository, "ls-remote", "--tags", str(remote))
            tree = git(remote, "ls-tree", "-r", "--name-only", commit)
            self.assertIn(f"{commit}\trefs/tags/{tag_name(GOOD_SOURCE['id'], '1')}^{{}}\n", tags.stdout)
            self.assertIn(GOOD_SOURCE["dest"] + "\n", tree.stdout)
            self.assertNotIn(second["dest"] + "\n", tree.stdout)
            self.assertIn(
                "| FAILED | missing | https://example.test/cp-cps.md | 404 | - | `-` | failed | - | - |",
                stderr.getvalue(),
            )


    def test_missing_entity_is_a_configuration_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "REMOTE": "origin", "TARGET_BRANCH": "mirror-test", "BASE_URL": BASE_URL, "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", side_effect=ValueError("manifest entity ats is missing")),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertIn("manifest entity ats is missing", summary)
            self.assertEqual("", git(repository, "ls-remote", "--heads", str(remote)).stdout)

    def test_empty_live_entries_commit_empty_archive_only(self) -> None:
        manifest = mirror.Manifest("ats", (), (), ())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()) as stderr,
                mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "REMOTE": "origin", "TARGET_BRANCH": "mirror-test", "BASE_URL": BASE_URL, "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_manifest", return_value=manifest),
            ):
                self.assertEqual(0, mirror.main())
            self.assertIn("no live entries found for entity ats", stderr.getvalue())
            self.assertIn("**Result: CHANGED**", summary_path.read_text(encoding="utf-8"))
            self.assertIn("archive-only commit", summary_path.read_text(encoding="utf-8"))
            self.assertNotEqual("", git(repository, "ls-remote", "--heads", str(remote)).stdout)

    def test_base_url_is_required(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "TARGET_BRANCH": "mirror-test", "BASE_URL": "", "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
            ):
                self.assertEqual(1, mirror.main())
            self.assertIn("BASE_URL is required", summary_path.read_text(encoding="utf-8"))


class OutcomeRunTests(unittest.TestCase):
    """ADDED and UPDATED outcomes as produced by mirror.main()."""

    def test_existing_different_file_reports_updated(self) -> None:
        body = b"updated content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            add_bot_source_commit(repository, body=b"old content\n")
            seed_remote_branch(repository, remote)
            code, stdout, _stderr, summary = run_main(
                root,
                repository,
                manifest_for_sources([GOOD_SOURCE]),
                lambda source, **_kwargs: FetchResult("200", body),
            )
            self.assertEqual(0, code)
            self.assertIn("**Result: CHANGED** - 0 added, 1 updated, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn(f"| UPDATED | {GOOD_SOURCE['id']} |", summary)
            self.assertNotIn("| ADDED |", summary)
            self.assertIn("**Result: CHANGED**", stdout)

    def test_mixed_run_reports_added_and_updated(self) -> None:
        bodies = {"one": b"new one\n", "two": b"new two\n"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            old_source = {"id": "one", "url": f"{BASE_URL}/one.md", "dest": "cp-cps/one.md"}
            add_bot_source_commit(repository, old_source, b"old one\n")
            seed_remote_branch(repository, remote)
            manifest = mirror.Manifest(
                "ats",
                tuple(
                    mirror.ManifestEntry(name, "2.7", "2026-01-15", None, f"/{name}.md", None)
                    for name in bodies
                ),
                (),
                tuple(
                    Source(name, f"{BASE_URL}/{name}.md", f"cp-cps/{name}.md", version="2.7", effective_date="2026-01-15")
                    for name in bodies
                ),
            )
            code, stdout, _stderr, summary = run_main(
                root,
                repository,
                manifest,
                lambda source, **_kwargs: FetchResult("200", bodies[source.id]),
            )
            self.assertEqual(0, code)
            expected = "**Result: CHANGED** - 1 added, 1 updated, 0 skipped, 0 retagged, 0 failed"
            self.assertIn(expected, summary)
            self.assertIn(expected, stdout)
            self.assertIn("| UPDATED | one |", summary)
            self.assertIn("| ADDED | two |", summary)


class SummaryRenderingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            SummaryRow(
                "ADDED",
                "new-source",
                "https://example.test/new|source.md",
                "200",
                "25",
                "newhash",
                "tagged",
                "0123456789ab",
                "new-source/v2.7",
            ),
            SummaryRow(
                "SKIPPED",
                "same-source",
                "https://example.test/same.md",
                "200",
                "25",
                "samehash",
                "skipped",
                "fedcba987654",
                "-",
            ),
            SummaryRow(
                "FAILED",
                "missing-source",
                "https://example.test/missing.md",
                "404",
                "-",
                "-",
                "failed",
                "-",
                "-",
            ),
        ]

    def test_archive_summary_line_formats_each_state(self) -> None:
        rendered_hash = "a" * 64
        cases = [
            (
                {"processed": True, "commit": "123456789abcdef", "pushed": True},
                "archive.json: UPDATED - 3 rows, sha256 aaaaaaaaaaaa - in commit 123456789abc",
            ),
            (
                {
                    "processed": True,
                    "commit": "123456789abcdef",
                    "pushed": True,
                    "failed_after_push": 1,
                },
                "archive.json: UPDATED - 3 rows, sha256 aaaaaaaaaaaa - in commit 123456789abc (1 entry failed after push)",
            ),
            (
                {"processed": True, "commit": "123456789abcdef"},
                "archive.json: NOT PUSHED - 3 rows, sha256 aaaaaaaaaaaa - committed locally in 123456789abc, push not verified",
            ),
            (
                {"processed": True, "run_failed": True},
                "archive.json: PENDING - archive section changed but Markdown mirroring failed; archive-only commit withheld",
            ),
            (
                {"processed": True, "run_failed": True, "failed_entries": 2},
                "archive.json: NOT UPDATED - 2 entries failed this run",
            ),
            ({}, "archive.json: NOT EVALUATED"),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(
                    expected,
                    mirror.archive_summary_line(rendered_hash, "b" * 64, 3, **kwargs),
                )
        with self.assertRaisesRegex(RuntimeError, "has no commit after a successful run"):
            mirror.archive_summary_line(rendered_hash, "b" * 64, 3, processed=True)
        self.assertEqual(
            "archive.json: UNCHANGED - 3 rows, sha256 aaaaaaaaaaaa",
            mirror.archive_summary_line(rendered_hash, rendered_hash, 3),
        )
        self.assertEqual(
            "archive.json: NOT UPDATED - 1 entry failed this run",
            mirror.archive_summary_line(
                rendered_hash, rendered_hash, 3, processed=True, failed_entries=1
            ),
        )
        self.assertEqual("archive.json: NOT EVALUATED", mirror.archive_summary_line(None, None))
        self.assertIn(
            "archive.json: NOT EVALUATED",
            render_summary(self.rows, "origin", "mirror-dev"),
        )

    def test_summary_has_outcome_identifiers_and_escaped_cells(self) -> None:
        summary = render_summary(self.rows, "origin", "mirror-dev")
        self.assertIn("### ATS mirror -> `mirror-dev` on `origin`", summary)
        self.assertIn("**Result: FAILED** - 1 added, 0 updated, 1 skipped, 0 retagged, 1 failed", summary)
        self.assertIn(
            "| outcome | id | url | status | bytes | sha256 | action | commit | tag |",
            summary,
        )
        self.assertIn(
            r"| ADDED | new-source | https://example.test/new\|source.md | 200 | 25 | `newhash` | tagged | 0123456789ab | new-source/v2.7 |",
            summary,
        )
        self.assertIn(
            "| SKIPPED | same-source | https://example.test/same.md | 200 | 25 | `samehash` | skipped | fedcba987654 | - |",
            summary,
        )
        self.assertIn(
            "| FAILED | missing-source | https://example.test/missing.md | 404 | - | `-` | failed | - | - |",
            summary,
        )

        self.assertEqual(r"one\\\|two", mirror.escape_table_cell(r"one\|two"))

    def test_summary_replaces_control_characters_in_cells(self) -> None:
        row = SummaryRow(
            "ADDED",
            "line\nbreak\t\x1b",
            "https://example.test/a\r\nb",
            "2\n00",
            "1\t2",
            "hash\x00value",
            "tagged",
            "commit",
            "tag",
        )
        summary = render_summary([row], "origin", "mirror-dev")
        self.assertIn("| ADDED | line break   | https://example.test/a  b | 2 00 | 1 2 |", summary)
        self.assertNotIn("\x00", summary)
        self.assertNotIn("\x1b", summary)
        self.assertNotIn("\t", summary)

    def test_headline_reports_changed_and_no_change(self) -> None:
        self.assertEqual(
            "**Result: CHANGED** - 1 added, 0 updated, 0 skipped, 0 retagged, 0 failed",
            run_headline([self.rows[0]]),
        )
        self.assertEqual(
            "**Result: NO CHANGE** - 0 added, 0 updated, 1 skipped, 0 retagged, 0 failed",
            run_headline([self.rows[1]]),
        )

    def test_control_characters_are_sanitized_in_logs_and_abort_output(self) -> None:
        with mock.patch("sys.stderr", new=io.StringIO()) as stderr:
            mirror.log("bad\n::warning")
            self.assertEqual("bad ::warning\n", stderr.getvalue())
        with mock.patch("sys.stdout", new=io.StringIO()) as stdout, mock.patch(
            "sys.stderr", new=io.StringIO()
        ):
            write_summary([], "origin", "mirror-test", aborted_error="bad\n::warning")
        self.assertIn("Run aborted: bad ::warning\n", stdout.getvalue())

    def test_write_summary_logs_headline_to_stdout(self) -> None:
        with (
            mock.patch("sys.stdout", new=io.StringIO()) as stdout,
            mock.patch("sys.stderr", new=io.StringIO()),
            mock.patch.dict(os.environ, {**RUN_ENV_DEFAULTS, "GITHUB_STEP_SUMMARY": ""}, clear=False),
        ):
            write_summary([self.rows[0]], "origin", "mirror-dev")
        self.assertEqual(
            "**Result: CHANGED** - 1 added, 0 updated, 0 skipped, 0 retagged, 0 failed\n"
            "archive.json: NOT EVALUATED\n",
            stdout.getvalue(),
        )


class VersionTagCollisionAndTargetTests(unittest.TestCase):
    def source_manifest(
        self,
        body: bytes,
        *,
        source_id: str = "one",
        version: str = "2.7",
        archive_versions: tuple[str, ...] = (),
    ) -> tuple[mirror.Manifest, Source]:
        source = Source(
            source_id,
            f"{BASE_URL}/{source_id}.md",
            f"cp-cps/{source_id}.md",
            hashlib.sha256(body).hexdigest(),
            version,
            "2026-01-15",
        )
        live = mirror.ManifestEntry(
            source_id,
            version,
            "2026-01-15",
            None,
            f"/{source_id}.md",
            source.expected_sha256,
        )
        archive = tuple(
            mirror.ManifestEntry(
                source_id,
                archive_version,
                "2025-01-15",
                f"/{source_id}-{archive_version}.pdf",
                None,
                None,
            )
            for archive_version in archive_versions
        )
        return mirror.Manifest("ats", (live,), archive, (source,)), source

    @staticmethod
    def fetch(body: bytes):
        return lambda _source, **_kwargs: FetchResult("200", body)

    def create_remote_annotated_tag(
        self,
        repository: Path,
        remote: Path,
        source: Source,
        commit: str,
        body: bytes,
    ) -> str:
        tag = mirror.tag_name(source.id, source.version or "")
        message = (
            f"{source.id} v{source.version}, effective {source.effective_date}\n\n"
            f"SHA-256: {hashlib.sha256(body).hexdigest()}\n"
            f"Source: {source.url}"
        )
        git(repository, "-c", f"user.name={mirror.BOT_NAME}", "-c", f"user.email={mirror.BOT_EMAIL}", "-c", "tag.gpgSign=false", "tag", "-a", "-f", tag, commit, "-m", message)
        git(repository, "push", str(remote), f"refs/tags/{tag}")
        git(repository, "tag", "-d", tag)
        return tag

    def side_commit(self, repository: Path, source: Source, body: bytes) -> str:
        """Commit body on a side branch that the target branch never contains."""

        git(repository, "checkout", "-q", "-b", "side")
        commit = add_bot_source_commit(
            repository, {"id": source.id, "url": source.url, "dest": source.dest}, body, "side copy"
        )
        git(repository, "checkout", "-q", "-")
        return commit

    def tagger(self, remote: Path, tag: str) -> str:
        return git(
            remote, "for-each-ref", "--format=%(taggername) %(taggeremail)", f"refs/tags/{tag}"
        ).stdout.strip()

    def test_new_mirror_creates_exact_annotated_version_tag(self) -> None:
        body = b"new content\n"
        manifest, source = self.source_manifest(body)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            code, _stdout, _stderr, summary = run_main(root, repository, manifest, self.fetch(body))
            self.assertEqual(0, code)
            branch = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            tag = mirror.tag_name(source.id, source.version or "")
            tag_object = git(remote, "cat-file", "-p", f"refs/tags/{tag}").stdout
            expected = (
                f"{source.id} v{source.version}, effective {source.effective_date}\n\n"
                f"SHA-256: {source.expected_sha256}\n"
                f"Source: {source.url}\n"
            )
            self.assertTrue(tag_object.startswith(f"object {branch}\ntype commit\ntag {tag}\n"), tag_object)
            self.assertTrue(tag_object.endswith(f"\n\n{expected}"), tag_object)
            self.assertEqual(f"{mirror.BOT_NAME} <{mirror.BOT_EMAIL}>", self.tagger(remote, tag))
            self.assertIn(f"| ADDED | {source.id} |", summary)
            self.assertIn(f"| tagged | {branch[:12]} | {tag} |", summary)
            self.assertNotIn("refs/tags/dev/", git(remote, "show-ref").stdout)

    def test_tag_message_replaces_control_characters(self) -> None:
        source = Source(
            "one",
            "https://example.test/one.md",
            "cp-cps/one.md",
            None,
            "2.7",
            "2026-01-15\r\n::warning\x1b",
        )
        message = mirror.tag_message(source, "a" * 64)
        self.assertEqual(
            [
                "one v2.7, effective 2026-01-15  ::warning ",
                "",
                f"SHA-256: {'a' * 64}",
                "Source: https://example.test/one.md",
            ],
            message.split("\n"),
        )

    def test_existing_matching_tag_on_target_is_plain_skip(self) -> None:
        body = b"same content\n"
        manifest, source = self.source_manifest(body)
        source_data = {"id": source.id, "url": source.url, "dest": source.dest}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            tagged = add_bot_source_commit(repository, source_data, body)
            tag = self.create_remote_annotated_tag(repository, remote, source, tagged, body)
            add_bot_source_commit(repository, source_data, b"later edit\n", "edit")
            seed_remote_branch(repository, remote)
            code, _stdout, stderr, summary = run_main(root, repository, manifest, self.fetch(body))
            self.assertEqual(0, code)
            self.assertIn("| UPDATED | one |", summary)
            self.assertIn("| skipped |", summary)
            self.assertNotIn("tag-elsewhere", summary)
            self.assertNotIn("WARNING", stderr)
            self.assertEqual(tagged, git(remote, "rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip())

    def test_existing_matching_tag_elsewhere_is_reported_with_warning(self) -> None:
        body = b"same content\n"
        manifest, source = self.source_manifest(body)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            seed_remote_branch(repository, remote)
            elsewhere = self.side_commit(repository, source, body)
            tag = self.create_remote_annotated_tag(repository, remote, source, elsewhere, body)
            code, _stdout, stderr, summary = run_main(root, repository, manifest, self.fetch(body))
            self.assertEqual(0, code)
            branch = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            self.assertIn("**Result: CHANGED**", summary)
            self.assertIn(f"| tag-elsewhere {elsewhere[:12]} | {branch[:12]} | - |", summary)
            self.assertIn(f"WARNING: tag {tag} already exists with matching bytes on {elsewhere}", stderr)
            self.assertEqual(elsewhere, git(remote, "rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip())

    def test_recovery_reports_tag_on_target_and_tag_elsewhere(self) -> None:
        body = b"published content\n"
        manifest, source = self.source_manifest(body)
        source_data = {"id": source.id, "url": source.url, "dest": source.dest}
        for elsewhere in (False, True):
            with self.subTest(elsewhere=elsewhere), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, remote = make_repository(root)
                if elsewhere:
                    tagged = self.side_commit(repository, source, body)
                    add_bot_source_commit(repository, source_data, body)
                else:
                    tagged = add_bot_source_commit(repository, source_data, body)
                tag = self.create_remote_annotated_tag(repository, remote, source, tagged, body)
                seed_remote_branch(repository, remote)
                code, _stdout, stderr, summary = run_main(root, repository, manifest, self.fetch(body))
                self.assertEqual(0, code)
                self.assertIn("0 retagged, 0 failed", summary)
                self.assertIn("| SKIPPED | one |", summary)
                if elsewhere:
                    self.assertIn(f"| tag-elsewhere {tagged[:12]} |", summary)
                    self.assertIn(f"WARNING: tag {tag} already exists", stderr)
                else:
                    self.assertIn("| skipped |", summary)
                    self.assertNotIn("WARNING", stderr)

    def test_new_mirror_tag_collision_fails_before_branch_update(self) -> None:
        old_body = b"old content\n"
        new_body = b"new content\n"
        manifest, source = self.source_manifest(new_body)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            seed_remote_branch(repository, remote)
            base = git(repository, "rev-parse", "HEAD").stdout.strip()
            conflict_commit = self.side_commit(repository, source, old_body)
            self.create_remote_annotated_tag(repository, remote, source, conflict_commit, old_body)
            code, _stdout, stderr, summary = run_main(root, repository, manifest, self.fetch(new_body))
            self.assertEqual(1, code)
            self.assertIn("| tag-collision |", summary)
            self.assertIn(f"tag collision for one/v2.7: tagged commit {conflict_commit}", stderr)
            self.assertEqual(base, git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip())

    def test_recovery_tag_collision_fails(self) -> None:
        branch_body = b"branch content\n"
        conflict_body = b"conflict content\n"
        manifest, source = self.source_manifest(branch_body)
        source_data = {"id": source.id, "url": source.url, "dest": source.dest}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            branch_commit = add_bot_source_commit(repository, source_data, branch_body)
            git(repository, "push", str(remote), "HEAD:refs/heads/mirror-test")
            conflict_commit = add_bot_source_commit(repository, source_data, conflict_body)
            self.create_remote_annotated_tag(repository, remote, source, conflict_commit, conflict_body)
            code, _stdout, _stderr, summary = run_main(root, repository, manifest, self.fetch(branch_body))
            self.assertEqual(1, code)
            self.assertIn("| tag-collision |", summary)
            self.assertEqual(branch_commit, git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip())

    def test_tag_failure_after_branch_push_is_row_local(self) -> None:
        bodies = {"one": b"one content\n", "two": b"two content\n"}
        sources = [
            {
                "id": entry_id,
                "url": f"{BASE_URL}/{entry_id}.md",
                "dest": f"cp-cps/{entry_id}.md",
                "expected_sha256": hashlib.sha256(body).hexdigest(),
            }
            for entry_id, body in bodies.items()
        ]
        manifest = manifest_for_sources(sources)
        for failure in ("collision", "create"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, remote = make_repository(root)
                seed_remote_branch(repository, remote)
                conflict = self.side_commit(repository, manifest.live_sources[0], b"other bytes\n")
                real_push_and_verify = mirror.push_and_verify
                real_run_git = mirror.run_git

                def push_then_collide(*args, **kwargs):
                    real_push_and_verify(*args, **kwargs)
                    git(repository, "push", str(remote), f"{conflict}:refs/tags/one/v1")

                def fail_first_tag(repo: Path, args, *, check: bool = True):
                    if "tag" in args and "-a" in args and "one/v1" in args:
                        return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"tag refused")
                    return real_run_git(repo, args, check=check)

                patch = (
                    mock.patch("mirror.push_and_verify", side_effect=push_then_collide)
                    if failure == "collision"
                    else mock.patch("mirror.run_git", side_effect=fail_first_tag)
                )
                code, _stdout, stderr, summary = run_main(
                    root,
                    repository,
                    manifest,
                    lambda source, **_kwargs: FetchResult("200", bodies[source.id]),
                    extra_patches=(patch,),
                )
                self.assertEqual(1, code)
                self.assertNotIn("Run aborted:", summary)
                one_commit = re.search(r"COMMIT one: \S+ at ([0-9a-f]{40})", stderr).group(1)
                head = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
                status, action = (
                    ("tag-collision", "tag-check") if failure == "collision" else ("tag-create-error", "tag-create")
                )
                self.assertIn(f"| FAILED | one | {BASE_URL}/one.md | {status} |", summary)
                self.assertIn(f"| {action} | {one_commit[:12]} | - |", summary)
                self.assertIn(f"| ADDED | two |", summary)
                self.assertIn(f"| tagged | {head[:12]} | two/v1 |", summary)
                self.assertEqual(head, git(remote, "rev-parse", "refs/tags/two/v1^{commit}").stdout.strip())
                if failure == "create":
                    self.assertIn("could not create local tag one/v1: tag refused", stderr)
                    self.assertNotIn("refs/tags/one/v1", git(remote, "show-ref").stdout)

    def two_entry_manifest(self) -> tuple[mirror.Manifest, dict[str, bytes]]:
        bodies = {"one": b"one content\n", "two": b"two content\n"}
        sources = [
            {
                "id": entry_id,
                "url": f"{BASE_URL}/{entry_id}.md",
                "dest": f"cp-cps/{entry_id}.md",
                "expected_sha256": hashlib.sha256(body).hexdigest(),
            }
            for entry_id, body in bodies.items()
        ]
        return manifest_for_sources(sources), bodies

    def test_preflight_tag_collision_keeps_archive_out_of_commits(self) -> None:
        manifest, bodies = self.two_entry_manifest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            seed_remote_branch(repository, remote)
            base = git(repository, "rev-parse", "HEAD").stdout.strip()
            conflict = self.side_commit(repository, manifest.live_sources[0], b"other bytes\n")
            git(repository, "push", str(remote), f"{conflict}:refs/tags/one/v1")
            code, stdout, stderr, summary = run_main(
                root,
                repository,
                manifest,
                lambda source, **_kwargs: FetchResult("200", bodies[source.id]),
            )
            self.assertEqual(1, code)
            head = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            self.assertEqual(base, git(remote, "rev-parse", f"{head}~1").stdout.strip())
            self.assertEqual(
                ["cp-cps/two.md"],
                git(remote, "diff-tree", "--no-commit-id", "--name-only", "-r", head).stdout.splitlines(),
            )
            self.assertEqual("", git(remote, "ls-tree", head, mirror.ARCHIVE_DEST).stdout)
            self.assertIn(f"| FAILED | one | {BASE_URL}/one.md | tag-collision |", summary)
            self.assertIn("| ADDED | two |", summary)
            self.assertIn("SKIP archive.json: not updated because 1 entry failed this run", stderr)
            self.assertNotIn("archive.json was already pushed", stderr)
            line = "archive.json: NOT UPDATED - 1 entry failed this run"
            self.assertIn(line, stdout)
            self.assertIn(line, summary)

    def test_tag_race_after_push_warns_that_archive_was_pushed(self) -> None:
        manifest, bodies = self.two_entry_manifest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            seed_remote_branch(repository, remote)
            base = git(repository, "rev-parse", "HEAD").stdout.strip()
            conflict = self.side_commit(repository, manifest.live_sources[0], b"other bytes\n")
            real_push_and_verify = mirror.push_and_verify

            def push_then_collide(*args, **kwargs):
                real_push_and_verify(*args, **kwargs)
                git(repository, "push", str(remote), f"{conflict}:refs/tags/one/v1")

            code, stdout, stderr, summary = run_main(
                root,
                repository,
                manifest,
                lambda source, **_kwargs: FetchResult("200", bodies[source.id]),
                extra_patches=(mock.patch("mirror.push_and_verify", side_effect=push_then_collide),),
            )
            self.assertEqual(1, code)
            head = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            archive_commit = git(
                remote, "log", "--format=%H", f"{base}..{head}", "--", mirror.ARCHIVE_DEST
            ).stdout.split()[-1]
            archive_hash = hashlib.sha256(
                git(remote, "cat-file", "blob", f"{head}:{mirror.ARCHIVE_DEST}").stdout.encode()
            ).hexdigest()
            self.assertIn(f"| FAILED | one | {BASE_URL}/one.md | tag-collision |", summary)
            self.assertIn(
                f"WARNING: archive.json was already pushed in commit {archive_commit[:12]} "
                "before a conflicting tag appeared for one",
                stderr,
            )
            line = (
                f"archive.json: UPDATED - 0 rows, sha256 {archive_hash[:12]} - in commit "
                f"{archive_commit[:12]} (1 entry failed after push)"
            )
            self.assertIn(line, stdout)
            self.assertIn(line, summary)

    def test_legacy_and_versioned_recovery_add_version_tag_and_keep_dev_tag(self) -> None:
        body = b"published content\n"
        digest = hashlib.sha256(body).hexdigest()
        for versioned in (False, True):
            with self.subTest(versioned=versioned), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, remote = make_repository(root)
                source_data = {"id": "one", "url": f"{BASE_URL}/one.md", "dest": "cp-cps/one.md"}
                subject = (
                    f"mirror: update one to v2.7 (sha256 {digest[:12]})"
                    if versioned
                    else f"mirror: update one (sha256 {digest[:12]})"
                )
                commit = add_bot_source_commit(repository, source_data, body, subject)
                dev_tag = f"dev/one/{commit[:12]}"
                git(repository, "tag", dev_tag, commit)
                git(repository, "push", str(remote), "HEAD:refs/heads/mirror-test", f"refs/tags/{dev_tag}")
                manifest, source = self.source_manifest(body)
                code, _stdout, _stderr, summary = run_main(root, repository, manifest, self.fetch(body))
                self.assertEqual(0, code)
                self.assertIn("| RETAGGED | one |", summary)
                tags = git(remote, "show-ref").stdout
                version_tag = mirror.tag_name(source.id, source.version or "")
                self.assertIn(f"refs/tags/{dev_tag}\n", tags)
                self.assertIn(f"refs/tags/{version_tag}\n", tags)
                self.assertEqual(commit, git(remote, "rev-parse", f"refs/tags/{version_tag}^{{commit}}").stdout.strip())
                self.assertEqual(f"{mirror.BOT_NAME} <{mirror.BOT_EMAIL}>", self.tagger(remote, version_tag))

    def test_archive_only_commit_message_identity_and_summary(self) -> None:
        body = b"published content\n"
        first_manifest, _source = self.source_manifest(body, archive_versions=("2.5",))
        second_manifest, _source = self.source_manifest(body, archive_versions=("2.5", "2.6"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, first_manifest, self.fetch(body))[0])
            markdown_commit = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            code, stdout, _stderr, summary = run_main(root, repository, second_manifest, self.fetch(body))
            self.assertEqual(0, code)
            archive_commit = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            self.assertEqual(markdown_commit, git(remote, "rev-parse", f"{archive_commit}^").stdout.strip())
            archive = mirror.render_archive(second_manifest, BASE_URL)
            archive_hash = hashlib.sha256(archive).hexdigest()
            manifest_url = mirror.join_website_path(BASE_URL, mirror.MANIFEST_PATH)
            message = git(remote, "show", "-s", "--format=%B", archive_commit).stdout.rstrip("\n")
            self.assertEqual(mirror.archive_commit_message(archive_hash, 2, manifest_url), message)
            lines = message.split("\n")
            self.assertEqual(f"mirror: update archive.json (sha256 {archive_hash[:12]})", lines[0])
            self.assertIn("Update archive index with 2 rows from the authoritative", lines[2])
            self.assertIn(f"Source: {manifest_url}", lines)
            self.assertTrue(all(len(line) <= 72 for line in lines if not line.startswith(("Source: ", "SHA-256: "))))
            identity = git(remote, "show", "-s", "--format=%an <%ae>%n%cn <%ce>", archive_commit).stdout.split("\n")[:2]
            self.assertEqual([f"{mirror.BOT_NAME} <{mirror.BOT_EMAIL}>"] * 2, identity)
            self.assertEqual(
                [mirror.ARCHIVE_DEST],
                git(remote, "diff-tree", "--no-commit-id", "--name-only", "-r", archive_commit).stdout.split(),
            )
            self.assertEqual("", git(remote, "tag", "--points-at", archive_commit).stdout)
            self.assertIn("**Result: CHANGED** - 0 added, 0 updated, 1 skipped, 0 retagged, 0 failed", summary)
            expected_line = (
                f"archive.json: UPDATED - 2 rows, sha256 {archive_hash[:12]} - "
                f"archive-only commit {archive_commit[:12]}"
            )
            self.assertIn(expected_line, stdout.splitlines())
            self.assertIn(expected_line, summary.splitlines())

    def test_archive_only_blob_mismatch_is_caught_locally_and_remotely(self) -> None:
        body = b"published content\n"
        first_manifest, _source = self.source_manifest(body, archive_versions=("2.5",))
        second_manifest, _source = self.source_manifest(body, archive_versions=("2.5", "2.6"))
        for check in ("local", "remote"):
            with self.subTest(check=check), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository, remote = make_repository(root)
                self.assertEqual(0, run_main(root, repository, first_manifest, self.fetch(body))[0])
                before = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
                real_sha256_blob = mirror.sha256_blob

                def wrong_archive_sha256(worktree: Path, ref: str, dest: str) -> str:
                    # The local check reads HEAD; the remote check reads the fetched SHA.
                    if dest == mirror.ARCHIVE_DEST and (ref == "HEAD") == (check == "local"):
                        return "0" * 64
                    return real_sha256_blob(worktree, ref, dest)

                code, _stdout, stderr, summary = run_main(
                    root,
                    repository,
                    second_manifest,
                    self.fetch(body),
                    extra_patches=(mock.patch("mirror.sha256_blob", side_effect=wrong_archive_sha256),),
                )
                self.assertEqual(1, code)
                self.assertIn("**Result: FAILED**", summary)
                after = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
                if check == "local":
                    self.assertIn(f"archive-only commit sha256 {'0' * 64}", stderr)
                    self.assertIn("nothing pushed", stderr)
                    self.assertEqual(before, after)
                else:
                    self.assertIn(f"archive.json remote blob sha256 {'0' * 64}", stderr)
                    self.assertNotEqual(before, after)
                    self.assertIn("archive.json: NOT PUSHED", summary)

    def test_archive_only_commit_is_not_a_recovery_candidate(self) -> None:
        body = b"published content\n"
        first_manifest, _source = self.source_manifest(body, archive_versions=("2.6",))
        second_manifest, source = self.source_manifest(body, archive_versions=("2.6", "2.7"))
        tag = mirror.tag_name(source.id, source.version or "")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            self.assertEqual(0, run_main(root, repository, first_manifest, self.fetch(body))[0])
            markdown_commit = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            self.assertEqual(0, run_main(root, repository, second_manifest, self.fetch(body))[0])
            archive_commit = git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip()
            self.assertNotEqual(markdown_commit, archive_commit)
            git(remote, "tag", "-d", tag)
            code, _stdout, _stderr, summary = run_main(root, repository, second_manifest, self.fetch(body))
            self.assertEqual(0, code)
            self.assertIn("**Result: RETAGGED**", summary)
            self.assertIn(f"| retagged | {markdown_commit[:12]} | {tag} |", summary)
            self.assertEqual(archive_commit, git(remote, "rev-parse", "refs/heads/mirror-test").stdout.strip())
            self.assertEqual(markdown_commit, git(remote, "rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip())

    def run_target(
        self,
        *,
        target: str,
        running: str | None,
        ref_type: str | None = None,
        github_actions: bool = True,
        checkout: str | None = None,
    ) -> tuple[int, str, Path, mock.Mock]:
        body = b"target content\n"
        manifest, _source = self.source_manifest(body)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        repository, remote = make_repository(root)
        if checkout is not None:
            git(repository, "checkout", "-q", "-b", checkout)
        fetch_manifest = mock.Mock(return_value=manifest)
        code, _stdout, _stderr, summary = run_main(
            root,
            repository,
            manifest,
            self.fetch(body),
            target_branch=target,
            running_branch=running,
            ref_type=ref_type,
            github_actions=github_actions,
            extra_patches=(mock.patch("mirror.fetch_manifest", fetch_manifest),),
        )
        return code, summary, remote, fetch_manifest

    def remote_heads(self, remote: Path) -> list[str]:
        return [line.split()[1] for line in git(remote, "show-ref", "--heads", check=False).stdout.splitlines()]

    def test_target_branch_accepted_cases(self) -> None:
        cases = (
            ("default is running branch", "", "main", None, True, None, "main"),
            ("mirror override", "mirror-alt", "main", None, True, None, "mirror-alt"),
            ("override equals non-mirror running branch", "release", "release", None, True, None, "release"),
            ("mirror override from a tag run", "mirror-alt", "one/v2.7", "tag", True, None, "mirror-alt"),
            ("local checked-out branch", "work", None, None, False, "work", "work"),
        )
        for name, target, running, ref_type, actions, checkout, expected in cases:
            with self.subTest(name):
                code, summary, remote, _fetch = self.run_target(
                    target=target, running=running, ref_type=ref_type, github_actions=actions, checkout=checkout
                )
                self.assertEqual(0, code, summary)
                self.assertEqual([f"refs/heads/{expected}"], self.remote_heads(remote))

    def test_target_branch_refused_cases(self) -> None:
        cases = (
            ("workflow-hosting branch", "mirror-skeleton", "mirror-skeleton", None, True, None,
             "target branch mirror-skeleton is not allowed"),
            ("default on workflow-hosting branch", "", "mirror-skeleton", None, True, None,
             "target branch mirror-skeleton is not allowed"),
            ("other name", "release", "main", None, True, None,
             "target branch must be the running branch or match mirror-*"),
            ("main when not running", "main", "mirror-x", None, True, None,
             "target branch must be the running branch or match mirror-*"),
            ("tag ref as target", "one/v2.7", "one/v2.7", "tag", True, None,
             "running ref one/v2.7 is not a branch; set a mirror-* target_branch"),
            ("tag run without override", "", "one/v2.7", "tag", True, None,
             "running ref one/v2.7 is not a branch; set a mirror-* target_branch"),
            ("ref name without type", "", "main", "", True, None,
             "running ref main is not a branch; set a mirror-* target_branch"),
            ("local run without target", "", None, None, False, None,
             "TARGET_BRANCH is required outside GitHub Actions"),
            ("local target is not the checked-out branch", "main", None, None, False, "work",
             "target branch must be the running branch or match mirror-*"),
        )
        for name, target, running, ref_type, actions, checkout, message in cases:
            with self.subTest(name):
                code, summary, remote, fetch_manifest = self.run_target(
                    target=target, running=running, ref_type=ref_type, github_actions=actions, checkout=checkout
                )
                self.assertEqual(1, code)
                self.assertIn(f"Run aborted: {message}", summary)
                fetch_manifest.assert_not_called()
                self.assertEqual([], self.remote_heads(remote))

    def test_workflow_passes_target_and_ref_type_without_push_trigger(self) -> None:
        workflow = (
            Path(mirror.SCRIPT_DIR).parent / "workflows" / "ats-mirror.yml"
        ).read_text(encoding="utf-8")
        mirror_step = workflow.split("- name: Mirror sources to target branch", 1)[1]
        self.assertIn("TARGET_BRANCH: ${{ inputs.target_branch || github.ref_name }}\n", mirror_step)
        self.assertIn("GITHUB_REF_TYPE: ${{ github.ref_type }}\n", mirror_step)
        self.assertNotIn("${{", mirror_step.split("run:", 1)[1])
        self.assertNotIn("mirror-dev", workflow)
        on_block = workflow.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        triggers = [
            line.strip()
            for line in on_block.splitlines()
            if re.fullmatch(r"  [A-Za-z_]+:.*", line)
        ]
        self.assertEqual(["workflow_dispatch:"], triggers)


if __name__ == "__main__":
    unittest.main()

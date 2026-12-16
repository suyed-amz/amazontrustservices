#!/usr/bin/env python3
"""Network-free tests for the CP/CPS mirror helpers and gates."""

import hashlib
import io
import json
import os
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
    validate_sources,
    validate_worktree_destination,
    write_summary,
)


GOOD_SOURCE = {
    "id": "aescts-cp-cps-test",
    "url": "https://example.test/cp-cps.md",
    "dest": "cp-cps/aescts-cp-cps.md",
}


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


def write_sources(root: Path, sources: list[dict[str, str]]) -> Path:
    sources_path = root / "sources.json"
    sources_path.write_text(json.dumps(sources), encoding="utf-8")
    return sources_path


class SourceValidationTests(unittest.TestCase):
    def test_good_source_is_normalized(self) -> None:
        sources = validate_sources([GOOD_SOURCE])
        self.assertEqual(1, len(sources))
        self.assertEqual("aescts-cp-cps-test", sources[0].id)
        self.assertEqual("cp-cps/aescts-cp-cps.md", sources[0].dest)

    def test_tag_name_uses_commit_prefix(self) -> None:
        self.assertEqual("dev/source/0123456789ab", tag_name("source", "0123456789abcdef"))

    def test_bad_source_values_are_rejected(self) -> None:
        cases = {
            "bad id": ({**GOOD_SOURCE, "id": "-bad"}, "invalid source id"),
            "bad url": ({**GOOD_SOURCE, "url": "http://example.test/root.md"}, "source URL is not HTTPS"),
            "missing host": ({**GOOD_SOURCE, "url": "https:///root.md"}, "source URL has no hostname"),
            "user info": ({**GOOD_SOURCE, "url": "https://user:pass@example.test/root.md"}, "source URL contains credentials"),
            "absolute destination": ({**GOOD_SOURCE, "dest": "/root.md"}, "invalid source destination"),
            "dot destination": ({**GOOD_SOURCE, "dest": "cp-cps/./root.md"}, "invalid source destination"),
            "parent destination": ({**GOOD_SOURCE, "dest": "cp-cps/../root.md"}, "invalid source destination"),
            "empty destination segment": ({**GOOD_SOURCE, "dest": "cp-cps//root.md"}, "invalid source destination"),
            "unapproved top-level": ({**GOOD_SOURCE, "dest": "web-pki/root.md"}, "top-level folder is not allowed"),
            "git segment": ({**GOOD_SOURCE, "dest": "cp-cps/.GIT/config"}, "contains a .git segment"),
        }
        for name, (source, message) in cases.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, message):
                    validate_sources([source])

    def test_duplicate_ids_and_destinations_are_rejected(self) -> None:
        duplicate_id = [GOOD_SOURCE, {**GOOD_SOURCE, "url": "https://example.test/other.md"}]
        duplicate_dest = [GOOD_SOURCE, {**GOOD_SOURCE, "id": "other"}]
        with self.assertRaisesRegex(ValueError, "duplicate source id"):
            validate_sources(duplicate_id)
        with self.assertRaisesRegex(ValueError, "duplicate source destination"):
            validate_sources(duplicate_dest)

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
            source = Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], GOOD_SOURCE["dest"])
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
            source = Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], GOOD_SOURCE["dest"])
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

    def test_git_log_failure_is_row_local(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            add_bot_source_commit(repository, body=body)
            seed_remote_branch(repository, remote)
            source = Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], GOOD_SOURCE["dest"])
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
            source = Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], GOOD_SOURCE["dest"])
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
            source = Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], GOOD_SOURCE["dest"])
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
        first = {**GOOD_SOURCE, "id": "first", "url": "https://example.test/first.md", "dest": "cp-cps/first.md"}
        second = {**GOOD_SOURCE, "id": "second", "url": "https://example.test/second.md", "dest": "cp-cps/second.md"}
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
        first = {**GOOD_SOURCE, "id": "first", "url": "https://example.test/first.md", "dest": "cp-cps/first.md"}
        second = {**GOOD_SOURCE, "id": "second", "url": "https://example.test/second.md", "dest": "cp-cps/second.md"}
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

    def test_bot_email_without_mirror_commit_message_is_not_retagged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            body = b"published content\n"
            add_bot_source_commit(repository, body=body, message="published")
            seed_remote_branch(repository, remote)
            source = Source(GOOD_SOURCE["id"], GOOD_SOURCE["url"], GOOD_SOURCE["dest"])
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

    def test_committed_blob_mismatch_does_not_push(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            sources_path = root / "sources.json"
            sources_path.write_text(json.dumps([GOOD_SOURCE]), encoding="utf-8")
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(os.environ, {"REMOTE": "origin", "TARGET_BRANCH": "mirror-test", "SOURCES": str(sources_path), "GITHUB_STEP_SUMMARY": str(summary_path)}, clear=False),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", b"new content\n")),
                mock.patch("mirror.sha256_blob", return_value="0" * 64),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| NEW |", summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test", check=False)
            tags = git(repository, "ls-remote", "--tags", str(remote), check=False)
            self.assertEqual("", branch.stdout)
            self.assertEqual("", tags.stdout)

    # TODO(prod): Assert the racer SHA and git stderr for non-fast-forward failures.
    def test_non_fast_forward_push_is_rejected_without_tags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            sources_path = write_sources(root, [GOOD_SOURCE])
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
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", b"new content\n")),
                mock.patch("mirror.process_sources", side_effect=process_and_advance),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| NEW |", summary)
            self.assertIn("| FAILED |", summary)
            tags = git(repository, "ls-remote", "--tags", str(remote))
            self.assertEqual("", tags.stdout)

    # TODO(prod): Assert the main-branch rejection text and that the remote has no refs/heads/main.
    def test_main_target_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            sources_path = write_sources(root, [GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "main",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": "",
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository):
                self.assertEqual(1, mirror.main())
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
            sources_path = write_sources(root, [GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)),
            ):
                self.assertEqual(1, mirror.main())
            first_summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", first_summary)
            self.assertNotIn("| NEW |", first_summary)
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
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_source", return_value=FetchResult("200", body)),
            ):
                self.assertEqual(0, mirror.main())
            second_summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: RETAGGED**", second_summary)
            tag = tag_name(GOOD_SOURCE["id"], mirror_commit)
            tags = git(repository, "ls-remote", "--tags", str(remote)).stdout
            self.assertIn(f"{mirror_commit}\trefs/tags/{tag}\n", tags)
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
            seed_remote_branch(repository, remote)
            branch_before = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout
            hook = remote / "hooks" / "pre-receive"
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            sources_path = write_sources(root, [GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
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
            tag = tag_name(GOOD_SOURCE["id"], commit)
            git(repository, "tag", tag)
            seed_remote_branch(repository, remote)
            git(repository, "push", "origin", f"refs/tags/{tag}")
            hooks = root / "hooks"
            hooks.mkdir()
            hook = hooks / "pre-receive"
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            git(remote, "config", "core.hooksPath", str(hooks))
            summary_path = root / "summary.md"
            sources_path = write_sources(root, [GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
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
            sources_path = write_sources(root, [GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            commit = branch.stdout.split()[0]
            tag = tag_name(GOOD_SOURCE["id"], commit)
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: CHANGED**", summary)
            self.assertNotIn("| FAILED |", summary)
            self.assertIn(f"| NEW | {GOOD_SOURCE['id']} | https://example.test/cp-cps.md | 200 | {len(body)} |", summary)
            self.assertIn(f"| tagged | {commit[:12]} | {tag} |", summary)
            tags = git(repository, "ls-remote", "--tags", str(remote))
            self.assertIn(f"{commit}\trefs/tags/{tag}\n", tags.stdout)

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
            sources_path = write_sources(root, [GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| NEW |", summary)
            self.assertIn("| FAILED |", summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            self.assertNotEqual("", branch.stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            second_summary = summary_path.read_text(encoding="utf-8")
            second_summary = "### CP/CPS mirror" + second_summary.rsplit("### CP/CPS mirror", 1)[1]
            self.assertIn("**Result: RETAGGED**", second_summary)
            self.assertIn("| RETAGGED |", second_summary)
            self.assertIn("| retagged |", second_summary)
            self.assertNotIn("Run aborted:", second_summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            commit = branch.stdout.split()[0]
            tag = tag_name(GOOD_SOURCE["id"], commit)
            self.assertIn(f"{commit}\trefs/tags/{tag}\n", git(repository, "ls-remote", "--tags", str(remote)).stdout)

    def test_one_retag_failure_does_not_abort_later_retags(self) -> None:
        first = {**GOOD_SOURCE, "id": "first", "url": "https://example.test/first.md", "dest": "cp-cps/first.md"}
        second = {**GOOD_SOURCE, "id": "second", "url": "https://example.test/second.md", "dest": "cp-cps/second.md"}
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
            sources_path = write_sources(root, [first, second])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch(
                    "mirror.fetch_source",
                    side_effect=[FetchResult("200", first_body), FetchResult("200", second_body)],
                ),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 1 retagged, 1 failed", summary)
            self.assertIn("| FAILED | first |", summary)
            self.assertIn("| RETAGGED | second |", summary)
            self.assertNotIn("Run aborted:", summary)
            first_tag = tag_name(first["id"], first_commit)
            second_tag = tag_name(second["id"], second_commit)
            tags = git(repository, "ls-remote", "--tags", str(remote)).stdout
            self.assertNotIn(f"{first_commit}\trefs/tags/{first_tag}\n", tags)
            self.assertIn(f"{second_commit}\trefs/tags/{second_tag}\n", tags)

    def test_skip_on_missing_remote_branch_uses_placeholder_commit(self) -> None:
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
            sources_path = write_sources(root, [GOOD_SOURCE])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()), mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source", return_value=FetchResult("200", body)
            ):
                self.assertEqual(0, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: NO CHANGE**", summary)
            self.assertIn(f"| skipped | - | - |", summary)
            self.assertEqual("", git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)

    def test_aborted_run_renders_failed_summary_and_logs_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            sources_path = write_sources(root, [GOOD_SOURCE])
            error = r"tag|name\bad"
            with mock.patch("sys.stdout", new=io.StringIO()) as stdout, mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": str(summary_path),
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.process_sources", side_effect=RuntimeError(error)
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            escaped_error = r"tag\|name\\bad"
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn(f"Run aborted: {escaped_error}", summary)
            self.assertIn(f"Run aborted: {escaped_error}", stdout.getvalue())

    def test_remote_base_abort_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            sources_path = write_sources(root, [GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.remote_base", side_effect=RuntimeError("remote lookup failed")),
            ):
                self.assertEqual(1, mirror.main())
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn("Run aborted: remote lookup failed", summary)

    def test_keyboard_interrupt_during_remote_base_propagates_after_failed_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            sources_path = write_sources(root, [GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.remote_base", side_effect=KeyboardInterrupt),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    mirror.main()
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn("Run aborted: KeyboardInterrupt", summary)

    def test_keyboard_interrupt_propagates_after_failed_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, _remote = make_repository(root)
            summary_path = root / "summary.md"
            sources_path = write_sources(root, [GOOD_SOURCE])
            with (
                mock.patch("sys.stdout", new=io.StringIO()),
                mock.patch("sys.stderr", new=io.StringIO()),
                mock.patch.dict(
                    os.environ,
                    {
                        "REMOTE": "origin",
                        "TARGET_BRANCH": "mirror-test",
                        "SOURCES": str(sources_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                    },
                    clear=False,
                ),
                mock.patch("mirror.repo_root", return_value=repository),
                mock.patch("mirror.fetch_source", side_effect=KeyboardInterrupt),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    mirror.main()
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 retagged, 0 failed", summary)
            self.assertIn("Run aborted: KeyboardInterrupt", summary)

    def test_partial_failure_is_reported_after_other_entries_are_processed(self) -> None:
        second = {**GOOD_SOURCE, "id": "missing", "dest": "cp-cps/missing.md"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            sources_path = write_sources(root, [GOOD_SOURCE, second])
            with mock.patch("sys.stdout", new=io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()) as stderr, mock.patch.dict(
                os.environ,
                {
                    "REMOTE": "origin",
                    "TARGET_BRANCH": "mirror-test",
                    "SOURCES": str(sources_path),
                    "GITHUB_STEP_SUMMARY": "",
                },
                clear=False,
            ), mock.patch("mirror.repo_root", return_value=repository), mock.patch(
                "mirror.fetch_source",
                side_effect=[FetchResult("200", b"new content\n"), FetchResult("404", None)],
            ):
                self.assertEqual(1, mirror.main())
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            commit = branch.stdout.split()[0]
            tags = git(repository, "ls-remote", "--tags", str(remote))
            tree = git(remote, "ls-tree", "-r", "--name-only", commit)
            self.assertIn(f"{commit}\trefs/tags/{tag_name(GOOD_SOURCE['id'], commit)}\n", tags.stdout)
            self.assertIn(GOOD_SOURCE["dest"] + "\n", tree.stdout)
            self.assertNotIn(second["dest"] + "\n", tree.stdout)
            self.assertIn(
                "| FAILED | missing | https://example.test/cp-cps.md | 404 | - | `-` | failed | - | - |",
                stderr.getvalue(),
            )


class SummaryRenderingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            SummaryRow(
                "NEW",
                "new-source",
                "https://example.test/new|source.md",
                "200",
                "25",
                "newhash",
                "tagged",
                "0123456789ab",
                "dev/new-source/0123456789ab",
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

    def test_summary_has_outcome_identifiers_and_escaped_cells(self) -> None:
        summary = render_summary(self.rows, "origin", "mirror-dev")
        self.assertIn("### CP/CPS mirror -> `mirror-dev` on `origin`", summary)
        self.assertIn("**Result: FAILED** - 1 new, 1 skipped, 0 retagged, 1 failed", summary)
        self.assertIn(
            "| outcome | id | url | status | bytes | sha256 | action | commit | tag |",
            summary,
        )
        self.assertIn(
            r"| NEW | new-source | https://example.test/new\|source.md | 200 | 25 | `newhash` | tagged | 0123456789ab | dev/new-source/0123456789ab |",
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
            "NEW",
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
        self.assertIn("| NEW | line break   | https://example.test/a  b | 2 00 | 1 2 |", summary)
        self.assertNotIn("\x00", summary)
        self.assertNotIn("\x1b", summary)
        self.assertNotIn("\t", summary)

    def test_headline_reports_changed_and_no_change(self) -> None:
        self.assertEqual(
            "**Result: CHANGED** - 1 new, 0 skipped, 0 retagged, 0 failed",
            run_headline([self.rows[0]]),
        )
        self.assertEqual(
            "**Result: NO CHANGE** - 0 new, 1 skipped, 0 retagged, 0 failed",
            run_headline([self.rows[1]]),
        )

    def test_write_summary_logs_headline_to_stdout(self) -> None:
        with (
            mock.patch("sys.stdout", new=io.StringIO()) as stdout,
            mock.patch("sys.stderr", new=io.StringIO()),
            mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}, clear=False),
        ):
            write_summary([self.rows[0]], "origin", "mirror-dev")
        self.assertEqual("**Result: CHANGED** - 1 new, 0 skipped, 0 retagged, 0 failed\n", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()

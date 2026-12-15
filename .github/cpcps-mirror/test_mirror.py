#!/usr/bin/env python3
"""Network-free tests for the CP/CPS mirror helpers and gates."""

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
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
    def test_redirect_to_http_is_rejected(self) -> None:
        handler = HttpsRedirectHandler()
        request = Request("https://example.test/source.md")
        with self.assertRaisesRegex(ValueError, "not HTTPS"):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.test/source.md")

    def test_request_uses_identity_encoding(self) -> None:
        class Response:
            status = 200
            headers = {}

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
            headers = {}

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

        encoded = Response({"Content-Encoding": "gzip"}, b"data")
        with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("mirror.urllib.request.build_opener", return_value=Opener(encoded)):
            result = fetch_source(Source("encoded", "https://example.test/encoded.md", "cp-cps/encoded.md"))
        self.assertEqual("unexpected-content-encoding", result.status)

        oversized = Response({"Content-Length": str(mirror.MAX_RESPONSE_BYTES + 1)}, b"data")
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

    def test_remote_sha_mismatch_creates_no_tag(self) -> None:
        body = b"new content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            summary_path = root / "summary.md"
            seed_remote_branch(repository, remote)

            racer = root / "racer"
            git(root, "clone", str(repository), str(racer))
            git(racer, "config", "user.name", "racer")
            git(racer, "config", "user.email", "racer@example.test")
            (racer / "README.md").write_text("alternate\n", encoding="utf-8")
            git(racer, "add", "README.md")
            git(racer, "commit", "-m", "alternate")
            alternate_sha = git(racer, "rev-parse", "HEAD").stdout.strip()
            git(racer, "remote", "set-url", "origin", str(remote))
            git(racer, "push", "origin", f"{alternate_sha}:refs/heads/race-object")
            # TODO(prod): Set core.hooksPath explicitly in hook-based tests.
            hook = remote / "hooks" / "post-receive"
            hook.write_text(f"#!/bin/sh\ngit update-ref refs/heads/mirror-test {alternate_sha}\n", encoding="utf-8")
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
            summary = summary_path.read_text(encoding="utf-8")
            self.assertIn("**Result: FAILED**", summary)
            self.assertNotIn("| NEW |", summary)
            self.assertIn("| FAILED |", summary)
            branch = git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test")
            tags = git(repository, "ls-remote", "--tags", str(remote))
            self.assertEqual(alternate_sha, branch.stdout.split()[0])
            self.assertEqual("", tags.stdout)

    def test_unchanged_content_is_skipped_without_push(self) -> None:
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
            self.assertIn(
                f"| SKIPPED | {GOOD_SOURCE['id']} | https://example.test/cp-cps.md | 200 | {len(body)} |",
                summary,
            )
            self.assertIn(f"| skipped | {branch_before.split()[0][:12]} | - |", summary)
            self.assertIn("SKIP", stderr.getvalue())
            self.assertEqual(branch_before, git(repository, "ls-remote", "--heads", str(remote), "refs/heads/mirror-test").stdout)
            self.assertEqual("", git(repository, "ls-remote", "--tags", str(remote)).stdout)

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

    def test_tag_push_failure_is_failed_without_new_row(self) -> None:
        body = b"new content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
            hooks = root / "hooks"
            hooks.mkdir()
            hook = hooks / "pre-receive"
            hook.write_text(
                "#!/bin/sh\n"
                "while read old new ref; do\n"
                "  case \"$ref\" in\n"
                "    refs/tags/*) exit 1 ;;\n"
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

    def test_skip_on_missing_remote_branch_uses_placeholder_commit(self) -> None:
        body = b"published content\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, remote = make_repository(root)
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
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 failed", summary)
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
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 failed", summary)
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
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 failed", summary)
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
            self.assertIn("**Result: FAILED** - 0 new, 0 skipped, 0 failed", summary)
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
        self.assertIn("**Result: FAILED** - 1 new, 1 skipped, 1 failed", summary)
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
            "**Result: CHANGED** - 1 new, 0 skipped, 0 failed",
            run_headline([self.rows[0]]),
        )
        self.assertEqual(
            "**Result: NO CHANGE** - 0 new, 1 skipped, 0 failed",
            run_headline([self.rows[1]]),
        )

    def test_write_summary_logs_headline_to_stdout(self) -> None:
        with (
            mock.patch("sys.stdout", new=io.StringIO()) as stdout,
            mock.patch("sys.stderr", new=io.StringIO()),
            mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}, clear=False),
        ):
            write_summary([self.rows[0]], "origin", "mirror-dev")
        self.assertEqual("**Result: CHANGED** - 1 new, 0 skipped, 0 failed\n", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()

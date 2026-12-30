#!/usr/bin/env python3
"""Mirror HTTPS-published CP/CPS files into a Git branch."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Sequence


SCRIPT_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = "/assets/repository/mirror-manifest.json"
ARCHIVE_DEST = "archive.json"
USER_AGENT = "ats-mirror/0.2"
CONNECT_TIMEOUT_SECONDS = 15
TOTAL_TIMEOUT_SECONDS = 60
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# TODO(prod): Allow main for production, remove the mirror-* restriction, and forbid the workflow-hosting branch during development.
TARGET_BRANCH_PATTERN = re.compile(r"^mirror-[A-Za-z0-9._/-]+$")
ALLOWED_DESTINATION_TOP_LEVELS = frozenset({"cp-cps"})
ENTITY_BY_HOST = {
    "www.amazontrust.com": "ats",
    "amazontrustservices.eu": "aescts",
    # TODO(prod): Remove the development stack host before production.
    "crht03wc4l.execute-api.us-east-1.amazonaws.com": "aescts",
}


@dataclass(frozen=True)
class Source:
    """One published file and its repository destination."""

    id: str
    url: str
    dest: str
    expected_sha256: str | None = None
    version: str | None = None
    effective_date: str | None = None


@dataclass(frozen=True)
class ManifestEntry:
    """One entry from an artifact type's live or archive list."""

    id: str
    version: str
    effective_date: str
    pdf: str | None
    md_path: str | None
    md_sha256: str | None


@dataclass(frozen=True)
class Manifest:
    """The selected entity data from the website manifest."""

    entity: str
    live_entries: tuple[ManifestEntry, ...]
    archive_entries: tuple[ManifestEntry, ...]
    live_sources: tuple[Source, ...]


@dataclass
class SummaryRow:
    """One row in the run summary."""

    outcome: str
    id: str
    url: str
    status: str
    bytes: str
    sha256: str
    action: str
    commit: str
    tag: str


@dataclass(frozen=True)
class FetchResult:
    """Result of one HTTPS GET."""

    status: str
    body: bytes | None


@dataclass
class RetagCandidate:
    """A skipped source whose bot-authored commit is missing its remote tag."""

    source: Source
    commit: str
    tag: str
    row: SummaryRow


class HttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when the next URL remains on the allowed origin."""

    def __init__(self, allowed_origin: tuple[str, str, int] | None = None) -> None:
        super().__init__()
        self.allowed_origin = allowed_origin

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            parsed = urllib.parse.urlsplit(newurl)
        except ValueError as error:
            raise ValueError("redirect target is invalid") from error
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("redirect target is not HTTPS")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("redirect target contains credentials")
        try:
            new_origin = url_origin(newurl)
        except ValueError as error:
            raise ValueError("redirect target is invalid") from error
        if new_origin != (self.allowed_origin or url_origin(req.full_url)):
            raise ValueError("redirect target is outside the base URL origin")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.add_header("User-Agent", USER_AGENT)
        return redirected


def validate_https_url(url: str) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port  # raises ValueError on invalid port
    except ValueError as error:
        raise ValueError(f"source URL is invalid: {url}") from error
    if parsed.scheme != "https":
        raise ValueError(f"source URL is not HTTPS: {url}")
    if not parsed.hostname:
        raise ValueError(f"source URL has no hostname: {url}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"source URL contains credentials: {url}")


def url_origin(url: str) -> tuple[str, str, int]:
    validate_https_url(url)
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.lower(), parsed.hostname.lower(), parsed.port or 443


def entity_for_base_url(base_url: str) -> str:
    host = url_origin(base_url)[1]
    try:
        return ENTITY_BY_HOST[host]
    except KeyError as error:
        raise ValueError(f"base URL host is not configured: {host}") from error


def join_website_path(base_url: str, website_path: str) -> str:
    parsed_base = urllib.parse.urlsplit(base_url)
    joined_path = parsed_base.path.rstrip("/") + "/" + website_path.lstrip("/")
    joined = urllib.parse.urlunsplit(
        (parsed_base.scheme, parsed_base.netloc, joined_path, "", "")
    )
    if url_origin(joined) != url_origin(base_url):
        raise ValueError(f"joined URL is outside the base URL origin: {website_path}")
    return joined


def destination_for(artifact_type: str, entry: ManifestEntry) -> str:
    # Keep the manifest-to-repository mapping isolated for future artifact types.
    if artifact_type != "cpCps":
        raise ValueError(f"unsupported artifact type: {artifact_type}")
    return f"cp-cps/{entry.id}.md"


def parse_manifest_entry(raw_entry: object, context: str) -> ManifestEntry:
    if not isinstance(raw_entry, dict):
        raise ValueError(f"{context} entry must be an object")
    required = {key: raw_entry.get(key) for key in ("id", "version", "effectiveDate")}
    if not all(isinstance(value, str) for value in required.values()):
        raise ValueError(f"{context} entry must have string id, version, and effectiveDate")
    pdf = raw_entry.get("pdf")
    if pdf is not None and not isinstance(pdf, str):
        raise ValueError(f"{context} entry pdf must be a string")
    md = raw_entry.get("md")
    md_path: str | None = None
    md_sha256: str | None = None
    if md is not None:
        if not isinstance(md, dict) or not isinstance(md.get("path"), str) or not isinstance(md.get("sha256"), str):
            raise ValueError(f"{context} entry md must have string path and sha256")
        md_path = md["path"]
        md_sha256 = md["sha256"]
    return ManifestEntry(
        required["id"],
        required["version"],
        required["effectiveDate"],
        pdf,
        md_path,
        md_sha256,
    )


def parse_manifest(
    raw_manifest: object, base_url: str, entity: str | None = None
) -> Manifest:
    """Select the derived entity and allowlisted artifact type from the manifest."""

    if not isinstance(raw_manifest, dict) or raw_manifest.get("schemaVersion") != 1:
        raise ValueError("manifest schemaVersion must be 1")
    entities = raw_manifest.get("entities")
    if not isinstance(entities, dict):
        raise ValueError("manifest entities must be an object")
    entity = entity if entity is not None else entity_for_base_url(base_url)
    if entity not in entities:
        raise ValueError(f"manifest entity {entity} is missing")
    entity_data = entities[entity]
    if not isinstance(entity_data, dict):
        raise ValueError(f"manifest entity {entity} must be an object")
    if "artifacts" not in entity_data:
        raise ValueError(f"manifest entity {entity} artifacts is missing")
    artifacts = entity_data["artifacts"]
    if not isinstance(artifacts, dict):
        raise ValueError(f"manifest entity {entity} artifacts must be an object")
    if "cpCps" not in artifacts:
        raise ValueError(f"manifest entity {entity} cpCps is missing")
    cp_cps = artifacts["cpCps"]
    if not isinstance(cp_cps, dict):
        raise ValueError(f"manifest entity {entity} cpCps must be an object")
    live_raw = cp_cps.get("live", [])
    archive_raw = cp_cps.get("archive", [])
    if not isinstance(live_raw, list) or not isinstance(archive_raw, list):
        raise ValueError("manifest cpCps live and archive must be arrays")
    live_entries = tuple(
        parse_manifest_entry(entry, f"{entity}.cpCps.live[{index}]")
        for index, entry in enumerate(live_raw)
    )
    archive_entries = tuple(
        parse_manifest_entry(entry, f"{entity}.cpCps.archive[{index}]")
        for index, entry in enumerate(archive_raw)
    )
    sources: list[Source] = []
    for entry in live_entries:
        if entry.md_path is None or entry.md_sha256 is None:
            raise ValueError(f"{entity}.cpCps.live entry {entry.id} must have md")
        sources.append(
            Source(
                entry.id,
                join_website_path(base_url, entry.md_path),
                destination_for("cpCps", entry),
                entry.md_sha256,
                entry.version,
                entry.effective_date,
            )
        )
    validate_source_objects(sources)
    return Manifest(entity, live_entries, archive_entries, tuple(sources))


def archive_version_key(version: str, entry_id: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError as error:
        raise ValueError(
            f"archive entry {entry_id} has non-numeric version {version}"
        ) from error


def render_archive(manifest: Manifest, base_url: str) -> bytes:
    allowed_origin = url_origin(base_url)
    rows: list[dict[str, str]] = []
    for entry in manifest.archive_entries:
        row = {
            "id": entry.id,
            "version": entry.version,
            "effectiveDate": entry.effective_date,
        }
        # join_website_path already rejects a changed origin; the checks below
        # are defense in depth for the published archive URLs.
        if entry.pdf is not None:
            row["pdf"] = join_website_path(base_url, entry.pdf)
            if url_origin(row["pdf"]) != allowed_origin:
                raise ValueError(f"archive entry {entry.id} pdf is outside the base URL origin")
        if entry.md_path is not None:
            row["md"] = join_website_path(base_url, entry.md_path)
            if url_origin(row["md"]) != allowed_origin:
                raise ValueError(f"archive entry {entry.id} md is outside the base URL origin")
        rows.append(row)
    rows.sort(key=lambda row: (row["id"], archive_version_key(row["version"], row["id"])))
    payload = {"schemaVersion": 1, "artifacts": {"cpCps": rows}}
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def fetch_manifest(base_url: str, entity: str | None = None) -> Manifest:
    manifest_url = join_website_path(base_url, MANIFEST_PATH)
    result = fetch_source(
        Source("manifest", manifest_url, "manifest"),
        allowed_origin=url_origin(base_url),
    )
    if result.body is None:
        raise ValueError(f"manifest GET {manifest_url} returned {result.status}")
    try:
        raw_manifest = json.loads(result.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"manifest is not valid UTF-8 JSON: {error}") from error
    return parse_manifest(raw_manifest, base_url, entity)


def sanitize_text(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in value)


def wrap_commit_line(line: str) -> str:
    if line.startswith(("Source: ", "SHA-256: ", "Version: ", "Effective date: ")):
        return line
    return textwrap.fill(line, width=72, break_long_words=False, break_on_hyphens=False)


def legacy_commit_subject(source: Source, fetched_hash: str) -> str:
    return f"mirror: update {sanitize_text(source.id)} (sha256 {fetched_hash[:12]})"


def mirror_commit_subject(source: Source, fetched_hash: str) -> str:
    if source.version is None:
        return legacy_commit_subject(source, fetched_hash)
    return (
        f"mirror: update {sanitize_text(source.id)} to v{sanitize_text(source.version)} "
        f"(sha256 {fetched_hash[:12]})"
    )


def mirror_commit_message(
    source: Source,
    fetched_hash: str,
    *,
    archive_updated: bool,
    archive_row_count: int,
) -> str:
    if source.version is None or source.effective_date is None:
        return legacy_commit_subject(source, fetched_hash)
    prose = (
        f"Mirror version {sanitize_text(source.version)} of {sanitize_text(source.id)}, "
        f"effective {sanitize_text(source.effective_date)}, from the authoritative website copy."
    )
    archive_state = (
        f"archive.json updated ({archive_row_count} rows)"
        if archive_updated
        else "archive.json unchanged"
    )
    lines = [
        mirror_commit_subject(source, fetched_hash),
        "",
        wrap_commit_line(prose),
        "",
        wrap_commit_line(f"Source: {sanitize_text(source.url)}"),
        wrap_commit_line(f"SHA-256: {fetched_hash}"),
        wrap_commit_line(f"Archive index: {archive_state}"),
        "",
        wrap_commit_line(f"Version: {sanitize_text(source.version)}"),
        wrap_commit_line(f"Effective date: {sanitize_text(source.effective_date)}"),
    ]
    return "\n".join(lines)


def blob_sha256_or_none(worktree: Path, ref: str, dest: str) -> str | None:
    result = run_git(worktree, ["cat-file", "blob", f"{ref}:{dest}"], check=False)
    if result.returncode != 0:
        return None
    return sha256_bytes(result.stdout)


def archive_summary_line(
    rendered_hash: str | None,
    target_hash: str | None,
    rows: int = 0,
    *,
    processed: bool = False,
    commit: str | None = None,
    pushed: bool = False,
    run_failed: bool = False,
) -> str:
    """Describe archive.json once the target branch's copy has been read.

    Before the sources are processed only UNCHANGED or NOT EVALUATED can be
    known. UPDATED requires a verified push of the commit that changed it.
    """

    if rendered_hash is None:
        return "archive.json: NOT EVALUATED"
    state = f"{rows} rows, sha256 {rendered_hash[:12]}"
    if rendered_hash == target_hash:
        return f"archive.json: UNCHANGED - {state}"
    if commit is not None:
        if pushed:
            return f"archive.json: UPDATED - {state} - in commit {commit[:12]}"
        return (
            f"archive.json: NOT PUSHED - {state} - committed locally in "
            f"{commit[:12]}, push not verified"
        )
    if not processed:
        return "archive.json: NOT EVALUATED"
    reason = "no Markdown was mirrored" if run_failed else "no Markdown changed"
    return (
        f"archive.json: PENDING - archive section changed but {reason}; "
        "archive-only commits are not supported yet"
    )


def first_archive_commit(worktree: Path, base: str) -> str | None:
    """Return the first commit after base that changed archive.json."""

    result = run_git(
        worktree,
        ["log", "--reverse", "--format=%H", f"{base}..HEAD", "--", ARCHIVE_DEST],
        check=False,
    )
    if result.returncode != 0:
        error = result.stderr.decode(errors="replace").strip()
        detail = f": {error}" if error else ""
        raise RuntimeError(f"git log failed{detail}")
    commits = result.stdout.decode().split()
    return commits[0] if commits else None


def log(message: str) -> None:
    print(sanitize_text(message), file=sys.stderr)


def die(message: str) -> None:
    raise RuntimeError(message)


def error_message(error: BaseException) -> str:
    message = str(error)
    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
        stderr = error.stderr.decode(errors="replace").strip() if isinstance(error.stderr, bytes) else str(error.stderr).strip()
        if stderr:
            return f"{message}: {stderr}"
    return message or type(error).__name__


def git_failure_reason(result: subprocess.CompletedProcess[bytes]) -> str:
    stderr = result.stderr.decode(errors="replace").strip() if result.stderr else ""
    return stderr or f"git exited with status {result.returncode}"


def tag_name(source_id: str, commit: str) -> str:
    # TODO(prod): Use the manifest's CP/CPS version in the tag format.
    return f"dev/{source_id}/{commit[:12]}"


def run_git(repo: Path, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    """Run git in a repository and return its byte-preserving result."""

    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def require_git() -> None:
    if shutil.which("git") is None:
        die("required tool not found: git")


def validate_ref(repo: Path, ref: str, *, branch: bool = False) -> None:
    args = ["check-ref-format"]
    if branch:
        args.append("--branch")
    args.append(ref)
    result = run_git(repo, args, check=False)
    if result.returncode != 0:
        die(f"invalid ref: {ref}")


def validate_source_objects(sources: list[Source]) -> None:
    ids: set[str] = set()
    destinations: set[str] = set()
    for source in sources:
        if ID_PATTERN.fullmatch(source.id) is None:
            raise ValueError(f"invalid source id: {source.id}")
        validate_https_url(source.url)
        validate_destination(source.dest)
        if source.id in ids:
            raise ValueError(f"duplicate source id: {source.id}")
        if source.dest in destinations:
            raise ValueError(f"duplicate source destination: {source.dest}")
        ids.add(source.id)
        destinations.add(source.dest)


def validate_destination(dest: str) -> None:
    """Reject destinations outside the explicitly approved repository layout."""

    segments = dest.split("/")
    if not dest or os.path.isabs(dest) or any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(f"invalid source destination: {dest}")
    if any(segment.lower() == ".git" for segment in segments):
        raise ValueError(f"source destination contains a .git segment: {dest}")
    if len(segments) < 2 or segments[0] not in ALLOWED_DESTINATION_TOP_LEVELS:
        raise ValueError(f"source destination top-level folder is not allowed: {dest}")


def validate_worktree_destination(worktree: Path, dest: str) -> None:
    """Refuse a destination that would write through a worktree symlink."""

    current = worktree
    for segment in dest.split("/"):
        current /= segment
        if current.is_symlink():
            raise ValueError(f"source destination traverses a symlink: {dest}")


def sha256_bytes(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def sha256_blob(worktree: Path, ref: str, dest: str) -> str:
    body = run_git(worktree, ["cat-file", "blob", f"{ref}:{dest}"]).stdout
    return sha256_bytes(body)


def existing_blob_matches(worktree: Path, ref: str, dest: str, fetched_hash: str) -> bool:
    """Return whether a destination Git blob has the fetched content hash."""

    result = run_git(worktree, ["cat-file", "blob", f"{ref}:{dest}"], check=False)
    return result.returncode == 0 and sha256_bytes(result.stdout) == fetched_hash


@contextmanager
def total_timeout(seconds: int) -> Iterator[None]:
    """Bound the whole request while urllib uses a shorter socket timeout."""

    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def alarm_handler(_signum: int, _frame: object) -> None:
        raise TimeoutError(f"request exceeded {seconds} seconds")

    signal.signal(signal.SIGALRM, alarm_handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)
        signal.signal(signal.SIGALRM, previous_handler)


def fetch_source(source: Source, *, allowed_origin: tuple[str, str, int] | None = None) -> FetchResult:
    try:
        source_origin = url_origin(source.url)
        if allowed_origin is not None and source_origin != allowed_origin:
            raise ValueError("source URL is outside the base URL origin")
    except Exception as error:
        log(f"request error for {source.id}: {error}")
        return FetchResult("request-error", None)
    request = urllib.request.Request(
        source.url,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        method="GET",
    )
    opener = urllib.request.build_opener(HttpsRedirectHandler(allowed_origin or url_origin(source.url)))
    try:
        with total_timeout(TOTAL_TIMEOUT_SECONDS):
            with opener.open(request, timeout=CONNECT_TIMEOUT_SECONDS) as response:
                status = str(response.status)
                if response.status != 200:
                    return FetchResult(status, None)
                encoding = response.headers.get("Content-Encoding", "").strip().lower()
                if encoding not in {"", "identity"}:
                    log(f"request error for {source.id}: unexpected Content-Encoding {encoding}")
                    return FetchResult("unexpected-content-encoding", None)
                if response.headers.get_content_type() == "text/html":
                    log(f"request error for {source.id}: unexpected Content-Type text/html")
                    return FetchResult("unexpected-content-type", None)
                content_length = response.headers.get("Content-Length")
                expected_length: int | None = None
                if content_length is not None:
                    try:
                        expected_length = int(content_length)
                        if expected_length < 0:
                            raise ValueError
                        if expected_length > MAX_RESPONSE_BYTES:
                            return FetchResult("response-too-large", None)
                    except ValueError:
                        log(f"request error for {source.id}: invalid Content-Length")
                        return FetchResult("invalid-content-length", None)
                elif not getattr(response, "chunked", False):
                    return FetchResult("unframed-body", None)
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        return FetchResult("response-too-large", None)
                    chunks.append(chunk)
                body = b"".join(chunks)
                if not body:
                    return FetchResult("empty-body", None)
                if expected_length is not None and len(body) != expected_length:
                    log(
                        f"request error for {source.id}: incomplete body, "
                        f"got {len(body)} of {expected_length} bytes"
                    )
                    return FetchResult("incomplete-body", None)
                return FetchResult(status, body)
    except urllib.error.HTTPError as error:
        return FetchResult(str(error.code), None)
    except Exception as error:
        log(f"request error for {source.id}: {error}")
        return FetchResult("request-error", None)


def escape_table_cell(value: str) -> str:
    printable = "".join(char if char.isprintable() else " " for char in value)
    return printable.replace("\\", r"\\").replace("|", r"\|")


def run_headline(rows: Iterable[SummaryRow], *, aborted: bool = False) -> str:
    rows = list(rows)
    added_count = sum(row.outcome == "ADDED" for row in rows)
    updated_count = sum(row.outcome == "UPDATED" for row in rows)
    skipped_count = sum(row.outcome == "SKIPPED" for row in rows)
    retagged_count = sum(row.outcome == "RETAGGED" for row in rows)
    failed_count = sum(row.outcome == "FAILED" for row in rows)
    if aborted or failed_count:
        result = "FAILED"
    elif added_count + updated_count:
        result = "CHANGED"
    elif retagged_count:
        result = "RETAGGED"
    else:
        result = "NO CHANGE"
    return (
        f"**Result: {result}** - {added_count} added, {updated_count} updated, "
        f"{skipped_count} skipped, {retagged_count} retagged, {failed_count} failed"
    )


def render_summary(
    rows: Iterable[SummaryRow],
    remote: str,
    target_branch: str,
    *,
    aborted_error: str | None = None,
    archive_summary: str = "archive.json: NOT EVALUATED",
) -> str:
    rows = list(rows)
    lines = [
        f"### ATS mirror -> `{target_branch}` on `{remote}`",
        "",
        run_headline(rows, aborted=aborted_error is not None),
    ]
    if aborted_error is not None:
        lines.extend(["", f"Run aborted: {escape_table_cell(aborted_error)}"])
    lines.extend(
        [
            "",
            "| outcome | id | url | status | bytes | sha256 | action | commit | tag |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for row in rows:
        cells = [
            escape_table_cell(row.outcome),
            escape_table_cell(row.id),
            escape_table_cell(row.url),
            escape_table_cell(row.status),
            escape_table_cell(row.bytes),
            f"`{escape_table_cell(row.sha256)}`",
            escape_table_cell(row.action),
            escape_table_cell(row.commit),
            escape_table_cell(row.tag),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    lines.extend(["", sanitize_text(archive_summary)])
    return "\n".join(lines) + "\n"


def write_summary(
    rows: list[SummaryRow],
    remote: str,
    target_branch: str,
    *,
    aborted_error: str | None = None,
    archive_summary: str = "archive.json: NOT EVALUATED",
) -> None:
    headline = run_headline(rows, aborted=aborted_error is not None)
    summary = render_summary(
        rows,
        remote,
        target_branch,
        aborted_error=aborted_error,
        archive_summary=archive_summary,
    )
    print(headline)
    if aborted_error is not None:
        print(f"Run aborted: {escape_table_cell(aborted_error)}")
    print(sanitize_text(archive_summary))
    print(summary, file=sys.stderr, end="")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as stream:
            stream.write(summary)


def remote_base(repo: Path, remote: str, target_branch: str) -> tuple[str, bool]:
    result = run_git(
        repo,
        ["ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{target_branch}"],
        check=False,
    )
    if result.returncode == 0:
        run_git(repo, ["fetch", "--no-tags", remote, f"refs/heads/{target_branch}"])
        base = run_git(repo, ["rev-parse", "FETCH_HEAD"]).stdout.decode().strip()
        log(f"target {remote}/{target_branch} exists at {base}")
        return base, True
    if result.returncode == 2:
        base = run_git(repo, ["rev-parse", "HEAD"]).stdout.decode().strip()
        log(f"target {remote}/{target_branch} does not exist; will create it from HEAD {base}")
        return base, False
    error = result.stderr.decode(errors="replace").strip()
    die(f"could not inspect {remote}/{target_branch}: {error}")


def repo_root() -> Path:
    return Path(run_git(SCRIPT_DIR, ["rev-parse", "--show-toplevel"]).stdout.decode().strip())


def push_and_verify(
    worktree: Path,
    remote: str,
    target_branch: str,
    head_sha: str,
    changed: list[tuple[Source, str, str]],
    archive_hash: str | None = None,
) -> None:
    run_git(worktree, ["push", remote, f"{head_sha}:refs/heads/{target_branch}"])
    run_git(worktree, ["fetch", "--no-tags", remote, f"refs/heads/{target_branch}"])
    remote_sha = run_git(worktree, ["rev-parse", "FETCH_HEAD"]).stdout.decode().strip()
    if remote_sha != head_sha:
        die(f"remote {target_branch} is at {remote_sha}, expected {head_sha}; no tags created")
    for source, fetched_hash, _commit, _destination_existed in changed:
        remote_hash = sha256_blob(worktree, remote_sha, source.dest)
        if remote_hash != fetched_hash:
            die(
                f"{source.id}: remote blob sha256 {remote_hash} != {fetched_hash}; "
                "no tags created"
            )
    if archive_hash is not None:
        remote_archive_hash = sha256_blob(worktree, remote_sha, ARCHIVE_DEST)
        if remote_archive_hash != archive_hash:
            die(
                f"archive.json remote blob sha256 {remote_archive_hash} != {archive_hash}; "
                "no tags created"
            )
    log(f"VERIFIED {remote}/{target_branch} at {remote_sha}")


def process_sources(
    repo: Path,
    worktree: Path,
    sources: list[Source],
    rows: list[SummaryRow],
    *,
    remote: str,
    target_branch_exists: bool = True,
    archive_content: bytes | None = None,
    archive_row_count_value: int = 0,
    allowed_origin: tuple[str, str, int] | None = None,
) -> tuple[list[tuple[Source, str, str, bool]], list[RetagCandidate], bool]:
    changed: list[tuple[Source, str, str, bool]] = []
    retags: list[RetagCandidate] = []
    base_commit = run_git(worktree, ["rev-parse", "HEAD"]).stdout.decode().strip()
    archive_hash = sha256_bytes(archive_content) if archive_content is not None else None
    archive_needs_update = (
        archive_hash is not None
        and blob_sha256_or_none(worktree, "HEAD", ARCHIVE_DEST) != archive_hash
    )
    # TODO(prod): Decide whether one failed entry should block or partially publish a multi-entry manifest.
    failed = False
    for source in sources:
        result = fetch_source(source, allowed_origin=allowed_origin)
        if result.body is None:
            log(f"FAIL {source.id}: GET {source.url} returned {result.status}")
            rows.append(SummaryRow("FAILED", source.id, source.url, result.status, "-", "-", "failed", "-", "-"))
            failed = True
            continue

        body = result.body
        fetched_hash = sha256_bytes(body)
        if source.expected_sha256 is not None and fetched_hash != source.expected_sha256:
            log(
                f"FAIL {source.id}: fetched sha256 {fetched_hash} != "
                f"manifest sha256 {source.expected_sha256}"
            )
            rows.append(
                SummaryRow(
                    "FAILED",
                    source.id,
                    source.url,
                    "sha256-mismatch",
                    str(len(body)),
                    fetched_hash,
                    "failed",
                    "-",
                    "-",
                )
            )
            failed = True
            continue
        destination = worktree / source.dest
        validate_worktree_destination(worktree, source.dest)
        destination_existed = (
            blob_sha256_or_none(worktree, "HEAD", source.dest) is not None
        )
        bytes_count = str(len(body))
        if existing_blob_matches(worktree, "HEAD", source.dest, fetched_hash):
            log(f"SKIP {source.id}: {source.dest} unchanged (sha256 {fetched_hash})")
            row = SummaryRow(
                "SKIPPED",
                source.id,
                source.url,
                result.status,
                bytes_count,
                fetched_hash,
                "skipped",
                base_commit[:12] if target_branch_exists else "-",
                "-",
            )
            rows.append(row)
            if target_branch_exists:
                last_commit_result = run_git(
                    worktree,
                    ["log", "-1", "--format=%H", "HEAD", "--", source.dest],
                    check=False,
                )
                if last_commit_result.returncode != 0:
                    row.outcome = "FAILED"
                    row.status = "tag-recovery-error"
                    row.action = "tag-recovery"
                    row.commit = "-"
                    row.tag = "-"
                    failed = True
                    log(f"FAIL {source.id}: could not find the last destination commit")
                    continue
                last_commit = last_commit_result.stdout.decode().strip()
                if last_commit:
                    commit_result = run_git(
                        worktree,
                        ["show", "-s", "--format=%ae%x00%ce%x00%s", last_commit],
                        check=False,
                    )
                    if commit_result.returncode != 0:
                        row.outcome = "FAILED"
                        row.status = "tag-recovery-error"
                        row.action = "tag-recovery"
                        row.commit = "-"
                        row.tag = "-"
                        failed = True
                        log(f"FAIL {source.id}: could not inspect destination commit {last_commit}")
                        continue
                    try:
                        author, committer, subject = (
                            commit_result.stdout.decode(errors="replace")
                            .rstrip("\n")
                            .split("\x00", 2)
                        )
                    except ValueError:
                        row.outcome = "FAILED"
                        row.status = "tag-recovery-error"
                        row.action = "tag-recovery"
                        row.commit = "-"
                        row.tag = "-"
                        failed = True
                        log(f"FAIL {source.id}: could not parse destination commit {last_commit}")
                        continue
                    expected_subjects = {legacy_commit_subject(source, fetched_hash)}
                    if source.version is not None:
                        expected_subjects.add(mirror_commit_subject(source, fetched_hash))
                    if author == BOT_EMAIL and committer == BOT_EMAIL and subject in expected_subjects:
                        tag = tag_name(source.id, last_commit)
                        tag_result = run_git(
                            worktree,
                            ["ls-remote", "--exit-code", "--tags", remote, f"refs/tags/{tag}"],
                            check=False,
                        )
                        if tag_result.returncode == 0:
                            pass
                        elif tag_result.returncode == 2:
                            retags.append(RetagCandidate(source, last_commit, tag, row))
                        else:
                            row.outcome = "FAILED"
                            row.status = "tag-check-error"
                            row.action = "tag-check"
                            row.commit = "-"
                            row.tag = "-"
                            failed = True
                            error = tag_result.stderr.decode(errors="replace").strip()
                            log(f"FAIL {source.id}: could not inspect tag {tag}: {error}")
            continue

        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
        paths_to_stage = [source.dest]
        if archive_content is not None:
            validate_worktree_destination(worktree, ARCHIVE_DEST)
            (worktree / ARCHIVE_DEST).write_bytes(archive_content)
            paths_to_stage.append(ARCHIVE_DEST)
        run_git(worktree, ["add", "--", *paths_to_stage])
        # TODO(prod): Create verified bot commits through the GitHub API instead of local unsigned commits.
        commit_message = mirror_commit_message(
            source,
            fetched_hash,
            archive_updated=archive_needs_update,
            archive_row_count=archive_row_count_value,
        )
        run_git(
            worktree,
            [
                "-c",
                f"user.name={BOT_NAME}",
                "-c",
                f"user.email={BOT_EMAIL}",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--no-verify",
                "-m",
                commit_message,
            ],
        )
        committed_hash = sha256_blob(worktree, "HEAD", source.dest)
        if committed_hash != fetched_hash:
            die(
                f"{source.id}: committed blob sha256 {committed_hash} != fetched "
                f"{fetched_hash}; nothing pushed"
            )
        if archive_content is not None:
            committed_archive_hash = sha256_blob(worktree, "HEAD", ARCHIVE_DEST)
            expected_archive_hash = sha256_bytes(archive_content)
            if committed_archive_hash != expected_archive_hash:
                die(
                    f"{source.id}: committed archive.json sha256 {committed_archive_hash} != "
                    f"{expected_archive_hash}; nothing pushed"
                )
        commit = run_git(worktree, ["rev-parse", "HEAD"]).stdout.decode().strip()
        validate_ref(repo, f"refs/tags/{tag_name(source.id, commit)}")
        archive_needs_update = False
        log(f"COMMIT {source.id}: {source.dest} at {commit} (sha256 {fetched_hash})")
        rows.append(
            SummaryRow(
                "FAILED",
                source.id,
                source.url,
                result.status,
                bytes_count,
                fetched_hash,
                "committed",
                "-",
                "-",
            )
        )
        changed.append((source, fetched_hash, commit, destination_existed))
    return changed, retags, failed


def run() -> int:
    require_git()
    remote = os.environ.get("REMOTE", "origin")
    target_branch = os.environ.get("TARGET_BRANCH", "mirror-dev")
    repository = repo_root()
    rows: list[SummaryRow] = []
    archive_content: bytes | None = None
    archive_summary = "archive.json: NOT EVALUATED"
    allowed_origin: tuple[str, str, int] | None = None

    try:
        if TARGET_BRANCH_PATTERN.fullmatch(target_branch) is None:
            die("target branch must match mirror-*")
        validate_ref(repository, target_branch, branch=True)
        run_git(repository, ["remote", "get-url", remote])
        base_url = os.environ.get("BASE_URL")
        if not base_url:
            die("BASE_URL is required")
        entity = entity_for_base_url(base_url)
        allowed_origin = url_origin(base_url)
        manifest = fetch_manifest(base_url, entity)
        sources = list(manifest.live_sources)
        archive_content = render_archive(manifest, base_url)
        if not manifest.live_entries:
            log(f"NO CHANGE: no live entries found for entity {manifest.entity}")
        for source in sources:
            validate_ref(repository, f"refs/tags/{tag_name(source.id, '0' * 40)}")
        base, target_branch_exists = remote_base(repository, remote, target_branch)
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
        aborted_error = error_message(error)
        log(f"ERROR: {aborted_error}")
        try:
            write_summary(
                rows,
                remote,
                target_branch,
                aborted_error=aborted_error,
                archive_summary=archive_summary,
            )
        except Exception as summary_error:
            log(
                "WARNING: could not write job summary: "
                f"{error_message(summary_error)}"
            )
        return 1
    except BaseException as error:
        aborted_error = error_message(error)
        log(f"ERROR: {aborted_error}")
        try:
            write_summary(
                rows,
                remote,
                target_branch,
                aborted_error=aborted_error,
                archive_summary=archive_summary,
            )
        except Exception as summary_error:
            log(
                "WARNING: could not write job summary: "
                f"{error_message(summary_error)}"
            )
        raise

    tmp_dir = Path(tempfile.mkdtemp(prefix="ats-mirror-"))
    try:
        worktree = tmp_dir / "worktree"
        aborted_error: str | None = None
        rendered_archive_hash = sha256_bytes(archive_content) if archive_content is not None else None
        target_archive_hash: str | None = None
        target_archive_read = False
        processed = False
        pushed = False
        failed = False
        result = 0
        try:
            run_git(repository, ["worktree", "add", "--detach", str(worktree), base])
            target_archive_hash = blob_sha256_or_none(worktree, "HEAD", ARCHIVE_DEST)
            target_archive_read = True
            for source in sources:
                validate_worktree_destination(worktree, source.dest)
            if archive_content is not None:
                validate_worktree_destination(worktree, ARCHIVE_DEST)
            changed, retags, failed = process_sources(
                repository,
                worktree,
                sources,
                rows,
                remote=remote,
                target_branch_exists=target_branch_exists,
                archive_content=archive_content,
                archive_row_count_value=len(manifest.archive_entries),
                allowed_origin=allowed_origin,
            )
            processed = True
            if changed:
                head_sha = run_git(worktree, ["rev-parse", "HEAD"]).stdout.decode().strip()
                push_and_verify(
                    worktree,
                    remote,
                    target_branch,
                    head_sha,
                    changed,
                    rendered_archive_hash,
                )
                pushed = True
                for source, _fetched_hash, commit, destination_existed in changed:
                    tag = tag_name(source.id, commit)
                    run_git(worktree, ["push", remote, f"{commit}:refs/tags/{tag}"])
                    for row in rows:
                        if row.id == source.id and row.action == "committed":
                            row.outcome = "UPDATED" if destination_existed else "ADDED"
                            row.commit = commit[:12]
                            row.tag = tag
                            row.action = "tagged"
                            break
                    log(f"TAG {tag} -> {commit}")
            for candidate in retags:
                try:
                    run_git(worktree, ["push", remote, f"{candidate.commit}:refs/tags/{candidate.tag}"])
                except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
                    candidate.row.outcome = "FAILED"
                    candidate.row.status = "tag-push-error"
                    candidate.row.action = "tag-push"
                    candidate.row.commit = "-"
                    candidate.row.tag = "-"
                    failed = True
                    log(f"FAIL {candidate.source.id}: could not push tag {candidate.tag}: {error_message(error)}")
                    continue
                candidate.row.outcome = "RETAGGED"
                candidate.row.commit = candidate.commit[:12]
                candidate.row.tag = candidate.tag
                candidate.row.action = "retagged"
                log(f"RETAG {candidate.tag} -> {candidate.commit}")
            if not changed and not retags:
                log("no changes; nothing pushed")
            if failed:
                log("ERROR: one or more entries failed; see summary")
                result = 1
            else:
                log("done")
        except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
            aborted_error = error_message(error)
            log(f"ERROR: {aborted_error}")
            result = 1
        except BaseException as error:
            aborted_error = error_message(error)
            raise
        finally:
            try:
                if target_archive_read:
                    archive_commit = None
                    if rendered_archive_hash not in (None, target_archive_hash):
                        archive_commit = first_archive_commit(worktree, base)
                    archive_summary = archive_summary_line(
                        rendered_archive_hash,
                        target_archive_hash,
                        len(manifest.archive_entries),
                        processed=processed,
                        commit=archive_commit,
                        pushed=pushed,
                        run_failed=failed or aborted_error is not None,
                    )
            except Exception as error:
                archive_summary = (
                    "archive.json: NOT VERIFIED - could not determine the archive commit"
                )
                log(
                    "WARNING: could not determine archive commit: "
                    f"{error_message(error)}"
                )

            summary_failed = False
            try:
                write_summary(
                    rows,
                    remote,
                    target_branch,
                    aborted_error=aborted_error,
                    archive_summary=archive_summary,
                )
            except Exception as error:
                summary_failed = True
                log(
                    "WARNING: could not write job summary: "
                    f"{error_message(error)}"
                )

            # Summary evidence is required for a clean run; cleanup is best effort.
            if summary_failed and aborted_error is None:
                if result == 0:
                    log("ERROR: run failed because the job summary could not be written")
                result = 1
            try:
                removed = run_git(
                    repository, ["worktree", "remove", "--force", str(worktree)], check=False
                )
                if removed.returncode != 0:
                    log(
                        "WARNING: could not remove temporary worktree: "
                        f"{git_failure_reason(removed)}"
                    )
            except Exception as error:
                log(
                    "WARNING: could not remove temporary worktree: "
                    f"{error_message(error)}"
                )
            try:
                pruned = run_git(repository, ["worktree", "prune"], check=False)
                if pruned.returncode != 0:
                    log(
                        "WARNING: could not prune worktrees: "
                        f"{git_failure_reason(pruned)}"
                    )
            except Exception as error:
                log(
                    "WARNING: could not prune worktrees: "
                    f"{error_message(error)}"
                )

        return result
    finally:
        # Removing the temporary directory never changes the run's result.
        try:
            shutil.rmtree(tmp_dir)
        except Exception as error:
            log(
                "WARNING: could not remove temporary directory: "
                f"{error_message(error)}"
            )


def main() -> int:
    try:
        return run()
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as error:
        log(f"ERROR: {error_message(error)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

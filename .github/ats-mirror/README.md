# ATS mirror

Mirrors the selected live CP/CPS Markdown files from the website manifest into
this repository. The workflow derives the entity from the configured base URL
host and does not validate manifest ordering or version policy.

## Configuration

The workflow sets `BASE_URL` to the website base URL. The value may include a
path prefix, and the workflow appends manifest paths to that prefix without
changing the URL origin. The entity mapping is fixed in the script:

| Base URL host | Entity |
| --- | --- |
| `www.amazontrust.com` | `ats` |
| `amazontrustservices.eu` | `aescts` |

The development stack host is also mapped to `aescts` until production is
configured.

## Manifest input

The workflow fetches `mirror-manifest.json` from
`BASE_URL/assets/repository/mirror-manifest.json`. It processes only
`entities[<derived entity>].artifacts.cpCps.live`. Unknown artifact types and
other entities are ignored. Each live entry supplies `id`, `version`,
`effectiveDate`, and an `md` object with a website-relative `path` and the
expected `sha256` of the published bytes. Multiple live entries are supported.
A missing entity, or an entity without `artifacts` or `cpCps`, is a
configuration error. An empty `live` list is reported as `NO CHANGE`.

Each live Markdown entry is written to `cp-cps/<id>.md`. The fetched bytes must
match the manifest hash before the file can be committed. The website owns
manifest validation, including version ordering and path policy.

## Gate order

For each live entry:

1. **Fetch once.** The manifest and Markdown use HTTPS GET requests with a
   fixed User-Agent. Every initial URL and redirect must remain HTTPS and on
   the base URL's origin. HTTP HEAD requests are not used.
2. **Hash** the fetched body with SHA-256 and compare it with the manifest.
3. **Skip if unchanged.** Compare the fetched hash with the target branch's
   Git blob using `git cat-file blob <rev>:<path>`, never with a worktree file.
4. **Check the version tag.** The tag is `<id>/v<version>`. Before a new
   mirror or recovery, an existing tag is accepted only when the destination
   blob in its tagged commit has the manifest hash. A mismatched tag is a
   failure, and a new mirror performs this check before pushing its branch.

Steps 1-4 run for every entry before any commit is made. Then:

5. **Stage the commit.** Stage each changed Markdown file with `archive.json`.
   If only `archive.json` changed, commit it alone with no tag. When any entry
   failed in this run, `archive.json` is not staged, only the successful
   Markdown entries are committed, and no archive-only commit is made.
6. **Verify the staged commit locally.** Verify every changed Markdown blob and
   the staged `archive.json` blob with `git cat-file`.

After all entries, when a commit exists:

7. **Push** fast-forward only to the selected target branch. The target must be
   the workflow's running branch or a `mirror-*` branch. `mirror-skeleton` is
   reserved for hosting the workflow and is refused as a target.
8. **Verify the remote.** Fetch the branch, require its SHA to equal the pushed
   commit SHA, and re-check every changed Markdown blob and, when it was
   staged, the `archive.json` blob at that SHA.
9. **Tag** each changed entry with an annotated `<id>/v<version>` tag only after
   remote verification succeeds. Existing `dev/<id>/<sha12>` tags are left
   untouched. Recovery adds the version tag to a commit that already has a
   legacy or new mirror subject and may already carry a dev tag.

An entry that fails to fetch or fails its hash check is reported and makes the
run exit non-zero; other entries continue to be processed. With a
multi-entry manifest, successful Markdown entries are committed and pushed,
but `archive.json` is never updated and no archive-only commit is made when
any entry failed in the run. A summary table is
printed to stderr and appended to `GITHUB_STEP_SUMMARY` when that variable is
set. The temporary worktree is removed, Git worktree metadata is pruned, and
the temporary directory is deleted during cleanup.

The current destination allowlist contains only `cp-cps/`. The target branch
may be the workflow branch or a `mirror-*` branch.

## Commit message

Each new mirror commit uses the source id, version, and short content hash in
its subject:

```text
mirror: update <id> to v<version> (sha256 <12>)

Mirror version <version> of <id>, effective <effectiveDate>, from the
authoritative website copy.

Source: <full .md URL>
SHA-256: <full 64-hex>
Archive index: archive.json updated (<n> rows)

Version: <version>
Effective-Date: <effectiveDate>
```

When the commit carries the same `archive.json` bytes as the target branch,
the archive line reads `Archive index: archive.json unchanged`. When the
archive changed but an entry failed in this run, it reads `Archive index:
archive.json not updated (<n> entries failed this run)`. With several
changed entries in one run, only the first commit changes `archive.json`.

Prose is wrapped at 72 columns. The Source, SHA-256, Version, and
Effective-Date lines are never wrapped, so URLs remain unbroken. The final
Version and Effective-Date lines are Git trailers, readable with `git
interpret-trailers --parse`. Tag recovery accepts both this subject and
the legacy `mirror: update <id> (sha256 <12>)` subject, provided both the
author and committer are the mirror bot.

Every new tag is annotated and uses this message:

```text
<id> v<version>, effective <effectiveDate>

SHA-256: <full 64-hex>
Source: <full .md URL>
```

The tagger is the mirror bot. The workflow explicitly fetches remote tags
before collision checks; the remote tag, not a local tag ref, decides whether a
tag exists. If an existing `<id>/v<version>` tag points to bytes with the
manifest hash, no new tag is created and the entry does not fail. If its
destination bytes differ, the entry is `FAILED` with status `tag-collision`.
Existing `dev/<id>/<sha12>` tags are never changed.

Version tags are repository-wide. When a matching tag already exists on a
commit that is not an ancestor of the target branch tip, the target's commit
stays untagged: the row's action is `tag-elsewhere <12-char tagged commit>` and
the run logs a `WARNING`. This is not a failure.

Tag failures are reported per entry and do not stop later entries:

- `tag-check-error` when the remote tag cannot be listed or fetched.
- `tag-collision` when the remote tag has different destination bytes.
- `tag-create-error` when the local annotated tag cannot be created.
- `tag-push-error` when the tag push fails.

After the branch push, a failed entry keeps its commit in the summary because
the commit was pushed; its tag is created by recovery on a later run.

Every tag check (`missing-version`, `tag-check-error`, `tag-collision`) runs
for every entry before any commit is staged, so a failure known at that point
keeps `archive.json` out of the run. Known race: a conflicting tag created on
the remote between that check and the branch push, or a tag create or push
failure, fails the entry after `archive.json` was already pushed. The pushed
commit is not undone; the row stays `FAILED`, the run logs `WARNING:
archive.json was already pushed in commit <12> before a conflicting tag
appeared for <id>` (or `before it failed with <status>`), and the archive line
ends with `(<n> entries failed after push)`.

The workflow generates repo-root `archive.json` from the selected entity's
`cpCps.archive` rows in the same commit as changed Markdown. Archive rows
contain only `id`, `version`, `effectiveDate`, and full `pdf` and/or `md` URLs.
Rows are sorted by id and dot-separated integer version, and the JSON uses
stable key order, two-space indentation, and a trailing newline. When the
archive changes without Markdown changes, the workflow creates an archive-only
commit with subject `mirror: update archive.json (sha256 <12>)`, a short body
that names the row count and manifest URL, and no tag. When any entry fails in
a run, `archive.json` is left unchanged on the target branch: it is not staged
with the successful Markdown commits and no archive-only commit is made. The
one exception is the known tag race described above.
The summary and stdout report one archive line after the results table:

- `UPDATED - <n> rows, sha256 <12> - in commit <12>` when Markdown changed and
  the push was verified. When an entry then failed after the push (see the
  known race above), ` (<n> entries failed after push)` is appended.
- `UPDATED - <n> rows, sha256 <12> - archive-only commit <12>` when only the
  archive changed and the push was verified.
- `UNCHANGED - <n> rows, sha256 <12>` when the rendered bytes match the target
  branch and no entry failed.
- `NOT PUSHED - <n> rows, sha256 <12> - committed locally in <12>, push not
  verified` when a commit was made but the push or verification failed.
- `NOT UPDATED - <n> entries failed this run` when at least one entry failed,
  whether or not the archive section changed. `archive.json` stays as it is on
  the target branch; successful Markdown entries are still committed and pushed
  without it.
- `PENDING - archive section changed but Markdown mirroring failed; archive-only
  commit withheld` when the run aborted before an archive commit was made.
- `NOT VERIFIED - could not determine the archive commit` when archive-state
  lookup fails.
- `NOT EVALUATED` when the run stops before the target branch's `archive.json`
  is read.

A summary-write failure is fatal when no primary run error exists because the
summary is the operator's evidence; the run logs `ERROR: run failed because
the job summary could not be written`. Cleanup failures (worktree removal,
worktree prune, temporary-directory removal), whether the step raises or its
Git command exits non-zero, only emit warnings and do not change the run
result. If a primary error exists, it always propagates even
when archive-state, summary, or cleanup finalization also fails.

## Run summary

The run summary starts with a headline and then renders one row per source:

```text
**Result: CHANGED** - 1 added, 0 updated, 0 skipped, 0 retagged, 0 failed

| outcome | id | url | status | bytes | sha256 | action | commit | tag |
|---|---|---|---|---|---|---|---|---|
| ADDED | ... | ... | 200 | ... | `...` | tagged | <12-char commit> | <id>/v<version> |

archive.json: UPDATED - <n> rows, sha256 <12> - in commit <12>
```

`ADDED` means the destination file did not exist on the target branch base and
was committed and pushed in this run. `UPDATED` means the destination file
existed with different bytes on the target branch base and was committed and
pushed in this run. A matching existing version tag is reported with action
`skipped`, or `tag-elsewhere <12>` when it is not on the target branch; a newly
created tag is reported with action `tagged`. `SKIPPED` means the fetched blob matches the target branch, or the
base commit it would be created from. `RETAGGED` means the fetched blob was
unchanged and a missing annotated version tag for that bot-authored destination
commit was pushed. Tag recovery is eligible only when both author and committer
are the mirror bot and the subject matches either `mirror: update <id> to
v<version> (sha256 <first 12 hex>)` or the legacy `mirror: update <id> (sha256
<first 12 hex>)` format. Archive-only commits do not qualify because they do not
touch a Markdown destination. A skipped entry whose last destination commit is
not eligible gets no tag action. `FAILED` means the source could not be
published or a gate failed. Pipe and backslash characters are escaped for
Markdown tables. The headline and the archive line are also written to stdout.

## Running

- **GitHub Actions:** dispatch the workflow from any branch that has the
  workflow file; GitHub shows the Run workflow button only once the file is on
  the default branch. Leave `target_branch` empty to publish to the running
  branch (`github.ref_name`), or provide a `mirror-*` override.
  `mirror-skeleton` is refused as a target. A run from a tag has no running
  branch and needs a `mirror-*` override.
- **Locally:** set `BASE_URL`, `REMOTE`, and `TARGET_BRANCH` before running the
  script; outside GitHub Actions `TARGET_BRANCH` is required. The target must
  be the checked-out branch or a `mirror-*` branch. The script uses Python 3
  standard-library modules and Git.

  ```sh
  PYTHONDONTWRITEBYTECODE=1 BASE_URL=https://www.amazontrust.com REMOTE=origin TARGET_BRANCH=mirror-dev python3 .github/ats-mirror/mirror.py
  ```

## Tests

Run the network-free unit tests with:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s .github/ats-mirror -v
```

## TODO(prod)

- Set `BASE_URL` to the production site URL before anything reaches the public repository.
- Remove the development stack host from the host-to-entity mapping.
- Refuse `mirror-*` target overrides before the public repository, so version tags are created only on the production branch.
- Enable the hourly cron after end-to-end validation against the website.
- Handle scheduled-workflow disablement after 60 days of inactivity and alert failures.
- Create verified bot commits through the GitHub API instead of local unsigned commits.
- Assert the racer SHA and git stderr for non-fast-forward failures.

## TODO

- Later phase: use a GitHub App installation token so a `require PR` ruleset can name the App as its only bypass actor.

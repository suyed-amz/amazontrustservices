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
4. **Stage the commit.** Stage each changed Markdown file with `archive.json`.
5. **Verify the staged commit locally.** Commit each changed file separately
   with the readable mirror message described below, then verify every changed
   Markdown blob and the staged `archive.json` blob with `git cat-file`.

After all entries, if anything was committed:

6. **Push** fast-forward only to a target branch matching `mirror-*`. The branch
   is created from the checked-out base when it does not exist remotely.
7. **Verify the remote.** Fetch the branch, require its SHA to equal the pushed
   commit SHA, and re-check every changed Markdown blob and `archive.json`
   blob at that SHA against the fetched or rendered bytes.
8. **Tag** each changed entry with `dev/<id>/<first 12 of commit sha>`, pushing
   tags only after remote verification succeeds.

An entry that fails to fetch or fails its hash check is reported and makes the
run exit non-zero; other entries continue to be processed. A summary table is
printed to stderr and appended to `GITHUB_STEP_SUMMARY` when that variable is
set. The temporary worktree is removed, Git worktree metadata is pruned, and
the temporary directory is deleted during cleanup.

The current destination allowlist contains only `cp-cps/`. The eventual target
branch is `main`; development runs remain restricted to `mirror-*` branches.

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
Effective date: <effectiveDate>
```

When the commit carries the same `archive.json` bytes as the target branch,
the archive line reads `Archive index: archive.json unchanged`. With several
changed entries in one run, only the first commit changes `archive.json`.

Prose is wrapped at 72 columns. The Source, SHA-256, Version, and Effective
date lines are never wrapped, so URLs remain unbroken. The final Version and
Effective date lines are trailers. Tag recovery accepts both this subject and
the legacy `mirror: update <id> (sha256 <12>)` subject, provided the author and
committer are the mirror bot.

The workflow generates repo-root `archive.json` from the selected entity's
`cpCps.archive` rows in the same commit as any changed Markdown. Archive rows
contain only `id`, `version`, `effectiveDate`, and full `pdf` and/or `md` URLs.
Rows are sorted by id and dot-separated integer version, and the JSON uses
stable key order, two-space indentation, and a trailing newline. An archive
change with no Markdown change is not committed yet. The summary and stdout
report one archive line after the results table:

- `UPDATED - <n> rows, sha256 <12> - in commit <12>` when the archive changed
  and the push was verified. The commit is the first one that changed
  `archive.json`.
- `UNCHANGED - <n> rows, sha256 <12>` when the rendered bytes match the target
  branch.
- `NOT PUSHED - <n> rows, sha256 <12> - committed locally in <12>, push not
  verified` when the archive was committed but the push or its verification
  failed.
- `PENDING - archive section changed but no Markdown changed; archive-only
  commits are not supported yet` when only the archive changed. The run exits
  as it would without the archive change. When a Markdown entry failed, the
  line says `no Markdown was mirrored` instead.
- `NOT VERIFIED - could not determine the archive commit` when archive-state
  lookup fails. The archive line is indeterminate rather than claiming PENDING
  or UPDATED.
- `NOT EVALUATED` when the run stops before the target branch's
  `archive.json` is read, or before the entries are processed when the archive
  differs.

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
| ADDED | ... | ... | 200 | ... | `...` | tagged | <12-char commit> | dev/<id>/<12-char commit> |

archive.json: UPDATED - <n> rows, sha256 <12> - in commit <12>
```

`ADDED` means the destination file did not exist on the target branch base and
was committed, pushed, and tagged in this run. `UPDATED` means the destination
file existed with different bytes on the target branch base and was committed,
pushed, and tagged in this run. `SKIPPED` means the fetched blob matches the
target branch, or the base commit it would be created from. `RETAGGED` means the
fetched blob was unchanged and a missing tag for that bot-authored destination
commit was pushed. Tag recovery is eligible only when both author and committer
are the mirror bot and the subject matches either `mirror: update <id> to
v<version> (sha256 <first 12 hex>)` or the legacy `mirror: update <id> (sha256
<first 12 hex>)` format. A skipped entry whose last destination commit is not
eligible stays `SKIPPED` and gets no tag. Only a failed recovery gate (reading
the destination commit or checking or pushing its tag) is `FAILED`; successful
missing-tag recovery is `RETAGGED`. `FAILED` means the source could not be
published or a gate failed. Pipe and backslash characters are escaped for
Markdown tables. The headline and the archive line are also written to stdout.

## Running

- **GitHub Actions:** dispatch the workflow with a `mirror-*` `target_branch`,
  or run it from a branch containing the workflow.
- **Locally:** set `BASE_URL`, `REMOTE`, and `TARGET_BRANCH` before running the
  script. The script uses Python 3 standard-library modules and Git.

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
- Allow `main` for production, remove the `mirror-*` restriction, and forbid the workflow-hosting branch during development.
- Remove the development-only push trigger before production.
- Enable the hourly cron after end-to-end validation against the website.
- Handle scheduled-workflow disablement after 60 days of inactivity and alert failures.
- Use the manifest's CP/CPS version in the tag format.
- Create verified bot commits through the GitHub API instead of local unsigned commits.
- Decide whether one failed entry should block or partially publish a multi-entry manifest.
- Assert the racer SHA and git stderr for non-fast-forward failures.
- Assert the main-branch rejection text and that the remote has no `refs/heads/main`.

## TODO

- Commit archive-only changes.
- Later phase: use a GitHub App installation token so a `require PR` ruleset can name the App as its only bypass actor.

# CP/CPS mirror (skeleton)

Mirrors HTTPS-published files into a branch of this repository. This development
skeleton reads `sources.json`; a later manifest adapter will replace that input.

## Input shape

`sources.json` is a JSON array. Each entry has three string fields:

| Field  | Meaning |
| ------ | ------- |
| `id`   | Stable identifier. Letters, digits, `.`, `_`, `-`. Used in commit and tag names. |
| `url`  | HTTPS URL of the published file. Responses must be HTTP 200, use no unexpected `Content-Encoding`, not be `text/html`, use `Content-Length` or chunked framing, contain a non-empty body, match `Content-Length` when present, and be at most 10 MiB. |
| `dest` | Repository-relative path under the approved `cp-cps/` folder. The path cannot contain `.`, `..`, empty, or `.git` segments, and cannot traverse a symlink. |

`id` and `dest` must be unique. A manifest adapter only has to emit this
array.

<!-- TODO(prod): Replace the development .pem stand-in URL with the published CP/CPS Markdown URL. -->
```json
[
  {
    "id": "aescts-cp-cps-test",
    "url": "https://amazontrustservices.eu/assets/repository/Amazon-RSA-2048-Root-EU-M1.pem",
    "dest": "cp-cps/aescts-cp-cps.md"
  }
]
```

## Gate order

For each entry:

1. **Fetch once.** One HTTPS GET with a fixed User-Agent. Redirects must remain
   HTTPS. HTTP HEAD requests are not used. A response-body failure affects only
   that entry.
2. **Hash** the saved body with SHA-256.
3. **Skip if unchanged.** Compare the fetched hash with the target branch's
   Git blob using `git cat-file blob <rev>:<path>`, never with a worktree file.
4. **Commit** each changed file separately with:
   `mirror: update <id> (sha256 <first 12 hex>)`.
5. **Verify the committed blob** with `git cat-file`; a mismatch stops the run
   before any push.

After all entries, if anything was committed:

6. **Push** fast-forward only to a target branch matching `mirror-*`. The branch
   is created from the checked-out base when it does not exist remotely.
7. **Verify the remote**: fetch the branch, require its SHA to equal the pushed
   commit SHA, and re-check every changed Git blob at that SHA against its
   fetched hash. The remote SHA equality is the main check; the blob re-check
   confirms the expected path content at that SHA.
8. **Tag** each changed entry with `dev/<id>/<first 12 of commit sha>`, pushing
   tags only after remote verification succeeds.

An entry that fails to fetch is reported and makes the run exit non-zero; other
entries continue to be processed. A summary table is printed to stderr and
appended to `GITHUB_STEP_SUMMARY` when that variable is set. The temporary
worktree is removed and Git worktree metadata is pruned during cleanup.

The current destination allowlist contains only `cp-cps/`. The eventual target
branch is `main`; the skeleton restricts runs to `mirror-*` branches until that
change is made deliberately.

The run summary starts with a headline and then renders one row per source:

```text
**Result: CHANGED** - 1 new, 0 skipped, 0 retagged, 0 failed

| outcome | id | url | status | bytes | sha256 | action | commit | tag |
|---|---|---|---|---|---|---|---|---|
| NEW | ... | ... | 200 | ... | `...` | tagged | <12-char commit> | dev/<id>/<12-char commit> |
```

`NEW` means the file was committed, pushed, and tagged in this run. `SKIPPED`
means the fetched blob matches the target branch, or the base commit it would
be created from. Its `commit` cell identifies that target or base commit, or is
`-` when the target branch does not exist, and its `tag` cell is `-`. When the
target branch exists, a skipped source is eligible for tag recovery only when its
last destination commit was authored and committed by the bot identity with the
expected mirror commit message. `RETAGGED` means the fetched blob was unchanged
and a missing tag for that bot-authored destination commit was pushed. A run
containing only recovered tags uses a `**Result: RETAGGED**` headline. `FAILED`
means the source could not be published, a tag-recovery lookup (`git log` or
`git show`) failed, a tag could not be inspected, or a recovered tag could not
be pushed; both identifier cells are `-`. Pipe and backslash characters are
escaped for Markdown tables. The headline is also written to stdout.

## Running

- **GitHub Actions:** dispatch the workflow with a `mirror-*` `target_branch`,
  or run it from a branch containing the workflow.
- **Locally:**

  ```sh
  PYTHONDONTWRITEBYTECODE=1 REMOTE=origin TARGET_BRANCH=mirror-dev python3 .github/cpcps-mirror/mirror.py
  ```

  Optional `SOURCES=/path/to/sources.json` overrides the input file. The script
  uses Python 3 standard-library modules and Git.

## Tests

Run the network-free unit tests with:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s .github/cpcps-mirror -v
```

## TODO

- Replace `sources.json` with an HTTPS manifest adapter that maps entries to `id`, `url`, and `dest`.
- Replace the development `.pem` stand-in URL with the published CP/CPS Markdown URL.
- Allow `main` for production, remove the `mirror-*` restriction, and forbid the workflow-hosting branch during development.
- Remove the development-only push trigger before production.
- Enable the hourly cron after the manifest adapter is ready.
- Handle scheduled-workflow disablement after 60 days of inactivity and add failure alerting.
- Use the manifest's CP/CPS version in the tag format.
- Create verified bot commits through the GitHub API instead of local unsigned commits.
- Decide whether one failed entry should block or partially publish a multi-entry manifest.
- Include git stderr in `CalledProcessError` logs.
- Assert the racer SHA and git stderr for non-fast-forward failures.
- Assert the main-branch rejection text and that the remote has no `refs/heads/main`.
- Set `core.hooksPath` explicitly in hook-based tests.
- Later phase: use a GitHub App installation token so a `require PR` ruleset can name the App as its only bypass actor.

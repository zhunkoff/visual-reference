English | [Русский](DEPLOYMENT.ru.md) | [Project overview](README.md)

# Deploy and recover the production site

Production uses the dedicated SFTP document root and pinned host key described
in [HOSTING.md](HOSTING.md). The **Deploy production** workflow reuses the CI
build and deploys its validated root-path artifact for the exact `main` commit.
Artifact generation uses the same pinned `linux/amd64` toolchain as pull-request
CI. See [the build environment update procedure](DEVELOPMENT.md#update-the-reference-build-environment).
The deployment runs in the protected `production` environment, which permits
only the `main` branch and requires the repository owner's manual approval.
The environment secrets `SFTP_USERNAME` and `SFTP_PRIVATE_KEY` supply the
hosting account login and the dedicated CI key. Only the SFTP steps in the
production and recovery jobs receive them. Administrative bypass is disabled,
and `main` is protected against force pushes and deletion. The deployment and
recovery jobs share a concurrency group, with cancellation of running jobs
disabled.

To publish a release:

1. In GitHub **Actions → Deploy production → Run workflow**, select `main`
   and leave `rollback_run_id` empty. The workflow builds the selected commit,
   checks both base paths, and uploads `site-<commit SHA>`.
2. Review the build result and source commit, then approve the `production`
   deployment in GitHub. The job downloads the exact artifact ID and requires
   matching archive and site checksums. It checks the SFTP server's pinned
   Ed25519 host key and acquires the exclusive SFTP operation lock
   `.world-illustrated-operation.json`. It verifies that the protected deployment
   belongs to the exact `main` commit, workflow run, attempt and job. It verifies
   the current release manifest against the last successful trusted release
   record in GitHub Deployments.
   Comparing that manifest with the new artifact's manifest by SHA-256 classifies
   files as added, changed, removed or unchanged. The job reads and backs up the
   original bytes of files to be replaced or removed, checks new paths for
   conflicts, records affected directories, and validates the recovery plan.
   It saves `production-backup-<run attempt>` and downloads it by its exact
   artifact ID with checksum verification before publication.
3. The publication step reacquires the same operation lock, which is also
   used by recovery from saved backups. It verifies the saved plan, the exact
   build and the previous release identity again, and stages and verifies only
   added and changed files and the new manifest in a temporary directory within
   the document root. Unchanged file contents are neither read over SFTP,
   backed up, staged nor replaced. It rechecks affected paths and directories
   after staging, rechecks the protected deployment ID and the trusted record,
   creates the release verification record in GitHub Deployments, then uses
   atomic SFTP overwrites for individual files.
   The hosting configuration and other unmanaged files are preserved. The
   release manifest records the commit and checksums of the managed files;
   obsolete managed files are removed. Before the first live file replacement,
   the workflow records the run and backup identity in an atomic transaction
   marker `.world-illustrated-pending.json`. A failure can leave a mixture of
   two releases, but another deployment is blocked until recovery completes.
4. Check the deployment result and the HTTP smoke checks for `/`, `/en/`, and
   `/ru/`. Each must return HTTP 200 with a response body matching the validated
   artifact. The job also checks the public manifest, the affected content and
   the absence of removed paths. After verifying the affected files and manifest
   over SFTP and completing the HTTP checks, it removes the transaction marker
   and marks the release record as successful. The record contains the source
   commit, expected manifest SHA-256, exact recovery plan SHA-256 and the
   associated protected deployment ID.
   The job releases the operation lock after recording completion.

The first release replaces the temporary `noindex` index and preserves the
host's `.htaccess` and default `index.php`. A release with identical content
still publishes its commit-bound manifest and records the new release identity.
A conflicting unmanaged file, a symlink on an affected path, a changed release
manifest or missing atomic rename support stops deployment. Managed assets
under `assets/` use explicitly allowed static file types and safe directory and
file names. Server-side executable extensions, including intermediate
extensions such as `.php.jpg`, are rejected before publication. The SFTP
client checks the canonical parent path before
uploads, renames, deletions and staging cleanup. Avoid changing the document root,
its ancestors or managed files through the hosting panel or other SFTP sessions
while a production job is running. SFTP path checks and individual file operations
are separate server requests.

The job logs and Actions summary report classification counts, phase wall times
(preparation and backup, staging and publication, verification, finalization),
SFTP content and control-file bytes transferred by completed reads and writes, and operation
counts by client call (including metadata calls such as `lstat` and `normalize`).
The publication summary combines both scripts and includes the elapsed time
between preparation and publication for the recovery artifact handoff. The
recovery summary includes the time from source-run verification through archive
download, backup verification and restoration. It reports counts in the reverse
direction, from the intended release to the previous one. The independent daily
audit performs full public content verification.

## Recover a failed deployment or roll back

The incremental pre-deployment recovery artifact contains `plan.json` with
both complete checksum inventories, the source commit, run ID and attempt,
and the presence of affected directories. The `files/` directory contains the
original bytes of updated and removed files and the exact prior release manifest
when present. `manifest-after.json` contains the exact intended release manifest,
including its commit. A metadata-only release needs only the two manifests and
plan. Legacy full-backup artifacts remain recoverable with the current scripts.
The validated site and recovery artifacts have a 90-day retention
period. Download and retain the relevant artifacts for longer-term recovery.

1. If publication fails or the site's smoke checks fail, find the run ID (the
   number in its Actions URL) and attempt number of the deployment to undo.
   Confirm that `production-backup-<run attempt>` exists. A failure before
   this artifact is saved cannot have changed the published files.
2. Run **Deploy production** manually on `main` with `rollback_run_id` and
   `rollback_attempt` set to those values. Approve the `production` job.
   It verifies the recovery artifact checksum, source run and attempt, and the
   completeness of its previous and intended release manifests and backup
   inventory. It acquires the same exclusive operation lock and verifies the
   exact protected recovery job and trusted release record. With a completed
   release and no pending marker, the live manifest must match that record.
   An incomplete record must identify the selected recovery plan even if its
   transaction marker is already absent. The job restores the affected original
   files and removes managed files that were absent before
   deployment. It checks the affected files and directories, the restored
   manifest, removed paths and the publicly served canonical pages before
   removing the transaction marker and marking the new
   release record as successful. The record describes the restored release,
   including its original source commit. Recovery removes
   directories absent before publication only if they are empty, starting with
   their deepest children. Pre-existing directories and directories containing
   unrelated files are preserved.
3. Verify the outcome before rerunning deployment. Recovery can be repeated
   after an interrupted restoration. It refuses to overwrite a state that
   differs from both recorded versions. Without a pending marker, it requires
   the affected paths to match the complete recorded before or after state.
   With the matching marker, a mixture of the two states is expected after an
   interrupted operation. For a subsequent successful release, roll back releases
   in reverse order. If a transaction is pending, the workflow
   accepts only its matching recovery backup. Use the run ID and attempt reported
   in the error message. Keep the transaction marker until verified recovery.

A hard interruption may leave a temporary `.world-illustrated-stage-…`
subdirectory. Its name is logged before the directory is created. With no
deployment or recovery running, remove only the staging subdirectory identified
by the interrupted run from this site's document root
through SFTP or the hosting control panel. Keep host-managed files and backup
artifacts intact. For an older saved backup whose GitHub artifact has expired,
perform the following approved recovery while production workflows are idle.
Use the current scripts, an authenticated `gh` with deployment write and Actions
artifact read access, Paramiko, the dedicated key and the pinned host. The SFTP commands require
`SFTP_USERNAME` and `SFTP_PRIVATE_KEY`. Set `backup` to the saved directory.
The restore command holds the operation lock throughout restoration, HTTP and
SFTP verification, and release recording.

```sh
python3 scripts/deploy_site.py restore --repo zhunkoff/world-illustrated --backup "$backup"
```

If recording completion fails, retain the record ID from the log in `record`
and the backup directory in `backup`.
While production is idle, retry completion with the same record. Use `--state after`
for publication or `--state before` for recovery. The command reacquires the lock,
checks the record identity and exact recovery plan SHA-256, verifies the affected
target paths, manifest and canonical pages over HTTPS and SFTP, and completes the
transaction and record. For a legacy full backup it verifies the complete target
inventory. A legacy incomplete record without a plan digest requires either the
matching transaction marker or an available original GitHub backup artifact; in
the latter case the archive SHA-256 and the original plan are checked before
completion or recovery. A subsequent failed attempt that never created a new
release record does not prevent this retry.

```sh
python3 scripts/deploy_site.py finish --repo zhunkoff/world-illustrated --backup "$backup" --state before --record-id "$record"
```

A hard interruption can leave `.world-illustrated-operation.json`. Its owner
ID and, for GitHub Actions, run and attempt are printed when acquiring the lock.
Before removing a stale lock through SFTP or the hosting panel, confirm that the
owner has stopped and no production workflow or manual recovery is running.
Remove only that verified lock from this site's document root and retain any
pending transaction marker and recovery backup. Then resume the approved recovery
or completion. Locks have no automatic expiration.

Manual dispatch remains the production trigger following the decision on
25 December 2026. If the decision changes, automatic publication can be enabled by
adding a `push` trigger for `main` to `.github/workflows/deploy.yml` and allowing
its `build` and `deploy` jobs for push events as well as manual non-rollback
runs. Keep the `main` condition, the build dependency, the protected environment,
and manual dispatch with recovery inputs. A push-triggered deployment still
requires manual approval.

## Daily public integrity audit

The **Audit production integrity** workflow runs daily at 01:17 UTC and can
be dispatched manually on `main` from GitHub Actions. Its repository token has
read-only permissions, and it uses HTTPS exclusively. It has a separate
concurrency group so it cannot replace a queued production deployment.

The expected release identity is stored in GitHub Deployments under the
`production-release` environment. A new record is created from the verified
recovery plan after acquiring the exclusive operation lock, staging and verifying
the planned remote state, and before any live file changes. New records include
the recovery plan digest and the verified protected deployment ID. The audit
continues to accept the historical baseline and older full-backup release
records. A record receives a successful status only after SFTP and HTTP checks
and transaction completion.
These records do not expire with build and recovery artifacts. Keep them while
the corresponding release is active. The initial baseline is the successful
deployment `8842868888` from
[run 51781526991](https://github.com/zhunkoff/world-illustrated/actions/runs/51781526991),
whose expected manifest digest was verified against its recovery artifact.
The historical release was registered as deployment `8867124521` in the separate
`production-release-baseline` environment. To repeat the registration if necessary,
use an authenticated `gh` with deployment write access and the validated
`production-backup-1` directory from that run. Registration performs a
full public audit before writing the record and uses HTTPS only. The audit uses
the historical record until the first regular release record exists, with the
manifest checksum stored in GitHub in both cases. A rollback records the
restored manifest and its actual commit, even if it differs from the workflow's commit.

```sh
python3 scripts/production_integrity.py --repo zhunkoff/world-illustrated register-baseline --backup "$backup"
```

The audit verifies the public release manifest's structure, safe paths,
SHA-256 and source commit against the trusted record. Then it checks every
listed file with up to eight parallel HTTPS requests. Each request uses a
fresh query parameter and cache-revalidation headers to obtain current content,
and hashes the received body. The audit checks the production workflow, the
operation lock, transaction marker, release record and manifest at both ends of the scan.

The Actions job summary reports the release, checked files, downloaded bytes,
elapsed time and affected paths with HTTP status or expected and observed
checksums. `FAILED` means a stable release has integrity discrepancies or HTTP
verification errors and fails the workflow. A failed manifest request is reported
along with any already detected discrepancies. Use the approved recovery procedure
to remediate confirmed integrity failures.
`INCONCLUSIVE` is explicitly reported with a workflow warning when publication
or recovery is active, the operation lock or transaction marker is present, the release changed,
or a production deployment has no corresponding completed release record.
A failed deployment before creation of a new release record can leave the
previous release verifiable if no transaction is pending. Rerun after the
operation is verified and production is stable.
Only `VERIFIED` confirms the complete public file set. Publication and recovery
verify their affected file sets and canonical pages synchronously. A successful
release record supplies the trusted identity for the next independent full audit.

Use the following command to run the same read-only audit locally with an authenticated `gh`.

```sh
python3 scripts/production_integrity.py --repo zhunkoff/world-illustrated audit
```

The script exits with code 0 for `VERIFIED`, 1 for `FAILED` and 2 for
`INCONCLUSIVE`. The scheduled workflow records an inconclusive result as a
warning with an explicit summary.

## First public deployment verification

The first production deployment was verified on 25 December 2026 for
[#84](https://github.com/zhunkoff/world-illustrated/issues/84).

- [Deploy production run 51602741049](https://github.com/zhunkoff/world-illustrated/actions/runs/51602741049),
  attempt 1, succeeded on 24 December 2026. Its source commit was
  `e57a3ddc5c7ef06ef3bf964af517ad3b629495f0`.
  The deployed artifact was `site-e57a3ddc5c7ef06ef3bf964af517ad3b629495f0`
  (ID `17776195715`). The calculated site digest matched the deploy job's
  `65404caa83858104816e132b3c9839eedd259f76e621b2158e9c165e624c8105`.
- [The public root](https://world-illustrated.com/) returned HTTP 200 over
  HTTPS and opened the English catalog in the browser. The HTTP and `www`
  variants returned HTTP 301 to the canonical HTTPS host, preserving the
  tested guide path. An absent URL returned HTTP 404.
- [The English catalog](https://world-illustrated.com/en/),
  [the Russian catalog](https://world-illustrated.com/ru/) and all 30 localized
  guide pages were reachable. All 128 files returned HTTP 200 with appropriate
  media types and matched the deployed artifact byte for byte, including 30
  PDFs, 30 SVGs and 32 PNGs. All 125 distinct internal link and image targets
  resolved. Every downloaded PDF contained one A4 page.
- [The sitemap](https://world-illustrated.com/sitemap.xml) contained exactly
  the 32 canonical catalog and guide URLs. The corresponding HTML had
  reciprocal English and Russian language links, consistent canonical URLs,
  descriptions and Open Graph metadata with reachable preview images.
  [The robots file](https://world-illustrated.com/robots.txt) allowed crawling
  and identified the production sitemap. No retrieved response had an
  `X-Robots-Tag` blocking indexing.
- Both catalogs and the [English](https://world-illustrated.com/en/abo-rhd-blood-groups/)
  and [Russian](https://world-illustrated.com/ru/abo-rhd-blood-groups/) blood
  guides were inspected in the browser at 1440 × 900 and 390 × 844 CSS pixels.
  Both standalone SVGs opened and rendered, and both downloaded PDFs were
  rendered and visually inspected. A long Russian heading overlapped the SVG
  on the desktop guide page. A stylesheet correction was verified locally
  across both catalogs and all 30 guide pages at widths of 320, 390, 672, 673,
  768, 1024 and 1440 CSS pixels without heading or page overflow. The local
  Docker build and check also passed for `/` and `/preview`, with all 43
  tests passing in each run. Publication and live verification of that
  correction are still pending.

The decision is to keep manual production deployment with manual approval.

Google Search Console, Yandex Webmaster and Bing Webmaster Tools were selected
for monitoring. The production sitemap submission results are as follows.

- [Google Search Console](https://search.google.com/search-console?resource_id=sc-domain%3Aworld-illustrated.com)
  verified the whole domain via a TXT record in the Sprinthost DNS zone on
  25 December 2026. The submitted sitemap was processed successfully, with
  32 discovered pages. Indexing reports are still being prepared.
- [Yandex Webmaster](https://webmaster.yandex.ru/site/https:world-illustrated.com:443/indexing/sitemap/)
  verified ownership of the canonical HTTPS site via a TXT record in the
  Sprinthost DNS zone on 25 December 2026. The sitemap was added successfully
  and queued for processing. The service temporarily keeps submitted files in
  this queue even after processing, so its processed URL count is not yet
  available.
- [Bing Webmaster Tools](https://www.bing.com/webmasters/sitemaps?siteUrl=https://world-illustrated.com/)
  verified the canonical HTTPS site through a CNAME record in the Sprinthost
  DNS zone on 25 December 2026. Sitemap submission succeeded. The status was
  `Processing`, with zero reported errors or warnings and no discovered URL
  count available yet.

Keep the TXT and CNAME verification records in the domain's DNS zone to retain
the verified ownership. All three webmaster tools have accepted the production
sitemap. Completion of the first launch verification remains pending until
the stylesheet correction is published and verified on the live site.

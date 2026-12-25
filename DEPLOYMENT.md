English | [Русский](DEPLOYMENT.ru.md) | [Project overview](README.md)

# Deploy and recover the production site

Production uses the dedicated SFTP document root and pinned host key described
in [HOSTING.md](HOSTING.md). The **Deploy production** workflow reuses the CI
build and deploys its validated root-path artifact for the exact `main` commit.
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
   Ed25519 host key, backs up the files it is about to replace or remove, and
   saves `production-backup-<run attempt>` before changing the site.
3. The job uploads and verifies the new files in a temporary directory within
   the document root. It rechecks the entire planned remote state after staging
   and before changing any published file, then uses atomic SFTP overwrites for
   individual files.
   The hosting configuration and other unmanaged files are preserved. The
   release manifest records the commit and checksums of the managed files;
   obsolete managed files are removed. Before the first live file replacement,
   the workflow records the run and backup identity in an atomic transaction
   marker `.world-illustrated-pending.json`. A failure can leave a mixture of
   two releases, but another deployment is blocked until recovery completes.
4. Check the deployment result and the HTTP smoke checks for `/`, `/en/`, and
   `/ru/`. Each must return HTTP 200 with a response body matching the validated
   artifact. The transaction marker is removed only after these checks and
   verification of the full published file set.

The first release replaces the temporary `noindex` index and preserves the
host's `.htaccess` and default `index.php`. A conflicting unmanaged file, a
symlink on a managed path, a changed release manifest or missing atomic rename
support stops deployment. The SFTP client checks the canonical parent path before
uploads, renames, deletions and staging cleanup. Avoid changing the document root,
its ancestors or managed files through the hosting panel or other SFTP sessions
while a production job is running. SFTP path checks and individual file operations
are separate server requests.

## Recover a failed deployment or roll back

The pre-deployment recovery artifact contains the previous published files,
release manifest when present, the presence of directories used by either
release, and checksums of both the previous and intended states. The validated
site and recovery artifacts have a 90-day retention
period. Download and retain the relevant artifacts for longer-term recovery.

1. If publication fails or the site's smoke checks fail, find the run ID (the
   number in its Actions URL) and attempt number of the deployment to undo.
   Confirm that `production-backup-<run attempt>` exists. A failure before
   this artifact is saved cannot have changed the published files.
2. Run **Deploy production** manually on `main` with `rollback_run_id` and
   `rollback_attempt` set to those values. Approve the `production` job.
   It verifies the recovery artifact checksum, source run and attempt, and the
   completeness of its previous and intended release manifests. It restores
   the backed-up files and removes only managed files that were absent before
   deployment. It verifies the restored files and checks publicly served
   backed-up pages before removing the transaction marker. Recovery removes
   directories absent before publication only if they are empty, starting with
   their deepest children. Pre-existing directories and directories containing
   unrelated files are preserved.
3. Verify the outcome before rerunning deployment. Recovery can be repeated
   after an interrupted restoration. It refuses to overwrite a state that
   differs from both recorded versions; for a subsequent successful release,
   roll back releases in reverse order. If a transaction is pending, the workflow
   accepts only its matching recovery backup. Use the run ID and attempt reported
   in the error message. Keep the transaction marker until verified recovery.

A hard interruption may leave a temporary `.world-illustrated-stage-…`
subdirectory. Its name is logged before the directory is created. With no
deployment or recovery running, remove only the staging subdirectory identified
by the interrupted run from this site's document root
through SFTP or the hosting control panel. Keep host-managed files and backup
artifacts intact. For an older saved backup whose GitHub artifact has expired,
use `python3 scripts/deploy_site.py restore --backup <directory>` with
Paramiko installed, the dedicated key and pinned host, while production
workflows are idle.
The script requires the `SFTP_USERNAME` and `SFTP_PRIVATE_KEY` environment
variables and validates the recorded state before restoring it. Then run
`python3 scripts/deploy_site.py smoke --site <directory>/files --revision recovery --allow-missing`
and, if the checks succeed, `python3 scripts/deploy_site.py finish --backup <directory> --state before`
with the same credentials to verify the restored state and clear its transaction
marker.

Manual dispatch is the initial production trigger. After the first live
verification and an explicit decision, automatic publication can be enabled by
adding a `push` trigger for `main` to `.github/workflows/deploy.yml` and allowing
its `build` and `deploy` jobs for push events as well as manual non-rollback
runs. Keep the `main` condition, the build dependency, the protected environment,
and manual dispatch with recovery inputs. A push-triggered deployment still
requires manual approval.

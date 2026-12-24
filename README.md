English | [Русский](README.ru.md)

# The World, Illustrated

Visual guides across disciplines, with online infographics and printable PDFs in English and Russian.

The collection will cover topics such as history, sociology, literature, health, construction and home improvement, electrical engineering, energy, and cooking. Each guide will have a page to read and share online and a standalone PDF to download and print.

Each guide links to publicly accessible sources so readers can verify its key facts and figures.

See the [roadmap (in Russian)](ROADMAP.md) for proposed guides and how they move into GitHub Issues.

## Build and preview

From a clean checkout, run:

```sh
docker build --tag world-illustrated-build .
docker run --rm --user "$(id -u):$(id -g)" \
  --volume "$PWD:/work" world-illustrated-build just build check
```

GitHub Actions runs the same build and check commands in this image with the
default base path and with `BASE_PATH=/preview`. After both checks succeed, it
retains the validated root-path output as `site-<commit SHA>` in the workflow
run artifacts, with its artifact ID and a commit-bound checksum of every file.
You can also
run `just build check` directly on macOS or Linux with `just`, Python 3.11 or
later (with Pillow and html5lib), LuaLaTeX with PDF metadata support (`\DocumentMetadata`), fontspec,
Babel (English and Russian), geometry, fancyhdr, TikZ and hyperref, the DejaVu
Sans and Serif fonts, and Poppler (`pdftocairo`, `pdfinfo`).
The [Dockerfile](Dockerfile) lists the Debian packages.

The site and downloads go to `dist/`. The default base path is `/` for hosting
at [world-illustrated.com](https://world-illustrated.com/). Publish the contents
of `dist/` in the web server's document root. Opening `/` redirects to the
English catalog at `/en/`. The Russian catalog is at `/ru/`. The check command
verifies the root redirect, local links, both versions of each guide, the SVGs,
the one-page A4 PDFs, and the SEO metadata and crawl files.

See [production hosting](HOSTING.md) for the document root and deployment
configuration.

Both catalogs and all guide pages have localized descriptions, canonical URLs,
reciprocal language links (`hreflang`), and Open Graph metadata with PNG previews.
The build produces `sitemap.xml` with the localized catalog and guide URLs and
`robots.txt` with the sitemap URL. All these public URLs use the production
domain and root path, including when `BASE_PATH` is overridden for a preview.

After building with the default configuration, start a local HTTP server.

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory dist
```

Open [the local preview](http://127.0.0.1:8000/) after starting the server.

To build for a different URL path, run `BASE_PATH=/preview just build check`
and serve the contents of `dist/` at `/preview/`. For Docker, add
`--env BASE_PATH=/preview` before the image name in the `docker run` command above.

## Deploy and recover the production site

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

### Recover a failed deployment or roll back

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

## Add a guide

Use the [3-4-5 triangle](materials/right-triangle/) demonstration as a starting
point. Create `materials/<slug>/` with a lowercase, hyphenated slug and add:

- `guide.toml` with `title`, `description`, and diagram `alt` text under both
  `[en]` and `[ru]`. Add a `[[sources]]` entry for each source with a `url`
  and the link text in `en` and `ru`.
- `guide.tex` with the layout and artwork. Load `../../latex/guide-layout.tex`
  in the preamble after `geometry` and `tikz`. The build defines
  `\GuideRussian` for the Russian edition. Put any editable inputs alongside
  the TeX file and use paths relative to that directory. Both editions must
  produce a standalone one-page A4 PDF.

Follow the example's `\DocumentMetadata` and `\hypersetup` settings to record the
author and CC BY 4.0 URL in the PDF metadata. The guide page displays the
license for the guide and downloads. Put printed source citations and required
third-party notices in the `guidesources` environment at the end of the guide.
It sets the footer text to 8 pt with 11 pt line spacing.

The build adds the guide to both catalogs. Keep the sources in Git and leave
the generated files in the ignored `build/` and `dist/` directories.

## Add a section

Register a section when adding its first guide.

1. Create `sections/<id>/` using a lowercase, hyphenated identifier.
2. Add `section.toml` with a `name` under both `[en]` and `[ru]`.
3. Add `icon.tex` with the TikZ drawing commands for the icon. Draw within
   the unit square from `(0,0)` to `(1,1)`. The shared header supplies the
   8 mm drawing area, color, and stroke style. Check the icon in grayscale at its
   final size on A4. For third-party artwork, record the creator, source,
   and license alongside the icon and include any required notices.

Set `section = "<id>"` in the guide's `guide.toml` above the first language
table. The build passes the localized name and icon to the shared header,
which repeats on every PDF page and appears in the SVG preview. See the
[Moon phases guide](materials/moon-phases/) and its
[section](sections/space-astronomy/) for examples.

Both catalogs group guides by their localized section names. Guides without a
section appear under Other guides.

With no `section` field, the header shows only the publication name. If the
identifier is unknown, the build fails and reports the guide's `guide.toml`
path. `just build check` builds and checks both languages.

## License

- **Materials** — Original text, infographics, illustrations, and their editable sources and published versions are licensed under [Creative Commons Attribution 4.0 International (CC BY 4.0)](LICENSE).
- **Code** — Original website code and build scripts are licensed under the [MIT License](LICENSE-MIT).

Third-party materials are subject to the terms given in their credits.

© 2026 Sergey Zhunkov

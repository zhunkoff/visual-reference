English | [Русский](DEVELOPMENT.ru.md) | [Project overview](README.md)

# Development

Development and material authoring for [The World, Illustrated](https://world-illustrated.com/).

## Build and preview

From a clean checkout with Docker, use the reference build:

```sh
./scripts/build-image.sh
docker run --rm --platform linux/amd64 --user "$(id -u):$(id -g)" \
  --volume "$PWD:/work" world-illustrated-build just build check
```

The script builds the site image from the immutable GHCR reference in
[build-env/image.lock](build-env/image.lock). Before the build it checks the
image's recipe fingerprint against the current files in `build-env/` and
rejects an outdated image. The check uses Bash and `sha256sum` or `shasum`.
The reference platform is `linux/amd64`, with locale `C.UTF-8` and timezone
`UTC`. On ARM hosts, Docker
needs amd64 emulation. Use this same image and platform when comparing output
files byte for byte.

GitHub Actions runs the same build and check commands in this image with the
default base path and with `BASE_PATH=/preview`. After both checks succeed, it
retains the validated root-path output as `site-<commit SHA>` in the workflow
run artifacts, with its artifact ID and a commit-bound checksum of every file.
You can also
run `just build check` directly on macOS or Linux with `just`, Python 3.11 or
later (with Pillow and html5lib), LuaLaTeX with PDF metadata support (`\DocumentMetadata`), fontspec,
Babel (English and Russian), geometry, fancyhdr, TikZ and hyperref, the DejaVu
Sans and Serif fonts, and Poppler (`pdftocairo`, `pdfinfo`).
The [toolchain Dockerfile](build-env/Dockerfile) lists the Debian packages.
Native builds use the tools installed on the host and may produce different
bytes.

The site and downloads go to `dist/`. The default base path is `/` for hosting
at [world-illustrated.com](https://world-illustrated.com/). Publish the contents
of `dist/` in the web server's document root. Opening `/` redirects to the
English catalog at `/en/`. The Russian catalog is at `/ru/`. The check command
verifies the root redirect, local links, both versions of each guide, the SVGs,
the one-page A4 PDFs, and the SEO metadata and crawl files.

See [production hosting](HOSTING.md) for the document root and server
configuration and [production deployment and recovery](DEPLOYMENT.md) for the
publication procedure.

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

The current build supports one-page A4 visual reference guides in English and
Russian, with web pages, SVG previews and downloadable PDFs. For other material
formats, specify the publication outputs in the issue and extend the site and
build when necessary.

## Update the reference build environment

The editable recipe is in [build-env/](build-env/). The Debian base is pinned
by digest. [debian.sources](build-env/debian.sources) uses the `20261225T000000Z`
Debian Snapshot timestamp in UTC for `trixie`, `trixie-updates`, and
`trixie-security`. APT verifies signed archived metadata and package hashes,
including transitive dependencies. The snapshot disables metadata expiration
checks so that historical builds can be repeated. The image contains the
complete package and tool version inventories at
`/usr/local/share/world-illustrated-build-env/packages.tsv` and `tools.txt`.
The SHA-256 recipe fingerprint covers the paths and contents of recipe inputs
in `build-env/`, including executable bits and symlink targets. The generated
`image.lock` and macOS `.DS_Store` files are excluded from the build context
and fingerprint. The published image stores the fingerprint in its OCI label
`io.github.zhunkoff.world-illustrated.build-env.recipe-sha256`.

To update tools or dependencies:

1. Change the toolchain recipe, including the base digest and snapshot timestamp
   as needed. Pin the version and integrity of any dependencies added outside
   the signed Debian snapshot repositories. Build and validate a local
   candidate before publishing:

   ```sh
   recipe_label=$(./scripts/build-env-recipe.sh label)
   docker build --platform linux/amd64 --label "$recipe_label" \
     --tag world-illustrated-build-env:candidate build-env
   ./scripts/build-env-recipe.sh verify world-illustrated-build-env:candidate
   docker run --rm --platform linux/amd64 --user "$(id -u):$(id -g)" \
     --volume "$PWD:/work" world-illustrated-build-env:candidate just build check
   docker run --rm --platform linux/amd64 --user "$(id -u):$(id -g)" \
     --volume "$PWD:/work" --env BASE_PATH=/preview \
     world-illustrated-build-env:candidate just build check
   ```

2. Make the reviewed recipe available in GitHub. For the first publication,
   follow the bootstrap tag procedure below. For subsequent updates, explicitly
   dispatch **Publish build environment** on the recipe's ref. The workflow
   builds the amd64 image, checks both site variants, and publishes a unique
   version to `ghcr.io/zhunkoff/world-illustrated-build-env`. Only this workflow has
   package write permissions. Its version tag includes the recipe commit,
   run ID and attempt. The OCI source label associates the package with this
   repository.
3. For the initial publication, make the GHCR package public in its settings
   so local developers and pull-request CI can pull without credentials.
   Verify the exact digest from the workflow summary using an independent
   `docker pull --platform linux/amd64 <immutable-reference>` with no GHCR
   login. Download the run's build-environment artifact with the version tag,
   digest reference (`image.lock`), recipe label and installed package/tool versions.
4. Replace [build-env/image.lock](build-env/image.lock) with the verified
   reference from that artifact. Re-run the ordinary build and check commands
   for `/` and `/preview`. The build refuses an image whose recipe label differs
   from the current recipe. Review the recipe and digest change together before
   using the environment for releases. Keep all versions referenced by
   published releases in GHCR, including their version tags and digests.

For the first publication, the workflow temporarily accepts creation of the
exact Git tag `build-env-bootstrap-v1`. After committing and reviewing the
complete recipe and workflow, create this tag at the reviewed commit and push
it to the canonical repository. GitHub runs the workflow from the tagged commit
before it is merged into `main`. An ordinary branch push cannot publish the
environment. Tag updates and deletions do not start a publication job. If a
run fails transiently, rerun it while retaining the original tag and commit.

After the image has been published, made public and independently verified,
record the digest as described above. Remove the temporary `push` tag trigger
and its job condition, retaining `workflow_dispatch` and the repository guard
for future updates. The final change can then pass ordinary CI and be merged
into `main` with the published digest in `image.lock`.

The protected production deployment continues to call the same CI site build,
which uses the pinned image of the selected source commit. Toolchain publication
has its own explicitly triggered workflow.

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

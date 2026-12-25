English | [Русский](DEVELOPMENT.ru.md) | [Project overview](README.md)

# Development

Development and material authoring for [The World, Illustrated](https://world-illustrated.com/).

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

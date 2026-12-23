#!/usr/bin/env python3
"""Build and validate the bilingual site for The World, Illustrated."""

import argparse
from dataclasses import dataclass
import fcntl
from html import escape
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
from urllib.parse import urlsplit
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
DIST = ROOT / "dist"
CC_BY_URL = "https://creativecommons.org/licenses/by/4.0/"
LANGUAGES = {
    "en": {
        "name": "English",
        "brand": "The World, Illustrated",
        "switcher": "Language",
        "catalog": "Guides",
        "uncategorized": "Other guides",
        "pdf": "Download PDF (A4)",
        "svg": "Open SVG",
        "sources": "Sources",
        "related": "See also",
        "license_scope": "Guides, SVGs and PDFs are licensed under",
    },
    "ru": {
        "name": "Русский",
        "brand": "Мир в иллюстрациях",
        "switcher": "Язык",
        "catalog": "Справочники",
        "uncategorized": "Другие справочники",
        "pdf": "Скачать PDF (A4)",
        "svg": "Открыть SVG",
        "sources": "Источники",
        "related": "См. также",
        "license_scope": "Материалы, SVG и PDF распространяются на условиях",
    },
}
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class Section:
    slug: str
    names: dict[str, str]
    icon: Path


@dataclass(frozen=True)
class Guide:
    directory: Path
    text: dict[str, dict[str, str]]
    sources: list[dict[str, str]]
    section: Section | None = None
    related: str | None = None
    landscape: bool = False

    @property
    def slug(self) -> str:
        return self.directory.name

    def route(self, language: str) -> str:
        return f"{language}/{self.slug}/"

    def filename(self, language: str, extension: str) -> str:
        return f"{self.slug}.{language}.{extension}"


def require_text(fields, key: str, path: Path) -> str:
    value = fields.get(key) if isinstance(fields, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: missing or empty {key}")
    return value


def read_sections() -> dict[str, Section]:
    sections = {}
    for path in sorted((ROOT / "sections").glob("*/section.toml")):
        slug = path.parent.name
        if not SLUG.fullmatch(slug):
            raise ValueError(f"{path}: use a lowercase hyphenated directory name")
        icon = path.with_name("icon.tex")
        if not icon.is_file():
            raise ValueError(f"{path}: icon.tex is missing")

        with path.open("rb") as metadata:
            data = tomllib.load(metadata)

        names = {
            language: require_text(data.get(language), "name", path).strip()
            for language in LANGUAGES
        }
        sections[slug] = Section(slug, names, icon)
    return sections


def read_guides() -> list[Guide]:
    sections = read_sections()
    guides = []
    for path in sorted((ROOT / "materials").glob("*/guide.toml")):
        if not SLUG.fullmatch(path.parent.name):
            raise ValueError(f"{path}: use a lowercase hyphenated directory name")
        if not (path.parent / "guide.tex").is_file():
            raise ValueError(f"{path}: guide.tex is missing")

        with path.open("rb") as metadata:
            data = tomllib.load(metadata)

        section = None
        if "section" in data:
            slug = require_text(data, "section", path)
            section = sections.get(slug)
            if section is None:
                raise ValueError(f"{path}: unknown section {slug!r}")

        translations = {}
        for language in LANGUAGES:
            fields = data.get(language)
            translations[language] = {
                key: require_text(fields, key, path) for key in ("title", "description", "alt")
            }

        sources = data.get("sources")
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"{path}: add at least one [[sources]] entry")
        for source in sources:
            url = urlsplit(require_text(source, "url", path))
            if url.scheme not in {"https", "http"} or not url.netloc:
                raise ValueError(f"{path}: source URL must be an absolute HTTP(S) URL")
            for language in LANGUAGES:
                require_text(source, language, path)

        related = require_text(data, "related", path) if "related" in data else None
        landscape = data.get("landscape", False)
        if not isinstance(landscape, bool):
            raise ValueError(f"{path}: landscape must be a boolean")
        guides.append(Guide(path.parent, translations, sources, section, related, landscape))

    if not guides:
        raise ValueError("No guides found under materials/*/guide.toml")
    slugs = {guide.slug for guide in guides}
    for guide in guides:
        if guide.related is not None and (guide.related == guide.slug or guide.related not in slugs):
            raise ValueError(f"{guide.directory / 'guide.toml'}: invalid related guide {guide.related!r}")
    return guides


def page(
    title: str, body: str, language: str, base: str, guide: Guide | None = None,
    *, redirect: str | None = None,
) -> str:
    labels = LANGUAGES[language]
    brand = escape(labels["brand"])
    other = "ru" if language == "en" else "en"
    other_path = guide.route(other) if guide else f"{other}/"
    refresh = f'  <meta http-equiv="refresh" content="0; url={redirect}">\n' if redirect else ""
    return f"""<!doctype html>
<html lang="{language}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}  <title>{escape(title)} · {brand}</title>
  <link rel="stylesheet" href="{base}/assets/site.css">
</head>
<body>
  <header class="site-header frame">
    <a class="brand" href="{base}/{language}/">{brand}</a>
    <nav aria-label="{labels["switcher"]}">
      <a href="{base}/{other_path}" lang="{other}" hreflang="{other}">{LANGUAGES[other]["name"]}</a>
    </nav>
  </header>
  <main class="frame">
{body}
  </main>
  <footer class="site-footer frame">
    Sergey Zhunkov · {labels["license_scope"]} <a rel="license" href="{CC_BY_URL}">CC BY 4.0</a>.
  </footer>
</body>
</html>
"""


def catalog_page(guides: list[Guide], language: str, base: str) -> str:
    labels = LANGUAGES[language]
    title = labels["catalog"]
    groups: dict[str, tuple[str, list[str]]] = {}
    for guide in guides:
        section = guide.section
        slug = f"section-{section.slug}" if section else "uncategorized"
        name = section.names[language] if section else labels["uncategorized"]
        _, cards = groups.setdefault(slug, (name, []))
        copy = guide.text[language]
        route = f"{base}/{guide.route(language)}"
        svg = guide.filename(language, "svg")
        cards.append(f"""      <li class="guide-card">
        <img src="{route}{svg}" alt="" loading="lazy">
        <div>
          <h3><a href="{route}">{escape(copy["title"])}</a></h3>
          <p>{escape(copy["description"])}</p>
        </div>
      </li>""")
    listings = []
    for slug, (name, cards) in sorted(
        groups.items(), key=lambda item: (item[0] == "uncategorized", item[1][0].casefold(), item[0])
    ):
        listing = "\n".join(cards)
        listings.append(f"""    <section class="catalog-section" aria-labelledby="{slug}">
      <h2 id="{slug}">{escape(name)}</h2>
      <ul class="guide-list">
{listing}
      </ul>
    </section>""")
    catalog = "\n".join(listings)
    body = f"""    <h1>{title}</h1>
{catalog}"""
    return page(title, body, language, base)


def guide_page(guide: Guide, language: str, base: str, related: Guide | None = None) -> str:
    labels = LANGUAGES[language]
    copy = guide.text[language]
    route = f"{base}/{guide.route(language)}"
    svg = route + guide.filename(language, "svg")
    pdf = route + guide.filename(language, "pdf")
    sources = "\n".join(
        f'          <li><a href="{escape(source["url"])}">{escape(source[language])}</a></li>'
        for source in guide.sources
    )
    related_html = ""
    if related is not None:
        related_title = escape(related.text[language]["title"])
        related_html = (
            f'\n        <p>{labels["related"]} '
            f'<a href="{base}/{related.route(language)}">{related_title}</a>.</p>'
        )
    guide_class = "guide guide-landscape" if guide.landscape else "guide"
    body = f"""    <article class="{guide_class}">
      <div class="guide-intro">
        <a class="back" href="{base}/{language}/">{labels["catalog"]}</a>
        <h1>{escape(copy["title"])}</h1>
        <p>{escape(copy["description"])}</p>
        <div class="actions">
          <a class="download" href="{pdf}" download>{labels["pdf"]}</a>
          <a href="{svg}">{labels["svg"]}</a>
        </div>
      </div>
      <figure class="guide-preview">
        <img src="{svg}" alt="{escape(copy["alt"])}">
      </figure>
      <div class="guide-details">
        <h2>{labels["sources"]}</h2>
        <ul class="sources">
{sources}
        </ul>{related_html}
      </div>
    </article>"""
    return page(copy["title"], body, language, base, guide)


def command(args: list[str], **kwargs) -> str:
    result = subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", **kwargs,
    )
    if result.returncode:
        raise ValueError(f"{args[0]} failed\n{result.stdout[-4000:].strip()}")
    return result.stdout


def tex_text(text: str) -> str:
    return " ".join(text.splitlines()).translate(str.maketrans({
        "\\": r"\textbackslash{}",
        "{": r"\{",
        "}": r"\}",
        "#": r"\#",
        "$": r"\$",
        "%": r"\%",
        "&": r"\&",
        "_": r"\_",
        "^": r"\textasciicircum{}",
        "~": r"\textasciitilde{}",
    }))


def build_artwork(guide: Guide, language: str, work: Path, destination: Path, env) -> None:
    print(f"Building {guide.slug} ({language})", flush=True)
    output = work / "tex" / guide.slug / language
    output.mkdir(parents=True)
    setup = []
    if language == "ru":
        setup.append(r"\def\GuideRussian{1}")
    if guide.section is not None:
        name = tex_text(guide.section.names[language])
        icon = os.path.relpath(guide.section.icon, guide.directory)
        setup.append(rf"\def\GuideSectionName{{{name}}}")
        setup.append(rf"\def\GuideSectionIcon{{{icon}}}")
    source = output / "source.tex"
    source.write_text("\n".join([*setup, r"\input{guide.tex}", ""]), encoding="utf-8")
    command(
        ["lualatex", "-halt-on-error", "-interaction=nonstopmode", "-no-shell-escape",
         "-jobname=guide", f"-output-directory={output}", str(source)],
        cwd=guide.directory, env=env,
    )
    pdf = destination / guide.filename(language, "pdf")
    shutil.copyfile(output / "guide.pdf", pdf)
    command(["pdftocairo", "-svg", str(pdf), str(destination / guide.filename(language, "svg"))])


def build(guides: list[Guide], base: str) -> None:
    cache = BUILD / "texmf-cache"
    cache.mkdir(exist_ok=True)
    env = os.environ | {"TEXMFVAR": str(cache), "TEXMFCACHE": str(cache)}
    by_slug = {guide.slug: guide for guide in guides}

    with tempfile.TemporaryDirectory(prefix="site-", dir=BUILD) as directory:
        work = Path(directory)
        site = work / "dist"
        (site / "assets").mkdir(parents=True)
        shutil.copyfile(ROOT / "site" / "site.css", site / "assets" / "site.css")

        for language in LANGUAGES:
            catalog = site / language / "index.html"
            catalog.parent.mkdir()
            catalog.write_text(catalog_page(guides, language, base), encoding="utf-8")
            for guide in guides:
                destination = site / guide.route(language)
                destination.mkdir()
                build_artwork(guide, language, work, destination, env)
                related = by_slug[guide.related] if guide.related is not None else None
                html = guide_page(guide, language, base, related)
                (destination / "index.html").write_text(html, encoding="utf-8")
        english_catalog = f"{base}/en/"
        root = page(
            LANGUAGES["en"]["catalog"],
            f'    <p><a href="{english_catalog}">Continue to the English catalog</a></p>',
            "en", base, redirect=english_catalog,
        )
        (site / "index.html").write_text(root, encoding="utf-8")
        validate(site, guides, base)

        # Keep the previous output available if generating or replacing the site fails.
        previous = work / "previous"
        if DIST.is_symlink() or (DIST.exists() and not DIST.is_dir()):
            raise ValueError("dist must be a directory")
        if DIST.exists():
            DIST.rename(previous)
        try:
            site.rename(DIST)
        except BaseException:
            if previous.exists():
                previous.rename(DIST)
            raise


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.language = None
        self.hrefs = set()
        self.images = set()
        self.refreshes = []
        self.language_switches = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "html":
            self.language = attributes.get("lang")
        if tag == "meta" and (attributes.get("http-equiv") or "").lower() == "refresh":
            self.refreshes.append(attributes.get("content"))
        if tag == "a" and "hreflang" in attributes:
            self.language_switches.append((attributes.get("hreflang"), attributes.get("href")))
        if href := attributes.get("href"):
            self.hrefs.add(href)
        if src := attributes.get("src"):
            self.images.add(src)


def check_page(
    site: Path, relative_path: str, language: str, base: str, hrefs: set[str], images: set[str],
    *, language_switch_href: str, redirect: str | None = None,
) -> None:
    path = site / relative_path
    links = PageLinks()
    links.feed(path.read_text(encoding="utf-8"))
    if links.language != language:
        raise ValueError(f"{path}: expected lang={language}")
    expected_refreshes = [f"0; url={redirect}"] if redirect else []
    if links.refreshes != expected_refreshes:
        raise ValueError(f"{path}: invalid meta refresh, expected {expected_refreshes}")
    other = "ru" if language == "en" else "en"
    if links.language_switches != [(other, language_switch_href)]:
        raise ValueError(f"{path}: expected language switch hreflang={other} to {language_switch_href}")
    required = hrefs | {f"{base}/assets/site.css"}
    missing = (required - links.hrefs) | (images - links.images)
    if missing:
        raise ValueError(f"{path}: missing links {', '.join(sorted(missing))}")

    prefix = f"{base}/"
    for link in sorted(links.hrefs | links.images):
        url = urlsplit(link)
        if url.scheme in {"http", "https"} and url.netloc:
            continue
        if url.scheme or url.netloc or not url.path.startswith(prefix):
            raise ValueError(f"{path}: link outside the site base path: {link}")
        target = site / url.path.removeprefix(prefix)
        if url.path.endswith("/"):
            target /= "index.html"
        if not target.resolve().is_relative_to(site) or not target.is_file():
            raise ValueError(f"{path}: broken link: {link}")


def check_artwork(pdf: Path, svg: Path) -> None:
    info = command(["pdfinfo", str(pdf)], env=os.environ | {"LC_ALL": "C"})
    size = re.search(r"^Page size:\s*([\d.]+) x ([\d.]+) pts", info, re.MULTILINE)
    short, long = sorted(map(float, size.groups())) if size else (0, 0)
    a4 = abs(short - 595.28) < 0.5 and abs(long - 841.89) < 0.5
    if not a4 or not re.search(r"^Pages:\s*1\s*$", info, re.MULTILINE):
        raise ValueError(f"{pdf}: expected a single A4 page")
    image = ElementTree.parse(svg).getroot()
    if image.tag != "{http://www.w3.org/2000/svg}svg" or not len(image):
        raise ValueError(f"{svg}: expected a nonempty SVG")


def validate(site: Path, guides: list[Guide], base: str) -> None:
    if (site / ".nojekyll").exists():
        raise ValueError(f"{site}: unexpected .nojekyll")
    english_catalog = f"{base}/en/"
    check_page(
        site, "index.html", "en", base,
        {english_catalog, f"{base}/ru/"}, set(),
        language_switch_href=f"{base}/ru/", redirect=english_catalog,
    )
    for language in LANGUAGES:
        other = "ru" if language == "en" else "en"
        catalog_links = {f"{base}/{language}/", f"{base}/{other}/"}
        catalog_previews = set()
        for guide in guides:
            route = guide.route(language)
            pdf = route + guide.filename(language, "pdf")
            svg = route + guide.filename(language, "svg")
            catalog_links.add(f"{base}/{route}")
            catalog_previews.add(f"{base}/{svg}")
            guide_links = {
                f"{base}/{language}/", f"{base}/{guide.route(other)}", f"{base}/{pdf}", f"{base}/{svg}",
            }
            if guide.related is not None:
                guide_links.add(f"{base}/{language}/{guide.related}/")
            check_page(
                site, f"{route}index.html", language, base,
                guide_links,
                {f"{base}/{svg}"},
                language_switch_href=f"{base}/{guide.route(other)}",
            )
            check_artwork(site / pdf, site / svg)
        check_page(
            site, f"{language}/index.html", language, base,
            catalog_links, catalog_previews,
            language_switch_href=f"{base}/{other}/",
        )


def check(guides: list[Guide], base: str) -> None:
    validate(DIST, guides, base)
    print(f"Checked {len(guides)} guide(s) in both languages under {base}/")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "check"))
    args = parser.parse_args()
    base = os.environ.get("BASE_PATH", "/")
    if not re.fullmatch(r"(?:/[A-Za-z0-9][A-Za-z0-9._~-]*)*/?", base):
        parser.error("BASE_PATH must be an absolute URL path, such as / or /preview")
    action = build if args.command == "build" else check
    try:
        BUILD.mkdir(exist_ok=True)
        with (BUILD / "site.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            action(read_guides(), base.rstrip("/"))
    except (OSError, ValueError, ElementTree.ParseError) as error:
        parser.exit(1, f"{args.command}: {error}\n")


if __name__ == "__main__":
    main()

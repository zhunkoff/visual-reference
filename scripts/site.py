#!/usr/bin/env python3
"""Build and validate the bilingual site for The World, Illustrated."""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
import fcntl
from hashlib import sha256
from html import escape
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
from urllib.parse import urlsplit
from uuid import RFC_4122, UUID, uuid5
from xml.etree import ElementTree

import html5lib
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
DIST = ROOT / "dist"
PUBLIC_SITE_URL = "https://world-illustrated.com/"
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
CC_BY_URL = "https://creativecommons.org/licenses/by/4.0/"
# An invariant compiler clock, independent of the checkout and publication dates.
SOURCE_DATE_EPOCH = "946684800"
LANGUAGES = {
    "en": {
        "name": "English",
        "brand": "The World, Illustrated",
        "switcher": "Language",
        "catalog": "Guides",
        "catalog_description": "Explore illustrated guides across disciplines, with online infographics and printable A4 PDFs in English.",
        "catalog_preview_alt": "Examples of illustrated guides from The World, Illustrated",
        "og_locale": "en_US",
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
        "catalog_description": "Визуальные справочники по разным областям знаний: инфографика для просмотра онлайн и PDF формата A4 для печати на русском языке.",
        "catalog_preview_alt": "Примеры справочников проекта «Мир в иллюстрациях»",
        "og_locale": "ru_RU",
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
    document_ids: dict[str, UUID]
    section: Section | None = None
    related: str | None = None
    landscape: bool = False
    publication_date: date | None = None
    update_date: date | None = None

    @property
    def slug(self) -> str:
        return self.directory.name

    def route(self, language: str) -> str:
        return f"{language}/{self.slug}/"

    def filename(self, language: str, extension: str) -> str:
        return f"{self.slug}.{language}.{extension}"


def public_url(route: str) -> str:
    return PUBLIC_SITE_URL + route


def page_route(language: str, guide: Guide | None = None) -> str:
    return guide.route(language) if guide else f"{language}/"


def preview_route(language: str, guide: Guide | None = None) -> str:
    if guide is None:
        return f"{language}/catalog.png"
    return guide.route(language) + guide.filename(language, "png")


@dataclass(frozen=True)
class PageMetadata:
    title: str
    description: str
    canonical: str
    alternates: dict[str, str]
    open_graph: dict[str, str]


def page_metadata(language: str, guide: Guide | None = None) -> PageMetadata:
    labels = LANGUAGES[language]
    copy = guide.text[language] if guide else {
        "title": labels["catalog"],
        "description": labels["catalog_description"],
        "alt": labels["catalog_preview_alt"],
    }
    title = f'{copy["title"]} · {labels["brand"]}'
    alternates = {lang: public_url(page_route(lang, guide)) for lang in LANGUAGES}
    canonical = alternates[language]
    other = "ru" if language == "en" else "en"
    open_graph = {
        "og:title": title,
        "og:type": "article" if guide else "website",
        "og:description": copy["description"],
        "og:url": canonical,
        "og:site_name": labels["brand"],
        "og:locale": labels["og_locale"],
        "og:locale:alternate": LANGUAGES[other]["og_locale"],
        "og:image": public_url(preview_route(language, guide)),
        "og:image:type": "image/png",
        "og:image:alt": copy["alt"],
    }
    return PageMetadata(title, copy["description"], canonical, alternates, open_graph)


def seo_head(metadata: PageMetadata, *, redirect: bool = False) -> str:
    tags = [f'  <link rel="canonical" href="{escape(metadata.canonical)}">']
    if not redirect:
        tags.append(f'  <meta name="description" content="{escape(metadata.description)}">')
        tags.extend(
            f'  <link rel="alternate" hreflang="{language}" href="{escape(url)}">'
            for language, url in metadata.alternates.items()
        )
        tags.extend(
            f'  <meta property="{key}" content="{escape(value)}">'
            for key, value in metadata.open_graph.items()
        )
    return "\n".join(tags)


def require_text(fields, key: str, path: Path) -> str:
    value = fields.get(key) if isinstance(fields, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: missing or empty {key}")
    return value


def optional_date(fields: dict, key: str, path: Path) -> date | None:
    if key not in fields:
        return None
    value = fields[key]
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(f"{path}: {key} must be a valid YYYY-MM-DD date")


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
    document_owners: dict[UUID, str] = {}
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
        document_ids = {}
        for language in LANGUAGES:
            fields = data.get(language)
            translations[language] = {
                key: require_text(fields, key, path) for key in ("title", "description", "alt")
            }
            value = require_text(fields, "pdf_document_id", path)
            owner = f"{path} [{language}]"
            try:
                document = UUID(value)
            except ValueError as error:
                raise ValueError(f"{owner}: pdf_document_id must be a UUID") from error
            if document.variant != RFC_4122 or str(document) != value:
                raise ValueError(f"{owner}: pdf_document_id must be a canonical UUID")
            if document in document_owners:
                raise ValueError(f"{owner}: duplicate pdf_document_id already used by {document_owners[document]}")
            document_owners[document] = owner
            document_ids[language] = document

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
        publication_date = optional_date(data, "publication_date", path)
        update_date = optional_date(data, "update_date", path)
        if publication_date and update_date and update_date < publication_date:
            raise ValueError(f"{path}: update_date must be on or after publication_date")
        guides.append(Guide(path.parent, translations, sources, document_ids, section, related,
                            landscape, publication_date, update_date))

    if not guides:
        raise ValueError("No guides found under materials/*/guide.toml")
    slugs = {guide.slug for guide in guides}
    for guide in guides:
        if guide.related is not None and (guide.related == guide.slug or guide.related not in slugs):
            raise ValueError(f"{guide.directory / 'guide.toml'}: invalid related guide {guide.related!r}")
    return guides


def page(
    body: str, language: str, base: str, guide: Guide | None = None,
    *, redirect: str | None = None,
) -> str:
    labels = LANGUAGES[language]
    brand = escape(labels["brand"])
    other = "ru" if language == "en" else "en"
    other_path = page_route(other, guide)
    metadata = page_metadata(language, guide)
    refresh = f'  <meta http-equiv="refresh" content="0; url={redirect}">\n' if redirect else ""
    return f"""<!doctype html>
<html lang="{language}" prefix="og: https://ogp.me/ns#">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}  <title>{escape(metadata.title)}</title>
{seo_head(metadata, redirect=redirect is not None)}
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
    return page(body, language, base)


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
    return page(body, language, base, guide)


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


def render_png(pdf: Path, png: Path) -> None:
    command(["pdftocairo", "-png", "-singlefile", "-scale-to", "1200", str(pdf), str(png.with_suffix(""))])


def document_id(guide: Guide, language: str) -> UUID:
    return guide.document_ids[language]


def pdf_date(value: date | None) -> str | None:
    return "D:" + value.isoformat().replace("-", "") if value else None


def compile_guide(
    guide: Guide, setup: list[str], output: Path, env, document: UUID, instance: UUID,
) -> Path:
    output.mkdir(parents=True)
    metadata = [f"pdfdocumentid={{uuid:{document}}}", f"pdfinstanceid={{uuid:{instance}}}"]
    publication = pdf_date(guide.publication_date)
    updated = pdf_date(guide.update_date)
    if publication:
        metadata.extend([f"pdfcreationdate={{{publication}}}", f"pdfdate={{{publication}}}"])
    if updated:
        metadata.extend([f"pdfmoddate={{{updated}}}", f"pdfmetadate={{{updated}}}"])
    source = output / "source.tex"
    source.write_text("\n".join([
        *setup,
        rf"\pdfvariable trailerid {{[<{document.hex}> <{instance.hex}>]}}",
        r"\AddToHook{package/hyperref/after}{",
        r"  \input{../../latex/guide-pdf-metadata.tex}",
        rf"  \hypersetup{{{','.join(metadata)}}}",
        r"}",
        r"\input{guide.tex}", "",
    ]), encoding="utf-8")
    command(
        ["lualatex", "-halt-on-error", "-interaction=nonstopmode", "-no-shell-escape",
         "-jobname=guide", f"-output-directory={output}", str(source)],
        cwd=guide.directory, env=env,
    )
    return output / "guide.pdf"


def build_artwork(guide: Guide, language: str, work: Path, destination: Path, env) -> None:
    print(f"Building {guide.slug} ({language})", flush=True)
    output = work / "tex" / guide.slug / language
    setup = []
    if language == "ru":
        setup.append(r"\def\GuideRussian{1}")
    if guide.section is not None:
        name = tex_text(guide.section.names[language])
        icon = os.path.relpath(guide.section.icon, guide.directory)
        setup.append(rf"\def\GuideSectionName{{{name}}}")
        setup.append(rf"\def\GuideSectionIcon{{{icon}}}")
    document = document_id(guide, language)
    # Hash an independently compiled PDF with provisional identifiers. This
    # covers exactly the rendered document, including its transitive inputs
    # and metadata, without hashing unrelated repository files or paths.
    provisional = compile_guide(guide, setup, output / "provisional", env, document, document)
    instance = uuid5(document, sha256(provisional.read_bytes()).hexdigest())
    compiled = compile_guide(guide, setup, output / "final", env, document, instance)
    pdf = destination / guide.filename(language, "pdf")
    shutil.copyfile(compiled, pdf)
    command(["pdftocairo", "-svg", str(pdf), str(destination / guide.filename(language, "svg"))])
    render_png(pdf, destination / guide.filename(language, "png"))


def catalog_preview_guides(guides: list[Guide]) -> list[Guide]:
    return guides[:3]


def build_catalog_preview(guides: list[Guide], language: str, work: Path, destination: Path, env) -> None:
    labels = LANGUAGES[language]
    output = work / "catalog-preview" / language
    output.mkdir(parents=True)
    samples = r"\hspace{3mm}".join(
        rf"\includegraphics[width=32mm,height=37mm,keepaspectratio]{{{guide.slug}/{guide.filename(language, 'pdf')}}}"
        for guide in catalog_preview_guides(guides)
    )
    source = output / "source.tex"
    layout = (ROOT / "site" / "catalog-preview.tex").read_text(encoding="utf-8")
    source.write_text(
        f'\\newcommand{{\\CatalogBrand}}{{{tex_text(labels["brand"])}}}\n'
        f'\\newcommand{{\\CatalogTitle}}{{{tex_text(labels["catalog"])}}}\n'
        f"\\newcommand{{\\CatalogSamples}}{{{samples}}}\n" + layout,
        encoding="utf-8",
    )
    command(
        ["lualatex", "-halt-on-error", "-interaction=nonstopmode", "-no-shell-escape",
         "-jobname=preview", f"-output-directory={output}", str(source)],
        cwd=destination, env=env,
    )
    render_png(output / "preview.pdf", destination / "catalog.png")


def published_routes(guides: list[Guide]) -> list[str]:
    return [page_route(language, guide) for language in LANGUAGES for guide in [None, *guides]]


def robots_txt() -> str:
    return f"User-agent: *\nDisallow:\n\nSitemap: {public_url('sitemap.xml')}\n"


def write_crawl_files(site: Path, guides: list[Guide]) -> None:
    sitemap = ElementTree.Element("urlset", xmlns=SITEMAP_NS)
    for route in published_routes(guides):
        entry = ElementTree.SubElement(sitemap, "url")
        ElementTree.SubElement(entry, "loc").text = public_url(route)
    ElementTree.indent(sitemap, space="  ")
    ElementTree.ElementTree(sitemap).write(site / "sitemap.xml", encoding="utf-8", xml_declaration=True)
    (site / "robots.txt").write_text(robots_txt(), encoding="utf-8")


def build(guides: list[Guide], base: str) -> None:
    cache = BUILD / "texmf-cache"
    cache.mkdir(exist_ok=True)
    env = os.environ | {
        "TEXMFVAR": str(cache), "TEXMFCACHE": str(cache),
        "SOURCE_DATE_EPOCH": SOURCE_DATE_EPOCH, "FORCE_SOURCE_DATE": "1", "TZ": "UTC",
    }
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
            build_catalog_preview(guides, language, work, catalog.parent, env)
        english_catalog = f"{base}/en/"
        root = page(
            f'    <p><a href="{english_catalog}">Continue to the English catalog</a></p>',
            "en", base, redirect=english_catalog,
        )
        (site / "index.html").write_text(root, encoding="utf-8")
        write_crawl_files(site, guides)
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


def active_elements(element):
    # Template contents are inert; scripting-enabled parsing treats noscript as text.
    if element.tag in {"template", "noscript"}:
        return
    yield element
    for child in element:
        yield from active_elements(child)


class PageLinks:
    def __init__(self, html: str, path: Path):
        parser = html5lib.HTMLParser(strict=True, namespaceHTMLElements=False)
        try:
            document = parser.parse(html, scripting=True)
        except html5lib.html5parser.ParseError as error:
            raise ValueError(f"{path}: invalid HTML: {error}") from error

        self.language = document.get("lang")
        self.hrefs = set()
        self.images = set()
        self.refreshes = []
        self.language_switches = []
        self.descriptions = []
        self.canonicals = []
        self.alternates = []
        self.open_graph = []
        self.robots = []

        # Only metadata in the parsed document head can describe the page.
        head = document.find("head")
        self.titles = ["".join(title.itertext()) for title in head.findall("title")]
        for element in head:
            if element.tag == "meta":
                name = (element.get("name") or "").lower()
                content = element.get("content")
                property_name = element.get("property") or ""
                if name == "description":
                    self.descriptions.append(content)
                if property_name.startswith("og:"):
                    self.open_graph.append((property_name, content))
            if element.tag == "link":
                rel = (element.get("rel") or "").lower().split()
                if "canonical" in rel:
                    self.canonicals.append(element.get("href"))
                if "alternate" in rel and "hreflang" in element.attrib:
                    self.alternates.append((element.get("hreflang"), element.get("href")))

        for element in active_elements(document):
            if element.tag == "meta":
                if (element.get("http-equiv") or "").lower() == "refresh":
                    self.refreshes.append(element.get("content"))
                # Search engines may honor robots directives outside the head.
                if (element.get("name") or "").strip().lower() in {"robots", "googlebot", "bingbot"}:
                    self.robots.append(element.get("content") or "")
            if element.tag == "a" and "hreflang" in element.attrib:
                self.language_switches.append((element.get("hreflang"), element.get("href")))
            if href := element.get("href"):
                self.hrefs.add(href)
            if src := element.get("src"):
                self.images.add(src)


def check_indexability(path: Path, directives: list[str]) -> None:
    now = datetime.now(timezone.utc)
    for content in directives:
        if {"noindex", "none"} & set(re.split(r"[,\s]+", content.lower())):
            raise ValueError(f"{path}: a canonical page must be indexable")
        for match in re.finditer(r"(?:^|[,\s])unavailable_after\s*:\s*", content, flags=re.IGNORECASE):
            # A date can contain a comma (e.g. an RFC 822 weekday); split only
            # at the comma preceding another robots directive.
            date = re.split(
                r",\s*(?=[a-z][a-z0-9_-]*(?:\s*[:,]|\s*$))", content[match.end():],
                maxsplit=1, flags=re.IGNORECASE,
            )[0].strip()
            try:
                expires = datetime.fromisoformat(date)
            except ValueError:
                try:
                    expires = parsedate_to_datetime(date)
                except (ValueError, TypeError, OverflowError) as error:
                    raise ValueError(f"{path}: invalid or unsupported unavailable_after date {date!r}") from error
            if expires.tzinfo is None:
                # Interpret dates without an explicit time zone in UTC.
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= now:
                raise ValueError(f"{path}: a canonical page must be indexable (unavailable_after expired: {date})")


def check_png(path: Path) -> None:
    try:
        with Image.open(path, formats=["PNG"]) as image:
            width, height = image.size
            if not (0 < width <= 1200 and 0 < height <= 1200):
                raise ValueError(f"{path}: invalid PNG preview dimensions {width}x{height}")
            image.load()
        # Decode the pixel data and separately verify the PNG chunk structure.
        with Image.open(path, formats=["PNG"]) as image:
            image.verify()
        with path.open("rb") as file:
            file.seek(-12, os.SEEK_END)
            if file.read() != b"\x00\x00\x00\x00IEND\xaeB`\x82":
                raise ValueError(f"{path}: incomplete PNG preview")
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError(f"{path}: invalid PNG preview: {error}") from error


def check_seo(
    site: Path, path: Path, links: PageLinks, language: str, guide: Guide | None, *, redirect: bool,
) -> None:
    labels = LANGUAGES[language]
    title = guide.text[language]["title"] if guide else labels["catalog"]
    title = f'{title} · {labels["brand"]}'
    if links.titles != [title]:
        raise ValueError(f"{path}: expected localized document title {title!r}")

    # Derive the canonical and the language pair from the output path itself.
    route = f"{language}/" if redirect else path.parent.relative_to(site).as_posix() + "/"
    if not route.startswith(f"{language}/"):
        raise ValueError(f"{path}: expected a route under /{language}/")
    canonical = PUBLIC_SITE_URL + route
    if links.canonicals != [canonical]:
        raise ValueError(f"{path}: expected canonical URL {canonical}")
    if redirect:
        if links.descriptions or links.alternates or links.open_graph:
            raise ValueError(f"{path}: unexpected SEO metadata on redirect page")
        return

    description = guide.text[language]["description"] if guide else labels["catalog_description"]
    if links.descriptions != [description]:
        raise ValueError(f"{path}: invalid localized meta description")
    suffix = route.split("/", 1)[1]
    alternates = [(lang, f"{PUBLIC_SITE_URL}{lang}/{suffix}") for lang in LANGUAGES]
    if Counter(links.alternates) != Counter(alternates):
        raise ValueError(f"{path}: invalid alternate language URLs")
    other = "ru" if language == "en" else "en"
    preview = guide.filename(language, "png") if guide else "catalog.png"
    open_graph = {
        "og:title": title,
        "og:type": "article" if guide else "website",
        "og:description": description,
        "og:url": canonical,
        "og:site_name": labels["brand"],
        "og:locale": labels["og_locale"],
        "og:locale:alternate": LANGUAGES[other]["og_locale"],
        "og:image": canonical + preview,
        "og:image:type": "image/png",
        "og:image:alt": guide.text[language]["alt"] if guide else labels["catalog_preview_alt"],
    }
    if Counter(links.open_graph) != Counter(open_graph.items()):
        raise ValueError(f"{path}: invalid localized Open Graph metadata")
    check_indexability(path, links.robots)
    image = path.parent / preview
    if not image.resolve().is_relative_to(site.resolve()) or not image.is_file():
        raise ValueError(f"{path}: Open Graph image must be a file inside the generated site: {image}")
    check_png(image)


def check_page(
    site: Path, relative_path: str, language: str, base: str, hrefs: set[str], images: set[str],
    *, language_switch_href: str, guide: Guide | None = None, redirect: str | None = None,
) -> PageLinks:
    path = site / relative_path
    links = PageLinks(path.read_text(encoding="utf-8"), path)
    if links.language != language:
        raise ValueError(f"{path}: expected lang={language}")
    expected_refreshes = [f"0; url={redirect}"] if redirect else []
    if links.refreshes != expected_refreshes:
        raise ValueError(f"{path}: invalid meta refresh, expected {expected_refreshes}")
    check_seo(site, path, links, language, guide, redirect=redirect is not None)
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
    return links


def pdf_trailer_ids(pdf: Path) -> tuple[UUID, UUID]:
    data = pdf.read_bytes()
    start = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", data)
    trailer = data[int(start[1]):].split(b"stream", 1)[0] if start else b""
    ids = re.search(rb"/ID\s*\[\s*<([0-9a-fA-F]{32})>\s*<([0-9a-fA-F]{32})>\s*\]", trailer)
    if not ids:
        raise ValueError(f"{pdf}: missing PDF trailer IDs")
    return UUID(ids[1].decode()), UUID(ids[2].decode())


def pdf_fields(pdf: Path) -> tuple[str | None, str | None, str | None]:
    """Read the actual Catalog language and raw Info dates with LuaTeX's PDF parser."""
    try:
        output = command(["texlua", str(ROOT / "scripts" / "pdf-fields.lua"), str(pdf)])
        language, created, modified = output.splitlines()
        values = []
        for field in (language, created, modified):
            if field == "-":
                values.append(None)
            else:
                value = bytes.fromhex(field)
                encoding = "utf-16" if value.startswith((b"\xfe\xff", b"\xff\xfe")) else "ascii"
                values.append(value.decode(encoding))
        return values[0], values[1], values[2]
    except ValueError as error:
        raise ValueError(f"{pdf}: invalid PDF Catalog or Info fields ({error})") from error


def check_pdf_dates(pdf: Path, guide: Guide, created: str | None, modified: str | None,
                    metadata: ElementTree.Element, namespaces: dict[str, str]) -> None:
    if (created, modified) != (pdf_date(guide.publication_date), pdf_date(guide.update_date)):
        raise ValueError(f"{pdf}: PDF Info dates must match declared material dates")
    publication = guide.publication_date.isoformat() if guide.publication_date else None
    updated = guide.update_date.isoformat() if guide.update_date else None
    for name, expected in (("CreateDate", publication), ("ModifyDate", updated), ("MetadataDate", updated)):
        tag = f"{{{namespaces['xmp']}}}{name}"
        values = [element.text for element in metadata.iter(tag)]
        values.extend(element.attrib[tag] for element in metadata.iter() if tag in element.attrib)
        if values != ([expected] if expected else []):
            raise ValueError(f"{pdf}: XMP {name} must match declared material dates")
    dc_date = f"{{{namespaces['dc']}}}date"
    dates = metadata.findall(".//dc:date", namespaces)
    values = metadata.findall(".//dc:date/rdf:Seq/rdf:li", namespaces)
    if (len(dates) != (1 if publication else 0)
            or [value.text for value in values] != ([publication] if publication else [])
            or any(dc_date in element.attrib for element in metadata.iter())):
        raise ValueError(f"{pdf}: XMP dc:date must match declared publication date")


def check_pdf_metadata(pdf: Path, info: str, guide: Guide, language: str) -> None:
    namespaces = {
        "dc": "http://purl.org/dc/elements/1.1/",
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "xmp": "http://ns.adobe.com/xap/1.0/",
        "xmpMM": "http://ns.adobe.com/xap/1.0/mm/",
        "xmpRights": "http://ns.adobe.com/xap/1.0/rights/",
    }
    try:
        metadata = ElementTree.fromstring(command(["pdfinfo", "-meta", str(pdf)]))
    except ElementTree.ParseError as error:
        raise ValueError(f"{pdf}: invalid XMP metadata ({error})") from error
    title = re.search(r"^Title:[ \t]*(\S[^\n]*)$", info, re.MULTILINE)
    if (not title or metadata.findtext(".//dc:title/rdf:Alt/rdf:li", namespaces=namespaces) != title[1]
            or not re.search(r"^Author:[ \t]*Sergey Zhunkov$", info, re.MULTILINE)
            or metadata.findtext(".//dc:creator/rdf:Seq/rdf:li", namespaces=namespaces) != "Sergey Zhunkov"
            or metadata.findtext(".//dc:rights/rdf:Alt/rdf:li", namespaces=namespaces) != "Sergey Zhunkov. CC BY 4.0."
            or metadata.findtext(".//xmpRights:WebStatement", namespaces=namespaces) != CC_BY_URL
            or metadata.findtext(".//dc:language/rdf:Bag/rdf:li", namespaces=namespaces) != language):
        raise ValueError(f"{pdf}: invalid title, author, copyright, license or language metadata")
    catalog_language, created, modified = pdf_fields(pdf)
    if catalog_language != language:
        raise ValueError(f"{pdf}: PDF Catalog language must be {language}")
    check_pdf_dates(pdf, guide, created, modified, metadata, namespaces)

    document = document_id(guide, language)
    document_value = metadata.findtext(".//xmpMM:DocumentID", namespaces=namespaces)
    instance_value = metadata.findtext(".//xmpMM:InstanceID", namespaces=namespaces) or ""
    if document_value != f"uuid:{document}" or not instance_value.startswith("uuid:"):
        raise ValueError(f"{pdf}: missing or invalid document or instance ID")
    try:
        instance = UUID(instance_value.removeprefix("uuid:"))
    except ValueError as error:
        raise ValueError(f"{pdf}: invalid instance ID") from error
    if instance.version != 5 or instance == document:
        raise ValueError(f"{pdf}: invalid instance ID")
    if pdf_trailer_ids(pdf) != (document, instance):
        raise ValueError(f"{pdf}: trailer IDs must match document and instance metadata")


def check_artwork(pdf: Path, svg: Path, guide: Guide, language: str) -> None:
    info = command(["pdfinfo", "-enc", "UTF-8", str(pdf)], env=os.environ | {"LC_ALL": "C"})
    size = re.search(r"^Page size:\s*([\d.]+) x ([\d.]+) pts", info, re.MULTILINE)
    short, long = sorted(map(float, size.groups())) if size else (0, 0)
    a4 = abs(short - 595.28) < 0.5 and abs(long - 841.89) < 0.5
    if not a4 or not re.search(r"^Pages:\s*1\s*$", info, re.MULTILINE):
        raise ValueError(f"{pdf}: expected a single A4 page")
    check_pdf_metadata(pdf, info, guide, language)
    image = ElementTree.parse(svg).getroot()
    if image.tag != "{http://www.w3.org/2000/svg}svg" or not len(image):
        raise ValueError(f"{svg}: expected a nonempty SVG")


def check_crawl_files(site: Path, pages: dict[str, PageLinks]) -> None:
    path = site / "sitemap.xml"
    robots = site / "robots.txt"
    for crawl_file in (path, robots):
        if not crawl_file.resolve().is_relative_to(site.resolve()) or not crawl_file.is_file():
            raise ValueError(f"{crawl_file}: crawl file must be a file inside the generated site")
    sitemap = ElementTree.parse(path).getroot()
    if sitemap.tag != f"{{{SITEMAP_NS}}}urlset":
        raise ValueError(f"{path}: expected a sitemap urlset")
    urls = []
    for entry in sitemap:
        if entry.tag != f"{{{SITEMAP_NS}}}url" or len(entry) != 1:
            raise ValueError(f"{path}: invalid sitemap entry")
        location = entry[0]
        if location.tag != f"{{{SITEMAP_NS}}}loc" or not location.text or len(location):
            raise ValueError(f"{path}: missing or invalid loc")
        urls.append(location.text)
    canonical_urls = []
    for url, page in pages.items():
        if page.canonicals != [url]:
            raise ValueError(f"{path}: inconsistent canonical URL for {url}")
        target = site / url.removeprefix(PUBLIC_SITE_URL) / "index.html"
        if (not url.startswith(PUBLIC_SITE_URL) or not target.resolve().is_relative_to(site.resolve())
                or not target.is_file()):
            raise ValueError(f"{path}: sitemap URL has no generated page: {url}")
        canonical_urls.extend(page.canonicals)
        for language, alternate_url in page.alternates:
            alternate = pages.get(alternate_url)
            if (alternate is None or alternate.language != language
                    or Counter(alternate.alternates) != Counter(page.alternates)):
                raise ValueError(f"{path}: non-reciprocal alternate language URL for {url}: {alternate_url}")
    if Counter(urls) != Counter(canonical_urls):
        raise ValueError(f"{path}: expected exactly the canonical catalog and guide URLs")
    if robots.read_text(encoding="utf-8").splitlines() != [
        "User-agent: *", "Disallow:", "", f"Sitemap: {PUBLIC_SITE_URL}sitemap.xml",
    ]:
        raise ValueError(f"{robots}: invalid crawl directives or public sitemap URL")


def validate(site: Path, guides: list[Guide], base: str) -> None:
    if (site / ".nojekyll").exists():
        raise ValueError(f"{site}: unexpected .nojekyll")
    english_catalog = f"{base}/en/"
    check_page(
        site, "index.html", "en", base,
        {english_catalog, f"{base}/ru/"}, set(),
        language_switch_href=f"{base}/ru/", redirect=english_catalog,
    )
    pages = {}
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
            pages[PUBLIC_SITE_URL + route] = check_page(
                site, f"{route}index.html", language, base,
                guide_links,
                {f"{base}/{svg}"},
                language_switch_href=f"{base}/{guide.route(other)}",
                guide=guide,
            )
            check_artwork(site / pdf, site / svg, guide, language)
        pages[f"{PUBLIC_SITE_URL}{language}/"] = check_page(
            site, f"{language}/index.html", language, base,
            catalog_links, catalog_previews,
            language_switch_href=f"{base}/{other}/",
        )
    check_crawl_files(site, pages)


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

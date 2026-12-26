"""Regression checks for the generated SEO metadata and crawl files."""

from dataclasses import replace
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID
import zlib

from PIL import Image

from scripts import site


class SeoValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.output = self.directory / "dist"
        self.guide = site.Guide(Path("example"), {
            "en": {"title": "An example & diagram", "description": "English description", "alt": "Diagram"},
            "ru": {"title": "Пример и схема", "description": "Русское описание", "alt": "Схема"},
        }, [], {
            "en": UUID("5eeddc63-830e-4e94-8370-554c309f1065"),
            "ru": UUID("156ecfeb-b859-418a-ae85-b7ba3c71395b"),
        })
        for language in site.LANGUAGES:
            for guide in (None, self.guide):
                path = self.page_path(language, guide)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(self.html(language, guide), encoding="utf-8")
                Image.new("RGB", (300, 200), "white").save(
                    self.output / site.preview_route(language, guide), format="PNG",
                )
        site.write_crawl_files(self.output, [self.guide])

    def page_path(self, language, guide):
        return self.output / site.page_route(language, guide) / "index.html"

    def html(self, language, guide):
        return site.page("", language, "", guide)

    def validate_html(self, language, guide, html):
        path = self.page_path(language, guide)
        links = site.PageLinks(html, path)
        site.check_seo(self.output, path, links, language, guide, redirect=False)
        return links

    def checked_pages(self):
        pages = {}
        for language in site.LANGUAGES:
            for guide in (None, self.guide):
                path = self.page_path(language, guide)
                pages[site.public_url(site.page_route(language, guide))] = self.validate_html(
                    language, guide, path.read_text(encoding="utf-8"),
                )
        return pages

    def test_valid_localized_pages_and_crawl_files(self):
        pages = self.checked_pages()
        self.assertEqual(set(pages), {
            "https://world-illustrated.com/en/", "https://world-illustrated.com/ru/",
            "https://world-illustrated.com/en/example/", "https://world-illustrated.com/ru/example/",
        })
        site.check_crawl_files(self.output, pages)
        self.validate_html("ru", self.guide, site.page("", "ru", "/preview", self.guide))

    def test_generator_regression_with_wrong_canonical(self):
        metadata = site.page_metadata("ru", self.guide)
        incorrect = metadata.alternates["en"]
        metadata = replace(metadata, canonical=incorrect, open_graph=metadata.open_graph | {"og:url": incorrect})
        with patch.object(site, "page_metadata", return_value=metadata):
            html = self.html("ru", self.guide)
            with self.assertRaisesRegex(ValueError, "expected canonical URL"):
                self.validate_html("ru", self.guide, html)

    def test_generator_regression_with_wrong_language_pair(self):
        metadata = site.page_metadata("ru", self.guide)
        metadata = replace(metadata, alternates={language: metadata.canonical for language in site.LANGUAGES})
        with patch.object(site, "page_metadata", return_value=metadata):
            html = self.html("ru", self.guide)
            with self.assertRaisesRegex(ValueError, "invalid alternate language URLs"):
                self.validate_html("ru", self.guide, html)

    def test_sitemap_matches_actual_canonical_urls(self):
        pages = self.checked_pages()
        sitemap = self.output / "sitemap.xml"
        original = sitemap.read_text(encoding="utf-8")
        for markup in (
            original.replace("https://world-illustrated.com/en/example/", "https://world-illustrated.com/", 1),
            original.replace("</urlset>", "<url><loc>https://world-illustrated.com/en/</loc></url></urlset>"),
        ):
            with self.subTest(sitemap=markup):
                sitemap.write_text(markup, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "expected exactly the canonical catalog and guide URLs"):
                    site.check_crawl_files(self.output, pages)

    def test_crawl_files_reject_non_reciprocal_parsed_links(self):
        pages = self.checked_pages()
        pages[site.public_url("ru/example/")].alternates.pop()
        with self.assertRaisesRegex(ValueError, "non-reciprocal alternate language URL"):
            site.check_crawl_files(self.output, pages)

    def test_crawl_files_reject_wrong_sitemap_directive(self):
        invalid = "User-agent: *\nDisallow:\n\nSitemap: https://example.com/sitemap.xml\n"
        with patch.object(site, "robots_txt", return_value=invalid):
            site.write_crawl_files(self.output, [self.guide])
            with self.assertRaisesRegex(ValueError, "invalid crawl directives or public sitemap URL"):
                site.check_crawl_files(self.output, self.checked_pages())

    def test_crawl_files_stay_inside_output(self):
        pages = self.checked_pages()
        for filename in ("sitemap.xml", "robots.txt"):
            path = self.output / filename
            external = self.directory / filename
            path.rename(external)
            try:
                path.symlink_to(external)
                with self.subTest(filename=filename, condition="external symlink"):
                    with self.assertRaisesRegex(ValueError, "crawl file must be a file inside"):
                        site.check_crawl_files(self.output, pages)
                path.unlink()
                with self.subTest(filename=filename, condition="missing file"):
                    with self.assertRaisesRegex(ValueError, "crawl file must be a file inside"):
                        site.check_crawl_files(self.output, pages)
            finally:
                path.unlink(missing_ok=True)
                external.rename(path)

    def test_indexing_directives_in_head_and_body(self):
        html = self.html("en", self.guide)
        for location in ("</head>", "</body>"):
            for crawler in ("robots", "GOOGLEBOT", "bingbot"):
                with self.subTest(location=location, crawler=crawler):
                    markup = html.replace(location, f'<meta name="{crawler}" content="follow, NOINDEX">{location}')
                    with self.assertRaisesRegex(ValueError, "must be indexable"):
                        self.validate_html("en", self.guide, markup)

    def test_expired_indexing_directives_in_head_and_body(self):
        html = self.html("en", self.guide)
        directives = (
            "unavailable_after: 2020-09-21",
            "follow, UNAVAILABLE_AFTER: 2020-09-21T12:00:00Z, index",
            "unavailable_after: Wed, 21 Oct 2015 07:28:00 GMT, follow",
            "unavailable_after: Wednesday, 21-Oct-15 07:28:00 GMT, max-snippet: 20",
        )
        for location in ("</head>", "</body>"):
            for content in directives:
                with self.subTest(location=location, content=content):
                    markup = html.replace(location, f'<meta name="robots" content="{content}">{location}')
                    with self.assertRaisesRegex(ValueError, "unavailable_after expired"):
                        self.validate_html("en", self.guide, markup)

    def test_future_indexing_expiration_is_indexable(self):
        html = self.html("en", self.guide)
        for content in ("unavailable_after: 2999-09-21", "unavailable_after: 21 Sep 2999 12:00:00 GMT, follow"):
            with self.subTest(content=content):
                markup = html.replace("</head>", f'<meta name="googlebot" content="{content}"></head>')
                self.validate_html("en", self.guide, markup)

    def test_invalid_indexing_expiration_is_rejected(self):
        html = self.html("en", self.guide)
        markup = html.replace("</head>", '<meta name="robots" content="unavailable_after: invalid"></head>')
        with self.assertRaisesRegex(ValueError, "invalid or unsupported unavailable_after date"):
            self.validate_html("en", self.guide, markup)

    def test_invalid_head_and_inert_seo_metadata(self):
        html = self.html("en", self.guide)
        canonical = '<link rel="canonical" href="https://world-illustrated.com/en/example/">'
        for invalid in ("<div></div>" + canonical, "<img src=\"/image.png\">" + canonical):
            with self.subTest(markup=invalid):
                with self.assertRaisesRegex(ValueError, "invalid HTML|expected canonical URL"):
                    self.validate_html("en", self.guide, html.replace(canonical, invalid))
        start = html.index(canonical)
        end = html.index('<link rel="stylesheet"', start)
        markup = html[:start] + "<template>" + html[start:end] + "</template>" + html[end:]
        with self.assertRaisesRegex(ValueError, "invalid HTML|expected canonical URL"):
            self.validate_html("en", self.guide, markup)

    def test_duplicate_seo_attribute_is_rejected(self):
        html = self.html("en", self.guide)
        markup = html.replace(
            'rel="canonical" href="https://world-illustrated.com/en/example/"',
            'rel="canonical" href="https://world-illustrated.com/ru/example/" '
            'href="https://world-illustrated.com/en/example/"',
        )
        with self.assertRaisesRegex(ValueError, "invalid HTML"):
            self.validate_html("en", self.guide, markup)

    def test_inert_robots_and_alternate_metadata_are_ignored(self):
        html = self.html("en", self.guide)
        markup = html.replace(
            "</body>",
            '<template><meta name="robots" content="noindex">'
            '<link rel="canonical" href="https://example.com/"></template>'
            '<noscript><meta name="robots" content="noindex"></noscript></body>',
        )
        links = self.validate_html("en", self.guide, markup)
        self.assertNotIn("https://example.com/", links.hrefs)

    def test_document_title_is_required_and_localized(self):
        html = self.html("en", self.guide)
        title = "<title>An example &amp; diagram · The World, Illustrated</title>"
        for replacement in ("", "<title>Другое название</title>", title + title):
            with self.subTest(replacement=replacement):
                with self.assertRaisesRegex(ValueError, "expected localized document title"):
                    self.validate_html("en", self.guide, html.replace(title, replacement))

    def test_localized_description_and_open_graph_url(self):
        html = self.html("en", self.guide)
        with self.assertRaisesRegex(ValueError, "invalid localized meta description"):
            self.validate_html("en", self.guide, html.replace('name="description"', 'name="other"'))
        with self.assertRaisesRegex(ValueError, "invalid localized Open Graph metadata"):
            self.validate_html("en", self.guide, html.replace('property="og:url"', 'property="og:other"'))

    def test_generator_regression_with_wrong_preview_url(self):
        metadata = site.page_metadata("en", self.guide)
        metadata = replace(metadata, open_graph=metadata.open_graph | {"og:image": "https://example.com/preview.png"})
        with patch.object(site, "page_metadata", return_value=metadata):
            html = self.html("en", self.guide)
            with self.assertRaisesRegex(ValueError, "invalid localized Open Graph metadata"):
                self.validate_html("en", self.guide, html)

    def test_open_graph_image_stays_inside_output(self):
        preview = self.output / site.preview_route("en", self.guide)
        external = self.directory / "external.png"
        preview.rename(external)
        preview.symlink_to(external)
        with self.assertRaisesRegex(ValueError, "Open Graph image must be a file inside"):
            self.validate_html("en", self.guide, self.html("en", self.guide))
        preview.unlink()
        with self.assertRaisesRegex(ValueError, "Open Graph image must be a file inside"):
            self.validate_html("en", self.guide, self.html("en", self.guide))

    def test_png_structure_and_pixel_data_are_validated(self):
        preview = self.output / site.preview_route("en", self.guide)
        original = preview.read_bytes()
        # Keep the genuine signature, IHDR and IEND. Provide no image data, or
        # an IDAT with a valid CRC but an invalid compressed pixel stream.
        invalid_data = b"not a zlib stream"
        idat = struct.pack(">I", len(invalid_data)) + b"IDAT" + invalid_data
        idat += struct.pack(">I", zlib.crc32(b"IDAT" + invalid_data))
        idat_size, = struct.unpack(">I", original[33:37])
        crc_offset = 33 + 8 + idat_size
        bad_crc = original[:crc_offset] + bytes([original[crc_offset] ^ 1]) + original[crc_offset + 1:]
        images = {
            "missing IDAT": original[:33] + original[-12:],
            "invalid compressed data": original[:33] + idat + original[-12:],
            "invalid CRC": bad_crc,
        }
        for name, image in images.items():
            with self.subTest(image=name):
                preview.write_bytes(image)
                with self.assertRaisesRegex(ValueError, "invalid PNG preview"):
                    self.validate_html("en", self.guide, self.html("en", self.guide))


if __name__ == "__main__":
    unittest.main()

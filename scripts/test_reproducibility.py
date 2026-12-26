"""Regression checks for the reproducibility comparisons."""

from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import call, patch

from scripts import check_reproducibility as repro
from scripts.check_reproducibility import CSS, css_changes, inventory, require_changes


class ReproducibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.before = self.root / "before"
        self.after = self.root / "after"
        for directory in (self.before, self.after):
            (directory / "assets").mkdir(parents=True)
            (directory / CSS).write_bytes(b"old" if directory == self.before else b"new")
            (directory / "index.html").write_text('<link rel="stylesheet" href="/assets/site.css">')

    def test_inventory_and_hash_differences(self):
        before, after = inventory(self.before), inventory(self.after)
        self.assertEqual(css_changes(self.before, self.after, before, after), {CSS})
        require_changes(before, after, {CSS}, "CSS change")
        with self.assertRaisesRegex(ValueError, "assets/site.css"):
            require_changes(before, after, set(), "Unchanged build")
        with self.assertRaisesRegex(ValueError, "expected changes missing.*index.html"):
            require_changes(before, after, {CSS, "index.html"}, "Missing change")
        (self.after / "index.html").rename(self.after / "other.html")
        with self.assertRaisesRegex(ValueError, "different file inventories") as error:
            require_changes(before, inventory(self.after), {CSS}, "Missing and added paths")
        self.assertIn("index.html", str(error.exception))
        self.assertIn("other.html", str(error.exception))

    def test_versioned_stylesheet_href_is_the_only_allowed_html_change(self):
        for parameter in ("v", "sha256"):
            with self.subTest(parameter=parameter):
                for directory in (self.before, self.after):
                    digest = inventory(directory)[CSS]
                    (directory / "index.html").write_text(f'<link rel="stylesheet" href="/{CSS}?{parameter}={digest}">')
                before, after = inventory(self.before), inventory(self.after)
                expected = css_changes(self.before, self.after, before, after)
                self.assertEqual(expected, {CSS, "index.html"})
                require_changes(before, after, expected, "Versioned CSS change")
        with (self.after / "index.html").open("a") as html:
            html.write("Unexpected content")
        with self.assertRaisesRegex(ValueError, "unexpected HTML difference in index.html"):
            css_changes(self.before, self.after, before, inventory(self.after))

    def test_material_edit_does_not_depend_on_the_original_drawing(self):
        source = self.root / "materials" / "new-guide" / "guide.tex"
        source.parent.mkdir(parents=True)
        original = r"\definecolor{custom}{HTML}{902D48}" + "\n"
        source.write_text(original, encoding="utf-8")
        repro.edit_material(self.root, "new-guide")
        modified = source.read_text(encoding="utf-8")
        self.assertIn(r"\AddToHook{shipout/foreground}", modified)
        self.assertTrue(modified.endswith(original))

    def test_preview_html_must_also_be_reproducible(self):
        (self.after / CSS).write_bytes((self.before / CSS).read_bytes())
        (self.after / "index.html").write_text('<link rel="stylesheet" href="/preview/assets/site.css">')
        repeated = self.root / "repeated"
        shutil.copytree(self.after, repeated)
        baseline = inventory(self.before)
        expected_calls = [call(self.root / "preview", "/preview"),
                          call(self.root / "preview-independent", "/preview")]
        with patch.object(repro, "clean_build", side_effect=[self.after, repeated]) as build:
            repro.check_preview(self.root, baseline)
            self.assertEqual(build.call_args_list, expected_calls)

        with (repeated / "index.html").open("a") as html:
            html.write("<!-- variable preview-only data -->")
        with patch.object(repro, "clean_build", side_effect=[self.after, repeated]):
            with self.assertRaisesRegex(ValueError, "Independent preview build") as error:
                repro.check_preview(self.root, baseline)
        self.assertIn("index.html", str(error.exception))


if __name__ == "__main__":
    unittest.main()

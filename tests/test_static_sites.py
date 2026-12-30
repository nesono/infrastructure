import tempfile
import unittest
from pathlib import Path

from roles.compose.files.validate_site import fingerprint, publish, validate


class SiteValidation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "index.html"

    def page(self, markup):
        self.home.write_text(
            f"<html><head><title>Test</title></head><body>{markup}</body></html>"
        )

    def test_missing_or_incomplete_home(self):
        for text in (None, "", "<html><title>Broken</title>"):
            with self.subTest(text=text):
                if text is not None:
                    self.home.write_text(text)
                with self.assertRaises(ValueError):
                    validate(self.root, "example.org")

    def test_relative_and_same_site_assets(self):
        self.page(
            '<link rel="icon" href="/icon.svg?v=2"><img src="https://other.example/image">'
        )
        article = self.root / "blog"
        article.mkdir()
        (article / "index.html").write_text(
            '<img src="chart.svg"><script src="https://example.org/app.js"></script>'
        )
        for path in (
            self.root / "icon.svg",
            article / "chart.svg",
            self.root / "app.js",
        ):
            path.write_text("asset")
        validate(self.root, "example.org")
        (article / "chart.svg").unlink()
        with self.assertRaisesRegex(ValueError, "chart.svg"):
            validate(self.root, "example.org")

    def test_empty_and_indirect_assets(self):
        self.page('<link rel="stylesheet" href="style.css">')
        css = self.root / "style.css"
        css.touch()
        with self.assertRaisesRegex(ValueError, "style.css"):
            validate(self.root, "example.org")
        css.write_text("body { background: url('missing.png') }")
        with self.assertRaisesRegex(ValueError, "missing.png"):
            validate(self.root, "example.org")

    def test_optional_canonical_url(self):
        self.page("Hello")
        validate(self.root, "example.org")
        with self.assertRaisesRegex(ValueError, "canonical"):
            validate(self.root, "example.org", "https://example.org/")

    def test_preview_script(self):
        self.page('<script src="http://localhost:1313/livereload.js"></script>')
        with self.assertRaisesRegex(ValueError, "preview"):
            validate(self.root, "example.org")


class ReleaseSwitch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.live = self.root / "html"
        old = self.root / "release-old"
        old.mkdir()
        (old / "index.html").write_text("old")
        self.live.symlink_to(old.name)
        self.stage = self.root / ".stage-test"
        self.site = self.stage / "site"
        self.site.mkdir(parents=True)
        (self.site / "index.html").write_text(
            '<html><head><title>New</title></head><body><img src="/icon.svg"></body></html>'
        )
        self.icon = self.site / "icon.svg"
        self.icon.write_text("asset")
        self.expected = fingerprint(self.site)

    def test_incomplete_or_modified_transfer_keeps_live_release(self):
        self.icon.unlink()
        with self.assertRaisesRegex(ValueError, "icon.svg"):
            publish(self.stage, "example.org", self.expected)
        self.icon.write_text("different")
        with self.assertRaisesRegex(ValueError, "differ"):
            publish(self.stage, "example.org", self.expected)
        self.assertEqual(self.live.readlink(), Path("release-old"))
        self.assertEqual((self.live / "index.html").read_text(), "old")

    def test_switch_uses_relative_link(self):
        publish(self.stage, "example.org", self.expected)
        self.assertFalse(self.live.readlink().is_absolute())
        self.assertRegex(self.live.readlink().name, r"^release-[0-9a-f]{32}$")
        self.assertEqual(fingerprint(self.live), self.expected)

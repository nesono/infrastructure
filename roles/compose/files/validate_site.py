"""Check static HTML and its local assets without making network requests."""

import fcntl
import hashlib
import json
import re
import shutil
import sys
import uuid
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit


def css_assets(text):
    return re.findall(r"""url\(\s*['"]?([^'")]+)""", text, re.IGNORECASE)


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []
        self.tags = set()
        self.canonical = None
        self.in_style = False

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        attrs = dict(attrs)
        if tag == "style":
            self.in_style = True
        if "style" in attrs:
            self.assets.extend(css_assets(attrs["style"]))
        if "srcset" in attrs:
            for candidate in attrs["srcset"].split(","):
                if candidate.strip():
                    self.assets.append(candidate.split()[0])
        if tag == "link":
            rel = attrs.get("rel", "").split()
            if "canonical" in rel:
                self.canonical = attrs.get("href")
            if set(rel) & {
                "stylesheet",
                "icon",
                "manifest",
                "preload",
                "modulepreload",
            }:
                self.assets.append(attrs.get("href"))
        if "src" in attrs:
            self.assets.append(attrs["src"])
        if "poster" in attrs:
            self.assets.append(attrs["poster"])

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False

    def handle_data(self, data):
        if self.in_style:
            self.assets.extend(css_assets(data))


def validate(root, host, canonical=""):
    home = root / "index.html"
    if not home.is_file() or home.is_symlink():
        raise ValueError(f"{host}: missing index.html")
    origin = f"https://{host}/"
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink: {path}")
        if not path.is_file() or path.suffix not in {".html", ".css", ".webmanifest"}:
            continue
        text = path.read_text(encoding="utf-8")
        base = urljoin(origin, path.relative_to(root).as_posix())
        if path.suffix == ".html":
            page = Page()
            page.feed(text)
            if path == home:
                if not {"html", "title", "body"} <= page.tags or not re.search(
                    r"<body\b[^>]*>\s*.+?</body>\s*</html>",
                    text,
                    re.IGNORECASE | re.DOTALL,
                ):
                    raise ValueError(f"{host}: incomplete index.html")
                if canonical and page.canonical != canonical:
                    raise ValueError(f"{host}: invalid homepage canonical URL")
            assets = page.assets
        elif path.suffix == ".webmanifest":
            assets = [icon["src"] for icon in json.loads(text).get("icons", [])]
        else:
            assets = css_assets(text)
        for ref in assets:
            if not ref or not ref.strip():
                raise ValueError(f"{path}: empty asset reference")
            url = urlsplit(urljoin(base, ref))
            if (
                url.hostname in {"localhost", "127.0.0.1", "::1"}
                or "livereload.js" in url.path
            ):
                raise ValueError(f"{path}: preview asset {ref}")
            if url.hostname != host or ref.startswith("#"):
                continue
            asset = root / unquote(url.path).lstrip("/")
            if (
                not asset.resolve().is_relative_to(root.resolve())
                or not asset.is_file()
                or not asset.stat().st_size
            ):
                raise ValueError(f"{path}: missing or empty asset {ref}")


def fingerprint(root):
    """Compare actual bytes, including names, independently of build timestamps."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink: {path}")
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def publish(stage, host, expected, canonical=""):
    candidate = stage / "site"
    validate(candidate, host, canonical)
    if fingerprint(candidate) != expected:
        raise ValueError(f"{host}: staged files differ from the validated source")
    root = stage.parent
    live = root / "html"
    # Serialize the switch and pruning, but never block another transfer.
    with (root / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = live.resolve() if live.is_symlink() else None
        release = root / f"release-{uuid.uuid4().hex}"
        candidate.rename(release)
        # The relative target resolves on both the host and the Nginx mount.
        link = stage / "next"
        link.symlink_to(release.name)
        link.replace(live)

        for old in root.glob("release-*"):
            if not re.fullmatch(r"release-[0-9a-f]{32}", old.name):
                continue
            if (
                old != release
                and old.resolve() != previous
                and not old.is_symlink()
                and old.is_dir()
            ):
                shutil.rmtree(old)


if __name__ == "__main__":
    action, directory, *args = sys.argv[1:]
    root = Path(directory)
    if action == "validate":
        validate(root, *args)
        print(fingerprint(root))
    elif action == "current":
        live = root / "html"
        print(fingerprint(live) if live.is_symlink() and live.is_dir() else "missing")
    elif action == "publish":
        publish(root, *args)
    else:
        sys.exit(f"Unknown action: {action}")

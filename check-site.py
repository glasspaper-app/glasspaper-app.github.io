#!/usr/bin/env python3
"""Checks this website before it goes online. Needs nothing but Python 3.9 or later.

    GLASSPAPER_FORBIDDEN="word one,word two" ./check-site.py [--draft] [--offline]

Fails when a link or file is missing, a checksum, size or build number doesn't match the zip in download/,
versions.json and the pages disagree, a page has no title, description or canonical link, or a word from
GLASSPAPER_FORBIDDEN shows up (commas between them; set it to nothing to skip this).

For a new build: the zip, BUILD and Glasspaper.zip.sha256 in download/; size, checksum and Versions in index.html; the
build in older.html, with ", the newest" taken off the one before; and newest and older in versions.json.

--draft    allows the NEXT placeholder and CHECK: comments, and counts them. Without it they fail.
--offline  skips links to other sites and to the releases.
"""
import hashlib
import json
import os
import plistlib
import re
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urldefrag, urljoin

ROOT: Path = Path(__file__).resolve().parent
SITE: str = "https://glasspaper-app.github.io/"
REPO: str = "glasspaper-app/glasspaper-app.github.io"
RELEASES: str = f"https://github.com/{REPO}/releases/"
ZIP: Path = ROOT / "download" / "Glasspaper.zip"
TEXT: Set[str] = {".html", ".css", ".json", ".md", ".txt", ".xml", ".py", ".yml", ".sha256", ""}
VOID: Set[str] = {"meta", "link", "img", "br", "hr", "input", "source"}

FILES: Set[str] = {p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*") if p.is_file() and p.name != ".DS_Store"
                   and not {".git", "__pycache__"} & set(p.relative_to(ROOT).parts)}

problems: List[str] = []
notes: List[str] = []


def fail(where: str, what: str) -> None:
    problems.append(f"{where}: {what}")


class Page(HTMLParser):
    """What the checks need from one page: links, ids, the head, and the text under each heading with an id."""

    def __init__(self, path: Path) -> None:
        super().__init__(convert_charrefs=True)
        self.name: str = path.relative_to(ROOT).as_posix()
        self.source: str = path.read_text(encoding="utf-8")
        self.links: List[str] = []
        self.ids: Set[str] = set()
        self.meta: Dict[str, str] = {}
        self.canonical: Optional[str] = None
        self.title: str = ""
        self.text: str = ""
        self.sections: Dict[str, str] = {}
        self.section_links: Dict[str, List[str]] = {}
        self._section: str = ""
        self._open: List[str] = []
        self.feed(self.source)
        self.text = " ".join(self.text.split())
        self.sections = {k: " ".join(v.split()) for k, v in self.sections.items()}

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        a: Dict[str, str] = {k: v or "" for k, v in attrs}
        if tag not in VOID:
            self._open.append(tag)
        if tag == "h2":
            self._section = a.get("id", "")
        if a.get("id"):
            self.ids.add(a["id"])
        found: List[str] = [a[k] for k in ("href", "src", "poster") if a.get(k)]
        found += re.findall(r"url\(['\"]?([^'\")]+)", a.get("style", ""))
        if "data-s" in a:  # the scene buttons: the script makes these two names
            found += [f"media/scene-{a['data-s']}.jpg", f"media/scene-{a['data-s']}.mp4"]
        if tag == "link" and a.get("rel") == "canonical":
            self.canonical = a.get("href")
        if tag == "meta":
            key: str = a.get("name") or a.get("property") or ""
            self.meta[key] = a.get("content", "")
            if key in ("og:image", "og:url"):
                found.append(a.get("content", ""))
        self.links += found
        self.section_links.setdefault(self._section, []).extend(found)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._open:
            while self._open.pop() != tag:
                pass

    def handle_data(self, data: str) -> None:
        if "title" in self._open:
            self.title += data
        if "script" in self._open or "style" in self._open:
            return
        self.text += data
        self.sections[self._section] = self.sections.get(self._section, "") + data


def megabytes(size: int) -> str:
    return f"{size / 1e6:.1f} MB"


def hashes(text: str) -> List[str]:
    return re.findall(r"\b[0-9a-f]{64}\b", text)


def check_head(page: Page) -> None:
    if not page.title.strip():
        fail(page.name, "no title")
    if not page.meta.get("description", "").strip():
        fail(page.name, "no description")
    want: str = SITE + ("" if page.name == "index.html" else page.name)
    if page.canonical is None:
        fail(page.name, "no canonical link")
    elif page.canonical != want:
        fail(page.name, f"canonical is {page.canonical}, should be {want}")


def check_local(where: str, link: str, base: str, pages: Dict[str, Page]) -> Optional[str]:
    """Checks a link into this site. Returns the address when it leads somewhere else."""
    url, anchor = urldefrag(urljoin(SITE + base, link))
    if not url.startswith(SITE):
        return url
    name: str = unquote(url[len(SITE):].split("?")[0]) or "index.html"
    # By name, not by asking the disk: a Mac doesn't mind Own.jpg for own.jpg, GitHub does.
    if name not in FILES:
        fail(where, f"{link} leads to a file that isn't here")
    elif anchor and name in pages and unquote(anchor) not in pages[name].ids:
        fail(where, f"{link}: there is no #{anchor} on that page")
    return None


def certificates() -> ssl.SSLContext:
    """Python from python.org comes without any. macOS keeps its own in this file."""
    context: ssl.SSLContext = ssl.create_default_context()
    mac: Path = Path("/etc/ssl/cert.pem")
    if not context.get_ca_certs() and mac.is_file():
        context.load_verify_locations(mac)
    return context


def fetch(url: str, method: str) -> Tuple[int, bytes]:
    request: urllib.request.Request = urllib.request.Request(url, method=method, headers={"User-Agent": "Mozilla/5.0 (link check)"})
    with urllib.request.urlopen(request, timeout=20, context=certificates()) as answer:
        return answer.status, answer.read()


def check_web(outside: Dict[str, str]) -> None:
    for url, where in sorted(outside.items()):
        if url.startswith(RELEASES):
            continue
        status: Any = None
        for method in ("HEAD", "GET"):
            try:
                status = fetch(url, method)[0]
                break
            except urllib.error.HTTPError as error:
                status = error.code
            except (OSError, ValueError) as error:
                status = str(error)
        if status in (404, 410):
            fail(where, f"{url} is gone ({status})")
        elif status != 200:
            notes.append(f"{url} couldn't be checked ({status})")


def scan_words(files: List[Path], words: List[str]) -> None:
    """Says which word by its place in the list, so the words don't end up in a log."""
    for path in files:
        name: str = path.relative_to(ROOT).as_posix()
        text: bool = path.suffix in TEXT
        lines: List[bytes] = path.read_bytes().lower().split(b"\n") if text else [path.read_bytes().lower()]
        for i, word in enumerate(words, 1):
            if word in name.lower():
                fail(name, f"forbidden word {i} is in the file name")
            if not text and len(word) < 5:
                continue  # short words turn up in pictures and zips by chance
            for number, line in enumerate(lines, 1):
                if word.encode("utf-8") in line:
                    fail(f"{name}:{number}" if text else name, f"forbidden word {i}")


def check_entry(where: str, entry: Any, pages: Dict[str, Page]) -> Optional[int]:
    """One build in versions.json, by the app's own rules: it silently skips an entry that breaks one of them."""
    if not isinstance(entry, dict) or type(entry.get("build")) is not int or entry["build"] < 1:
        fail(where, "an entry has no build number")
        return None
    build: int = entry["build"]
    if not re.fullmatch(r"\d{2}(\.\d{1,3}){0,2}", str(entry.get("minMacOS"))):
        fail(where, f"build {build}: minMacOS isn't a version")
    chips: Any = entry.get("chips")
    if not isinstance(chips, list) or not chips or not set(chips) <= {"intel", "apple"}:
        fail(where, f"build {build}: chips has to be a list of intel and apple")
    if len(str(entry.get("name", ""))) > 24:
        fail(where, f"build {build}: the app cuts names after 24 letters")
    address: str = str(entry.get("page"))
    if not address.startswith(SITE):
        fail(where, f"build {build}: page isn't on this site")
    else:
        check_local(where, address, "", pages)
    return build


def check_versions(pages: Dict[str, Page]) -> Tuple[Dict[str, Any], Set[int], Set[int]]:
    """Reads versions.json. Gives back the newest free entry, the older builds and the pulled ones."""
    where: str = "versions.json"
    try:
        raw: bytes = (ROOT / where).read_bytes()
        editions: Any = json.loads(raw)["editions"]
        free: Any = editions["free"]
        newest: Any = free["newest"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        fail(where, f"can't be read: {error!r}")
        return {}, set(), set()
    if len(raw) > 64 * 1024:
        fail(where, "bigger than 64 KB, the app won't read it")
    for name, edition in editions.items():
        label: str = f"{where}, {name}"
        top: Optional[int] = check_entry(label, edition.get("newest"), pages)
        older: Set[int] = {b for b in (check_entry(label, e, pages) for e in edition.get("older", [])) if b}
        pulled: Set[int] = {e["build"] for e in edition.get("pulled", [])}
        if top and older and max(older) >= top:
            fail(label, f"build {max(older)} is under older but isn't older than {top}")
        if top in pulled:
            fail(label, f"build {top} is the newest and pulled at once")
        for e in edition.get("pulled", []):
            if not e.get("reason"):
                fail(label, f"build {e['build']} is pulled without a reason")
            elif len(e["reason"]) > 140:
                fail(label, f"build {e['build']}: the app cuts reasons after 140 letters")
        if name == "free":
            free_older, free_pulled = older, pulled
    usable: bool = isinstance(newest, dict) and type(newest.get("build")) is int
    return newest if usable else {}, free_older, free_pulled


def check_builds(pages: Dict[str, Page], offline: bool) -> None:
    newest, older, pulled = check_versions(pages)
    build: Any = newest.get("build")

    data: bytes = ZIP.read_bytes()
    digest: str = hashlib.sha256(data).hexdigest()
    if (ROOT / "download" / "Glasspaper.zip.sha256").read_text().split() != [digest, "Glasspaper.zip"]:
        fail("download/Glasspaper.zip.sha256", "doesn't match the zip")
    with zipfile.ZipFile(ZIP) as archive:
        plist: Dict[str, Any] = plistlib.loads(archive.read("Glasspaper.app/Contents/Info.plist"))
    inside: str = str(plist["CFBundleVersion"])
    if (ROOT / "download" / "BUILD").read_text().strip() != inside:
        fail("download/BUILD", f"the app in the zip is build {inside}")
    if str(build) != inside:
        fail("versions.json", f"newest is build {build}, the app in the zip is build {inside}")
    if newest and newest.get("minMacOS") != plist["LSMinimumSystemVersion"]:
        fail("versions.json", f"minMacOS is {newest.get('minMacOS')}, the app says {plist['LSMinimumSystemVersion']}")

    home: Page = pages["index.html"]
    said: List[str] = re.findall(r"newest is build (\w+)", home.sections.get("versions", ""))
    if said != [str(build)]:
        fail("index.html", f"says the newest is build {', '.join(said) or 'nothing'}, versions.json says {build}")
    if hashes(home.text) != [digest]:
        fail("index.html", "the checksum doesn't match the zip")
    if set(re.findall(r"[\d.]+ MB(?=\. One file)", home.text)) != {megabytes(len(data))}:
        fail("index.html", f"the size by the button should be {megabytes(len(data))}")

    history: Page = pages["older.html"]
    listed: Dict[int, str] = {int(k[6:]): v for k, v in history.sections.items() if re.fullmatch(r"build-\d+", k)}
    for b in sorted(({build} if build else set()) | older | pulled):
        if b not in listed:
            fail("older.html", f"build {b} is in versions.json but not on the page")
    for b, text in listed.items():
        if b not in older | pulled | {build}:
            fail("versions.json", f"build {b} is in older.html but not here")
        if len(hashes(text)) != 1:
            fail("older.html", f"build {b} needs exactly one checksum")
        if ("the newest" in text) != (b == build):
            fail("older.html", f"build {b}: only build {build} is the newest")
        if bool(re.search(r"\bpulled\b", text, re.I)) != (b in pulled):
            fail("older.html", f"build {b}: the page and versions.json disagree on whether it was pulled")
    if ("None have been pulled" in history.text) == bool(pulled):
        fail("older.html", "the line on pulled builds doesn't fit versions.json")
    if build in listed and (hashes(listed[build]) != [digest] or megabytes(len(data)) not in listed[build]):
        fail("older.html", f"checksum or size of build {build} doesn't match the zip")
    if not offline:
        check_releases(pages, listed, build)


def ask_github(path: str) -> Any:
    """GitHub answers 60 questions an hour without a login, for everything on this network. After that, its own tool."""
    try:
        return json.loads(fetch(f"https://api.github.com/{path}", "GET")[1])
    except urllib.error.HTTPError:
        if not shutil.which("gh"):
            raise
        return json.loads(subprocess.run(["gh", "api", path], capture_output=True, check=True, timeout=30).stdout)


def check_releases(pages: Dict[str, Page], listed: Dict[int, str], newest: Any) -> None:
    """Older zips aren't in this folder, so their size and checksum are compared with what GitHub says about them.
    Asking about them, not for them, also keeps the download counts right."""
    try:
        releases: Any = ask_github(f"repos/{REPO}/releases?per_page=100")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        fail("older.html", f"the releases couldn't be checked ({error}), use --offline to skip that")
        return
    assets: Dict[str, Any] = {a["browser_download_url"]: a for r in releases for a in r["assets"]}
    for page in pages.values():
        for link in set(page.links):
            if not link.startswith(RELEASES) or link == RELEASES + "latest/download/Glasspaper.zip" or link in assets:
                continue
            if f"/build-{newest}/" in link:
                notes.append(f"build {newest} has no release yet, its link works after the push")
            else:
                fail(page.name, f"{link} isn't a file of any release")
    for b, text in listed.items():
        asset: Any = assets.get(f"{RELEASES}download/build-{b}/Glasspaper.zip")
        if asset is None:
            if b != newest:
                fail("older.html", f"there is no release for build {b}")
            continue
        if [asset.get("digest")] != ["sha256:" + h for h in hashes(text)]:
            fail("older.html", f"the checksum of build {b} isn't the one GitHub has")
        if megabytes(asset["size"]) not in text:
            fail("older.html", f"the size of build {b} should be {megabytes(asset['size'])}")


def main() -> int:
    draft: bool = "--draft" in sys.argv[1:]
    offline: bool = "--offline" in sys.argv[1:]
    unknown: List[str] = [a for a in sys.argv[1:] if a not in ("--draft", "--offline")]
    if unknown:
        print(__doc__)
        return 2

    files: List[Path] = [ROOT / name for name in sorted(FILES)]
    # Google's proof file is one line of text, not a page.
    pages: Dict[str, Page] = {p.name: Page(p) for p in files if p.suffix == ".html" and not p.name.startswith("google")}

    outside: Dict[str, str] = {}
    for page in pages.values():
        check_head(page)
        for link in page.links:
            away: Optional[str] = check_local(page.name, link, page.name, pages)
            if away and away.startswith("http"):
                outside.setdefault(away, page.name)
    for link in re.findall(r"url\(['\"]?([^'\")]+)", (ROOT / "style.css").read_text(encoding="utf-8")):
        check_local("style.css", link, "style.css", pages)
    listed: List[str] = re.findall(r"<loc>([^<]+)</loc>", (ROOT / "sitemap.xml").read_text(encoding="utf-8"))
    for link in listed:
        check_local("sitemap.xml", link, "", pages)
    for page in pages.values():
        if page.canonical and page.canonical not in listed:
            fail("sitemap.xml", f"{page.name} isn't in it")

    check_builds(pages, offline)
    if offline:
        notes.append("links to other sites and the releases were not checked (--offline)")
    else:
        check_web(outside)

    left: List[str] = []
    for path in files:
        if path.suffix in (".html", ".json", ".xml"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"\bNEXT\b|<!-- CHECK:", line):
                    left.append(f"{path.name}:{number}: {line.strip()[:110]}")
    if left and draft:
        notes.append(f"{len(left)} lines still have NEXT or a CHECK: comment, fine for a draft")
    else:
        problems.extend(left)

    listing: Optional[str] = os.environ.get("GLASSPAPER_FORBIDDEN")
    if listing is None:
        fail("GLASSPAPER_FORBIDDEN", "not set, so no words were looked for")
    else:
        words: List[str] = [w.strip().lower() for w in listing.split(",") if w.strip()]
        notes.append(f"looked for {len(words)} forbidden words")
        scan_words(files, words)

    for note in notes:
        print("note:", note)
    for problem in problems:
        print("PROBLEM:", problem)
    print(f"{len(problems)} problems" if problems else f"OK: {len(pages)} pages, {len(files)} files")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

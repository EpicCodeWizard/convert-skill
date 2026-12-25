"""Downloads converter tools and Python packages on first use and caches them.

ensure("ffmpeg") returns once cache/tools/ffmpeg is ready. For each tool the newest
official release is tried first, then the release this skill was tested with. Nothing
runs before its checksum or signature has been checked and Defender, where it is
available, has found nothing. Recipes live in recipes/*.py.
"""
import contextlib
import errno
import hashlib
import http.client
import importlib
import importlib.abc
import json
import msvcrt
import os
import pkgutil
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("CONVERT_CACHE") or Path(os.environ["LOCALAPPDATA"]) / "convert-skill").resolve()
TOOLS = CACHE / "tools"
SITE = Path(sys.prefix) / "Lib" / "site-packages"
SYSTEM = Path(os.environ["SystemRoot"]) / "System32"
MARK = ".convert.json"
UA = {"User-Agent": "convert-skill"}
used = {}  # tool or package -> version, for the report
alerts = []  # files that failed a security check, for the report


class FetchError(Exception):
    pass


class Rejected(FetchError):
    """The file failed its checksum, signature or malware check."""


@dataclass
class Release:
    version: str
    url: str
    file: str                       # name to save as
    sha256: Optional[str] = None    # published by the vendor, or recorded when tested
    sha512: Optional[str] = None
    md5: Optional[str] = None


@dataclass
class Recipe:
    name: str                       # folder under cache/tools, e.g. "ffmpeg"
    page: str                       # official page that leads to the download
    license: str
    size_mb: int                    # rough download size
    latest: Callable                # () -> Release
    tested: Release                 # known good, sha256 required
    install: Callable               # (download: Path, dest: Path) -> None, unpacks and trims
    check: Callable                 # (dest: Path) -> None, raises when the tool does not work
    publisher: Optional[str] = None # text the Authenticode subject must contain
    needs: list = field(default_factory=list)
    notice: str = ""                # licence terms the user must know about


def say(msg):
    print(f"setup: {msg}", file=sys.stderr, flush=True)


# ---- network ----

class HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise FetchError(f"{req.full_url} redirects to an unencrypted address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, timeout=60):
    if not url.startswith("https://"):
        raise FetchError(f"refusing a download that is not https: {url}")
    req = urllib.request.Request(url, headers=UA)
    if url.startswith("https://api.github.com/") and os.environ.get("GITHUB_TOKEN"):
        req.add_unredirected_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
    try:
        return urllib.request.build_opener(HttpsOnly).open(req, timeout=timeout)
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError):
            raise
    # Windows adds a missing root certificate only when one of its own programs asks for it. Python still decides
    subprocess.run([SYSTEM / "curl.exe", "-sI", "-m", "30", "--proto", "=https", url], capture_output=True,
                   stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    return urllib.request.build_opener(HttpsOnly).open(req, timeout=timeout)


def text(url):
    with open_url(url) as r:
        return r.read().decode("utf-8", "replace")


def github(repo, asset, tag=None):
    """Newest stable release of repo with an asset matching the regex. Needs GitHub's own digest."""
    j = json.loads(text(f"https://api.github.com/repos/{repo}/releases/" + (f"tags/{tag}" if tag else "latest")))
    for a in j["assets"]:
        if re.fullmatch(asset, a["name"]):
            if not (a.get("digest") or "").startswith("sha256:"):
                raise FetchError(f"GitHub gives no checksum for {a['name']}")
            return Release(j["tag_name"], a["browser_download_url"], a["name"], sha256=a["digest"][7:])
    raise FetchError(f"{repo} {j['tag_name']} has no file matching {asset}")


def digest(path, kind):
    h = hashlib.new(kind)
    with open(path, "rb") as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def download(rel, folder):
    if Path(rel.file).name != rel.file:
        raise FetchError(f"bad file name: {rel.file}")
    out = folder / rel.file
    for attempt in range(3):
        try:
            with open_url(rel.url) as r, open(out, "wb") as f:
                total, got, shown = int(r.headers.get("Content-Length") or 0), 0, time.time()
                while b := r.read(1 << 20):
                    f.write(b)
                    got += len(b)
                    if time.time() - shown > 15:
                        shown = time.time()
                        say(f"  {got >> 20} of {total >> 20 or '?'} MB")
            if total and got != total:
                raise OSError("download was cut short")
            break
        except (OSError, http.client.HTTPException) as e:
            if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                raise FetchError(f"the disk that holds {CACHE} is full")
            gone = isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 404, 410)
            if attempt == 2 or gone:
                raise FetchError(f"cannot download {rel.url}: {e}")
            time.sleep(2 * (attempt + 1))
    for kind in ("sha256", "sha512", "md5"):
        want = getattr(rel, kind)
        if want and digest(out, kind) != want.lower():
            raise Rejected(f"{rel.file} does not match its expected {kind}; it was not used")
    return out


# ---- checks ----

def powershell(script, *args):
    env = {**os.environ, **{f"A{i}": str(a) for i, a in enumerate(args)}}
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], env=env,
                       capture_output=True, stdin=subprocess.DEVNULL, timeout=300, creationflags=subprocess.CREATE_NO_WINDOW)
    return r.stdout.decode("utf-8", "replace").strip()


def signed_by(path, publisher):
    out = powershell("$s=Get-AuthenticodeSignature -LiteralPath $env:A0; \"$($s.Status)|$($s.SignerCertificate.Subject)\"", path)
    status, _, subject = out.partition("|")
    if status != "Valid" or publisher.lower() not in subject.lower():
        raise Rejected(f"{Path(path).name} should be signed by {publisher}, but the signature is: {out or 'unreadable'}")


def scan(path):
    """Defender scan. Returns 'clean' or 'not scanned'; raises when a threat is found."""
    base = Path(os.environ.get("ProgramData", "C:/ProgramData")) / "Microsoft/Windows Defender/Platform"
    found = sorted(base.glob("*/MpCmdRun.exe"), key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.name)])
    exe = found[-1] if found else Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Windows Defender/MpCmdRun.exe"
    if not exe.exists():
        return "not scanned"
    for wait in (5, 15, 0):  # Defender can be busy, for example while it updates itself
        try:
            r = subprocess.run([str(exe), "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=900, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            break
        if r.returncode == 0:
            return "clean"
        # code 2 means a threat or a failed scan, and only a failure prints an error number. The words are translated
        if r.returncode == 2 and not re.search(rb"0x[0-9a-fA-F]{8}", r.stdout + r.stderr):
            raise Rejected(f"Microsoft Defender reports a threat in {Path(path).name}; it was not used")
        time.sleep(wait)
    say(f"Microsoft Defender could not scan {Path(path).name}")
    return "not scanned"


# ---- unpacking helpers for recipes ----

def quiet(cmd, timeout=900, ok=(0,), cwd=None, env=None):
    try:
        r = subprocess.run([str(c) for c in cmd], capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, cwd=cwd,
                           env={**os.environ, **(env or {})}, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise FetchError(f"{Path(str(cmd[0])).name} did not finish within {timeout} seconds")
    if r.returncode not in ok:
        raise FetchError(f"{Path(str(cmd[0])).name} failed ({r.returncode}): {(r.stderr or r.stdout).decode('utf-8', 'replace')[-600:]}")
    return r.stdout.decode("utf-8", "replace")


def seven(archive, dest, *only):
    """Unpack with the cached 7-Zip (the recipe needs "7zip"). `only` limits it to these patterns."""
    quiet([TOOLS / "7zip/7z.exe", "x", "-y", "-bso0", "-bsp0", f"-o{dest}", "--", archive, *only])


def unzip(archive, dest):
    with zipfile.ZipFile(archive) as z:
        z.extractall(dest)


def inno(installer, dest, *only):
    """Unpack an Inno Setup installer without running it (needs "innounp"). Files land in dest/{app}/..."""
    quiet([TOOLS / "innounp/innounp.exe", "-x", "-q", "-y", f"-d{dest}", installer, *only])


def msi(package, dest):
    """Administrative unpack: copies the files out, installs and registers nothing."""
    with lock("Windows Installer"):  # it does one job at a time
        for wait in (10, 20, 40, 60, 120, 180, 0):
            try:
                r = subprocess.run(f'"{SYSTEM}\\msiexec.exe" /a "{package}" /qn TARGETDIR="{dest}"', timeout=3600, capture_output=True,
                                   stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            except subprocess.TimeoutExpired:
                raise FetchError(f"unpacking {Path(package).name} took longer than an hour")
            if r.returncode != 1618:  # 1618: another program is installing something
                break
            say("Windows Installer is busy, waiting")
            time.sleep(wait)
    if r.returncode:
        raise FetchError(f"msiexec could not unpack {Path(package).name} (code {r.returncode})")
    for p in Path(dest).rglob("*"):  # some packages mark their files read-only, and those cannot be deleted
        if p.is_file():
            p.chmod(stat.S_IWRITE)


def move(src, dest):
    """Rename within the cache, waiting out a virus scanner that holds new files.

    Not shutil.move: when a file is in use that copies, then deletes half of the source."""
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    for wait in (0.5, 1, 2, 4, 8, 15, 30, 30, 0):
        try:
            return os.replace(src, dest)
        except PermissionError:
            if not wait:
                raise
            time.sleep(wait)


def wipe(folder):
    """Delete a folder with its read-only files. What is in use stays until scratch() finds it a day later."""
    def again(fn, path, _):
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IWRITE)
            fn(path)
    shutil.rmtree(folder, onexc=again)


def prune(root, *patterns):
    """Delete files and folders under root by glob pattern."""
    for pat in patterns:
        for p in list(Path(root).glob(pat)):
            wipe(p) if p.is_dir() else p.unlink(missing_ok=True)


# ---- cache ----

@contextlib.contextmanager
def lock(name):
    """One download of the same thing at a time, across processes."""
    d = CACHE / "locks"
    try:
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / (name.replace("/", "_") + ".lock"), "a+b")
    except OSError as e:
        raise FetchError(f"cannot write to the cache folder {CACHE}: {e.strerror}")
    with f:
        told = False
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if not told:
                    say(f"waiting for another process that uses {name}")
                    told = True
                time.sleep(1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def scratch():
    """A new folder in the cache, on the same disk as the tools so that finished ones can be renamed into place."""
    top = CACHE / "tmp"
    top.mkdir(parents=True, exist_ok=True)
    for p in top.iterdir():  # left by a run that was killed
        with contextlib.suppress(OSError):
            if time.time() - p.stat().st_mtime > 86400:
                wipe(p)
    tmp = top / uuid.uuid4().hex[:8]  # short: some packages have very long paths
    tmp.mkdir()
    try:
        yield tmp
    finally:
        wipe(tmp)


_recipes = None


def recipes():
    global _recipes
    if _recipes is None:
        import recipes as pkg
        _recipes = {}
        for m in pkgutil.iter_modules(pkg.__path__):
            for r in importlib.import_module(f"recipes.{m.name}").RECIPES:
                _recipes[r.name] = r
    return _recipes


def installed(name):
    try:
        return json.loads((TOOLS / name / MARK).read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _build(r, rel):
    proof = next((k for k in ("sha256", "sha512", "md5") if getattr(rel, k)), None)
    if not proof and not r.publisher:
        raise FetchError(f"{rel.file} has no checksum or signature to check it with")
    with scratch() as tmp:
        got = download(rel, tmp)
        if r.publisher:
            signed_by(got, r.publisher)
        verdict = scan(got)
        new = tmp / "new"
        new.mkdir()
        r.install(got, new)
        r.check(new)
        (new / MARK).write_text(json.dumps({
            **asdict(rel), "release": "tested" if digest(got, "sha256") == r.tested.sha256 else "newer than tested",
            "page": r.page, "license": r.license, "notice": r.notice, "sha256_of_download": digest(got, "sha256"),
            "checked": "sha256 recorded in testing" if rel is r.tested else f"{proof} from the vendor" if proof else "signature only",
            "signature": r.publisher or "not required", "defender": verdict,
            "installed": time.strftime("%Y-%m-%d")}, indent=1), "utf-8")
        final, old = TOOLS / r.name, tmp / "old"
        final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists():
            try:
                move(final, old)
            except PermissionError:
                raise FetchError(f"{r.name} is in use; close what uses it and try again")
        try:
            move(new, final)
        except BaseException:
            if old.exists():
                move(old, final)
            raise


def _choices(r, have):
    """The releases to try, best first."""
    if not os.environ.get("CONVERT_PINNED"):
        try:
            rel = r.latest()
            if rel.url != r.tested.url:
                yield rel
        except Exception as e:  # no network, a rate limit, a changed page
            if have:  # the tested release could be older
                raise FetchError(f"cannot look up the latest {r.name}, {have['version']} is still in place: {e}")
            say(f"{r.name}: cannot look up the latest release ({e}), using the tested one")
    yield r.tested


def ensure(name, update=False):
    """Make tool `name` ready and return its folder."""
    r = recipes().get(name)
    if r is None:
        raise FetchError(f"there is no download recipe for {name}")
    have = installed(name)
    if not have or update:
        for n in r.needs:
            ensure(n)
        with lock(name):
            have = installed(name)
            if not have or update:
                _fetch(r, have)
        have = installed(name)
    used[name] = have["version"]
    return TOOLS / name


def _fetch(r, have):
    why = None
    for rel in _choices(r, have):
        if have and (have["url"], have["version"]) == (rel.url, rel.version):
            if not why:
                say(f"{r.name} {rel.version} is already current")
            break
        say(f"fetching {r.name} {rel.version} (about {r.size_mb} MB)")
        try:
            _build(r, rel)
            if r.notice:
                say(f"{r.name}: {r.notice}")
            return
        except Exception as e:  # recipes meet every kind of damage
            why = e
            say(f"{r.name} {rel.version} failed: {e}")
            if isinstance(e, Rejected):
                alerts.append(f"{r.name} {rel.version}: {e}")
        if have:
            break
    if why and have:
        raise FetchError(f"could not update {r.name}, {have['version']} is still in place: {why}")
    if why:
        raise FetchError(f"could not set up {r.name}: {why}")


def path_of(rel):
    """Absolute path of tools/<rel>, fetching the tool that owns it. The longest recipe name wins."""
    parts = Path(rel).parts
    for n in range(len(parts), 0, -1):
        name = "/".join(parts[:n])
        if name in recipes():
            ensure(name)
            break
    p = TOOLS / rel
    if not p.exists():
        raise FetchError(f"{rel} is missing from the cached tool; delete {TOOLS / name} and run this again")
    return p


# ---- Python packages, pinned by hash in packages.json ----

_lock = None


def packages():
    global _lock
    if _lock is None:
        _lock = json.loads((HERE / "packages.json").read_text("utf-8"))
    return _lock


def package(dist):
    """Install one pinned package and what it requires into the private Python."""
    p = packages()["packages"][dist]
    mark = SITE / f".convert-{dist}"
    if mark.exists() and mark.read_text() == p["sha256"]:
        used[dist] = p["version"]
        return
    for d in p["requires"]:
        package(d)
    if Path(sys.prefix).resolve() != CACHE / "python":
        raise FetchError("start this through convert.ps1, so that packages go into its private Python")
    with lock("py-" + dist):
        if not (mark.exists() and mark.read_text() == p["sha256"]):
            say(f"fetching Python package {dist} {p['version']}")
            with scratch() as tmp:
                got = download(Release(p["version"], p["url"], p["url"].rsplit("/", 1)[1], sha256=p["sha256"]), tmp)
                scan(got)
                x = tmp / "x"
                if got.name.endswith(".whl"):
                    unzip(got, x)
                    for data in list(x.glob("*.data")):
                        for part in ("purelib", "platlib"):
                            if (data / part).is_dir():
                                shutil.copytree(data / part, x, dirs_exist_ok=True)
                        shutil.rmtree(data)
                else:  # a source package that is a single module
                    x.mkdir()
                    with tarfile.open(got) as t:
                        for m in t.getmembers():
                            if m.isfile() and m.name.count("/") == 1 and m.name.split("/")[1] in p["files"]:
                                (x / m.name.split("/")[1]).write_bytes(t.extractfile(m).read())
                shutil.copytree(x, SITE, dirs_exist_ok=True)
                mark.write_text(p["sha256"])
    importlib.invalidate_caches()
    used[dist] = p["version"]


class Finder(importlib.abc.MetaPathFinder):
    """Makes sure a pinned package is complete before a handler imports it."""

    def find_spec(self, name, path=None, target=None):
        dist = packages()["modules"].get(name) if path is None else None
        # openpyxl only looks whether numpy happens to be there
        asking = getattr(sys.modules.get("openpyxl"), "__spec__", None)
        if dist and not (dist == "numpy" and getattr(asking, "_initializing", False)):
            package(dist)
        return None  # the normal import goes on from here


def hook():
    if not any(isinstance(f, Finder) for f in sys.meta_path):
        # first, or a package that another process is still copying would be imported half done
        sys.meta_path.insert(0, Finder())

"""Archivers beyond 7-Zip, FFmpeg, and the Flash player that records swf files."""
import re
import shutil
import zipfile

import fetch
from fetch import FetchError, Recipe, Release


def _pick(got, dest, files):
    """Take single files out of a zip: {regex for the path inside: name to save as}."""
    with zipfile.ZipFile(got) as z:
        for pattern, name in files.items():
            hits = [n for n in z.namelist() if re.fullmatch(pattern, n)]
            if len(hits) != 1:
                raise FetchError(f"{got.name} has {len(hits)} files matching {pattern}, expected 1")
            out = dest / name
            out.parent.mkdir(parents=True, exist_ok=True)
            with z.open(hits[0]) as f, open(out, "wb") as o:
                shutil.copyfileobj(f, o, 1 << 20)


def _round_trip(dest, pack, test):
    """Pack a small file and test the archive, then remove both."""
    d = dest / "check"
    d.mkdir()
    (d / "a.txt").write_text("sample " * 500)
    fetch.quiet([*pack, "a.arc", "a.txt"], cwd=d, timeout=120)
    fetch.quiet([*test, "a.arc"], cwd=d, timeout=120)
    shutil.rmtree(d)


# ---- rar ----

def _rar_latest():
    # language and beta builds have letters after the number
    found = re.findall(r'href="/rar/winrar-x64-(\d+)\.exe"', fetch.text("https://www.rarlab.com/download.htm"))
    if not found:
        raise FetchError("rarlab.com/download.htm no longer lists the English 64-bit WinRAR")
    n = max(found, key=int)
    return Release(f"{n[:-2]}.{n[-2:]}", f"https://www.rarlab.com/rar/winrar-x64-{n}.exe", f"winrar-x64-{n}.exe")


def _rar_install(got, dest):
    # the installer is a RAR archive behind a small program; 7-Zip must be told so, and warns (1) about the program
    files = ["Rar.exe", "UnRAR.exe", "License.txt", "Order.htm", "Rar.txt"]
    fetch.quiet([fetch.TOOLS / "7zip/7z.exe", "x", "-y", "-tRar5", f"-o{dest}", "--", got, *files], ok=(0, 1))


def _rar_check(d):
    for exe in ("Rar.exe", "UnRAR.exe"):
        fetch.signed_by(d / exe, "win.rar GmbH")
    _round_trip(d, [d / "Rar.exe", "a", "-cfg-", "-idq"], [d / "UnRAR.exe", "t", "-cfg-", "-idq"])


# ---- unar ----

def _unar_latest():
    found = re.search(r"https://cdn\.theunarchiver\.com/[\w./-]*unar[\w.-]*Windows[\w.-]*\.zip",
                      fetch.text("https://theunarchiver.com/command-line"))
    if not found:
        raise FetchError("theunarchiver.com/command-line no longer lists a Windows build")
    url = found[0]
    # the page names no version, so a new address is the only sign of a new build
    return Release("1.8.1" if url == UNAR else "newer than 1.8.1", url, url.rsplit("/", 1)[1])


UNAR = "https://cdn.theunarchiver.com/downloads/unarWindows.zip"


# ---- ffmpeg ----

FFMPEG = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases"


def _ffmpeg_latest():
    # files under the "latest" tag are replaced daily, so use the dated build it was made from
    tag = max(re.findall(r"/releases/tag/(autobuild-[\d-]+)\"", fetch.text(FFMPEG + ".atom")), default=None)
    if not tag:
        raise FetchError("no dated FFmpeg build found")
    base = f"{FFMPEG}/download/{tag}/"
    # n9.1-58-g... is a release branch; master builds start with N- and shared ones say so
    found = re.findall(r"^(\w{64}) [ *]((?:ffmpeg-)(n[\w.-]+)-win64-gpl-(\d+(?:\.\d+)+)\.zip)\s*$",
                       fetch.text(base + "checksums.sha256"), re.M)
    if not found:
        raise FetchError(f"{tag} has no release branch build")
    sha, name, version, _ = max(found, key=lambda m: [int(x) for x in m[3].split(".")])
    return Release(version, base + name, name, sha256=sha)


def _ffmpeg_check(d):
    fetch.quiet([d / "bin/ffprobe.exe", "-version"], timeout=120)
    fetch.quiet([d / "bin/ffmpeg.exe", "-v", "error", "-f", "lavfi", "-i", "testsrc2=d=0.2", "-f", "lavfi", "-i", "sine=d=0.2",
                 "-c:v", "libx264", "-c:a", "aac", "-f", "null", "-"], timeout=120)


# ---- ruffle ----

def _ruffle_install(got, dest):
    fetch.unzip(got, dest)
    fetch.prune(dest, "*.map", "package.json", "README.md")


def _ruffle_check(d):
    # it only runs inside a browser, so check that the script and the plain build it loads belong together
    js = (d / "ruffle.js").read_text("utf-8")
    plain = [p for p in d.glob("*.wasm") if "mvp" not in p.name]
    if len(plain) != 1 or plain[0].name not in js or plain[0].read_bytes()[:4] != b"\0asm":
        raise FetchError("the Ruffle package has an unexpected layout")


RECIPES = [
    Recipe(
        name="rar", page="https://www.rarlab.com/download.htm", license="proprietary shareware (UnRAR is freeware)", size_mb=4,
        latest=_rar_latest,
        tested=Release("7.30", "https://www.rarlab.com/rar/winrar-x64-730.exe", "winrar-x64-730.exe",
                       sha256="fd96b506f92e06f5875734f7804ac8352058b892e547f6809f5c9946b83730b5"),
        publisher="win.rar GmbH", needs=["7zip"], install=_rar_install, check=_rar_check,
        notice="RAR is shareware: it may be tried for 40 days, after that a paid licence is required (Order.htm)"),
    Recipe(
        name="unar", page="https://theunarchiver.com/command-line", license="LGPL-2.1-or-later", size_mb=5,
        latest=_unar_latest,
        tested=Release("1.8.1", UNAR, "unarWindows.zip",
                       sha256="61a6b299606282f72f51c278801eac11d3dccfac83e2d68bccce33539912e0dd"),
        install=lambda got, d: _pick(got, d, {r"(?:[^_].*/)?" + re.escape(n): n for n in ("unar.exe", "lsar.exe", "Foundation.1.0.dll")}),
        check=lambda d: [fetch.quiet([d / n, "-v"], timeout=120) for n in ("unar.exe", "lsar.exe")]),
    Recipe(
        name="freearc", page="https://peazip.github.io/", license="GPL", size_mb=17,
        # FreeArc's own site is gone; PeaZip is maintained and ships the last build
        latest=lambda: fetch.github("peazip/PeaZip", r"peazip_portable-[\d.]+\.WIN64\.zip"),
        tested=Release("11.5.0", "https://github.com/peazip/PeaZip/releases/download/11.5.0/peazip_portable-11.5.0.WIN64.zip",
                       "peazip_portable-11.5.0.WIN64.zip", sha256="b9e438e3c1b252a57407fce4abc08d3b398b25c4ad8825fd09867ba9967d5c20"),
        # arc.ini is left out on purpose: with it an archive could start external packers
        install=lambda got, d: _pick(got, d, {
            r".*/bin/arc/Arc\.exe": "Arc.exe", r".*/bin/arc/facompress\.dll": "facompress.dll",
            r".*/bin/arc/facompress_mt\.dll": "facompress_mt.dll", r".*/arc license\.txt": "arc license.txt"}),
        check=lambda d: _round_trip(d, [d / "Arc.exe", "a", "-cfg-", "-y"], [d / "Arc.exe", "t", "-cfg-"])),
    Recipe(
        name="ffmpeg", page="https://ffmpeg.org/download.html", license="GPL-3.0-or-later", size_mb=195,
        latest=_ffmpeg_latest,
        # a month-end build, because daily ones are deleted after about two weeks
        tested=Release("n9.1-7-gb19b76de55", FFMPEG + "/download/autobuild-2026-11-30-12-45/ffmpeg-n9.1-7-gb19b76de55-win64-gpl-9.1.zip",
                       "ffmpeg-n9.1-7-gb19b76de55-win64-gpl-9.1.zip",
                       sha256="9eed0a1d7afe36f2ecb44c03104a545c62ef87cc017f7d862ea18bffe0204a14"),
        install=lambda got, d: _pick(got, d, {
            r"[^/]+/bin/ffmpeg\.exe": "bin/ffmpeg.exe", r"[^/]+/bin/ffprobe\.exe": "bin/ffprobe.exe", r"[^/]+/LICENSE\.txt": "LICENSE.txt"}),
        check=_ffmpeg_check),
    Recipe(
        name="ruffle", page="https://ruffle.rs/downloads", license="MIT OR Apache-2.0", size_mb=11,
        latest=lambda: fetch.github("ruffle-rs/ruffle", r"ruffle-[\d.]+-web-selfhosted\.zip"),
        tested=Release("v0.8.0", "https://github.com/ruffle-rs/ruffle/releases/download/v0.8.0/ruffle-0.8.0-web-selfhosted.zip",
                       "ruffle-0.8.0-web-selfhosted.zip", sha256="9c08a0220a79dbe410435499d576d7ce6d0f146b4691ceb1e4e4d46ed2cf0bc4"),
        install=_ruffle_install, check=_ruffle_check),
]

"""Chromium, Ghostscript, GhostXPS, ImageMagick, GIMP and DjVuLibre."""
import base64
import contextlib
import json
import os
import re
import shutil
import struct
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

import fetch
from fetch import FetchError, Recipe, Release

ASSETS = fetch.HERE.parent / "assets"
ARTIFEX = "AGPL-3.0 (or a commercial licence from Artifex)"


def version_key(v):
    return [int(n) for n in re.findall(r"\d+", v)]


def take(src, dest, *patterns):
    """Move what matches out of src. Every pattern must match, so a changed release fails here and not later."""
    dest.mkdir(parents=True, exist_ok=True)
    for pat in patterns:
        found = list(src.glob(pat))
        if not found:
            raise FetchError(f"this release has no {pat}")
        for p in found:
            fetch.move(p, dest / p.name)


# ---- Chromium ----

def chromium_latest():
    feed = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
    stable = json.loads(fetch.text(feed))["channels"]["Stable"]
    url = next(d["url"] for d in stable["downloads"]["chrome-headless-shell"] if d["platform"] == "win64")
    # no checksum file is published, but the storage server names the MD5 of what it holds
    with fetch.open_url(url) as r:
        m = re.search(r"md5=([\w+/=]+)", ",".join(r.headers.get_all("x-goog-hash") or []))
    return Release(stable["version"], url, "chrome-headless-shell-win64.zip",
                   md5=base64.b64decode(m[1]).hex() if m else None)


def chromium_check(d):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as prof:
        out = fetch.quiet([d / "chrome-headless-shell-win64/chrome-headless-shell.exe", f"--user-data-dir={prof}", "--no-first-run",
                           "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
                           "--dump-dom", "data:text/html,<p id=a></p><script>a.textContent=6*7</script>"], timeout=120)
    if ">42</p>" not in out:
        raise FetchError("chrome-headless-shell does not render pages")


# ---- Ghostscript and GhostXPS ----

def ghostscript_install(got, dest):
    x = dest / "x"
    fetch.seven(got, x, "bin", "lib", "Resource", "iccprofiles", "doc/COPYING")
    take(x / "bin", dest / "bin", "gswin64c.exe", "gsdll64.dll")
    take(x, dest, "lib", "Resource", "iccprofiles", "doc/COPYING")
    for name in ("srgb.icc", "default_cmyk.icc"):
        if not (dest / "iccprofiles" / name).is_file():
            raise FetchError(f"this release has no {name}")
    shutil.rmtree(x)


def ghostscript_check(d):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        pdf = Path(t) / "t.pdf"
        fetch.quiet([d / "bin/gswin64c.exe", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite", f"-sOutputFile={pdf}",
                     "-c", "/Helvetica 20 selectfont 50 50 moveto (test) show showpage"], timeout=120)
        if not pdf.is_file() or pdf.read_bytes()[:5] != b"%PDF-":
            raise FetchError("Ghostscript does not write PDF files")


def ghostxps_install(got, dest):
    x = dest / "x"
    fetch.unzip(got, x)
    take(x, dest, "**/gxpswin64.exe", "**/gxpsdll64.dll", "**/COPYING", "**/LICENSE")
    shutil.rmtree(x)


XPS = {  # the smallest document that draws something
    "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="fdseq" ContentType="application/vnd.ms-package.xps-fixeddocumentsequence+xml"/>'
        '<Default Extension="fdoc" ContentType="application/vnd.ms-package.xps-fixeddocument+xml"/>'
        '<Default Extension="fpage" ContentType="application/vnd.ms-package.xps-fixedpage+xml"/></Types>',
    "_rels/.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r" Target="/a.fdseq" '
        'Type="http://schemas.microsoft.com/xps/2005/06/fixedrepresentation"/></Relationships>',
    "a.fdseq": '<FixedDocumentSequence xmlns="http://schemas.microsoft.com/xps/2005/06"><DocumentReference Source="/a.fdoc"/></FixedDocumentSequence>',
    "a.fdoc": '<FixedDocument xmlns="http://schemas.microsoft.com/xps/2005/06"><PageContent Source="/a.fpage"/></FixedDocument>',
    "a.fpage": '<FixedPage xmlns="http://schemas.microsoft.com/xps/2005/06" xml:lang="en" Width="96" Height="96">'
        '<Path Data="M 0,0 L 96,0 96,96 0,96 Z" Fill="#ff0000"/></FixedPage>',
}


def ghostxps_check(d):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        with zipfile.ZipFile(Path(t) / "t.xps", "w") as z:
            for name, body in XPS.items():
                z.writestr(name, body)
        fetch.quiet([d / "gxpswin64.exe", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=ppmraw", "-r10", "-o", "t.ppm", "t.xps"], cwd=t, timeout=120)
        if b"\xff\0\0" * 10 not in (Path(t) / "t.ppm").read_bytes():
            raise FetchError("GhostXPS does not render pages")


# ---- ImageMagick ----

def imagemagick_install(got, dest):
    x = dest / "x"
    fetch.seven(got, x)
    # sRGB.icc stays out on purpose: it is a v4 perceptual profile that shifts colours
    take(x, dest, "**/magick.exe", "**/*.xml", "**/LICENSE.txt", "**/NOTICE.txt")
    shutil.rmtree(x)
    shutil.copy(ASSETS / "imagemagick/policy.xml", dest / "policy.xml")


def imagemagick_check(d):
    env = {"MAGICK_CONFIGURE_PATH": str(d)}
    fetch.quiet([d / "magick.exe", "-size", "8x8", "gradient:red-blue", "png:-"], timeout=120, env=env)
    if "HTTPS" not in fetch.quiet([d / "magick.exe", "-list", "policy"], timeout=120, env=env):
        raise FetchError("ImageMagick does not read the strict policy")


# ---- GIMP ----

GIMP_FILES = [
    r"bin\gimp-console.exe", r"bin\gimp-console,*.exe", r"bin\gimp-script-fu-interpreter*.exe", r"bin\gspawn-win64-helper*.exe",
    r"bin\*.dll", r"etc\fonts\*", r"etc\gimp\*", r"lib\babl-*\*.dll", r"lib\gegl-*\*.dll", r"lib\gegl-*\*.json", r"lib\girepository-*\*.typelib",
    r"lib\gimp\*\environ\default.env", r"lib\gimp\*\interpreters\gimp-script-fu*", r"lib\gimp\*\plug-ins\file-png\*.exe",
    r"lib\gimp\*\plug-ins\file-psd\*.exe", r"lib\gimp\*\plug-ins\file-tiff\*.exe", r"lib\gimp\*\plug-ins\script-fu\*.exe",
    r"share\gimp\*\gimp-release", r"share\gimp\*\images\gimp-*.png", r"share\gimp\*\images\sidrat.data", r"share\gimp\*\menus\*.ui",
    r"share\gimp\*\scripts\scriptfu-init\*", r"share\gimp\*\tags\gimp-tags-default.xml", r"share\glib-2.0\schemas\gschemas.compiled"]

GIMPRC = """
# local converter: no update checks, no history
(check-updates no)
(undo-levels 1)
(thumbnail-size none)
(save-document-history no)
(use-opencl no)
"""


def gimp_latest():
    found = []
    for r in json.loads(fetch.text("https://www.gimp.org/gimp_versions.json"))["STABLE"]:
        for w in r.get("windows", []):
            if re.fullmatch(r"gimp-[\d.]+-setup(-\d+)?\.exe", w["filename"]):
                found.append((version_key(w["filename"]), r["version"], w))
    if not found:
        raise FetchError("gimp.org lists no Windows installer")
    _, version, w = max(found, key=lambda f: f[0])
    series = ".".join(version.split(".")[:2])
    return Release(version, f"https://download.gimp.org/gimp/v{series}/windows/{w['filename']}", w["filename"], sha256=w["sha256"])


def pe(path):
    """(machine type, names of the DLLs it needs) of an exe or dll."""
    b = path.read_bytes()
    at = struct.unpack_from("<I", b, 60)[0]
    machine, sections, opt_size = struct.unpack_from("<HH12xH", b, at + 4)
    if machine != 0x8664:
        return machine, set()
    parts = [struct.unpack_from("<4I", b, at + 24 + opt_size + 40 * i + 8) for i in range(sections)]

    def where(rva):
        return next(rva - v + raw for size, v, raw_size, raw in parts if v <= rva < v + max(size, raw_size))

    needs, rva = set(), struct.unpack_from("<I", b, at + 24 + 120)[0]
    p = where(rva) if rva else 0
    while p and (name := struct.unpack_from("<I", b, p + 12)[0]):
        n = where(name)
        needs.add(b[n:b.index(0, n)].decode("ascii").lower())
        p += 20
    return machine, needs


def gimp_install(got, dest):
    # only the wanted files are written: the whole installer has 13,000
    fetch.inno(got, dest / "x", *(r"{app}" + "\\" + f for f in GIMP_FILES))
    # x64 and ARM64 copies share a name, and innounp numbers them: name,1.dll name,2.dll. Data files are the same in both
    app, needs = dest / "x/{app}", {}
    for p in sorted(app.rglob("*")):
        if not p.is_file():
            continue
        real = p.with_name(re.sub(r",\d+(?=\.|$)", "", p.name))
        if p.suffix in (".dll", ".exe"):
            machine, dlls = pe(p)
            if machine != 0x8664:
                p.unlink()
                continue
            needs[real] = dlls
        if real != p and real.exists():
            p.unlink()
        elif real != p:
            os.replace(p, real)
    fetch.prune(app, "lib/gegl-*/*-load.dll", "lib/gegl-*/*-save.dll", "lib/gegl-*/*-display.dll")
    # drop the libraries that only removed plug-ins used
    bins = {p.name.lower(): p for p in (app / "bin").glob("*.dll")}
    todo, keep = [p for p in needs if p.is_file() and p not in bins.values()], set()
    while todo:
        for d in needs[todo.pop()]:
            if d in bins and d not in keep:
                keep.add(d)
                todo.append(bins[d])
    for name, p in bins.items():
        if name not in keep:
            p.unlink()
    take(app, dest, "bin", "etc", "lib", "share")
    shutil.rmtree(dest / "x")
    with open(next((dest / "etc/gimp").glob("*/gimprc")), "a", encoding="utf-8") as f:
        f.write(GIMPRC)
    shutil.copytree(ASSETS / "gimp", dest / "profile")
    # the first start asks every plug-in what it does; keeping that list saves the time later
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        gimp_run(dest, t, "(gimp-quit 0)")
        shutil.copy(Path(t) / "profile/pluginrc", dest / "profile")


@contextlib.contextmanager
def babl_folder():
    """GIMP's colour library always makes this folder in the user's AppData. Remove it if it was not there before."""
    p = Path(os.environ["LOCALAPPDATA"]) / "babl-0.1"
    before = p.exists()
    try:
        yield
    finally:
        if not before:
            with contextlib.suppress(OSError):
                (p / "babl-fishes.txt").unlink(missing_ok=True)
                p.rmdir()


def gimp_run(d, t, script):
    home = Path(t) / "profile"
    shutil.copytree(d / "profile", home, dirs_exist_ok=True)
    with babl_folder():
        return fetch.quiet([d / "bin/gimp-console.exe", "-n", "-i", "-d", "-f", "--batch-interpreter", "plug-in-script-fu-eval", "-b", script, "--quit"],
                           cwd=t, timeout=600, ok=range(256), env={
            "GIMP3_DIRECTORY": str(home), "DBUS_SESSION_BUS_ADDRESS": "null:", "GIO_USE_VFS": "local", "GSETTINGS_BACKEND": "memory",
            "FONTCONFIG_FILE": str(home / "fonts.conf"), "XDG_CACHE_HOME": str(home / "cache"), "TEMP": str(t), "TMP": str(t)})


def gimp_check(d):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        base = Path(t).as_posix()
        out = gimp_run(d, t, f"""(let* ((image (car (gimp-image-new 8 8 RGB))) (layer (car (gimp-layer-new image "a" 8 8 RGB-IMAGE 100 LAYER-MODE-NORMAL))))
            (gimp-image-insert-layer image layer 0 0)
            (gimp-file-save RUN-NONINTERACTIVE image "{base}/t.xcf")
            (let* ((again (car (gimp-file-load RUN-NONINTERACTIVE "{base}/t.xcf"))))
              (gimp-file-save RUN-NONINTERACTIVE again "{base}/t.png")
              (gimp-file-save RUN-NONINTERACTIVE again "{base}/t.psd")))""")
        for name in ("t.png", "t.psd"):
            if not (Path(t) / name).is_file():
                raise FetchError(f"GIMP did not write {name}: {out[-500:]}")


# ---- DjVuLibre ----

def djvulibre_latest():
    feed = fetch.text("https://sourceforge.net/projects/djvu/rss?path=/DjVuLibre_Windows")
    found = re.findall(r"<title><!\[CDATA\[(/DjVuLibre_Windows/[^\]]*/(DjVuLibre-([\d.]+)_DjView[^/\]]*_Setup\.exe))\]\]></title>"
                       r"(?:(?!</item>).)*?<media:hash algo=\"md5\">(\w{32})<", feed, re.S)
    if not found:
        raise FetchError("the SourceForge file list has no DjVuLibre installer")
    path, name, version, md5 = max(found, key=lambda f: version_key(f[2]))
    return Release(version, "https://downloads.sourceforge.net/project/djvu" + quote(path), name, md5=md5)


def vc_runtime(redist, dest, names):
    """Copy 32-bit Microsoft runtime DLLs: from Windows, else out of the redistributable that DjVuLibre ships."""
    system = Path(os.environ["SystemRoot"]) / "SysWOW64"
    if all((system / n).is_file() for n in names):
        for n in names:
            shutil.copyfile(system / n, dest / n)
        return
    fetch.signed_by(redist, "Microsoft Corporation")
    # the installer is never run: its cabinets are appended to the exe, and one of them holds the DLLs' cabinet
    data, x = redist.read_bytes(), redist.parent / "vc"
    x.mkdir()
    for m in re.finditer(rb"MSCF\0\0\0\0", data):
        size = struct.unpack_from("<I", data, m.end())[0]
        if 1000 < size <= len(data) - m.start():
            (x / "part.cab").write_bytes(data[m.start():m.start() + size])
            fetch.seven(x / "part.cab", x / "in")
    for p in sorted((x / "in").iterdir()):
        with open(p, "rb") as f:
            if f.read(4) == b"MSCF":
                fetch.seven(p, dest, *names)
    if not all((dest / n).is_file() for n in names):
        raise FetchError("DjVuLibre needs the 32-bit Microsoft Visual C++ runtime. Install vc_redist.x86.exe from "
                         "https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist and try again")


def djvulibre_install(got, dest):
    x = dest / "x"
    fetch.seven(got, x)
    take(x, dest, "ddjvu.exe", "djvudump.exe", "djvused.exe", "djvutxt.exe", "libdjvulibre.dll", "libjpeg*.dll", "libtiff*.dll",
         "libz*.dll", "COPYING*")
    vc_runtime(x / "vcredist_x86.exe", dest, ["vcruntime140.dll", "msvcp140.dll"])
    shutil.rmtree(x)


def djvulibre_check(d):
    # a one-page file made of only a header is enough to see all of the libraries load
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        info = b"INFO" + struct.pack(">I", 10) + struct.pack(">HH", 8, 8) + b"\x18\x00\x2c\x01\x16\x01"
        page = Path(t) / "t.djvu"
        page.write_bytes(b"AT&TFORM" + struct.pack(">I", 4 + len(info)) + b"DJVU" + info)
        if "1" not in fetch.quiet([d / "djvused.exe", page, "-e", "n"], timeout=60):
            raise FetchError("djvused cannot read DjVu files")
        fetch.quiet([d / "djvudump.exe", page], timeout=60)
        fetch.quiet([d / "ddjvu.exe", "-format=pdf", page, Path(t) / "t.pdf"], timeout=60)


RECIPES = [
    Recipe(
        name="chromium", page="https://googlechromelabs.github.io/chrome-for-testing/", license="BSD-3-Clause and others", size_mb=125,
        latest=chromium_latest,
        tested=Release("159.0.8154.112", "https://storage.googleapis.com/chrome-for-testing-public/159.0.8154.112/win64/chrome-headless-shell-win64.zip",
                       "chrome-headless-shell-win64.zip", sha256="7ad3b156ffc0c19e6cb6ecb2767c00b4d97496425d1792688e1a98bed58e8ccd"),
        install=fetch.unzip, check=chromium_check),
    Recipe(
        name="ghostscript", page="https://ghostscript.com/releases/gsdnld.html", license=ARTIFEX, size_mb=63, needs=["7zip"],
        latest=lambda: fetch.github("ArtifexSoftware/ghostpdl-downloads", r"gs\d+w64\.exe"),
        tested=Release("gs10081", "https://github.com/ArtifexSoftware/ghostpdl-downloads/releases/download/gs10081/gs10081w64.exe", "gs10081w64.exe",
                       sha256="e661bfbbbbbd3935a5b6f26dd5e5856e3b1434288178a1132be1cdd5fc28adb8"),
        publisher="Artifex Software", install=ghostscript_install, check=ghostscript_check),
    Recipe(
        name="ghostxps", page="https://ghostscript.com/releases/gxpsdnld.html", license=ARTIFEX, size_mb=6,
        latest=lambda: fetch.github("ArtifexSoftware/ghostpdl-downloads", r"ghostxps-[\d.]+-win64\.zip"),
        tested=Release("gs10081", "https://github.com/ArtifexSoftware/ghostpdl-downloads/releases/download/gs10081/ghostxps-10.08.1-win64.zip",
                       "ghostxps-10.08.1-win64.zip", sha256="cba0088422b0a079089b64dd2598d2a34449ff34cbd460376ad735b1995610ba"),
        install=ghostxps_install,
        check=ghostxps_check),
    Recipe(
        name="imagemagick", page="https://imagemagick.org/download/", license="ImageMagick License", size_mb=12, needs=["7zip"],
        latest=lambda: fetch.github("ImageMagick/ImageMagick", r"ImageMagick-[\d.-]+-portable-Q16-HDRI-x64\.7z"),
        tested=Release("7.1.2-38", "https://github.com/ImageMagick/ImageMagick/releases/download/7.1.2-38/ImageMagick-7.1.2-38-portable-Q16-HDRI-x64.7z",
                       "ImageMagick-7.1.2-38-portable-Q16-HDRI-x64.7z", sha256="709ceb8d7284812a6f0cf9ab233467271a8e5ed8915cb5383afe91e4fd1da320"),
        install=imagemagick_install, check=imagemagick_check),
    Recipe(
        name="gimp", page="https://www.gimp.org/downloads/", license="GPL-3.0-or-later", size_mb=177, needs=["innounp"],
        latest=gimp_latest,
        tested=Release("3.2.8", "https://download.gimp.org/gimp/v3.2/windows/gimp-3.2.8-setup.exe", "gimp-3.2.8-setup.exe",
                       sha256="1d78874295661d791eaf149982e9b3564888631ea29186da5ff99e8114020a5b"),
        publisher="Jernej Simoncic",  # GIMP's Windows packager signs under his own name
        install=gimp_install, check=gimp_check),
    Recipe(
        name="djvulibre", page="https://djvu.sourceforge.net/", license="GPL-2.0-or-later", size_mb=23, needs=["7zip"],
        latest=djvulibre_latest,
        tested=Release("3.5.29", "https://downloads.sourceforge.net/project/djvu/DjVuLibre_Windows/3.5.29%2B4.12/DjVuLibre-3.5.29_DjView-4.12_Setup.exe",
                       "DjVuLibre-3.5.29_DjView-4.12_Setup.exe", sha256="92233fbf891c63f3fb7a0b5e1ce108baa4c29a40c89a442d1313f883aae84670"),
        install=djvulibre_install, check=djvulibre_check),
]

"""Vector, CAD, font, ebook and markup tools."""
import contextlib
import re
import shutil
import subprocess
import tarfile
import winreg

import fetch
from fetch import FetchError, Recipe, Release


def _find(pattern, page, what):
    m = re.search(pattern, page)
    if not m:
        raise FetchError(f"cannot find {what}; the page has changed")
    return m


def _lift(root, exe, dest):
    """Move the folder that holds exe to dest, whatever versioned folders it sits in."""
    found = next(root.rglob(exe), None)
    if found is None:
        raise FetchError(f"{exe} is not in the download; its layout has changed")
    for p in found.parents[exe.count("/")].iterdir():
        fetch.move(p, dest / p.name)


def _made(path, tool):
    if not path.is_file() or not path.stat().st_size:
        raise FetchError(f"{tool} started but wrote no file")


def _home(folder):
    """Keeps settings that a test run writes out of the user's profile."""
    return dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"), str(folder))


def _fonts_conf(dest):
    """Keep font lists in XDG_CACHE_HOME, which convert.py sets, instead of the user's AppData."""
    f = dest / "etc/fonts/fonts.conf"
    t, n = re.subn("<cachedir>LOCAL_APPDATA_FONTCONFIG_CACHE</cachedir>", '<cachedir prefix="xdg">fontconfig</cachedir>', f.read_text("utf-8"))
    if not n:
        raise FetchError("fonts.conf has changed")
    # these lie in the throwaway home of each run and would add a new list every time
    f.write_text(re.sub('<dir>~/[^<]*</dir>|<dir prefix="xdg">[^<]*</dir>', "", t), "utf-8")


SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><rect width="20" height="20" fill="#f00"/></svg>'


# ---- Inkscape ----

def _inkscape_latest():
    with fetch.open_url("https://inkscape.org/release/") as r:  # redirects to the current stable release
        version = _find(r"/release/inkscape-(\d[\d.]*)/", r.url, "the current Inkscape version")[1]
    page = fetch.text(f"https://inkscape.org/release/inkscape-{version}/windows/64-bit/compressed-7z/dl/")
    name = _find(r"/gallery/item/\d+/(inkscape-[\w.-]+\.7z)", page, "the Inkscape download")[1]
    sums = _find(r'https://media\.inkscape\.org/[^"]+\.sha256', page, "the Inkscape checksum")[0]
    sha = _find(r"\b[0-9a-f]{64}\b", fetch.text(sums), "the Inkscape checksum")[0]
    return Release(version, "https://media.inkscape.org/dl/resources/file/" + name, name, sha256=sha)


def _inkscape_install(got, dest):
    fetch.seven(got, got.parent / "x")
    _lift(got.parent / "x", "bin/inkscape.exe", dest)
    fetch.prune(dest, "*.bat", "bin/gdb.exe", "bin/*.bat", "bin/inkview.*", "include", "lib/aspell*", "lib/cmake", "lib/*.a",
                "lib/pkgconfig", "lib/tcl*", "lib/tk*", "share/gdb", "share/gtksourceview*", "share/locale",
                *(f"share/inkscape/{d}" for d in ("doc", "examples", "screens", "symbols", "tutorials")))
    # menu entries of extensions; only the CGM reader is needed
    for p in (dest / "share/inkscape/extensions").glob("*.inx"):
        if p.name != "cgm_input.inx":
            p.unlink()
    _fonts_conf(dest)


def _inkscape_check(d):
    t = d.parent
    (t / "t.svg").write_text(SVG, "utf-8")
    fetch.quiet([d / "bin/inkscape.exe", f"--export-filename={t / 't.pdf'}", t / "t.svg"], timeout=300, cwd=t,
                env={**_home(t), "INKSCAPE_PROFILE_DIR": str(t / "profile")})
    _made(t / "t.pdf", "Inkscape")
    if not (d / "share/inkscape/extensions/cgm_input.inx").is_file():
        raise FetchError("this Inkscape has no CGM reader")


# ---- FontForge ----

def _fontforge_install(got, dest):
    fetch.inno(got, got.parent / "x")
    _lift(got.parent / "x", "bin/ffpython.exe", dest)
    fetch.prune(dest, "*.bat", "run_fontforge.exe", "CHANGELOG.txt", "README.txt", "lib/tcl*", "lib/tk*", "share/locale")
    _fonts_conf(dest)


def _fontforge_check(d):
    t = d.parent
    (t / "t.py").write_text("import sys, fontforge\nf = fontforge.font()\ng = f.createChar(65)\np = g.glyphPen()\n"
                            "p.moveTo((0, 0)); p.lineTo((0, 500)); p.lineTo((500, 0)); p.closePath()\np = None\n"
                            "f.generate(sys.argv[1])\n", "utf-8")
    fetch.quiet([d / "bin/ffpython.exe", "-I", t / "t.py", t / "t.ttf"], timeout=300, cwd=t, env=_home(t))
    _made(t / "t.ttf", "FontForge")


# ---- UniConvertor ----

def _uniconvertor_latest():
    # the project publishes no checksum and does not sign its files
    page = fetch.text("https://sk1project.net/uc2/download/")
    m = _find(r'https://downloads\.sk1project\.net/[^"]+/(uniconvertor-([\w.]+)-win64_headless\.msi)', page, "the UniConvertor download")
    return Release(m[2], m[0], m[1])


def _uniconvertor_install(got, dest):
    fetch.msi(got, got.parent / "x")
    _lift(got.parent / "x", "uniconvertor.exe", dest)


def _uniconvertor_check(d):
    t = d.parent
    (t / "t.svg").write_text(SVG, "utf-8")
    fetch.quiet([d / "uniconvertor.exe", "t.svg", "t.pdf"], timeout=300, cwd=t, env=_home("."))  # Python 2 fails on an accented home
    _made(t / "t.pdf", "UniConvertor")


# ---- ODA File Converter ----

ODA = "https://www.opendesign.com/guestfiles/get?filename=ODAFileConverter_QT6_vc16_amd64dll.msi"


def _oda_latest():
    if "ODAFileConverter_QT6_vc16_amd64dll.msi" not in fetch.text("https://www.opendesign.com/guestfiles/oda_file_converter"):
        raise FetchError("the ODA download page has changed")
    # ODA keeps one address for every version; the storage server it leads to names the version
    with fetch.open_url(ODA) as r:
        version = _find(r"amd64dll_([\d.]+)\.msi", r.url, "the ODA File Converter version")[1]
        build = r.headers.get("ETag", "").strip('"')[:8]
    # the part after # is never sent, it only makes a new build look new
    return Release(version, f"{ODA}#{version}-{build}", "ODAFileConverter.msi")


@contextlib.contextmanager
def oda_key():
    """The converter leaves an empty registry key behind. Take it away again if it was not there before."""
    key = r"Software\ODA"

    def there():
        with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
            return True

    before = there()
    try:
        yield
    finally:
        if not before:
            with contextlib.suppress(OSError):  # Windows refuses to delete a key that holds other keys
                for k in (key + r"\ODAFileConverter", key):
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, k)


def _oda_install(got, dest):
    fetch.msi(got, got.parent / "x")
    _lift(got.parent / "x", "ODAFileConverter.exe", dest)
    fetch.prune(dest, "*.msi")


def _oda_check(d):
    t = d.parent
    for n in ("in", "out"):
        (t / n).mkdir()
    (t / "in/t.dxf").write_text("0\nSECTION\n2\nENTITIES\n0\nLINE\n8\n0\n10\n0\n20\n0\n11\n9\n21\n9\n0\nENDSEC\n0\nEOF\n", "ascii")
    with oda_key():
        fetch.quiet([d / "ODAFileConverter.exe", t / "in", t / "out", "ACAD2018", "DWG", "0", "1", "*.dxf"], timeout=300, cwd=t)
    _made(t / "out/t.dwg", "ODA File Converter")


# ---- libeot, a Linux program run through WSL ----

def wsl_distro():
    """Name of an installed WSL distribution that can run Debian programs, the default one first, or None."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as k:
            first = winreg.QueryValueEx(k, "DefaultDistribution")[0]
            ids = sorted((winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])), key=lambda i: i != first)
            names = []
            for i in ids:
                try:
                    with winreg.OpenKey(k, i) as sub:
                        names.append(winreg.QueryValueEx(sub, "DistributionName")[0])
                except OSError:
                    pass
    except OSError:
        return None
    for name in names:
        try:
            # Docker's own distributions and Alpine have no glibc
            r = subprocess.run(["wsl.exe", "-d", name, "--exec", "test", "-e", "/lib64/ld-linux-x86-64.so.2"], timeout=120,
                               capture_output=True, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            return name
    return None


def eot2ttf(distro, folder, source, target):
    """Command that runs folder/eot2ttf. Start it in the folder of source and target."""
    wsl = [f"/mnt/{p.drive[0].lower()}{p.as_posix()[2:]}" for p in (folder.resolve(), source.resolve(), target.resolve())]
    return ["wsl.exe", "-d", distro, "--exec", "env", f"LD_LIBRARY_PATH={wsl[0]}", f"{wsl[0]}/eot2ttf", *wsl[1:]]


def _deb(package):
    page = fetch.text(f"https://packages.debian.org/sid/amd64/{package}/download")
    name = _find(rf"\b{package}_([\w.+~-]+)_amd64\.deb", page, f"the {package} package")
    sha = _find(r"\b[0-9a-f]{64}\b", page, f"the {package} checksum")[0]
    return Release(name[1], "https://deb.debian.org/debian/pool/main/libe/libeot/" + name[0], name[0], sha256=sha)


# Debian deletes old versions from its mirrors, its snapshot archive keeps them
SNAPSHOT = "https://snapshot.debian.org/archive/debian/20261121T023257Z/pool/main/libe/libeot/"
EOT2TTF = Release("0.0.4-3", SNAPSHOT + "eot2ttf_0.0.4-3_amd64.deb", "eot2ttf_0.0.4-3_amd64.deb",
                  sha256="0e768b20bc87d24de7c5018c8a9d28d9622152bac889f5930bdd1bc43fd42a68")
LIBEOT0 = Release("0.0.4-3", SNAPSHOT + "libeot0_0.0.4-3_amd64.deb", "libeot0_0.0.4-3_amd64.deb",
                  sha256="b7e3d75743151f915395e2c630d569c0008587f7be5a1b3763ca5503c1c75e2c")


def _libeot_install(got, dest):
    # the program and its library are two packages of the same version
    lib = LIBEOT0 if got.name == EOT2TTF.file else _deb("libeot0")
    if lib.file != got.name.replace("eot2ttf", "libeot0"):
        raise FetchError("Debian has different versions of eot2ttf and libeot0 right now")
    other = fetch.download(lib, got.parent)
    fetch.scan(other)
    for deb, wanted, name in ((got, r".*/bin/eot2ttf", "eot2ttf"), (other, r".*/libeot\.so\.0[.\d]*", "libeot.so.0"),
                              (other, r".*/copyright", "copyright")):
        x = got.parent / deb.stem
        if not x.exists():
            fetch.seven(deb, x)
        with tarfile.open(next(x.glob("data.tar*"))) as t:
            m = next((m for m in t if m.isfile() and re.fullmatch(wanted, m.name)), None)
            if m is None:
                raise FetchError(f"{deb.name} has no {name}")
            (dest / name).write_bytes(t.extractfile(m).read())


def _libeot_check(d):
    distro = wsl_distro()
    if not distro:
        raise FetchError("there is no WSL distribution that can run it")
    bad = d.parent / "t.eot"
    bad.write_bytes(b"not a font")
    r = subprocess.run(eot2ttf(distro, d, bad, d.parent / "t.ttf"), capture_output=True, stdin=subprocess.DEVNULL, timeout=120,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    said = (r.stdout + r.stderr).decode("utf-8", "replace")
    if r.returncode in (126, 127) or "GLIBC" in said:  # the shell could not start it
        raise FetchError(f"eot2ttf does not run in {distro}: {said.strip()[-300:]}")


# ---- calibre ----

def _calibre_install(got, dest):
    fetch.msi(got, got.parent / "x")
    _lift(got.parent / "x", "ebook-convert.exe", dest)
    for p in dest.glob("*.exe"):
        if p.name not in ("ebook-convert.exe", "ebook-meta.exe", "calibre-parallel.exe"):
            p.unlink()
    # grammar checker data, text-to-speech data and browser developer tools
    fetch.prune(dest, "app/resources/langtool", "app/share", "app/resources/qtwebengine_devtools_resources.pak")


def _calibre_check(d):
    t = d.parent
    (t / "t.txt").write_text("Chapter 1\n\nHello.\n", "utf-8")
    fetch.quiet([d / "ebook-convert.exe", t / "t.txt", t / "t.epub"], timeout=600, cwd=t,
                env={"CALIBRE_CONFIG_DIRECTORY": str(t / "cfg"), "CALIBRE_CACHE_DIRECTORY": str(t / "cfg/cache"), "CALIBRE_TEMP_DIR": str(t)})
    _made(t / "t.epub", "calibre")


# ---- pandoc ----

def _pandoc_install(got, dest):
    fetch.unzip(got, got.parent / "x")
    _lift(got.parent / "x", "pandoc.exe", dest)
    fetch.signed_by(dest / "pandoc.exe", "SignPath Foundation")  # the signer named in pandoc's code signing policy
    for p in dest.iterdir():
        if p.name not in ("pandoc.exe", "COPYRIGHT.txt"):
            shutil.rmtree(p) if p.is_dir() else p.unlink()


def _pandoc_check(d):
    (d.parent / "t.md").write_text("# Title\n\n*hello*\n", "utf-8")
    if "<em>hello</em>" not in fetch.quiet([d / "pandoc.exe", d.parent / "t.md", "-t", "html"], timeout=120):
        raise FetchError("pandoc gave a wrong result")


RECIPES = [
    Recipe(
        name="inkscape", page="https://inkscape.org/release/", license="GPL-3.0-or-later", size_mb=105, needs=["7zip"],
        latest=_inkscape_latest,
        tested=Release("1.4.4", "https://media.inkscape.org/dl/resources/file/inkscape-1.4.4_2026-05-05_dcaf3e7-x64_mHK170m.7z",
                       "inkscape-1.4.4_2026-05-05_dcaf3e7-x64_mHK170m.7z",
                       sha256="c4dbd64a92628abe7d7316c43f9325396e4d48417866027ee3d993d4f5b54c6a"),
        install=_inkscape_install, check=_inkscape_check),
    Recipe(
        name="fontforge", page="https://fontforge.org/en-US/downloads/windows/", license="GPL-3.0-or-later with BSD parts", size_mb=30,
        needs=["innounp"],
        latest=lambda: fetch.github("fontforge/fontforge", r"FontForge-[\d-]+-Windows-x64\.exe"),
        tested=Release("20251009", "https://github.com/fontforge/fontforge/releases/download/20251009/FontForge-2025-10-09-Windows-x64.exe",
                       "FontForge-2025-10-09-Windows-x64.exe", sha256="548523f08834e344bda69abb759e30c0f84a1a5ef9a5e965eb946d86a11118a3"),
        install=_fontforge_install, check=_fontforge_check),
    Recipe(
        name="uniconvertor", page="https://sk1project.net/uc2/download/", license="AGPL-3.0", size_mb=28,
        latest=_uniconvertor_latest,
        tested=Release("2.0rc5", "https://downloads.sk1project.net/uc2/MS_Windows/uniconvertor-2.0rc5-win64_headless.msi",
                       "uniconvertor-2.0rc5-win64_headless.msi", sha256="935ead2951f1cf85e220bd9bca498865366fb26e098e39f7ddea9206e8406829"),
        install=_uniconvertor_install, check=_uniconvertor_check),
    Recipe(
        name="oda", page="https://www.opendesign.com/guestfiles/oda_file_converter", license="proprietary, free to use", size_mb=32,
        latest=_oda_latest, publisher="OPEN DESIGN ALLIANCE",
        notice="ODA File Converter is proprietary and free to use. Check the Open Design Alliance's terms before using it at work.",
        tested=Release("27.11", ODA, "ODAFileConverter.msi", sha256="1ce13e0e51f76b8d27e6fd0773a24a1e0dd5913d09f2010c0df902f2493a8c70"),
        install=_oda_install, check=_oda_check),
    Recipe(
        name="linux/libeot", page="https://packages.debian.org/sid/eot2ttf", license="MPL-2.0", size_mb=1, needs=["7zip"],
        latest=lambda: _deb("eot2ttf"), tested=EOT2TTF, install=_libeot_install, check=_libeot_check),
    Recipe(
        name="calibre", page="https://calibre-ebook.com/download_windows", license="GPL-3.0", size_mb=283, publisher="Kovid Goyal",
        latest=lambda: fetch.github("kovidgoyal/calibre", r"calibre-64bit-[\d.]+\.msi"),
        tested=Release("v9.21.0", "https://github.com/kovidgoyal/calibre/releases/download/v9.21.0/calibre-64bit-9.21.0.msi",
                       "calibre-64bit-9.21.0.msi", sha256="7cf0b104dc427adebd89284b6d3324da687be29a14a956ec734c14557d9d682c"),
        install=_calibre_install, check=_calibre_check),
    Recipe(
        name="pandoc", page="https://pandoc.org/installing.html", license="GPL-2.0-or-later", size_mb=40,
        latest=lambda: fetch.github("jgm/pandoc", r"pandoc-[\d.]+-windows-x86_64\.zip"),
        tested=Release("3.15", "https://github.com/jgm/pandoc/releases/download/3.15/pandoc-3.15-windows-x86_64.zip",
                       "pandoc-3.15-windows-x86_64.zip", sha256="e2a4ef90759932b574f4e4afcf624b7f8b9b14cbba8744e86266a9096d351247"),
        install=_pandoc_install, check=_pandoc_check),
]

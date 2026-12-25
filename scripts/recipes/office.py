"""LibreOffice, and the Java reader for Hangul (.hwp) files that runs inside it."""
import json
import re
import shutil
from pathlib import Path

import fetch
from fetch import FetchError, Recipe, Release

ASSETS = Path(__file__).resolve().parents[2] / "assets/libreoffice"
STABLE = "https://download.documentfoundation.org/libreoffice/stable/"
ZULU = "https://api.azul.com/metadata/v1/zulu/packages/"


# ---- LibreOffice ----

def _lo_latest():
    found = re.findall(r'href="(\d+\.\d+\.\d+)/"', fetch.text(STABLE))
    if not found:
        raise FetchError("the LibreOffice download page lists no versions")
    v = max(found, key=lambda s: [int(x) for x in s.split(".")])
    file = f"LibreOffice_{v}_Win_x86-64.msi"
    url = f"{STABLE}{v}/win/x86_64/{file}"
    sha = re.match(r"[0-9a-f]{64}\b", fetch.text(url + ".sha256"))
    if not sha:
        raise FetchError(f"no published checksum for {file}")
    return Release(v, url, file, sha256=sha[0])


def _job(lo, profile, src, out, java=None):
    """One conversion through the same helper the handlers use."""
    jf = out.with_suffix(".json")
    jf.write_text(json.dumps(dict(src=str(src), out=str(out), fmt=out.suffix[1:], profile=str(profile), java=bool(java),
                                  timeout=600, page_size=None, margin=None, landscape=None)), "utf-8")
    fetch.quiet([lo / "program/python.exe", fetch.HERE / "handlers/_office_lo.py", jf],
                env={"JAVA_HOME": str(java)} if java else None)


def _lo_install(got, dest):
    raw = got.parent / "raw"
    fetch.say("unpacking LibreOffice, which can take 10 to 20 minutes on a busy PC")
    fetch.msi(got, raw)
    for p in ("program", "share", "presets", "LICENSE.html", "license.txt", "NOTICE", "CREDITS.fodt"):
        if (raw / p).exists():
            fetch.move(raw / p, dest / p)
    # the installer would put these two groups into the Windows folders
    for p in (raw / "System64").glob("*.dll"):
        fetch.move(p, dest / "program" / p.name)
    if not (dest / "program/vcruntime140.dll").exists():
        raise FetchError("the LibreOffice package no longer holds the Visual C++ runtime where it is expected")
    fetch.move(raw / "Fonts", dest / "share/fonts/truetype")
    fetch.prune(dest, "program/updater.*", "program/update_service.exe", "program/minidump_upload.exe", "program/mar.exe",
                "program/quickstart.exe", "program/senddoc.exe", "share/extensions/nlpsolver", "share/extensions/wiki-publisher",
                *(f"share/extensions/dict-*/{x}" for x in ("pythonpath", "help", "dialog", "icon", "icons", "images", "*.py", "*.components")))
    for m in dest.glob("share/extensions/dict-*/META-INF/manifest.xml"):  # dictionaries only, not their grammar scripts
        t = m.read_text("utf-8")
        m.write_text(re.sub(r"<manifest:file-entry\b[^>]*?(?:/>|>\s*</manifest:file-entry>)",
                            lambda e: e[0] if "dictionaries.xcu" in e[0] else "", t), "utf-8")
    # a first job with the locked-down settings registers the dictionaries, so later starts are quick
    user, note = dest / "profile/user", got.parent / "first.txt"
    user.mkdir(parents=True)
    shutil.copy(ASSETS / "registrymodifications.xcu", user)
    note.write_text("first start", "utf-8")
    for _ in range(3):  # it stops once with code 81 to ask for a restart
        fetch.quiet([dest / "program/soffice.bin", "--headless", "--norestore", "--nofirststartwizard",
                     "-env:UserInstallation=" + user.parent.as_uri(), "--convert-to", "pdf", "--outdir", got.parent, note],
                    ok=(0, 81), env={"SAL_DISABLE_WATCHDOG": "1"})
        if (got.parent / "first.pdf").exists():
            break
    else:
        raise FetchError("LibreOffice does not start")
    if "DisableMacrosExecution" not in (user / "registrymodifications.xcu").read_text("utf-8"):
        raise FetchError("LibreOffice did not keep the locked-down settings")
    fetch.prune(user, ".lock", "crash", "backup", "pack", "gallery", "autotext", "database")


def _lo_check(dest):
    src, out = dest.parent / "test.txt", dest.parent / "test.pdf"
    src.write_text("LibreOffice works", "utf-8")
    shutil.copytree(dest / "profile", dest.parent / "test")
    _job(dest, dest.parent / "test", src, out)
    if not out.read_bytes().startswith(b"%PDF"):
        raise FetchError("LibreOffice made no PDF")


# ---- Java and the Hangul reader ----

def _zulu_latest():
    query = ("?os=windows&arch=x64&archive_type=zip&java_package_type=jre&javafx_bundled=false&latest=true"
             "&release_status=ga&availability_types=CA&support_term=lts&page_size=100")
    found = [p for p in json.loads(fetch.text(ZULU + query)) if re.fullmatch(r"zulu[\d.]+-ca-jre[\d.]+-win_x64\.zip", p["name"])]
    if not found:
        raise FetchError("Azul lists no Java runtime for Windows")
    p = json.loads(fetch.text(ZULU + max(found, key=lambda p: p["java_version"])["package_uuid"]))
    return Release(".".join(map(str, p["java_version"])), p["download_url"], p["name"], sha256=p["sha256_hash"])


def _zulu_install(got, dest):
    fetch.unzip(got, got.parent / "x")
    for p in next((got.parent / "x").glob("zulu*")).iterdir():
        fetch.move(p, dest / p.name)
    fetch.signed_by(dest / "bin/java.exe", "Azul Systems")


def _hwp_install(got, dest):
    """Register the extension in a copy of the clean profile and keep only what that added."""
    lo, profile = fetch.TOOLS / "libreoffice", got.parent / "profile"
    shutil.copytree(lo / "profile", profile)
    fetch.quiet([lo / "program/unopkg.com", "add", "--suppress-license", "-env:UserInstallation=" + profile.as_uri(), got],
                env={"JAVA_HOME": str(fetch.TOOLS / "java-jre")})
    if not list(profile.glob("user/uno_packages/cache/uno_packages/*/*/H2Orestart.jar")):
        raise FetchError("LibreOffice did not accept the H2Orestart extension")
    (dest / "user").mkdir()
    fetch.move(profile / "user/uno_packages", dest / "user/uno_packages")


def _hwp_check(dest):
    lo, profile, out = fetch.TOOLS / "libreoffice", dest.parent / "test", dest.parent / "test.txt"
    shutil.copytree(lo / "profile", profile)
    shutil.copytree(dest / "user", profile / "user", dirs_exist_ok=True)
    # check.hwp is testHWP_5.0.hwp from Apache Tika's test documents (Apache-2.0)
    _job(lo, profile, ASSETS / "check.hwp", out, java=fetch.TOOLS / "java-jre")
    if not out.read_text("utf-8-sig").strip():
        raise FetchError("H2Orestart read no text from its test document")


RECIPES = [
    Recipe(
        name="libreoffice", page="https://www.libreoffice.org/download/download-libreoffice/", license="MPL-2.0", size_mb=359,
        latest=_lo_latest,
        # the stable folder drops old versions, the archive keeps this same file under its build number
        tested=Release("26.8.4", "https://downloadarchive.documentfoundation.org/libreoffice/old/26.8.4.1/win/x86_64/"
                       "LibreOffice_26.8.4.1_Win_x86-64.msi", "LibreOffice_26.8.4.1_Win_x86-64.msi",
                       sha256="ee44cbdb322e78eb730ccc4f6a3363443f71918b8ac7970dd3297a44da4588db"),
        publisher="The Document Foundation", install=_lo_install, check=_lo_check),
    Recipe(  # used for .hwp files only
        name="libreoffice-hwp", page="https://github.com/ebandal/H2Orestart", license="GPL-3.0", size_mb=1,
        latest=lambda: fetch.github("ebandal/H2Orestart", r"H2Orestart\.oxt"),
        tested=Release("v0.9.0", "https://github.com/ebandal/H2Orestart/releases/download/v0.9.0/H2Orestart.oxt", "H2Orestart.oxt",
                       sha256="3d7e14753931e3d775e6b6bb2346dcf6c79386cf7eaf6360d12825cb58514708"),
        needs=["libreoffice", "java-jre"], install=_hwp_install, check=_hwp_check),
    Recipe(
        name="java-jre", page="https://www.azul.com/downloads/", license="GPL-2.0 with Classpath Exception", size_mb=56,
        latest=_zulu_latest,
        tested=Release("25.0.5.1", "https://cdn.azul.com/zulu/bin/zulu25.38.201-ca-jre25.0.5.1-win_x64.zip",
                       "zulu25.38.201-ca-jre25.0.5.1-win_x64.zip",
                       sha256="6c2c84c1541ea2db58bf15387454b21911505ede8d02cfcb7afba2de680ae379"),
        install=_zulu_install,
        check=lambda d: fetch.quiet([d / "bin/java.exe", "-version"])),
]

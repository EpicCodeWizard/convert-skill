"""7-Zip and the Inno Setup unpacker, which other recipes use to open their downloads."""
import shutil

import fetch
from fetch import Recipe, Release


def _seven_install(got, dest):
    # 7zr.exe is the official single-file unpacker; it opens the installer without running it
    small = fetch.download(SEVENZR, got.parent)
    fetch.scan(small)
    fetch.quiet([small, "x", "-y", f"-o{dest}", got, "7z.exe", "7z.dll", "License.txt"])


SEVENZR = Release("26.06", "https://github.com/ip7z/7zip/releases/download/26.06/7zr.exe", "7zr.exe", sha256="e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc")


def _inno_install(got, dest):
    fetch.unzip(got, dest / "x")
    shutil.move(str(next((dest / "x").rglob("innounp.exe"))), dest / "innounp.exe")
    shutil.rmtree(dest / "x")


RECIPES = [
    Recipe(
        name="7zip", page="https://www.7-zip.org/download.html", license="LGPL-2.1-or-later with unRAR restriction", size_mb=3,
        latest=lambda: fetch.github("ip7z/7zip", r"7z\d+-x64\.exe"),
        tested=Release("26.06", "https://github.com/ip7z/7zip/releases/download/26.06/7z2606-x64.exe", "7z2606-x64.exe",
                       sha256="9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec"),
        install=_seven_install,
        check=lambda d: fetch.quiet([d / "7z.exe", "i"])),
    Recipe(
        name="innounp", page="https://github.com/jrathlev/InnoUnpacker-Windows-GUI", license="GPL-3.0", size_mb=1,
        latest=lambda: fetch.github("jrathlev/InnoUnpacker-Windows-GUI", r"innounp-2\.zip"),
        tested=Release("ui_2_2_14", "https://github.com/jrathlev/InnoUnpacker-Windows-GUI/releases/download/ui_2_2_14/innounp-2.zip",
                       "innounp-2.zip", sha256="078ddb005aa17e669f0b5545980bff92200f7401418174172dca0d75f9e5d8f0"),
        install=_inno_install,
        check=lambda d: fetch.quiet([d / "innounp.exe"], ok=(0, 1))),
]

"""Maintainers: writes scripts/packages.json, the hash-pinned Python packages. python make_packages.py"""
import json
import re
import urllib.request
from pathlib import Path

PY = 14
# version, what it needs here (not everything upstream lists), importable names
WANT = {
    "acefile": ("0.6.14", [], ["acefile"]),
    "brotli": ("1.2.1", [], ["brotli"]),
    "certifi": ("2026.11.20", [], ["certifi"]),
    "et-xmlfile": ("2.0.0", [], ["et_xmlfile"]),
    "ezdxf": ("1.4.5", ["pyparsing", "typing-extensions", "numpy", "fonttools"], ["ezdxf"]),
    "fonttools": ("4.69.1", ["brotli"], ["fontTools"]),
    "img2pdf": ("0.6.3", ["pillow", "pikepdf"], ["img2pdf"]),
    "inflate64": ("1.0.4", [], ["inflate64"]),
    "lxml": ("6.2.1", [], ["lxml"]),
    "multivolumefile": ("0.2.3", [], ["multivolumefile"]),
    "numpy": ("2.4.6", [], ["numpy"]),
    "openpyxl": ("3.1.5", ["et-xmlfile"], ["openpyxl"]),
    "packaging": ("26.4", [], ["packaging"]),
    "pikepdf": ("10.19.0", ["pillow", "lxml", "packaging"], ["pikepdf"]),
    "pillow": ("13.0.0", [], ["PIL"]),
    "psutil": ("7.2.2", [], ["psutil"]),
    "py7zr": ("1.1.4", ["texttable", "pycryptodomex", "brotli", "psutil", "pyppmd", "pybcj", "multivolumefile", "inflate64"], ["py7zr"]),
    "pybcj": ("1.0.8", [], ["bcj"]),
    "pycryptodomex": ("3.24.2", [], ["Cryptodome"]),
    "pymupdf": ("2.3", [], ["pymupdf", "fitz"]),
    "pyogrio": ("0.13.0", ["certifi", "numpy", "packaging"], ["pyogrio"]),
    "pyparsing": ("3.3.4", [], ["pyparsing"]),
    "pypdfium2": ("5.16.0", [], ["pypdfium2"]),
    "pyppmd": ("1.3.3", [], ["pyppmd"]),
    "python-lzo": ("1.17", [], ["lzo"]),
    "pywin32": ("312", [], ["pythoncom", "win32com", "win32event"]),
    "texttable": ("1.7.6", [], ["texttable"]),
    "typing-extensions": ("4.16.0", [], ["typing_extensions"]),
    "websocket-client": ("1.9.2", [], ["websocket"]),
}


def fits(name):
    py, abi, plat = name[:-4].split("-")[-3:]
    if plat != "any" and "win_amd64" not in plat:
        return 0
    if f"cp3{PY}" in py.split(".") and abi == f"cp3{PY}":
        return 3
    m = re.match(r"cp3(\d+)", py)
    if "abi3" in abi and m and int(m[1]) <= PY:
        return 2
    return 1 if "py3" in py.split(".") and abi == "none" else 0


def main():
    out = {"python": f"3.{PY}", "packages": {}, "modules": {}}
    for name, (ver, needs, mods) in WANT.items():
        files = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{ver}/json", timeout=60))["urls"]
        wheels = [f for f in files if f["filename"].endswith(".whl") and fits(f["filename"])]
        pick = max(wheels, key=lambda f: fits(f["filename"])) if wheels else None
        extra = {}
        if not pick:  # only a source package, taken as plain modules
            pick, extra = next(f for f in files if f["filename"].endswith(".tar.gz")), {"files": ["acefile.py"]}
        out["packages"][name] = {"version": ver, "url": pick["url"], "sha256": pick["digests"]["sha256"], "requires": needs, **extra}
        out["modules"].update(dict.fromkeys(mods, name))
    path = Path(__file__).resolve().parent.parent / "scripts/packages.json"
    path.write_text(json.dumps(out, indent=1) + "\n", "utf-8")
    print(len(out["packages"]), "packages")


if __name__ == "__main__":
    main()

"""convert.py INPUT FORMAT [-o KEY=VALUE ...] [--out-dir DIR] [--force]
convert.py --list [FORMAT]  |  --options  |  --tools  |  --update [TOOL ...]"""
import argparse
import json
import os
import sys
from pathlib import Path

# Windows would look for powershell.exe and others in the user's current folder first
os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
sys.pycache_prefix = str(Path(sys.prefix).parent / "pyc")  # nothing is written into the skill folder
os.environ["XDG_CACHE_HOME"] = str(Path(sys.prefix).parent / "fonts")  # font lists of ezdxf, Inkscape and FontForge
sys.path.insert(0, str(Path(__file__).resolve().parent))
import core
import fetch


def security():
    for a in fetch.alerts:
        print(f"SECURITY: {a}")


def main():
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Convert a file with the best tool available here.")
    ap.add_argument("input", nargs="?")
    ap.add_argument("format", nargs="?")
    ap.add_argument("--out-dir")
    ap.add_argument("--force", action="store_true", help="replace an existing output")
    ap.add_argument("--list", nargs="?", const="*", metavar="FORMAT", help="show supported conversions")
    ap.add_argument("-o", "--opt", action="append", default=[], metavar="KEY=VALUE")
    ap.add_argument("--options", action="store_true", help="show every option")
    ap.add_argument("--tools", action="store_true", help="show the tools and which are cached")
    ap.add_argument("--update", nargs="*", metavar="TOOL", help="fetch newer releases of cached tools, or of the ones named")
    # convert.ps1 sends its arguments this way because PowerShell 5.1 damages quotes and empty values
    args = json.loads(os.environ.pop("CONVERT_ARGS", "null"))
    args = sys.argv[1:] if args is None else args
    # a file name such as -x.png would be taken for an option
    a = ap.parse_args([f"./{x}" if x.startswith("-") and Path(x).is_file() else x for x in args])
    fetch.hook()
    if a.tools:
        print(f"cache: {fetch.TOOLS}")
        for n, r in sorted(fetch.recipes().items()):
            have = fetch.installed(n)
            print(f"{n}: " + (f"{have['version']} cached" if have else f"not cached, about {r.size_mb} MB") + f", {r.license}, {r.page}")
        return 0
    if a.update is not None:
        bad = 0
        with core.work_folder():
            for n in a.update or [n for n in fetch.recipes() if fetch.installed(n)]:
                try:
                    fetch.ensure(n, update=True)
                    print(f"{n}: {fetch.installed(n)['version']}")
                except fetch.FetchError as e:
                    bad = 1
                    print(f"ERROR: {e}", file=sys.stderr)
        security()
        return bad
    if a.options:
        for k, v in core.OPTIONS.items():
            print(f"{k}: {v}")
        return 0
    if any("=" not in o for o in a.opt):
        ap.error("options look like -o quality=50")
    opts = {k.strip(): v if "password" in k else v.strip() for k, v in (o.split("=", 1) for o in a.opt)}

    if a.list:
        table = {}
        for (i, o), r in core.routes().items():
            if a.list in ("*", i):
                table.setdefault(i, []).append(o + ("*" if r.note else ""))
        for i in sorted(table):
            print(f"{i} -> {' '.join(sorted(table[i]))}")
        print("(* = works with a quality limit)")
        return 0
    if not a.input or not a.format:
        ap.error("need an input file and an output format")
    try:
        dest, r, warnings, n = core.convert(a.input, a.format, a.out_dir, a.force, opts)
    except (core.ConversionError, fetch.FetchError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        security()
        return 1
    except Exception as e:  # damaged files can surprise any of the libraries
        print(f"ERROR: cannot convert this file, it may be damaged ({type(e).__name__}: {str(e)[:300]})", file=sys.stderr)
        return 1
    print(f"OK: {dest}" + (f" ({n} files)" if n > 1 else f" ({dest.stat().st_size:,} bytes)"))
    print(f"tool: {r.tool}")
    if fetch.used:
        print("used: " + ", ".join(f"{k} {v}" for k, v in fetch.used.items()))
    for w in warnings:
        print(f"note: {w}")
    security()
    return 0


if __name__ == "__main__":
    sys.exit(main())

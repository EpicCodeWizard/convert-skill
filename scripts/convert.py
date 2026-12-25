"""convert.py INPUT FORMAT [-o KEY=VALUE ...] [--out-dir DIR] [--force]
convert.py --list [FORMAT]  |  convert.py --options"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import core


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
    # a file name such as -x.png would be taken for an option
    a = ap.parse_args([f"./{x}" if x.startswith("-") and Path(x).is_file() else x for x in sys.argv[1:]])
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
    except core.ConversionError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # damaged files can surprise any of the libraries
        print(f"ERROR: cannot convert this file, it may be damaged ({type(e).__name__}: {str(e)[:300]})", file=sys.stderr)
        return 1
    print(f"OK: {dest}" + (f" ({n} files)" if n > 1 else f" ({dest.stat().st_size:,} bytes)"))
    print(f"tool: {r.tool}")
    for w in warnings:
        print(f"note: {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

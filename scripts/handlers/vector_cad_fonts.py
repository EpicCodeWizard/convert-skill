"""Vector drawings (Inkscape, Ghostscript, UniConvertor), CAD (ODA File Converter, ezdxf)
and fonts (fontTools, FontForge, libeot)."""
import ast
import ctypes
import gzip
import html
import math
import os
import re
import shutil
import struct
import urllib.parse
from pathlib import Path

import core
from core import ConversionError, Route, flag, opt, run, tool, warn

ROUTES = {}
MM = 25.4 / 72


# ---------------------------------------------------------------- options

def number(name, default=None, lo=1.0, hi=100000.0):
    raw = opt(name)
    if raw is None:
        return default
    try:
        v = float(str(raw).strip().lower().removesuffix("px").removesuffix("dpi").removesuffix("%"))
    except ValueError:
        raise ConversionError(f"{name} must be a number, got {raw!r}")
    if not lo <= v <= hi:
        raise ConversionError(f"{name} must be between {lo:g} and {hi:g}")
    return v


def page_list(count):
    """0-based page numbers chosen with the pages option, all pages by default."""
    raw = opt("pages")
    if raw is None:
        return list(range(count))
    picked = []
    for part in str(raw).replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)?(-)?(\d+)?", part)
        if not m or not (m[1] or m[3]):
            raise ConversionError(f"cannot read pages={raw!r}, use something like 1-3,7")
        a = int(m[1] or 1)
        b = int(m[3] or count) if m[2] else a
        if not 1 <= a <= b <= count:
            raise ConversionError(f"pages={raw} is outside this file, which has {count} page(s)")
        picked += range(a - 1, b)
    return list(dict.fromkeys(picked))


def color(raw):
    """(r, g, b), or None for transparent."""
    from PIL import ImageColor
    if str(raw).strip().lower() in ("transparent", "none"):
        return None
    try:
        return ImageColor.getrgb(str(raw).strip())[:3]
    except ValueError:
        raise ConversionError(f"background must be a colour name, #rrggbb or transparent, got {raw!r}")


def raster_options(default_dpi):
    return dict(dpi=number("dpi", default_dpi, 1, 4800), scale=number("scale", 100.0, 0.1, 10000),
                width=number("width"), height=number("height"))


def pixel_scale(w_pt, h_pt, o):
    """Horizontal and vertical pixels per point."""
    s = o["dpi"] / 72 * o["scale"] / 100
    sx = o["width"] / w_pt if o["width"] else None
    sy = o["height"] / h_pt if o["height"] else None
    sx, sy = sx or sy or s, sy or sx or s
    if w_pt * sx * h_pt * sy > 400e6 or max(w_pt * sx, h_pt * sy) > 65000:
        raise ConversionError(f"the picture would be {w_pt * sx:.0f}x{h_pt * sy:.0f} pixels; use a lower dpi, scale or width")
    return sx, sy


def numbered(out, i):
    return out.with_name(f"{out.stem}-{i:04d}{out.suffix}")


def plain_copy(src, out, work):
    shutil.copyfile(src, out)


# ---------------------------------------------------------------- shared PDF steps

def ghostscript(args, src, out):
    run([tool("ghostscript/bin/gswin64c.exe"), "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", *args,
         f"-sOutputFile={out}", "-f", src], cwd=Path(out).parent)
    if not Path(out).is_file() or not Path(out).stat().st_size:
        raise ConversionError("Ghostscript found no page to draw in this file")


KEEP_IMAGES = ["-dDownsampleColorImages=false", "-dDownsampleGrayImages=false", "-dDownsampleMonoImages=false",
               "-dAutoFilterColorImages=false", "-dAutoFilterGrayImages=false",
               "-dColorImageFilter=/FlateEncode", "-dGrayImageFilter=/FlateEncode",
               "-dPassThroughJPEGImages=true", "-dPassThroughJPXImages=true", "-dColorConversionStrategy=/LeaveColorUnchanged"]


def postscript_pdf(src, work, fmt):
    """eps, ps, ai or pdf to a plain PDF."""
    head = src.open("rb").read(1024)
    plain = work / "input.pdf"
    if b"%PDF-" in head and fmt == "pdf":
        shutil.copyfile(src, plain)
        return plain
    if b"%PDF-" not in head and b"%!" not in head and not head.startswith(b"\xc5\xd0\xd3\xc6"):
        raise ConversionError(f"this does not look like a valid {fmt} file")
    copy = work / ("source.pdf" if b"%PDF-" in head else "source.ps")
    shutil.copyfile(src, copy)
    crop = ["-dEPSCrop"] if fmt in ("eps", "ai") and b"%PDF-" not in head else []
    ghostscript(["-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.7", *crop, *KEEP_IMAGES], copy, plain)
    return plain


def open_pdf(path):
    import pymupdf
    pymupdf.TOOLS.mupdf_display_errors(False)
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except Exception as e:
        raise ConversionError(f"cannot read the PDF: {e}")
    if doc.needs_pass and not doc.authenticate(opt("password", "")):
        raise ConversionError("this PDF needs a password (password=...)")
    if not doc.page_count:
        raise ConversionError("the file has no pages")
    return doc


def pick_pages(pdf, work):
    """One single-page PDF per chosen page."""
    import pymupdf
    doc = open_pdf(pdf)
    made = []
    for n, i in enumerate(page_list(doc.page_count), 1):
        one = pymupdf.open()
        one.insert_pdf(doc, from_page=i, to_page=i)
        p = work / f"page-{n:04d}.pdf"
        one.save(p, garbage=3, deflate=True)
        made.append(p)
    return made


def pdf_postscript(pdf, out):
    device = "eps2write" if out.suffix == ".eps" else "ps2write"
    ghostscript([f"-sDEVICE={device}", "-dDownsampleColorImages=false", "-dDownsampleGrayImages=false",
                 "-dDownsampleMonoImages=false", "-dAutoFilterColorImages=false", "-dAutoFilterGrayImages=false",
                 "-dColorImageFilter=/LZWEncode", "-dGrayImageFilter=/LZWEncode", "-dColorConversionStrategy=/LeaveColorUnchanged"],
                pdf, out)


def pdf_raster(pdf, out, o, background):
    """Render page 1 and save in the format of out. background None keeps transparency."""
    import pymupdf
    from PIL import Image
    page = open_pdf(pdf)[0]
    sx, sy = pixel_scale(page.rect.width, page.rect.height, o)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(sx, sy), alpha=True)
    im = Image.frombytes("RGBa", (pix.width, pix.height), pix.samples).convert("RGBA")
    size = (max(1, round(page.rect.width * sx)), max(1, round(page.rect.height * sy)))
    if im.size != size:
        im = im.crop((0, 0, *size))
    fmt = out.suffix[1:]
    if background is None and fmt in ("jpg", "bmp"):
        background = (255, 255, 255)
    if background is not None:
        flat = Image.new("RGB", im.size, background)
        flat.paste(im, mask=im.getchannel("A"))
        im = flat
    dpi = (sx * 72, sy * 72)
    if fmt == "jpg":
        im.save(out, "JPEG", quality=int(number("quality", 95, 1, 100)), subsampling=0, dpi=dpi, optimize=True)
    elif fmt == "tiff":
        im.save(out, "TIFF", compression="tiff_lzw", dpi=dpi)
    elif fmt == "gif":
        im.quantize(256, method=Image.Quantize.FASTOCTREE if im.mode == "RGBA" else Image.Quantize.MEDIANCUT,
                    dither=Image.Dither.NONE).save(out, "GIF")
    else:
        im.save(out, "PNG" if fmt == "png" else "BMP", dpi=dpi)


# ---------------------------------------------------------------- PDF to DXF

def define_layers(doc):
    """Layers that are used but not declared would be drawn white on white."""
    for e in list(doc.entitydb.values()):
        name = e.dxf.get("layer") if e.is_alive and e.dxf and e.dxf.is_supported("layer") else None
        if name and name not in doc.layers:
            doc.layers.add(name)


def pdf_dxf(pdf, out):
    """Rebuild page 1 as DXF entities: exact splines and lines, fills as hatches, text as TEXT, in mm."""
    import ezdxf
    from ezdxf import path as dpath
    from ezdxf.lldxf.const import VALID_DXF_LINEWEIGHTS
    page = open_pdf(pdf)[0]
    if page.rotation:
        page.remove_rotation()
    top = page.rect.height
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    msp = doc.modelspace()

    def pt(p):
        return (p[0] * MM, (top - p[1]) * MM)

    def rgb(c):
        r, g, b = (round(max(0, min(1, x)) * 255) for x in c)
        return {"color": 7} if r + g + b == 0 else {"true_color": r << 16 | g << 8 | b}

    def linetype(dashes):
        nums = [float(x) * MM for x in re.findall(r"[\d.]+", (dashes or "").split("]")[0])]
        if not nums or not sum(nums):
            return {}
        if len(nums) % 2:
            nums *= 2
        name = "DASH_" + "_".join(f"{x:.3f}".replace(".", "p") for x in nums)[:200]
        if name not in doc.linetypes:
            doc.linetypes.add(name, [sum(nums)] + [x if i % 2 == 0 else -x for i, x in enumerate(nums)])
        return {"linetype": name}

    entities = 0
    for d in page.get_drawings():
        subs, cur, end = [], None, None
        for it in d["items"]:
            if it[0] == "re":
                r = it[1]
                q = [r.tl, r.tr, r.br, r.bl] if it[2] >= 0 else [r.tl, r.bl, r.br, r.tr]
            elif it[0] == "qu":
                q = [it[1].ul, it[1].ur, it[1].lr, it[1].ll]
            else:
                a = it[1]
                if cur is None or end is None or abs(a.x - end.x) + abs(a.y - end.y) > 1e-4:
                    cur = dpath.Path(pt(a))
                    subs.append(cur)
                end = it[-1]
                if it[0] == "l":
                    cur.line_to(pt(end))
                else:
                    cur.curve4_to(pt(it[4]), pt(it[2]), pt(it[3]))
                continue
            box = dpath.Path(pt(q[0]))
            for p in q[1:]:
                box.line_to(pt(p))
            box.close()
            subs.append(box)
            cur = None
        if d.get("closePath") or d.get("fill"):
            for s in subs:
                if len(s) and not s.is_closed:
                    s.close()
        subs = [s for s in subs if len(s)]
        if not subs:
            continue
        if d.get("fill") and d.get("fill_opacity", 1) != 0:
            attr = rgb(d["fill"])
            try:
                dpath.render_hatches(msp, subs, edge_path=True, dxfattribs={"layer": "FILLS", **attr})
            except Exception:
                warn("some filled areas were written as outlines only")
            if not d.get("color"):
                dpath.render_splines_and_polylines(msp, subs, dxfattribs={"layer": "OUTLINES", **attr})
            entities += 1
        if d.get("color"):
            w = round((d.get("width") or 0) * MM * 100)
            lw = min((v for v in VALID_DXF_LINEWEIGHTS if v >= 0), key=lambda v: abs(v - w))
            dpath.render_splines_and_polylines(
                msp, subs, dxfattribs={"layer": "LINES", "lineweight": lw, **rgb(d["color"]), **linetype(d.get("dashes"))})
            entities += 1
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", ()):
            dx, dy = line["dir"]
            for s in line["spans"]:
                if not s["text"].strip():
                    continue
                name = re.sub(r"^[A-Z]{6}\+", "", s["font"])
                style = re.sub(r"[^\w-]", "_", name) or "TEXT"
                if style not in doc.styles:
                    st = doc.styles.add(style, font="arial.ttf")
                    family, _, kind = name.partition("-")
                    st.set_extended_font_data(family, italic="talic" in kind or "blique" in kind, bold="old" in kind)
                c = s["color"]
                attr = {"color": 7} if c == 0 else {"true_color": c}
                # DXF text height is the capital height, about 0.716 of the font size
                msp.add_text(s["text"], height=max(s["size"] * MM * 0.716, 0.01), rotation=math.degrees(math.atan2(-dy, dx)),
                             dxfattribs={"layer": "TEXT", "style": style, "insert": pt(s["origin"]), **attr})
                entities += 1
    if page.get_images():
        warn("bitmap images are not included in the drawing")
    if not entities:
        raise ConversionError("there are no lines, shapes or text to turn into a drawing (a scanned page has only a picture)")
    from ezdxf import bbox, zoom
    zoom.extents(msp, 1.05)
    define_layers(doc)
    doc.saveas(out)


# ---------------------------------------------------------------- Inkscape

def inkscape(src, out, args=()):
    try:
        return inkscape_once(src, out, args)
    except ConversionError:
        if not any(a.startswith("--pdf-font") for a in args):
            raise
        # the built-in PDF reader crashes on some files, the Poppler one is the second way in
        return inkscape_once(src, out, ["--pdf-poppler", *(a for a in args if not a.startswith("--pdf-font"))])


def short_path(path):
    """The DOS name of a path with letters outside ASCII, where Windows keeps one."""
    buf = ctypes.create_unicode_buffer(32768)
    ok = not path.isascii() and ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
    return buf.value if ok else path


def inkscape_once(src, out, args):
    prof = out.parent / "inkscape-profile"
    prof.mkdir(exist_ok=True)
    # its PDF reader crashes when Inkscape itself lies in a folder with accented letters
    r = run([short_path(tool("inkscape/bin/inkscape.exe")), *args, f"--export-filename={out}", src], cwd=out.parent, timeout=900,
            env={"INKSCAPE_PROFILE_DIR": str(prof), "HOME": str(prof), "GTK_USE_PORTAL": "0", "PYTHONNOUSERSITE": "1"})
    if not out.is_file() or not out.stat().st_size:
        tail = r.stderr.decode("utf-8", "replace").strip()[-600:]
        if "Failed to open" in tail or "parser error" in tail:
            raise ConversionError(f"Inkscape cannot read this {src.suffix[1:]} file. It is damaged or saved in a version "
                                  "its importer does not support")
        raise ConversionError(f"Inkscape could not read or export this file. {tail}")


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"}


def safe_svg(src, work):
    """Copy an SVG into work. Local pictures beside it come along; nothing else can be pulled in."""
    raw = src.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        with gzip.open(src) as f:
            raw = f.read(500_000_001)
        if len(raw) > 500_000_000:
            raise ConversionError("the unpacked SVG is larger than 500 MB")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        enc = "utf-16"
    else:
        m = re.match(rb"\s*(?:\xef\xbb\xbf)?<\?xml[^>]*encoding\s*=\s*[\"']([\w.-]+)", raw)
        enc = m[1].decode().lower() if m else "utf-8"
        if not re.fullmatch(r"utf-?8|us-ascii|ascii|iso-8859-\d+|latin-?1|windows-125\d|cp125\d", enc):
            raise ConversionError(f"unsupported SVG text encoding {enc}")
    text = raw.decode(enc, "replace").lstrip("\ufeff")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1)
    if not re.search(r"<(?:[\w-]+:)?svg\b", text):
        raise ConversionError("this is not an SVG file")
    if re.search(r"<!ENTITY\s+(?:%\s+)?\S+\s+(?:SYSTEM|PUBLIC)", text):
        raise ConversionError("this SVG pulls in outside files through entities, so it was not opened")
    if any("<" in v or "&" in v for _, v in re.findall(r"""<!ENTITY\s+[^\s"']+\s+(["'])(.*?)\1""", text, re.S)):
        raise ConversionError("this SVG hides markup inside entities, so it was not opened")
    text = text.replace("http://www.w3.org/2001/XInclude", "urn:disabled").replace("http://www.w3.org/2003/XInclude", "urn:disabled")
    base = src.resolve().parent
    dropped = []

    def href(m):
        val = html.unescape(m[3]).strip()
        if not val or val[0] == "#" or val[:5].lower() == "data:":
            return m[0]
        rel = Path(urllib.parse.unquote(val))
        try:
            real = (base / rel).resolve()
            if not rel.is_absolute() and not rel.drive and ":" not in val and real.is_relative_to(base) \
                    and real.suffix.lower() in IMAGE_EXT and real.is_file():
                name = f"linked{len(list(work.glob('linked*')))}{real.suffix.lower()}"
                shutil.copyfile(real, work / name)
                return f"{m[1]}{m[2]}{name}{m[2]}"
        except (OSError, ValueError):
            pass
        dropped.append(val[:80])
        return f"{m[1]}{m[2]}{m[2]}"

    def tag(m):
        if m[1].split(":")[-1] == "a":
            return m[0]
        return re.sub(r"""((?:\s|:)href\s*=\s*)(["'])(.*?)\2""", href, m[0], flags=re.S)

    text = re.sub(r"""<([A-Za-z_][\w:.-]*)(?:[^<>"']|"[^"]*"|'[^']*')*>""", tag, text)
    text = re.sub(r"""url\(\s*(?!["']?\s*(?:#|data:)|&quot;#|&apos;#)[^)]*\)""", "none", text)
    if dropped:
        warn(f"left out {len(dropped)} linked file(s) that are missing or outside the SVG's folder: {', '.join(dropped[:3])}")
    out = work / "input.svg"
    out.write_text(text, encoding="utf-8", errors="replace", newline="")
    return out


SK_CALLS = set("""gl pe ps pgl pgr pgc phs pit fp fe ft lp le lw lc lj ld la1 la2 Fs Fn dstyle style use_style document
layout grid add_pages page layer masterlayer guidelayer guide G G_ M M_ B Bi B_ PT pt PT_ PC PC_ r e b bs bc bn bC txt
bm im eps""".split())


def safe_sk(src, out):
    """UniConvertor executes every line of an sk/sk1 file as Python. Keep only known drawing calls with
    literal arguments and write them out again from the parsed values, so no other code can get through."""
    lines = src.read_bytes().decode("latin-1").split("\n")
    head = lines[0].rstrip("\r")
    if not re.fullmatch(r"##(?:sK1|Sketch) [\d. ]+", head):
        raise ConversionError("this is not an sK1 or Skencil drawing")
    kept, bad, i = [head], 0, 1
    while i < len(lines):
        line = lines[i].strip("\r")
        i += 1
        if not line.strip():
            continue
        try:
            try:
                tree = ast.parse(line.strip(), mode="eval")
            except SyntaxError:
                # Python 2 long integers such as 53821224L
                tree = ast.parse(re.sub(r"(?<=\d)L(?=\s*[,)])", "", line.strip()), mode="eval")
            call = tree.body
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in SK_CALLS):
                raise ValueError
            args = [ast.literal_eval(a) for a in call.args]
            kw = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
            if None in kw:
                raise ValueError
        except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
            bad += 1
            continue
        name = call.func.id
        if name == "im":
            # UniConvertor 2.0rc5 stops with an error on any bitmap
            warn("bitmap pictures in the drawing were left out, UniConvertor cannot read them")
            continue
        block = []
        if name == "bm":
            if len(args) != 1 or kw or not isinstance(args[0], int):
                warn("a picture linked from outside the drawing was left out")
                continue
            data, ended = "", False
            while i < len(lines) and not ended:
                part = lines[i].strip()
                i += 1
                ended = part.endswith("-")
                data += part.removesuffix("-")
            if not ended or not re.fullmatch(r"[A-Za-z0-9+/=]*", data):
                raise ConversionError("damaged picture data in the drawing")
            block = [data, "-"]
        elif name == "txt" and args and isinstance(args[0], int):
            n = int(args[0])
            text = "\n".join(lines[i:i + n]).encode("latin-1").decode("utf-8", "replace")
            i += n
            units = text.encode("utf-16-be", "surrogatepass")
            args[0] = "".join(f"\\u{units[k]:02x}{units[k + 1]:02x}" for k in range(0, len(units), 2))
        code = ", ".join([ascii(a) for a in args] + [f"{k}={ascii(v)}" for k, v in kw.items()])
        if re.search(r"\b(?:inf|nan)\b", re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", "", code)):
            bad += 1
            continue
        kept.append(f"{name}({code})")
        kept += block
    if bad:
        warn(f"{bad} line(s) of the drawing were not valid drawing commands and were skipped")
    out.write_text("\n".join(kept) + "\n", encoding="ascii", newline="")


def svg_like(fmt):
    """Bring a drawing into something Inkscape opens. Returns a list, one entry per page."""
    def prepare(src, work):
        if fmt in ("svg", "svgz"):
            return [safe_svg(src, work)]
        plain = work / f"input.{fmt}"
        if fmt in ("sk", "sk1"):
            safe_sk(src, plain)
            pdf = work / "input.pdf"
            # relative, because its Python 2 cannot use a home folder with letters outside ASCII
            run([tool("uniconvertor/uniconvertor.exe"), plain.name, pdf.name], cwd=work, timeout=600,
                env={"HOME": ".", "USERPROFILE": ".", "APPDATA": "."})
            if not pdf.is_file() or not pdf.stat().st_size:
                raise ConversionError("UniConvertor could not read this drawing")
            return pick_pages(pdf, work)
        shutil.copyfile(src, plain)
        return [plain]
    return prepare


def inkscape_background(args):
    bg = opt("background")
    if bg is not None:
        c = color(bg)
        args += ["--export-background-opacity=0"] if c is None else \
            ["--export-background=#%02x%02x%02x" % c, "--export-background-opacity=1"]


def has_transparency(pdf):
    """Ghostscript turns a whole page into a bitmap for PostScript when anything on it is see-through."""
    doc = open_pdf(pdf)
    return any(re.search(r"/ca 0?\.\d|/CA 0?\.\d|/ca 0\b|/SMask (?!/None)|/BM ?/(?!Normal|Compatible)", doc.xref_object(x))
               for x in range(1, doc.xref_length()))


def flatten_opacity(path, max_inches):
    """Metafiles paint see-through shapes solid. Drop invisible ones and mix the rest with white first."""
    from lxml import etree
    from PIL import ImageColor
    tree = etree.parse(str(path), etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True, recover=True))
    root = tree.getroot()
    size = [re.fullmatch(r"\s*([\d.]+)\s*(px|pt|pc|mm|cm|in)?\s*", root.get(k) or "") for k in ("width", "height")]
    if max_inches and all(size):
        # WMF coordinates are 16 bit at 1200 per inch
        per = {None: 96, "px": 96, "pt": 72, "pc": 6, "mm": 25.4, "cm": 2.54, "in": 1}
        w, h = (float(m[1]) / per[m[2]] for m in size)
        if max(w, h) > max_inches:
            if not root.get("viewBox"):
                root.set("viewBox", f"0 0 {w * 96:g} {h * 96:g}")
            k = max_inches / max(w, h)
            root.set("width", f"{w * k:g}in")
            root.set("height", f"{h * k:g}in")
            warn(f"scaled to {k * 100:.0f}% because WMF cannot hold a page this large")
    for el in tree.iter(etree.Element):
        # letters imported from PDF end in an empty subpath, which makes the WMF writer drop the shape
        if el.get("d"):
            el.set("d", re.sub(r"(?<=[zZ])\s+[mM]\s*[-\d.]+[ ,][-\d.]+\s*(?=$)", "", el.get("d")))
        style = dict((k.strip(), v.strip()) for k, _, v in (x.partition(":") for x in (el.get("style") or "").split(";")) if v)

        def look(name):
            return style.get(name) or el.get(name)

        def amount(name):
            v = look(name) or "1"
            try:
                return float(v[:-1]) / 100 if v.endswith("%") else float(v)
            except ValueError:
                return 1.0
        whole = 1.0 if len(el) else amount("opacity")
        for paint in ("fill", "stroke"):
            share = amount(f"{paint}-opacity") * whole
            value = look(paint)
            if share >= 0.999 or value in (None, "none") and share > 0:
                continue
            if share <= 0.001:
                style[paint] = "none"
            else:
                try:
                    c = ImageColor.getrgb(value)[:3]
                except ValueError:
                    continue
                style[paint] = "#%02x%02x%02x" % tuple(round(x * share + 255 * (1 - share)) for x in c)
            style[f"{paint}-opacity"] = "1"
            el.set("style", ";".join(f"{k}:{v}" for k, v in style.items()))
        if not len(el) and whole < 0.999 and not el.tag.endswith("}image"):
            style["opacity"] = "1"
            el.set("style", ";".join(f"{k}:{v}" for k, v in style.items()))
    tree.write(str(path), encoding="utf-8", xml_declaration=True)


def draw(src, out, fmt, pdf_input):
    """One page to one output file."""
    a = []
    o = out.suffix[1:]
    if pdf_input:
        # embedded fonts are drawn as shapes, so the look does not depend on installed fonts
        a += ["--pdf-font-strategy=draw-all"]
    if o == "png":
        if pdf_input:
            bg = opt("background")
            return pdf_raster(src, out, raster_options(300), None if bg is None else color(bg))
        r = raster_options(96)
        a += ["--export-area-page"]
        if r["width"]:
            a.append(f"--export-width={round(r['width'])}")
        if r["height"]:
            a.append(f"--export-height={round(r['height'])}")
        if not r["width"] and not r["height"]:
            a.append(f"--export-dpi={r['dpi'] * r['scale'] / 100:g}")
        inkscape_background(a)
        return inkscape(src, out, a)
    if o == "dxf":
        pdf = src
        if not pdf_input:
            pdf = out.with_suffix(".pdf")
            inkscape(src, pdf, ["--export-area-page", "--export-dpi=300"])
        return pdf_dxf(pdf, out)
    if pdf_input and o == "pdf":
        return shutil.copyfile(src, out) and None
    if pdf_input and o in ("eps", "ps") and not (has_transparency(src) and open_pdf(src).page_count == 1):
        return pdf_postscript(src, out)
    if o in ("emf", "wmf") and fmt not in ("emf", "wmf"):
        drawing = src
        if src.suffix != ".svg":
            drawing = out.with_suffix(".flat.svg")
            inkscape(src, drawing, [*a, "--export-plain-svg"])
        flatten_opacity(drawing, 27 if o == "wmf" else None)
        src, a = drawing, []
    if o == "svg":
        a += ["--export-plain-svg"]
    elif o in ("pdf", "eps", "ps"):
        a += ["--export-area-page", f"--export-dpi={number('dpi', 600, 30, 2400):g}"]
        if o != "pdf":
            a += ["--export-ps-level=3"]
    inkscape(src, out, a)


def office_pages(src, fmt, work):
    """Inkscape shows only the first page of cdr and vsd files, and puts Visio text in the wrong corner.
    LibreOffice reads both. Returns its PDF pages, or None when Inkscape does better."""
    plain = work / f"office.{fmt}"
    shutil.copyfile(src, plain)
    try:
        from handlers import office
        pdf = office.libre(plain, "pdf", work)[0]
        doc = open_pdf(pdf)
        empty = any(not (p.get_drawings() or p.get_text().strip() or p.get_images()) for p in doc)
        count = doc.page_count
        doc.close()
    except Exception as e:
        warn(f"only the first page was converted ({str(e)[:120] or 'LibreOffice is not available'})")
        return None
    if count > 1 or fmt == "vsd" and not empty or opt("pages") is not None:
        return pick_pages(pdf, work)
    return None


def vector(fmt):
    def convert(src, out, work):
        paged = office_pages(src, fmt, work) if fmt in ("cdr", "vsd") else None
        if paged:
            items, is_pdf = paged, True
        elif fmt in ("eps", "ps", "ai", "pdf"):
            pdf = postscript_pdf(src, work, fmt)
            if out.suffix == ".pdf" and opt("pages") is None:
                shutil.copyfile(pdf, out)
                return
            items, is_pdf = pick_pages(pdf, work), True
        else:
            items, is_pdf = svg_like(fmt)(src, work), fmt in ("sk", "sk1")
        if is_pdf and out.suffix in (".pdf", ".ps") and len(items) > 1:
            import pymupdf
            merged = pymupdf.open()
            for p in items:
                merged.insert_pdf(pymupdf.open(p))
            merged.save(work / "merged.pdf", garbage=3, deflate=True)
            items = [work / "merged.pdf"]
        if len(items) == 1:
            draw(items[0], out, fmt, is_pdf)
            return
        made = []
        for i, p in enumerate(items, 1):
            made.append(numbered(out, i))
            draw(p, made[-1], fmt, is_pdf)
        return made
    return convert


def svgz_to_svg(src, out, work):
    raw = src.read_bytes()
    if raw[:2] != b"\x1f\x8b":
        return plain_copy(src, out, work)
    with gzip.open(src) as f, open(out, "wb") as g:
        shutil.copyfileobj(f, g)


META = "Windows metafiles have no transparency (see-through colours are mixed with white), and gradients become one flat colour"
SK_NOTE = "read with UniConvertor 2.0 (last released 2021), the only reader for this old format"
CDR_NOTE = "CorelDRAW files are read by a reverse-engineered importer; check text and grouping in the result"
VSD_NOTE = "Visio files are read by a reverse-engineered importer; check the result against the original"
DXF_NOTE = "lines, curves, fills and text are rebuilt from the page; gradients, clipping and pictures are not kept"

for a in "ai cdr cgm emf sk sk1 svg svgz vsd wmf".split():
    for b in "dxf emf eps pdf png ps svg wmf".split():
        if a == b:
            ROUTES[a, b] = Route(plain_copy, "file copy")
            continue
        notes = [{"sk": SK_NOTE, "sk1": SK_NOTE, "cdr": CDR_NOTE, "vsd": VSD_NOTE}.get(a, ""),
                 META if b in ("emf", "wmf") else DXF_NOTE if b == "dxf" else ""]
        engine = {"vsd": "libreoffice + inkscape", "sk": "uniconvertor + inkscape", "sk1": "uniconvertor + inkscape"}.get(a, "inkscape")
        if a == "ai" and b in ("pdf", "png", "eps", "ps"):
            engine = "ghostscript"
        ROUTES[a, b] = Route(vector(a), engine, "; ".join(n for n in notes if n))
ROUTES["svgz", "svg"] = Route(svgz_to_svg, "gzip")
for a, outs in (("eps", "emf eps pdf png ps svg wmf"), ("ps", "emf eps png ps svg wmf"), ("pdf", "emf eps wmf")):
    for b in outs.split():
        if a == b:
            ROUTES[a, b] = Route(plain_copy, "file copy")
        else:
            ROUTES[a, b] = Route(vector(a), "inkscape" if b in ("emf", "wmf", "svg") else "ghostscript",
                                 META if b in ("emf", "wmf") else "")


# ---------------------------------------------------------------- CAD

def oda(src, fmt, work):
    """DWG or DXF in any version to DWG/DXF 2018."""
    ind, outd = work / "oda_in", work / "oda_out"
    for d in (ind, outd):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir()
    kind = "dxf" if src.suffix.lower() == ".dxf" else "dwg"
    shutil.copyfile(src, ind / f"drawing.{kind}")
    from recipes.vector_docs import oda_key
    exe = tool("oda/ODAFileConverter.exe")
    with oda_key():
        run([exe, ind, outd, "ACAD2018", fmt.upper(), "0", "1", f"*.{kind}"], cwd=work, timeout=900)
    made = outd / f"drawing.{fmt}"
    if not made.is_file():
        err = " ".join(p.read_text("utf-8", "replace")[:500] for p in outd.glob("*.err"))
        raise ConversionError(f"ODA File Converter could not read this drawing. {err}".strip())
    return made


def dgn_dxf(src, out):
    """MicroStation V7 through GDAL."""
    import ezdxf
    import numpy as np
    if src.open("rb").read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ConversionError("this is a MicroStation V8 drawing. Only the paid ODA Drawings SDK reads V8; "
                              "save it as V7, DWG or DXF in MicroStation first")
    import pyogrio.raw
    try:
        meta, _, geoms, fields = pyogrio.raw.read(src, sql="SELECT *, OGR_STYLE FROM elements")
    except Exception as e:
        raise ConversionError(f"cannot read this DGN file: {e}")
    names = list(meta["fields"])
    col = {n: fields[i] for i, n in enumerate(names)}
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    types = {2: "DOT", 1: "DOT", 3: "DASHED", 4: "DASHDOT", 5: "DASHED", 6: "DIVIDE", 7: "CENTER"}

    def parse(buf, pos=0):
        end = "<" if buf[pos] else ">"
        kind, = struct.unpack_from(end + "I", buf, pos + 1)
        pos += 5
        dims = 3 if kind & 0x80000000 or (kind & 0xFFFF) // 1000 in (1, 3) else 2
        kind = (kind & 0xFFFF) % 1000

        def pts(n):
            nonlocal pos
            v = np.frombuffer(buf, end + "f8", n * dims, pos).reshape(n, dims)
            pos += n * dims * 8
            return v.tolist()

        def count():
            nonlocal pos
            pos += 4
            return struct.unpack_from(end + "I", buf, pos - 4)[0]
        if kind == 1:
            return "point", pts(1), pos
        if kind == 2:
            return "line", [pts(count())], pos
        if kind == 3:
            return "poly", [pts(count()) for _ in range(count())], pos
        parts, what = [], "line"
        for _ in range(count()):
            what, p, pos = parse(buf, pos)
            parts += p
        return what, parts, pos

    for i, g in enumerate(geoms):
        if g is None:
            continue
        style = str(col["OGR_STYLE"][i] or "") if "OGR_STYLE" in col else ""
        attr = {"layer": f"LEVEL_{int(col['Level'][i])}"}
        m = re.search(r"c:#([0-9a-fA-F]{6})", style)
        if m and m[1].lower() != "ffffff":
            attr["true_color"] = int(m[1], 16)
        text = col["Text"][i] if "Text" in col else None
        kind, parts, _ = parse(bytes(g))
        if kind == "point":
            if text:
                size = re.search(r"\bs:([\d.eE+-]+)", style)
                angle = re.search(r"\ba:([\d.eE+-]+)", style)
                msp.add_text(str(text), height=float(size[1]) if size else 1.0, rotation=float(angle[1]) if angle else 0,
                             dxfattribs={**attr, "insert": parts[0]})
            else:
                msp.add_point(parts[0], dxfattribs=attr)
            continue
        if "Style" in col and int(col["Style"][i] or 0) in types:
            attr["linetype"] = types[int(col["Style"][i])]
        if "Weight" in col and int(col["Weight"][i] or 0) > 0:
            attr["lineweight"] = [0, 25, 35, 50, 70, 80, 100, 120, 140, 158, 200, 211][min(int(col["Weight"][i]), 11)]
        for p in parts:
            if len(p[0]) == 3 and len({q[2] for q in p}) > 1:
                msp.add_polyline3d(p, close=kind == "poly", dxfattribs=attr)
            else:
                msp.add_lwpolyline([q[:2] for q in p], close=kind == "poly", dxfattribs=attr)
    if not len(msp):
        raise ConversionError("no drawing elements found in this DGN file")
    from ezdxf import zoom
    zoom.extents(msp, 1.05)
    define_layers(doc)
    doc.saveas(out)


def cad_dxf(src, fmt, work):
    """Any readable CAD input as a DXF file in work."""
    out = work / "drawing.dxf"
    if fmt == "dxf":
        shutil.copyfile(src, out)
    elif fmt == "dgn":
        plain = work / "input.dgn"
        shutil.copyfile(src, plain)
        dgn_dxf(plain, out)
    else:
        if src.open("rb").read(2) != b"AC":
            raise ConversionError(f"this is not a valid {fmt} drawing")
        shutil.copyfile(oda(src, "dxf", work), out)
    return out


UNIT_MM = {1: 25.4, 2: 304.8, 4: 1, 5: 10, 6: 1000, 7: 1e6, 8: 25.4e-6, 9: 0.0254, 10: 914.4, 13: 0.001, 14: 100, 15: 10000}
PAPER = {"a0": (841, 1189), "a1": (594, 841), "a2": (420, 594), "a3": (297, 420), "a4": (210, 297), "a5": (148, 210),
         "letter": (215.9, 279.4), "legal": (215.9, 355.6), "tabloid": (279.4, 431.8), "ledger": (279.4, 431.8)}


def millimetres(name, default):
    raw = opt(name)
    if raw is None:
        return default
    m = re.fullmatch(r"([\d.]+)\s*(mm|cm|in|pt)?", str(raw).strip().lower())
    if not m:
        raise ConversionError(f"{name} should look like 10mm or 1cm, got {raw!r}")
    return float(m[1]) * {"mm": 1, "cm": 10, "in": 25.4, "pt": MM}[m[2] or "mm"]


def cad_pages(dxf, work, target):
    """Draw model space and every used paper layout. Returns one pdf (or svg) per layout."""
    from ezdxf import recover
    from ezdxf.addons.drawing import Frontend, RenderContext, layout, pymupdf as mu, svg
    from ezdxf.addons.drawing.config import BackgroundPolicy, ColorPolicy, Configuration
    try:
        doc, _ = recover.readfile(dxf)
    except Exception:
        try:
            doc, _ = recover.readfile(oda(dxf, "dxf", work))
        except ConversionError:
            raise
        except Exception as e:
            raise ConversionError(f"cannot read this drawing: {e}")
    define_layers(doc)
    spaces = [doc.modelspace()] + [doc.paperspace(n) for n in doc.layout_names_in_taborder() if n != "Model"]
    spaces = [s for s in spaces if any(e.dxftype() != "VIEWPORT" or e.dxf.get("id", 1) != 1 for e in s)]
    if not spaces:
        raise ConversionError("the drawing is empty")
    solids = {e.dxftype() for s in spaces for e in s} & {"3DSOLID", "BODY", "REGION", "SURFACE", "ACAD_PROXY_ENTITY"}
    if solids:
        warn(f"{', '.join(sorted(solids))} objects may be missing from the picture; dwg and dxf outputs keep them")
    bg = opt("background")
    c = (255, 255, 255) if bg is None else color(bg)
    cfg = Configuration(background_policy=BackgroundPolicy.OFF if c is None else BackgroundPolicy.CUSTOM,
                        custom_bg_color="#ffffff" if c is None else "#%02x%02x%02x" % c, color_policy=ColorPolicy.COLOR)
    size = opt("page_size")
    if size is not None and size.strip().lower() not in PAPER:
        raise ConversionError(f"page_size must be one of {', '.join(PAPER)}")
    turn = opt("landscape")
    margin = millimetres("margin", None)
    made = []
    for n, i in enumerate(page_list(len(spaces)), 1):
        space = spaces[i]
        backend = mu.PyMuPdfBackend() if target == "pdf" else svg.SVGBackend()
        ctx = RenderContext(doc)
        ctx.set_current_layout(space)
        if c is not None and sum(c) < 384:
            ctx.current_layout_properties.set_colors("#%02x%02x%02x" % c)
        else:
            ctx.current_layout_properties.set_colors("#ffffff" if c is None else "#%02x%02x%02x" % c)
        Frontend(ctx, backend, config=cfg).draw_layout(space, finalize=True)
        box = backend.player().bbox()
        if not box.has_data:
            warn(f"layout {space.name} has nothing that can be drawn")
            continue
        w, h = max(box.size.x, 1e-9), max(box.size.y, 1e-9)
        m = layout.Margins.all(5 if margin is None else margin)
        settings = layout.Settings(fit_page=True)
        if size is None and i and space.is_any_paperspace and space.dxf.get("paper_width", 0) > 10:
            page = layout.Page.from_dxf_layout(space)
            if margin is not None:
                page = layout.Page(page.width, page.height, page.units, m)
        else:
            if size is not None:
                pw, ph = PAPER[size.strip().lower()]
                wide = flag("landscape") if turn is not None else w > h
                pw, ph = (ph, pw) if wide else (pw, ph)
            else:
                k = UNIT_MM.get(space.units or doc.header.get("$INSUNITS", 0), 1) if not i else 1
                big = max(w, h) * k
                # true size when it is a sensible sheet, otherwise fitted to an A2-long page
                k *= 1 if 50 <= big <= 1189 else 594 / big
                pad = m.left * 2
                pw, ph = max(w * k, 5) + pad, max(h * k, 5) + pad
                if turn is not None and flag("landscape") != (pw > ph):
                    pw, ph = ph, pw
            page = layout.Page(pw, ph, layout.Units.mm, m)
        p = work / f"layout-{n:04d}.{target}"
        if target == "pdf":
            p.write_bytes(backend.get_pdf_bytes(page, settings=settings))
        else:
            p.write_text(backend.get_string(page, settings=settings), encoding="utf-8")
        made.append(p)
    if not made:
        raise ConversionError("nothing in this drawing can be drawn")
    return made


def dwfx_pdf(src, work):
    """2D DWFx sheets are XPS pages."""
    if src.open("rb").read(2) != b"PK":
        raise ConversionError("this is not a valid DWFx file")
    plain, pdf = work / "input.xps", work / "sheets.pdf"
    shutil.copyfile(src, plain)
    run([tool("ghostxps/gxpswin64.exe"), "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite",
         *KEEP_IMAGES, f"-sOutputFile={pdf}", plain], cwd=work)
    if not pdf.is_file() or not pdf.stat().st_size:
        raise ConversionError("no 2D sheet found in this DWFx file (3D models are not supported)")
    return pdf


def merge(pdfs, out):
    import pymupdf
    if len(pdfs) == 1:
        shutil.copyfile(pdfs[0], out)
        return
    doc = pymupdf.open()
    for p in pdfs:
        doc.insert_pdf(pymupdf.open(p))
    doc.save(out, garbage=3, deflate=True)


def spread(items, out, fn):
    """fn(item, target) for each page; one page writes out itself."""
    if len(items) == 1:
        fn(items[0], out)
        return None
    made = []
    for i, p in enumerate(items, 1):
        made.append(numbered(out, i))
        fn(p, made[-1])
    return made


def page_drawing(pdf, target, work):
    if target.suffix == ".dxf":
        return pdf_dxf(pdf, target)
    tmp = work / (target.stem + "-rebuilt.dxf")
    pdf_dxf(pdf, tmp)
    shutil.copyfile(oda(tmp, "dwg", work), target)


def cad(fmt):
    def convert(src, out, work):
        o = out.suffix[1:]
        if fmt in ("dwfx", "pdf"):
            pages = pick_pages(dwfx_pdf(src, work) if fmt == "dwfx" else postscript_pdf(src, work, "pdf"), work)
            if o in ("dwg", "dxf"):
                return spread(pages, out, lambda p, t: page_drawing(p, t, work))
        else:
            if o in ("dwg", "dxf"):
                if fmt == "dgn":
                    dxf = cad_dxf(src, fmt, work)
                    shutil.copyfile(dxf if o == "dxf" else oda(dxf, "dwg", work), out)
                else:
                    if fmt != "dxf" and src.open("rb").read(2) != b"AC":
                        raise ConversionError(f"this is not a valid {fmt} drawing")
                    shutil.copyfile(oda(src, o, work), out)
                return
            pages = cad_pages(cad_dxf(src, fmt, work), work, "svg" if o == "svg" else "pdf")
            if o == "svg":
                return spread(pages, out, shutil.copyfile)
        if o == "pdf":
            return merge(pages, out)
        if o == "eps":
            return spread(pages, out, pdf_postscript)
        if o == "svg":
            return spread(pages, out, lambda p, t: draw(p, t, "pdf", True))
        r = raster_options(300)
        bg = opt("background")
        back = (255, 255, 255) if bg is None else color(bg)
        return spread(pages, out, lambda p, t: pdf_raster(p, t, r, back))
    return convert


DRAWN = "drawn by ezdxf: AutoCAD SHX fonts are replaced with similar ones and 3D solids are not shown"
REBUILT = "rebuilt from page graphics in millimetres on paper; layers, blocks and real-world scale are not recovered"
DWFX = "2D sheets only, read as page graphics; tested with XPS-based samples, not with files from AutoCAD"
DGN = "MicroStation V7 only, basic geometry and text; V8 needs the paid ODA SDK"
for a in "dgn dwg dws dwt dxf dwfx".split():
    for b in "bmp dwg dxf eps gif jpg pdf png svg tiff".split():
        if a == b:
            if a == "dwg":
                ROUTES[a, b] = Route(plain_copy, "file copy")
            continue
        exact = b in ("dwg", "dxf")
        note = {"dgn": DGN + ("" if exact else "; " + DRAWN), "dwfx": DWFX + ("; " + REBUILT if exact else "")}.get(
            a, "" if exact else DRAWN)
        ROUTES[a, b] = Route(cad(a), "oda file converter" if exact and a != "dwfx" else "ezdxf" if a != "dwfx" else "ghostxps", note)
ROUTES["pdf", "dwg"] = Route(cad("pdf"), "pymupdf + oda file converter", REBUILT)


# ---------------------------------------------------------------- fonts

def eot_font(src, work):
    """The font inside an EOT wrapper."""
    data = src.read_bytes()
    if len(data) < 82 or data[34:36] != b"LP":
        raise ConversionError("this is not a valid EOT font")
    total, size, version, flags = struct.unpack_from("<4I", data)
    if flags & 0x4:
        plain, out = work / "input.eot", work / "unpacked.ttf"
        shutil.copyfile(src, plain)
        from recipes.vector_docs import eot2ttf, wsl_distro
        distro = wsl_distro()
        if not distro:
            raise ConversionError("this EOT font is compressed, and the program that unpacks it (libeot) needs Linux. "
                                  "Install a WSL distribution (wsl --install -d Ubuntu) and try again")
        run(eot2ttf(distro, Path(tool("linux/libeot/eot2ttf")).parent, plain, out), cwd=work, timeout=180)
        if not out.is_file() or not out.stat().st_size:
            raise ConversionError("libeot could not unpack this compressed EOT font")
        return out
    if not 0 < size <= len(data):
        raise ConversionError("damaged EOT header")
    font = data[total - size:total] if size < total <= len(data) else data[-size:]
    if flags & 0x10000000:
        font = bytes(b ^ 0x50 for b in font)
    out = work / "unpacked.ttf"
    out.write_bytes(font)
    return out


def write_eot(font_path, out):
    from fontTools.ttLib import TTFont
    data = Path(font_path).read_bytes()
    f = TTFont(font_path, lazy=True)
    os2, head = f["OS/2"], f["head"]
    p = os2.panose
    panose = bytes([p.bFamilyType, p.bSerifStyle, p.bWeight, p.bProportion, p.bContrast, p.bStrokeVariation,
                    p.bArmStyle, p.bLetterForm, p.bMidline, p.bXHeight])
    head_fixed = panose + struct.pack("<BBIHH", 1, os2.fsSelection & 1, os2.usWeightClass, os2.fsType, 0x504C)
    head_fixed += struct.pack("<6I", os2.ulUnicodeRange1, os2.ulUnicodeRange2, os2.ulUnicodeRange3, os2.ulUnicodeRange4,
                              getattr(os2, "ulCodePageRange1", 0), getattr(os2, "ulCodePageRange2", 0))
    head_fixed += struct.pack("<I16xH", head.checkSumAdjustment, 0)
    names = b""
    for i in (1, 2, 5, 4):
        n = f["name"].getName(i, 3, 1, 0x409)
        s = (n.toUnicode() if n else f["name"].getDebugName(i) or "").encode("utf-16-le")
        names += struct.pack("<H", len(s)) + s + b"\0\0"
    names += struct.pack("<H", 0)
    body = head_fixed + names
    Path(out).write_bytes(struct.pack("<4I", 16 + len(body) + len(data), len(data), 0x00020001, 0) + body + data)


def fontforge(src, out, work):
    script = work / "generate.py"
    script.write_text("import sys, fontforge\nf = fontforge.open(sys.argv[1])\n"
                      "f.generate(sys.argv[2], flags=('opentype', 'no-FFTM-table'))\n", encoding="utf-8")
    run([tool("fontforge/bin/ffpython.exe"), "-I", script, src, out], cwd=work, timeout=900,
        env={"HOME": str(work), "APPDATA": str(work), "LOCALAPPDATA": str(work), "USERPROFILE": str(work)})
    if not Path(out).is_file() or not Path(out).stat().st_size:
        raise ConversionError("FontForge produced no font")


def make_static(font):
    if "fvar" in font:
        from fontTools.varLib import instancer
        warn("this is a variable font; only its default style was converted")
        font = instancer.instantiateVariableFont(font, {a.axisTag: a.defaultValue for a in font["fvar"].axes})
    return font


def to_truetype(font):
    """Cubic outlines to quadratic. Layout tables stay as they are."""
    from fontTools.pens.cu2quPen import Cu2QuPen
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.ttLib import newTable
    font = make_static(font)
    warn("outlines were redrawn as TrueType curves; the original hinting is not kept")
    order, glyphs = font.getGlyphOrder(), font.getGlyphSet()
    err = font["head"].unitsPerEm * 0.0005
    glyf = newTable("glyf")
    glyf.glyphOrder, glyf.glyphs = order, {}
    for name in order:
        pen = TTGlyphPen(glyphs)
        flat = DecomposingRecordingPen(glyphs)
        glyphs[name].draw(flat)
        flat.replay(Cu2QuPen(pen, err, reverse_direction=True))
        glyf.glyphs[name] = pen.glyph()
    font["loca"], font["glyf"] = newTable("loca"), glyf
    for name in order:
        g = glyf[name]
        g.recalcBounds(glyf)
        font["hmtx"][name] = (font["hmtx"][name][0], getattr(g, "xMin", 0))
    for t in ("CFF ", "CFF2", "VORG", "DSIG", "cvt ", "fpgm", "prep"):
        if t in font:
            del font[t]
    m = font["maxp"]
    m.tableVersion = 0x00010000
    for k in ("maxTwilightPoints maxStorage maxFunctionDefs maxInstructionDefs maxStackElements maxSizeOfInstructions "
              "maxPoints maxContours maxCompositePoints maxCompositeContours maxComponentElements maxComponentDepth").split():
        setattr(m, k, 0)
    m.maxZones = 1
    m.maxComponentElements = 0
    post = font["post"]
    post.formatType, post.extraNames, post.mapping, post.glyphOrder = 2.0, [], {}, order
    font.sfntVersion = "\0\1\0\0"
    return font


def to_cff(font):
    """Quadratic outlines to cubic. Layout tables stay as they are."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.qu2cuPen import Qu2CuPen
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.pens.t2CharStringPen import T2CharStringPen
    font = make_static(font)
    warn("outlines were redrawn as PostScript curves; the original hinting is not kept")
    glyphs = font.getGlyphSet()
    err = font["head"].unitsPerEm * 0.0005
    strings = {}
    for name in font.getGlyphOrder():
        pen = T2CharStringPen(font["hmtx"][name][0], glyphs)
        flat = DecomposingRecordingPen(glyphs)
        glyphs[name].draw(flat)
        flat.replay(Qu2CuPen(pen, err, all_cubic=True, reverse_direction=True))
        strings[name] = pen.getCharString()
    names = font["name"]
    ps = re.sub(r"[^!-~]|[\[\](){}<>/%]", "", names.getDebugName(6) or names.getDebugName(4) or "Font")[:63] or "Font"
    info = {k: v for k, v in (("FullName", names.getDebugName(4)), ("FamilyName", names.getDebugName(1)),
                              ("Weight", names.getDebugName(2))) if v}
    for t in ("glyf", "loca", "cvt ", "fpgm", "prep", "gasp", "hdmx", "LTSH", "VDMX", "DSIG"):
        if t in font:
            del font[t]
    fb = FontBuilder(font=font)
    fb.isTTF = False
    font.sfntVersion = "OTTO"
    fb.setupCFF(ps, info, strings, {})
    m = font["maxp"]
    m.tableVersion, m.numGlyphs = 0x00005000, len(strings)
    post = font["post"]
    post.formatType = 3.0
    return font


def font_route(a, b):
    def convert(src, out, work):
        from fontTools.ttLib import TTFont, TTLibError
        if a == "eot":
            path = eot_font(src, work)
        elif a == "svg":
            raw = src.read_bytes()
            if not re.search(rb"<(?:\w+:)?font[\s>]", raw) or not re.search(rb"<(?:\w+:)?glyph[\s/>]", raw):
                raise ConversionError("this SVG is a drawing, not an SVG font, so it cannot become a font")
            if b"<!ENTITY" in raw:
                raise ConversionError("this SVG font declares entities, so it was not opened")
            plain = work / "input.svg"
            plain.write_bytes(raw)
            path = work / ("made.otf" if b == "otf" else "made.ttf")
            fontforge(plain, path, work)
        else:
            path = src
        magic = Path(path).open("rb").read(4)
        # FontForge picks its reader by content, so nothing but these containers may reach it
        if magic not in (b"\0\1\0\0", b"true", b"OTTO", b"wOFF", b"wOF2", b"ttcf"):
            raise ConversionError(f"this is not a valid {a} font")
        if magic == b"ttcf":
            warn("this is a font collection; only its first font was converted")
        try:
            font = TTFont(path, fontNumber=0, recalcBBoxes=False, recalcTimestamp=False)
            cff = "CFF " in font or "CFF2" in font
            if not cff and "glyf" not in font:
                raise ConversionError("this font has only bitmap glyphs, which cannot be converted")
            changed = False
            if b == "ttf" and cff or b == "eot" and cff:
                font, changed = to_truetype(font), True
            elif b == "otf" and not cff:
                font, changed = to_cff(font), True
            if b in ("woff", "woff2"):
                font.flavor = b
                font.save(out, reorderTables=None if b == "woff2" else False)
                return
            sfnt = work / f"plain.{'otf' if 'CFF ' in font or 'CFF2' in font else 'ttf'}"
            if not changed and magic in (b"\0\1\0\0", b"true", b"OTTO"):
                shutil.copyfile(path, sfnt)
            else:
                font.flavor = None
                font.save(sfnt, reorderTables=False)
        except (TTLibError, struct.error, AssertionError, KeyError, EOFError) as e:
            raise ConversionError(f"damaged or unsupported font: {type(e).__name__} {e}")
        if b == "svg":
            if "fvar" in font:
                font = make_static(font)
                font.save(sfnt)
            fontforge(sfnt, out, work)
        elif b == "eot":
            write_eot(sfnt, out)
        else:
            shutil.copyfile(sfnt, out)
    return convert


SVG_FONT = "SVG fonts cannot hold hinting or most OpenType features, so those are lost"
for a, outs in (("eot", "otf svg ttf woff woff2"), ("otf", "eot svg ttf woff woff2"), ("svg", "eot otf ttf woff woff2"),
                ("ttf", "eot otf svg woff woff2"), ("woff", "eot otf svg ttf woff2"), ("woff2", "eot otf svg ttf woff")):
    for b in outs.split():
        ROUTES[a, b] = Route(font_route(a, b), "fontforge" if "svg" in (a, b) else "fonttools", SVG_FONT if b == "svg" else "")

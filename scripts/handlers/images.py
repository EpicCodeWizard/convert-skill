"""Raster images, camera RAW, XCF, SVG/PDF/PS/EPS/AI/XPS/EMF/WMF rendering, DjVu to PDF.

ImageMagick decodes and encodes; Chromium draws SVG, Ghostscript draws PDF/PS/EPS/AI,
GhostXPS draws XPS and GIMP flattens XCF. Everything runs inside `work` on plainly
named copies, so odd file names never reach a command line.
"""
import base64
import gzip
import math
import re
import shutil
import struct
import zlib
from pathlib import Path

import core
from core import ConversionError, Route, flag, opt, run, tool, warn

RAW = "3fr arw cr2 cr3 crw dcr dng erf iiq kdc mos mrw nef orf pef raf raw rw2".split()
RASTER = "avif bmp gif heic heif ico j2k jp2 jpf jpg jxl pcd pcx png ppm psb psd tga tiff webp".split()
RASTER_OUT = "avif bmp gif ico jpg png psd tiff webp".split()
ALPHA_OUT = {"avif", "gif", "ico", "png", "psd", "tiff", "webp"}
KEEP_CMYK = {"tiff", "psd"}
NO_ICC = {"bmp", "gif", "ico"}
LOSSY_IN = {"jpg", "heic", "heif", "avif", "webp", "jxl", "pcd"}  # sources where lossless output only adds size


# ---------- option parsing ----------

def number(name, lo, hi, whole=False):
    v = opt(name)
    if v is None:
        return None
    try:
        n = float(str(v).strip().removesuffix("px").removesuffix("%"))
    except ValueError:
        n = math.nan
    if not lo <= n <= hi or (whole and n != int(n)):
        raise ConversionError(f"{name} must be a {'whole ' if whole else ''}number from {lo} to {hi}, got {v!r}")
    return int(n) if whole else n


def color_opt():
    v = opt("background")
    if v is None:
        return None
    v = v.strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{3,8}|[a-zA-Z]{3,30}\d{0,3}|(rgb|hsl)a?\([\d.,% ]+\)", v):
        raise ConversionError(f"background is not a colour: {v!r} (use a name, #rrggbb or rgb(r,g,b))")
    return v


def page_list():
    """The pages option as a list of (first, last), last None when open ended."""
    v = opt("pages")
    if v is None:
        return None
    out = []
    for part in v.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:(-)(\d*))?", part)
        if not m or int(m[1]) < 1 or (m[3] and int(m[3]) < int(m[1])):
            raise ConversionError(f"pages must look like 1-3,7, got {v!r}")
        out.append((int(m[1]), int(m[1]) if not m[2] else int(m[3]) if m[3] else None))
    return out


def pick(count):
    """1-based page numbers selected by the pages option."""
    sel = page_list()
    if sel is None:
        return list(range(1, count + 1))
    out = [n for a, b in sel for n in range(a, min(b or count, count) + 1)]
    if not out:
        raise ConversionError(f"the input has only {count} page(s)")
    return list(dict.fromkeys(out))


def target_bytes():
    v = opt("target_size")
    if v is None:
        return None
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmg]?)(i?)b?\s*", v.lower())
    try:
        n = float(m[1]) * (1024 if m[3] else 1000) ** " kmg".index(m[2] or " ")
    except (TypeError, ValueError):
        n = 0
    if n < 100:
        raise ConversionError(f"target_size must look like 800KB or 8MB, got {v!r}")
    return int(n)


# ---------- ImageMagick ----------

def magick(args, work, ok=(0,)):
    home = Path(tool("imagemagick/magick.exe")).parent
    return run([home / "magick.exe", *args], cwd=work, ok=ok,
               env={"MAGICK_CONFIGURE_PATH": str(home), "MAGICK_TEMPORARY_PATH": str(work)})


def info(name, work):
    """One dict per frame of an image already in work; sizes are after EXIF rotation."""
    r = magick([name, "-quiet", "-auto-orient", "-format",
                r"%m|%w|%h|%[opaque]|%z|%[colorspace]|%x|%U|%T|%[profile:icc]\n", "info:"], work)
    out = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        f = line.split("|", 9)
        if len(f) == 10:
            res = float(re.match(r"[\d.]*", f[6])[0] or 0)
            out.append({"fmt": f[0], "w": int(f[1]), "h": int(f[2]), "alpha": f[3].lower() == "false",
                        "depth": int(f[4]), "cs": f[5], "dpi": res * (2.54 if "Centi" in f[7] else 1),
                        "delay": f[8], "icc": f[9].strip()})
    if not out:
        raise ConversionError("this file is not a readable image")
    return out


def geometry(w, h, resize=True):
    """ImageMagick arguments for crop, rotate and resize; w and h are the source size."""
    a = []
    c = opt("crop")
    if c is not None:
        m = re.fullmatch(r"(\d+)x(\d+)(?:\+(\d+)\+(\d+))?", c.replace(" ", ""))
        if not m or not int(m[1]) or not int(m[2]):
            raise ConversionError(f"crop must look like WxH+X+Y, got {c!r}")
        cw, ch, x, y = int(m[1]), int(m[2]), int(m[3] or 0), int(m[4] or 0)
        if x + cw > w or y + ch > h:
            raise ConversionError(f"crop {c} is outside the {w}x{h} image")
        a += ["-crop", f"{cw}x{ch}+{x}+{y}", "+repage"]
        w, h = cw, ch
    r = number("rotate", -360, 360)
    if r:
        a += ["-virtual-pixel", "background", "-rotate", f"{r:g}", "+repage"]
        if r % 180 == 90:
            w, h = h, w
        elif r % 90:
            t = math.radians(r)
            w, h = (round(abs(w * math.cos(t)) + abs(h * math.sin(t))),
                    round(abs(w * math.sin(t)) + abs(h * math.cos(t))))
    if resize:
        nw, nh = new_size(w, h)
        if (nw, nh) != (w, h):
            a += ["-filter", "Lanczos", "-resize", f"{nw}x{nh}!"]
            w, h = nw, nh
    return a, w, h


def new_size(w, h):
    ow, oh = number("width", 1, 60000, True), number("height", 1, 60000, True)
    s = number("scale", 0.1, 10000)
    if s and (ow or oh):
        raise ConversionError("use either scale or width/height, not both")
    if s:
        return max(1, round(w * s / 100)), max(1, round(h * s / 100))
    if ow and oh:
        if abs(ow / oh - w / h) > 0.02 * w / h:
            warn("width and height were both given, so the picture was stretched to that exact size")
        return ow, oh
    if ow:
        return ow, max(1, round(h * ow / w))
    if oh:
        return max(1, round(w * oh / h)), oh
    return w, h


def colour_args(fmt, meta, strip):
    """Convert to sRGB where the target cannot carry the source colours."""
    a = []
    # not ImageMagick's own sRGB.icc: that is the v4 "perceptual" profile, which visibly shifts colours.
    # Looked up only when needed, because most pictures do not and Ghostscript is a 63 MB download
    srgb = "ghostscript/iccprofiles/srgb.icc"
    if meta["cs"] == "CMYK" and fmt not in KEEP_CMYK:
        if not meta["icc"]:
            a += ["-profile", tool("ghostscript/iccprofiles/default_cmyk.icc")]
        a += ["-profile", tool(srgb)]
    elif meta["cs"] == "Lab" and fmt not in KEEP_CMYK:
        a += ["-colorspace", "sRGB"]
    elif meta["icc"] and "srgb" not in meta["icc"].lower() and (fmt in NO_ICC or strip) \
            and meta["cs"] not in ("Gray", "CMYK"):
        a += ["-profile", tool(srgb)]
    if fmt in NO_ICC:
        a += ["+profile", "icc"]
    return a


def encoder(fmt, lossy_src, depth, alpha, animated, dpi):
    """(ImageMagick arguments without quality, output prefix, default quality or None when lossless)."""
    a, prefix, q = [], "", None
    if fmt == "jpg":
        a, q = ["-sampling-factor", "4:4:4", "-define", "jpeg:dct-method=float"], 95
    elif fmt == "webp":
        a = ["-define", "webp:method=6"]
        q = 95 if lossy_src else None
        if flag("lossless"):
            q = None
    elif fmt == "avif":
        a = ["-define", "heic:chroma=444", "-define", "heic:speed=4", "-depth", "8" if depth <= 8 else "10"]
        q = 95
        if flag("lossless"):
            # identity matrix, otherwise the RGB to YUV step rounds
            q, a = None, ["-define", "heic:chroma=444", "-define", "heic:cicp=1/13/0/1", "-depth", "8" if depth <= 8 else "12"]
            if depth > 12:
                warn("avif holds at most 12 bits per channel, so this 16-bit picture lost its finest steps")
    elif fmt == "png":
        lv = number("level", 0, 9, True)
        a = ["-define", f"png:compression-level={9 if lv is None else lv}"]
    elif fmt == "tiff":
        a = ["-compress", "zip"] + (["-define", "tiff:alpha=unassociated"] if alpha else [])
    elif fmt == "bmp":
        prefix = "BMP:" if alpha else "BMP3:"
    elif fmt == "gif":
        lp = number("loop", 0, 65535, True)
        a = ["-dither", "FloydSteinberg"] + (["-loop", str(lp or 0)] if animated or lp is not None else [])
    if fmt in ("webp", "avif") and animated:
        lp = number("loop", 0, 65535, True) if fmt == "webp" else None
        a += ["-loop", str(lp)] if lp is not None else []
    if fmt in ("png", "tiff", "bmp", "psd", "ico", "gif"):
        if opt("lossless") is not None and not flag("lossless"):
            raise ConversionError(f"{fmt} output has no lossy mode")
    if dpi:
        a += ["-units", "PixelsPerInch", "-density", f"{dpi:g}"]
    return a, prefix, q


def with_quality(fmt, q):
    if fmt == "webp" and q is None:
        # every setting is pixel exact; quality only buys effort, and 100 takes minutes
        return ["-define", "webp:lossless=true", "-define", "webp:exact=true", "-quality", "75"]
    if fmt == "webp":
        return ["-define", "webp:lossless=false", "-define", "webp:use-sharp-yuv=true", "-quality", str(q)]
    if fmt == "avif" and q is None:
        return ["-define", "heic:lossless=true", "-quality", "100"]
    return [] if q is None else ["-quality", str(q)]


def finish(name, fmt, out, work, lossy_src, resize=True, dpi=None, matte="white", choose=False):
    """Apply the picture options to an image in work and write `out`. Returns a list when
    several frames cannot share one file. `choose` applies the pages option to its frames."""
    frames = info(name, work)
    bg = color_opt()
    strip, gray = flag("strip_metadata"), flag("grayscale")
    limit = target_bytes()
    want_q = number("quality", 1, 100, True) if fmt in ("jpg", "webp", "avif") else None
    if limit and fmt not in ("jpg", "webp", "avif"):
        raise ConversionError(f"target_size works for jpg, webp and avif, not {fmt}")
    if limit and want_q:
        raise ConversionError("use either quality or target_size, not both")

    # layered or thumbnail-carrying formats: the picture is one frame, not a sequence
    kind = frames[0]["fmt"]
    with open(Path(work) / name, "rb") as f:
        if f.read(4) in (b"\0\0\1\0", b"\0\0\2\0"):
            kind = "ICO"  # icons can hold PNG pictures, which are then reported as PNG
    if kind in ("PSD", "PSB", "HEIC", "HEIF", "PCD"):
        keep = [1]
    elif kind in ("ICO", "CUR"):
        keep = [1 + max(range(len(frames)), key=lambda i: (frames[i]["w"], frames[i]["depth"]))]
    else:
        keep = pick(len(frames)) if choose else list(range(1, len(frames) + 1))
    paged = kind in ("TIFF", "TIFF64", "PDF")
    animated = len(frames) > 1 and len(keep) > 1 and not paged
    one_file = len(keep) == 1 or (fmt in ("gif", "webp") and animated)

    if animated:  # partial frames need the ones before them
        magick([name, "-coalesce", "full.miff"], work)
        name = "full.miff"
    elif len(frames) > 1 and kind == "GIF":
        magick([f"{name}[0-{keep[0] - 1}]", "-coalesce", "-delete", "0--2", "full.miff"], work) \
            if keep[0] > 1 else magick([f"{name}[0]", "full.miff"], work)
        name, keep = "full.miff", [1]
    if animated and not one_file and fmt != "tiff":
        warn(f"the input is an animation; every frame became its own {fmt} file (use pages=1 for only the first)")

    groups = [keep] if one_file else [[k] for k in keep]
    made = []
    for n, group in enumerate(groups):
        meta = frames[group[0] - 1] if len(frames) >= group[0] else frames[0]
        sel = f"{name}[{','.join(str(k - 1) for k in group)}]"
        a = [sel, "-quiet", "-auto-orient"]
        a += colour_args(fmt, meta, strip or gray)
        alpha = any(frames[k - 1]["alpha"] for k in group) if len(group) > 1 else meta["alpha"]
        fill = bg or (matte if fmt not in ALPHA_OUT else "none")
        a += ["-background", fill]
        rot = number("rotate", -360, 360)
        if rot and rot % 90 and fmt in ALPHA_OUT and not bg:
            a += ["-alpha", "set"]
            alpha = True
        geo, w, h = geometry(meta["w"], meta["h"], resize=resize)
        a += geo
        if gray:
            a += ["-colorspace", "Gray", "+profile", "icc"]  # an RGB profile would not fit a gray picture
        if bg or fmt not in ALPHA_OUT and fmt != "bmp":
            a += ["-alpha", "remove", "-alpha", "off"]
            alpha = False
        elif not alpha:
            a += ["-alpha", "off"]
        if fmt == "bmp" and not bg and alpha:
            warn("the bmp keeps transparency (32-bit); some old programs ignore it")
        big = {"webp": 16383, "jpg": 65500, "gif": 65535, "avif": 65536}.get(fmt)
        if big and max(w, h) > big:
            raise ConversionError(f"{fmt} allows at most {big} pixels per side, this picture is {w}x{h}; set width or scale")
        if strip:
            a += ["-strip"]
        if fmt == "gif" and alpha and not animated:
            # gif has on/off transparency: blend soft edges with white instead of leaving dark fringes
            a += ["(", "-clone", "0", "-background", matte, "-alpha", "remove", "-alpha", "off", ")",
                  "(", "-clone", "0", "-alpha", "extract", "-threshold", "50%", ")",
                  "-delete", "0", "-compose", "CopyAlpha", "-composite", "-compose", "Over"]
        if fmt == "ico":
            a += ico_args(w, h)
        enc, prefix, q = encoder(fmt, lossy_src, meta["depth"], alpha, animated, dpi)
        if want_q:
            if fmt != "jpg" and flag("lossless"):
                raise ConversionError("use either quality or lossless, not both")
            q = want_q
        if fmt == "gif" and animated:
            a += ["-layers", "optimize"]
        name_out = f"done{n}.{fmt}"
        if limit:
            fit_size(a, enc, fmt, prefix, name_out, limit, work)
        else:
            magick(a + enc + with_quality(fmt, q) + [prefix + name_out], work)
        made.append(Path(work) / name_out)
    if fmt == "tiff" and len(made) > 1:  # one file holds all pages; each was edited at its own size
        magick([*[p.name for p in made], "-compress", "zip", "-adjoin", "all.tiff"], work)
        made = [Path(work) / "all.tiff"]
    if len(made) == 1:
        shutil.move(made[0], out)
        return None
    return made


def ico_args(w, h):
    side = min(256, max(w, h))
    sizes = [s for s in (256, 128, 64, 48, 32, 24, 16) if s <= side] or [side]
    if side not in sizes:
        sizes.insert(0, side)
    a = ["-alpha", "set", "-background", "none", "-gravity", "center", "-extent", f"{max(w, h)}x{max(w, h)}"]
    for s in sizes:
        a += ["(", "-clone", "0", "-filter", "Lanczos", "-resize", f"{s}x{s}", ")"]
    return a + ["-delete", "0"]


def fit_size(a, enc, fmt, prefix, name_out, limit, work):
    """Highest quality whose file is no larger than limit."""
    magick(a + ["fit.miff"], work)
    lo, hi, best = 1, 100, None
    while lo <= hi:
        q = (lo + hi) // 2
        magick(["fit.miff", *enc, *with_quality(fmt, q), f"{prefix}try.{fmt}"], work)
        p = Path(work) / f"try.{fmt}"
        if p.stat().st_size <= limit:
            p.replace(Path(work) / name_out)
            best, lo = q, q + 1
        else:
            hi = q - 1
    if best is None:
        raise ConversionError(f"cannot get below {limit:,} bytes even at the lowest quality; also set width or scale")
    warn(f"quality {best} was the highest that fits the target size")


# ---------- handlers: raster and RAW input ----------

def same_format(src, out, work):
    shutil.copyfile(src, out)


def set_options():
    """Names of the options given, without marking them as applied."""
    return set(core._opts[-1])


def plain(src, work, ext):
    p = Path(work) / f"in.{ext}"
    shutil.copyfile(src, p)
    return p.name


def pcd_scene(name, work):
    """Largest resolution stored in a Photo CD file."""
    best = None
    for scene in (5, 4, 3):
        try:
            magick([f"pcd:{name}[{scene}]", f"pcd{scene}.miff"], work)
            m = info(f"pcd{scene}.miff", work)[0]
        except ConversionError:
            continue
        if best is None or m["w"] > best[1]:
            best = (f"pcd{scene}.miff", m["w"])
    if best is None:
        raise ConversionError("this Photo CD file cannot be decoded")
    if best[1] <= 768:
        warn("only the 768x512 base picture could be read from this Photo CD file")
    return best[0]


def raster_to(fmt, ext):
    def fn(src, out, work):
        if fmt == ext and not set_options():
            return same_format(src, out, work)
        name = plain(src, work, ext)
        if ext == "pcd":
            name = pcd_scene(name, work)
        dpi = number("dpi", 1, 10000)
        if ext in RAW:
            name = develop(name, ext, work)
        return finish(name, fmt, out, work, lossy_src=ext in LOSSY_IN or ext in RAW, dpi=dpi, choose=True)
    return fn


def develop(name, ext, work):
    """Decode a camera RAW once at full size, 16-bit, camera white balance."""
    magick(["-quiet", "-define", "dng:use-camera-wb=true", f"{ext}:{name}", "-auto-orient", "raw.miff"], work)
    return "raw.miff"


def raster_to_page(fmt, ext):
    """raster to pdf, eps or ps: the picture goes in losslessly, one page per frame."""
    def fn(src, out, work):
        import img2pdf
        name = plain(src, work, ext)
        dpi = number("dpi", 1, 10000)
        untouched = not (set_options() - {"dpi"})
        if ext == "pcd":
            name = pcd_scene(name, work)
        elif ext in RAW:
            name = develop(name, ext, work)
        frames = info(name, work)
        page_dpi = dpi or (frames[0]["dpi"] if 30 <= frames[0]["dpi"] <= 2400 else 96)
        page_dpi = max(page_dpi, max(max(f["w"], f["h"]) for f in frames) * 72 / 14000)
        layout = img2pdf.get_fixed_dpi_layout_fun((page_dpi, page_dpi))
        pdf = Path(work) / "pic.pdf"
        if fmt == "pdf" and ext == "jpg" and untouched and frames[0]["fmt"] == "JPEG":
            try:  # keep the original JPEG data untouched
                pdf.write_bytes(img2pdf.convert(str(Path(work) / name), layout_fun=layout))
                shutil.move(pdf, out)
                return
            except Exception:
                pass
        jpg_q = number("quality", 1, 100, True) if fmt == "pdf" else None
        mid = "jpg" if jpg_q else "png"
        flat = Path(work) / f"flat.{mid}"
        if fmt == "pdf" and not jpg_q and opt("lossless") is not None:
            flag("lossless")
        # png cannot carry quality, so finish() must not see it twice
        many = finish(name, mid, flat, work, lossy_src=False, choose=True) or [flat]
        pages = []
        for i, p in enumerate(many):
            rel = Path(p).name
            see_through = mid == "png" and info(rel, work)[0]["alpha"]
            if see_through and fmt != "pdf":
                warn(f"{fmt} has no transparency, so clear areas became {opt('background') or 'white'}")
            if fmt == "pdf" and see_through:
                magick([rel, "-units", "PixelsPerInch", "-density", f"{page_dpi:g}", "-compress", "zip", f"pg{i}.pdf"], work)
                pages.append(Path(work) / f"pg{i}.pdf")
            else:
                if see_through:
                    magick([rel, "-background", "white", "-alpha", "remove", "-alpha", "off", f"op{i}.png"], work)
                    rel = f"op{i}.png"
                q = Path(work) / f"pg{i}.pdf"
                q.write_bytes(img2pdf.convert(str(Path(work) / rel), layout_fun=layout))
                pages.append(q)
        if fmt == "pdf":
            import pikepdf
            with pikepdf.new() as doc:
                for p in pages:
                    with pikepdf.open(p) as one:
                        doc.pages.extend(one.pages)
                doc.save(out)
            return
        if fmt == "eps" and len(pages) > 1:
            return [ghost_vector(p, Path(work) / f"v{i}.eps", work, "eps") for i, p in enumerate(pages)]
        ghost_vector(pages, out, work, fmt)
    return fn


# ---------- Ghostscript / GhostXPS ----------

GS_SAFE = ["-dSAFER", "-dBATCH", "-dNOPAUSE", "-dQUIET", "-dNOPROMPT"]


def ghost(kind):
    if kind == "xps":
        return tool("ghostxps/gxpswin64.exe")
    return tool("ghostscript/bin/gswin64c.exe")


def ghost_vector(src, out, work, fmt, kind="pdf", extra=()):
    srcs = src if isinstance(src, list) else [src]
    dev = {"eps": "eps2write", "ps": "ps2write"}[fmt]
    run([ghost(kind), *GS_SAFE, f"-sDEVICE={dev}", "-dColorConversionStrategy=/LeaveColorUnchanged",
         "-dDownsampleColorImages=false", "-dDownsampleGrayImages=false", "-dDownsampleMonoImages=false",
         "-dAutoFilterColorImages=false", "-dAutoFilterGrayImages=false",
         "-dColorImageFilter=/LZWEncode", "-dGrayImageFilter=/LZWEncode",
         *extra, f"-sOutputFile={Path(out).name}", *[Path(s).name for s in srcs]], cwd=work)
    made = Path(work) / Path(out).name
    if made != Path(out):
        shutil.move(made, out)
    return Path(out)


def gs_pages():
    sel = page_list()
    if not sel:
        return []
    return ["-sPageList=" + ",".join(str(a) if a == b else f"{a}-{b or ''}" for a, b in sel)]


def sniff_page_file(src, ext):
    """Real type of an ai/eps/ps/pdf file, since ai can be PDF or PostScript inside."""
    with open(src, "rb") as f:
        head = f.read(4096)
    if b"%PDF-" in head[:1100]:
        return "pdf"
    if ext in ("ps", "eps"):
        return ext  # some old files lack the usual first line, so Ghostscript decides
    if head[:4] == b"\xc5\xd0\xd3\xc6" or b"%!PS" in head[:200]:
        return "eps"
    if ext == "ai":
        raise ConversionError("this .ai file holds no PDF or PostScript data (it was saved without "
                              "'Create PDF Compatible File'); only Illustrator can open it")
    raise ConversionError(f"this is not a valid {ext} file")


def ghost_render(src, kind, work, dpi, alpha, pages, password=None):
    """Render to page PNGs in work, returns their names."""
    for old in Path(work).glob("p-*.png"):
        old.unlink()
    a = [ghost(kind), *GS_SAFE, f"-sDEVICE={'png16malpha' if alpha else 'png16m'}", f"-r{dpi:.6g}",
         "-dTextAlphaBits=4", "-dGraphicsAlphaBits=4", "-dDOINTERPOLATE", *pages]
    if kind == "pdf":
        a += ["-dUseCropBox"] + ([f"-sPDFPassword={password}"] if password else [])
    if kind == "eps":
        a += ["-dEPSCrop"]
    try:
        run([*a, "-sOutputFile=p-%05d.png", src], cwd=work)
    except ConversionError as e:
        if "assword" in str(e) or "invalidfileaccess" in str(e) and kind == "pdf":
            raise ConversionError("the PDF is protected: the password is missing or wrong")
        raise
    made = sorted(p.name for p in Path(work).glob("p-*.png"))
    if not made:
        if kind == "pdf" and password is None:
            raise ConversionError("no pages were rendered (damaged file, wrong page range, or a password is needed)")
        raise ConversionError("no pages were rendered (damaged file, wrong password or wrong page range)")
    return made


def check_pages(pdf, password):
    """Ghostscript silently skips pages that do not exist."""
    import pikepdf
    try:
        with pikepdf.open(pdf, password=password or "") as doc:
            count = len(doc.pages)
    except pikepdf.PasswordError:
        raise ConversionError("the PDF is protected: the password is missing or wrong")
    except pikepdf.PdfError:
        return  # Ghostscript repairs more files, or explains what is wrong
    last = max(b or a for a, b in page_list())
    if last > count:
        raise ConversionError(f"page {last} does not exist, the PDF has {count} page(s)")


def page_to(fmt, ext):
    """pdf, ps, eps, ai, xps to a raster format, default 300 dpi."""
    def fn(src, out, work):
        kind = "xps" if ext == "xps" else sniff_page_file(src, ext)
        name = plain(src, work, kind)
        password = opt("password") if kind == "pdf" else None
        if kind == "pdf" and page_list():
            check_pages(Path(work) / name, password)
        pages = gs_pages() if ext != "eps" else []
        alpha = ext in ("eps", "ai") and fmt in ALPHA_OUT or color_opt() is not None
        dpi = number("dpi", 10, 4800) or 300
        names = ghost_render(name, kind, work, dpi, alpha, pages, password)
        # bigger output than 300 dpi gives: render finer instead of enlarging pixels
        sized = opt("width") or opt("height") or opt("scale")
        if sized and not opt("crop"):
            m = info(names[0], work)[0]
            nw, nh = new_size(m["w"], m["h"])
            grow = max(nw / m["w"], nh / m["h"])
            if grow > 1:
                names = ghost_render(name, kind, work, min(4800, dpi * grow), alpha, pages, password)
        if fmt == "tiff" and len(names) > 1:
            outs = []
            for i, n in enumerate(names):
                sub = Path(work) / f"t{i}.tiff"
                finish(n, "tiff", sub, work, lossy_src=False, dpi=None if sized else dpi)
                outs.append(sub.name)
            magick([*outs, "-compress", "zip", "all.tiff"], work)
            shutil.move(Path(work) / "all.tiff", out)
            return
        made = []
        for i, n in enumerate(names):
            sub = Path(work) / f"o{i:05d}.{fmt}"
            finish(n, fmt, sub, work, lossy_src=False, dpi=None if sized else dpi)
            made.append(sub)
        if len(made) == 1:
            shutil.move(made[0], out)
            return
        return made
    return fn


def pdf_to_txt(src, out, work):
    if sniff_page_file(src, "pdf") != "pdf":
        raise ConversionError("this is not a PDF file")
    name = plain(src, work, "pdf")
    pw = opt("password")
    run([ghost("pdf"), *GS_SAFE, "-sDEVICE=txtwrite", "-dTextFormat=3", *gs_pages(),
         *([f"-sPDFPassword={pw}"] if pw else []), "-sOutputFile=text.txt", name], cwd=work)
    p = Path(work) / "text.txt"
    if not p.exists() or not p.read_bytes().strip(b"\xef\xbb\xbf \r\n\t\x0c"):
        raise ConversionError("no text in this PDF (scanned pages need OCR), or it needs a password")
    shutil.move(p, out)


def xps_to_vector(fmt):
    def fn(src, out, work):
        plain(src, work, "xps")
        if fmt == "eps":  # an EPS file holds one page
            run([ghost("xps"), *GS_SAFE, "-sDEVICE=eps2write", *gs_pages(), "-sOutputFile=v-%05d.eps", "in.xps"], cwd=work)
            made = sorted(Path(work).glob("v-*.eps"))
            if len(made) == 1:
                shutil.move(made[0], out)
                return
            return made
        ghost_vector(Path(work) / "in.xps", out, work, fmt, "xps", gs_pages())
    return fn


# ---------- SVG through Chromium ----------

UNITS = {"": 1, "px": 1, "pt": 96 / 72, "pc": 16, "mm": 96 / 25.4, "cm": 96 / 2.54, "in": 96, "em": 16, "rem": 16, "ex": 8}


def svg_size(data):
    from lxml import etree
    root = None
    try:
        parser = etree.XMLPullParser(events=("start",), resolve_entities=False, no_network=True, recover=True)
        for i in range(0, len(data), 65536):
            parser.feed(data[i:i + 65536])
            for _, el in parser.read_events():
                root = el
                break
            if root is not None:
                break
    except etree.XMLSyntaxError:
        pass
    if root is None or etree.QName(root).localname != "svg":
        raise ConversionError("this is not a valid SVG file")

    def length(v):
        m = re.fullmatch(r"\s*\+?([\d.]+(?:e[+-]?\d+)?)\s*([a-z]*)\s*", v or "", re.I)
        return float(m[1]) * UNITS[m[2].lower()] if m and m[2].lower() in UNITS else None

    w, h = length(root.get("width")), length(root.get("height"))
    vb = [float(x) for x in re.findall(r"[-+]?[\d.]+(?:e[-+]?\d+)?", root.get("viewBox") or "", re.I)]
    if len(vb) == 4 and vb[2] > 0 and vb[3] > 0:
        if w and not h:
            h = w * vb[3] / vb[2]
        elif h and not w:
            w = h * vb[2] / vb[3]
        elif not w:
            w, h = vb[2], vb[3]
    return w or 300, h or 150


def svg_to(fmt, ext):
    def fn(src, out, work):
        data = Path(src).read_bytes()
        if data[:2] == b"\x1f\x8b":
            d = zlib.decompressobj(31)
            data = d.decompress(data, 256 << 20)
            if d.unconsumed_tail:
                raise ConversionError("this svgz unpacks to more than 256 MB")
        w, h = svg_size(data)
        dpi = number("dpi", 1, 4800)
        if dpi:
            w, h = w * dpi / 96, h * dpi / 96
        resized = not opt("crop")
        if resized:
            w, h = new_size(w, h)
        pw, ph = max(1, math.ceil(w - 0.01)), max(1, math.ceil(h - 0.01))
        if max(pw, ph) > 16384:
            raise ConversionError(f"this SVG would be {pw}x{ph} pixels, the limit is 16384 per side; set width or scale")
        (Path(work) / "in.svg").write_bytes(data)
        # inside <img> an SVG cannot run scripts or load anything from disk or network
        (Path(work) / "page.html").write_text(
            "<!doctype html><meta http-equiv=Content-Security-Policy content=\"default-src 'none'; img-src file: data:; "
            "style-src 'unsafe-inline'\"><style>*{margin:0;padding:0}html,body{background:transparent;overflow:hidden}"
            f"img{{display:block;width:{w:.4f}px;height:{h:.4f}px}}</style><img src=in.svg>", encoding="utf-8")
        chrome = tool("chromium/chrome-headless-shell-win64/chrome-headless-shell.exe")
        run([chrome, "--headless", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
             "--force-color-profile=srgb", "--default-background-color=00000000", "--no-first-run",
             "--disable-background-networking", "--proxy-server=127.0.0.1:9", "--disable-extensions",
             f"--user-data-dir={Path(work) / 'chrome'}", f"--window-size={pw},{ph}",
             f"--screenshot={Path(work) / 'shot.png'}", (Path(work) / "page.html").as_uri()], cwd=work, timeout=300)
        if not (Path(work) / "shot.png").exists():
            raise ConversionError("Chromium could not draw this SVG")
        return finish("shot.png", fmt, out, work, lossy_src=False, resize=not resized, dpi=dpi)
    return fn


# ---------- EMF / WMF ----------

def wmf_placeable(data):
    """Bare WMF files lack the size header ImageMagick needs, so build it from the window records."""
    if data[:4] == b"\xd7\xcd\xc6\x9a" or data[40:44] == b" EMF":
        return data
    if len(data) < 18 or data[:4] not in (b"\x01\x00\x09\x00", b"\x02\x00\x09\x00"):
        raise ConversionError("this is not a valid WMF file")
    pos, ext, org = 18, None, (0, 0)
    while pos + 6 <= len(data):
        size, func = struct.unpack_from("<IH", data, pos)
        if size < 3 or func == 0:
            break
        if func in (0x020B, 0x020C) and pos + 10 <= len(data):
            y, x = struct.unpack_from("<hh", data, pos + 6)
            if func == 0x020C and ext is None:
                ext = (x, y)
            elif func == 0x020B:
                org = (x, y)
        pos += size * 2
    if not ext or not ext[0] or not ext[1]:
        raise ConversionError("this WMF file does not say how large the drawing is")
    warn("this WMF has no physical size; its longer side was taken as 8 inches")
    inch = max(1, max(abs(ext[0]), abs(ext[1])) // 8)
    head = struct.pack("<IHhhhhHI", 0x9AC6CDD7, 0, org[0], org[1], org[0] + ext[0], org[1] + ext[1], min(inch, 65535), 0)
    check = 0
    for v in struct.unpack("<10H", head):
        check ^= v
    return head + struct.pack("<H", check) + data


def metafile_to(fmt, ext):
    """Windows draws the metafile at four times the size, then it is averaged down for smooth edges."""
    def fn(src, out, work):
        data = Path(src).read_bytes()
        if ext == "wmf":
            data = wmf_placeable(data)
        elif data[40:44] != b" EMF":
            raise ConversionError("this is not a valid EMF file")
        kind = "emf" if data[40:44] == b" EMF" else "wmf"
        (Path(work) / f"in.{kind}").write_bytes(data)
        dpi = number("dpi", 10, 2400) or 96
        r = magick(["identify", "-quiet", "-density", f"{dpi:g}", "-format", "%w %h", f"{kind}:in.{kind}"], work)
        w, h = (int(x) for x in r.stdout.split()[:2])
        resized = not opt("crop")
        if resized:
            w, h = new_size(w, h)
        if max(w, h) > 30000:
            raise ConversionError(f"this drawing would be {w}x{h} pixels; set a smaller width or dpi")
        k = 4 if max(w, h) <= 6000 else 2 if max(w, h) <= 12000 else 1
        magick(["-quiet", "-size", f"{w * k}x{h * k}", "-background", color_opt() or "white", f"{kind}:in.{kind}",
                "-alpha", "off", "-filter", "Box", "-resize", f"{w}x{h}!", "+set", "units", "drawn.png"], work)
        return finish("drawn.png", fmt, out, work, lossy_src=False, resize=not resized, dpi=dpi)
    return fn


# ---------- XCF through GIMP ----------

def check_xcf(data):
    if data[:9] != b"gimp xcf ":
        raise ConversionError("this is not a GIMP xcf file")
    # CVE-2026-137941, unfixed in GIMP 3.2.8: a Levels filter with a bad channel writes out of bounds.
    # Only the five valid channel names or numbers 0-4 may appear.
    start = data.find(b"gimp:levels")
    if start < 0:
        return
    for m in re.finditer(rb"(?<![\w-])channel(?![\w-])", data[start:]):
        i = start + m.start()
        text = re.match(rb"channel (value|red|green|blue|alpha)\)", data[i:i + 20]) and data[i - 1:i] == b"("
        number = data[i - 4:i] == b"\0\0\0\x08" and data[i + 7:i + 8] == b"\0" \
            and int.from_bytes(data[i + 16:i + 20], "big") <= 4
        if not (text or number):
            raise ConversionError("this xcf has a malformed Levels filter that could attack GIMP, so it was not opened")


def xcf_to(fmt):
    def fn(src, out, work):
        check_xcf(Path(src).read_bytes())
        name = plain(src, work, "xcf")
        if fmt == "psd" and not set_options():
            gimp(name, "layers.psd", work)  # keeps the layers
            shutil.move(Path(work) / "layers.psd", out)
            return None
        gimp(name, "gimp.png", work)
        if fmt in ("eps", "ps", "pdf"):
            return raster_to_page(fmt, "png")(Path(work) / "gimp.png", out, work)
        return finish("gimp.png", fmt, out, work, lossy_src=False, dpi=number("dpi", 1, 10000))
    return fn


def gimp(name, made, work):
    """Open an XCF in GIMP and save it as a layered PSD or as one flattened picture."""
    exe = tool("gimp/bin/gimp-console.exe")
    home = Path(work) / "gimp"
    shutil.copytree(tool("gimp/profile"), home)
    base = Path(work).as_posix()
    flat = "" if made.endswith(".psd") else "(gimp-image-merge-visible-layers image CLIP-TO-IMAGE)"
    script = f"""(let* ((image (car (gimp-file-load RUN-NONINTERACTIVE "{base}/{name}"))))
      {flat} (gimp-file-save RUN-NONINTERACTIVE image "{base}/{made}") (gimp-image-delete image))"""
    from recipes.graphics import babl_folder
    with babl_folder():
        r = run([exe, "-n", "-i", "-d", "-f", "--batch-interpreter", "plug-in-script-fu-eval", "-b", script, "--quit"],
                cwd=work, timeout=900, ok=tuple(range(256)),
                env={"GIMP3_DIRECTORY": str(home), "DBUS_SESSION_BUS_ADDRESS": "null:", "GIO_USE_VFS": "local",
                     "GSETTINGS_BACKEND": "memory", "FONTCONFIG_FILE": str(home / "fonts.conf"), "XDG_CACHE_HOME": str(home / "cache"), "TEMP": str(work), "TMP": str(work)})
    if not (Path(work) / made).exists():
        raise ConversionError("GIMP could not open this xcf: " + (r.stderr + r.stdout).decode("utf-8", "replace").strip()[-600:])


# ---------- DjVu ----------

# an empty font: the text layer is invisible and only needs positions and Unicode values
GLYPHLESS = ("eNqVULFKA0EQfXN7RiOiIhaWR7BQOBUsxEIwNqYJCskH6BLPO+TOHLkEkkZSWlhY2IqdGvADLBT8GEE/4LQ9Z9c1miCIb5nZeW/n5t4uCMA4"
             "uhBwdqsrq8X3rXWAFljdr0UyxgS2mZ8xd/2wcwgNelAp8OTB0uOFy/Udx1rAgijQMtfPHPNB1GxTqvtPOdlhvSbN9/eKR7Idw+IFGmPuHMvI"
             "613eLjJ/Yn4S15Mm+2JYRTUPyivH0c2Vuze18QYhXtXpS7V3/XM3EGry5++YOJm6V/qtDIC+ZhtYGIaglM4xAhv/xCbjjxan78zSvoFZzqR3"
             "G3Na146yTMeg+xx2jELI929hYZQZmY68nku2UmYwbWoLkyiYOqf0UtiJg7KXJBXPb4WygRJCdBAjQBkeEl4V3n20WJdo/PpSwy+LD8/+QJY=")


def sexpr(text):
    """Parse the parenthesised lists djvused prints."""
    esc = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "a": "\a"}

    def unescape(t):
        # octal escapes are bytes of UTF-8 text
        raw = re.sub(rb"\\([0-7]{1,3}|.)", lambda m: bytes([int(m[1], 8) & 255]) if m[1][:1].isdigit()
                     else esc.get(m[1].decode("latin-1"), m[1].decode("latin-1")).encode("latin-1"),
                     t.encode("utf-8"), flags=re.S)
        return raw.decode("utf-8", "replace")

    stack = [[]]
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"|([()])|([^\s()"]+)', text, re.S):
        if m[2] == "(":
            stack.append([])
        elif m[2] == ")":
            if len(stack) > 1:
                done = stack.pop()
                stack[-1].append(done)
        elif m[3]:
            stack[-1].append(int(m[3]) if re.fullmatch(r"-?\d+", m[3]) else m[3])
        else:
            stack[-1].append(("text", unescape(m[1])))
    return stack[0]


def djvu_words(node, line=None):
    """(x0, y0, x1, y1, text) for every word, or line where words are not marked.

    Words take the height of their line. With their own, "Way" and "4" would sit on different
    baselines and programs that read the text would break the line there."""
    if not isinstance(node, list) or len(node) < 5 or not all(isinstance(v, int) for v in node[1:5]):
        return
    kids = node[5:]
    text = "".join(k[1] for k in kids if isinstance(k, tuple))
    if node[0] == "word" and not text:
        text = "".join(k[5][1] for k in kids if isinstance(k, list) and len(k) > 5 and isinstance(k[5], tuple))
        kids = []
    text = re.sub(r"[\x00-\x1f\ufffe\uffff]+", " ", text).strip()
    x0, y0, x1, y1 = node[1:5]
    if node[0] == "line":
        line = y0, y1
    if text:
        if line and line[1] - line[0] < 2 * (y1 - y0):  # a slanted line is much taller than its words
            y0, y1 = line
        yield x0, y0, x1, y1, text
    for k in kids:
        yield from djvu_words(k, line)


def djvu_to_pdf(src, out, work):
    import pikepdf
    from pikepdf import Dictionary, Name
    with open(src, "rb") as f:
        if f.read(8) != b"AT&TFORM":
            raise ConversionError("this is not a DjVu file")
    name = plain(src, work, "djvu")
    sed = tool("djvulibre/djvused.exe")

    def ask(script):
        r = run([sed, name, "-u", "-e", script], cwd=work, timeout=300)
        return r.stdout.decode("utf-8", "replace").replace("\ufeff", "")

    count = int(re.search(r"\d+", ask("n"))[0])
    pages = pick(count)
    q = number("quality", 1, 100, True)
    # pages with only a black and white layer are stored as fax-compressed bitmaps, the rest as full colour
    dump = run([tool("djvulibre/djvudump.exe"), name], cwd=work, timeout=300).stdout.decode("utf-8", "replace")
    bodies = re.split(r"FORM:DJVU \[", dump)[1:]
    mono = {n for n, b in enumerate(bodies, 1) if "Sjbz" in b and not re.search(r"\b(BG|FG)(44|jp|bz|2k)\b", b.split("FORM:")[0])}
    groups = [("black", [p for p in pages if p in mono]), ("color", [p for p in pages if p not in mono])]
    for mode, some in groups:
        if some:
            run([tool("djvulibre/ddjvu.exe"), "-format=pdf", f"-mode={mode}", *([f"-quality={q}"] if q else []),
                 "-page=" + ",".join(map(str, some)), name, f"{mode}.pdf"], cwd=work)

    ids = {}
    for line in ask("ls").splitlines():
        m = re.match(r"\s*(\d+)\s+P\s+\d+\s+(.+?)\s*$", line)
        if m:
            ids[m[2].split(" T=")[0]] = int(m[1])
    (Path(work) / "dump.txt").write_text(
        "".join(f"select {p}; size; print-txt\n" for p in pages), encoding="ascii")
    dump = run([sed, name, "-u", "-f", "dump.txt"], cwd=work, timeout=900).stdout.decode("utf-8", "replace").replace("\ufeff", "")
    parts = re.split(r"^width=(\d+) height=(\d+)(?: rotation=(\d+))?[^\n]*$", dump, flags=re.M)[1:]
    title, author = opt("title"), opt("author")

    # both groups go back into the asked page order
    with pikepdf.new() as pdf:
        opened = {mode: (pikepdf.open(Path(work) / f"{mode}.pdf"), some) for mode, some in groups if some}
        for p in pages:
            part, some = opened["black" if p in mono else "color"]
            pdf.pages.append(part.pages[some.index(p)])
        font = None
        for i, page in enumerate(pdf.pages):
            if i * 4 + 3 >= len(parts):
                break
            w, h, turn = int(parts[i * 4]), int(parts[i * 4 + 1]), int(parts[i * 4 + 2] or 0)
            words = [t for n in sexpr(parts[i * 4 + 3]) for t in djvu_words(n)]
            if not words:
                continue
            if turn:
                warn("text on rotated DjVu pages was left out of the PDF text layer")
                continue
            font = font or djvu_font(pdf)
            box = [float(v) for v in page.mediabox]
            sx, sy = (box[2] - box[0]) / w, (box[3] - box[1]) / h
            ops = [b"q BT 3 Tr"]
            for x0, y0, x1, y1, text in words:
                size = max(1.0, (y1 - y0) * sy)
                code = (text + " ").encode("utf-16-be")
                natural = (len(code) // 2 - 1) * size * 0.5
                stretch = max(1.0, min(5000.0, 100 * (x1 - x0) * sx / natural))
                ops.append(b"/FT %.2f Tf %.2f Tz 1 0 0 1 %.2f %.2f Tm <%s> Tj" % (
                    size, stretch, box[0] + x0 * sx, box[1] + (y0 * sy) + 0.2 * size, code.hex().encode()))
            ops.append(b"ET Q")
            page.contents_add(b"q", prepend=True)
            page.contents_add(b"Q\n" + b"\n".join(ops))
            if Name.Font not in page.resources:
                page.resources[Name.Font] = Dictionary()
            page.resources[Name.Font][Name.FT] = font

        marks = sexpr(ask("print-outline"))
        if marks:
            where = {p: i for i, p in enumerate(pages)}

            def target(ref):
                ref = ref[1:] if ref.startswith("#") else None
                if ref is None:
                    return None
                n = ids.get(ref) or (int(ref) if ref.isdigit() else None)
                return where.get(n)

            def items(nodes):
                got = []
                for n in nodes:
                    if not isinstance(n, list) or len(n) < 2 or not isinstance(n[0], tuple):
                        continue
                    kids = items(n[2:])
                    to = target(n[1][1]) if isinstance(n[1], tuple) else None
                    if to is None and not kids:
                        continue
                    it = pikepdf.OutlineItem(n[0][1], to)
                    it.children.extend(kids)
                    got.append(it)
                return got

            with pdf.open_outline() as ol:
                ol.root.extend(items(marks[0][1:] if isinstance(marks[0], list) else []))
        with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
            if title:
                meta["dc:title"] = title
            if author:
                meta["dc:creator"] = [author]
        pdf.save(out)


def djvu_font(pdf):
    from pikepdf import Array, Dictionary, Name
    ttf = zlib.decompress(base64.b64decode(GLYPHLESS))
    file = pdf.make_stream(ttf, Length1=len(ttf))
    info_ = pdf.make_indirect(Dictionary(
        Type=Name.FontDescriptor, FontName=Name.GlyphLess, Flags=4, FontBBox=Array([0, -200, 500, 800]),
        ItalicAngle=0, Ascent=800, Descent=-200, CapHeight=800, StemV=80, FontFile2=file))
    cid = pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name.GlyphLess, FontDescriptor=info_, DW=500,
        CIDSystemInfo=Dictionary(Registry=b"Adobe", Ordering=b"Identity", Supplement=0),
        CIDToGIDMap=pdf.make_stream(bytes(131072))))
    ranges = [f"<{b:02x}00> <{b:02x}ff> <{b:02x}00>" for b in range(256)]
    blocks = "\n".join(f"{len(c)} beginbfrange\n" + "\n".join(c) + "\nendbfrange"
                       for c in (ranges[k:k + 100] for k in range(0, 256, 100)))
    cmap = ("/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            "/CMapName /Adobe-Identity-UCS def /CMapType 2 def\n"
            "1 begincodespacerange <0000> <ffff> endcodespacerange\n"
            f"{blocks}\nendcmap CMapName currentdict /CMap defineresource pop end end")
    return pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type0, BaseFont=Name.GlyphLess, Encoding=Name("/Identity-H"),
        DescendantFonts=Array([cid]), ToUnicode=pdf.make_stream(cmap.encode())))


# ---------- route table ----------

EMF_NOTE = "metafiles are drawn by Windows on a white background, so transparency is lost"
ROUTES = {}
for i in RASTER + RAW + ["xcf"]:
    if i == "xcf":
        raster, page, eng = xcf_to, xcf_to, "GIMP + ImageMagick"
    else:
        raster, page, eng = (lambda o, i=i: raster_to(o, i)), (lambda o, i=i: raster_to_page(o, i)), "ImageMagick"
    note = {"pcd": "the 64Base detail layer of Photo CD files is not decoded (largest result is 3072x2048)"}.get(i, "")
    if i in RAW:
        note = "camera RAW was developed with standard settings, not the camera maker's own look"
    for o in RASTER_OUT:
        ROUTES[i, o] = Route(raster(o), eng, note)
    for o in ("eps", "pdf", "ps"):
        ROUTES[i, o] = Route(page(o), eng + " + img2pdf" + ("" if o == "pdf" else " + Ghostscript"),
                             note)
for o in "avif bmp gif ico jpg psd tiff webp".split():
    for i in ("ai", "eps", "ps", "pdf"):
        ROUTES[i, o] = Route(page_to(o, i), "Ghostscript + ImageMagick")
    for i in ("svg", "svgz"):
        ROUTES[i, o] = Route(svg_to(o, i), "Chromium + ImageMagick")
    for i in ("emf", "wmf"):
        ROUTES[i, o] = Route(metafile_to(o, i), "ImageMagick (Windows metafile player)", EMF_NOTE)
    ROUTES["xps", o] = Route(page_to(o, "xps"), "GhostXPS + ImageMagick")
ROUTES["pdf", "png"] = Route(page_to("png", "pdf"), "Ghostscript + ImageMagick")
ROUTES["pdf", "txt"] = Route(pdf_to_txt, "Ghostscript")
ROUTES["xps", "eps"] = Route(xps_to_vector("eps"), "GhostXPS")
ROUTES["xps", "ps"] = Route(xps_to_vector("ps"), "GhostXPS")
ROUTES["djvu", "pdf"] = Route(djvu_to_pdf, "DjVuLibre + pikepdf")

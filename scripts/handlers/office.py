"""Word processing, spreadsheet, slide, Publisher/Draw and iWork files.

Microsoft formats go through the installed Microsoft Office, everything else
through LibreOffice. Page images are drawn from the PDF of either one.
"""
import base64
import copy
import csv
import html
import io
import json
import re
import shutil
import sys
import urllib.parse
import winreg
import zipfile
import zlib
from pathlib import Path

import core
import fetch
from core import ConversionError, Route, flag, opt, run, tool, warn

HERE = Path(__file__).resolve().parent
PANDOC = "pandoc/pandoc.exe"
WORD = {"doc", "docm", "docx", "dot", "dotx", "rtf", "txt", "html"}
EXCEL = {"xls", "xlsm", "xlsx"}
SLIDES = {"ppt", "pptx", "pptm", "pot", "potx", "pps", "ppsx"}
LO_TEXT = {"odt", "abw", "zabw", "lwp", "wpd", "wps", "hwp", "pages"}
LO_SHEET = {"ods", "et", "numbers"}
LO_SLIDES = {"odp", "dps", "key"}
DRAW = {"odg", "pub"}
IWORK = {"pages", "numbers", "key"}
DECKS = SLIDES | LO_SLIDES
PAGED = WORD | EXCEL | LO_TEXT | LO_SHEET | {"csv", "md"}
IMAGES = {"jpg", "png", "bmp"}
KINGSOFT = {"wps": ("WordDocument", "doc", "docx"), "et": ("Workbook", "xls", "xlsx"),
            "dps": ("PowerPoint Document", "ppt", "pptx")}
PAGE_SIZES = {  # points
    "a3": (841.9, 1190.55), "a4": (595.3, 841.9), "a5": (419.55, 595.3), "b4": (708.65, 1000.65),
    "b5": (498.9, 708.65), "letter": (612, 792), "legal": (612, 1008), "tabloid": (792, 1224)}
UNITS = {"mm": 72 / 25.4, "cm": 72 / 2.54, "in": 72, "pt": 1, "": 1, "px": 0.75}


# ---------- options ----------

def number(name, default, low, high):
    v = opt(name)
    if v is None:
        return default
    try:
        n = float(v)
    except ValueError:
        n = None
    if n is None or not low <= n <= high:
        raise ConversionError(f"{name} must be a number from {low} to {high}, not {v!r}")
    return n


def page_range(text, count):
    """'1-3,7' to 1-based page numbers, checked against count when it is known."""
    out = []
    for part in text.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:(-)(\d*))?", part)
        if not m:
            raise ConversionError(f"pages should look like 1-3,7, not {text!r}")
        a = int(m[1])
        b = int(m[3]) if m[3] else (count or a) if m[2] else a
        if a < 1 or b < a:
            raise ConversionError(f"bad page range {part!r}")
        if b > (count or 100000):
            raise ConversionError(f"page {b} does not exist, there are {count}")
        out += range(a, b + 1)
    return list(dict.fromkeys(out))


def layout():
    """page_size, landscape and margin, in points."""
    size, name, margin = opt("page_size"), None, opt("margin")
    if size:
        name = size.lower()
        if name in PAGE_SIZES:
            size = PAGE_SIZES[name]
        else:
            m = re.fullmatch(r"([\d.]+)\s*(mm|cm|in|pt)?\s*x\s*([\d.]+)\s*(mm|cm|in|pt)", name)
            if not m:
                raise ConversionError(f"page_size must be one of {', '.join(PAGE_SIZES)} or like 20x30cm")
            u = UNITS[m[4]]
            size = (float(m[1]) * UNITS.get(m[2] or m[4], u), float(m[3]) * u)
    if margin is not None:
        m = re.fullmatch(r"([\d.]+)\s*(mm|cm|in|pt|px|)", margin.lower())
        if not m:
            raise ConversionError(f"margin should look like 1cm, not {margin!r}")
        margin = max(float(m[1]) * UNITS[m[2]], 0.01)  # 0 would read as unset
    land = opt("landscape")
    return dict(page_size=size, page_name=name, margin=margin, landscape=None if land is None else flag("landscape"))


# ---------- making hostile input harmless ----------

REMOTE = re.compile(r"^\s*(?:https?:|ftp:|file:/*[^/:]+/(?!/)|\\\\|//)", re.I)


def remote(url):
    return bool(REMOTE.match(url)) and not re.match(r"^\s*file:/*[a-z][:|]", url, re.I)


def defuse_ooxml(p):
    """Cut remote templates, linked pictures and objects, which Office would fetch on open."""
    kinds = ("/image", "/attachedTemplate", "/frame", "/oleObject", "/subDocument")
    changed = {}
    try:
        with zipfile.ZipFile(p) as z:
            for n in z.namelist():
                if not n.endswith(".rels") or z.getinfo(n).file_size > 50_000_000:
                    continue
                text = z.read(n).decode("utf-8", "replace")

                def fix(m):
                    tag = m[0]
                    t = re.search(r'\bTarget\s*=\s*(["\'])(.*?)\1', tag, re.S)
                    k = re.search(r'\bType\s*=\s*(["\'])(.*?)\1', tag, re.S)
                    if t and k and "External" in tag and k[2].endswith(kinds) and remote(html.unescape(t[2])):
                        return tag[:t.start(2)] + "file:///C:/not-loaded" + tag[t.end(2):]
                    return tag
                new = re.sub(r"<Relationship\b[^>]*>", fix, text)
                if new != text:
                    changed[n] = new.encode()
            if not changed:
                return
            q = p.with_name("clean_" + p.name)
            with zipfile.ZipFile(q, "w", zipfile.ZIP_DEFLATED) as o:
                for i in z.infolist():
                    data = changed.get(i.filename) or z.read(i)
                    o.writestr(copy.copy(i), data)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as e:
        # fail closed: Office may still open what Python cannot read, and then fetch its links
        raise ConversionError(f"this Office file is damaged ({e})")
    q.replace(p)
    warn("content linked from the internet was not loaded")


def defuse_rtf(p):
    b = p.read_bytes()
    n = re.sub(rb"\{\\\*\\template[^{}]*\}", b"", b)
    # ADDIN fields do nothing; a made-up address would make Word stop and ask
    n = re.sub(rb'(\\fldinst(?:\s|[{}]|\\\*|\\[a-z]+-?\d*)*)(?:DDE(?:AUTO)?(?=\s)|(?:INCLUDEPICTURE|INCLUDETEXT|LINK)'
               rb'(?=\s[^{}]*?(?:https?:|ftp:|file:|\\\\\\\\)))', rb"\1ADDIN", n, flags=re.I)
    if n != b:
        p.write_bytes(n)


def clean_html(src, work):
    """One safe HTML file with every local picture beside it; nothing is fetched."""
    from lxml import html as lx
    from PIL import Image
    raw = src.read_bytes()
    m = re.search(rb'charset\s*=\s*["\']?([\w-]+)', raw[:4096], re.I)
    text = decode(raw, m and m[1].decode())
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    if not text.strip():
        raise ConversionError("the HTML file is empty")
    root = lx.document_fromstring(text)
    base = src.resolve().parent
    skipped = 0

    def local(url):
        nonlocal skipped
        url = (url or "").strip()
        if not url or url.startswith("#"):
            return None
        if url.lower().startswith("data:"):
            head, _, body = url.partition(",")
            try:
                return base64.b64decode(re.sub(r"\s", "", urllib.parse.unquote(body)) + "==") if ";base64" in head.lower() \
                    else urllib.parse.unquote_to_bytes(body)
            except ValueError:
                return None
        if not re.match(r"[a-z][a-z0-9+.-]*:|//|\\\\", url, re.I):
            p = (base / urllib.parse.unquote(url.split("?")[0].split("#")[0])).resolve()
            if p.is_file() and base in p.parents and p.stat().st_size < 200_000_000:
                return p.read_bytes()
        skipped += 1
        return None

    for e in list(root.iter("script", "iframe", "object", "embed", "applet", "base", "noscript", "source")):
        e.drop_tree()
    for e in list(root.iter("meta")):
        if e.get("http-equiv") or e.get("charset"):
            e.drop_tree()
    for e in list(root.iter("link")):
        css = local(e.get("href")) if "stylesheet" in (e.get("rel") or "").lower() else None
        if css is not None:
            s = lx.Element("style")
            s.text = decode(css)
            e.addprevious(s)
        e.drop_tree()

    def css_clean(t):
        return re.sub(r"@import[^;]*;?|url\([^)]*\)", "", t or "", flags=re.I)
    for e in root.iter("style"):
        e.text = css_clean(e.text)
    for n, e in enumerate(list(root.iter("img"))):
        data = local(e.get("src"))
        for a in ("srcset", "loading"):
            e.attrib.pop(a, None)
        if data and data.lstrip()[:5].lower() in (b"<?xml", b"<svg ", b"<svg>"):
            warn("SVG pictures in the page were left out")
            data = None
        name = None
        if data:
            try:
                im = Image.open(io.BytesIO(data))
                kind = im.format
                name = f"img{n}." + {"JPEG": "jpg", "GIF": "gif"}.get(kind, "png")
                if kind in ("PNG", "JPEG", "GIF"):
                    (work / name).write_bytes(data)
                else:
                    im.save(work / name)
                if not (e.get("width") or e.get("height") or "width" in (e.get("style") or "")):
                    e.set("width", str(im.width))
                    e.set("height", str(im.height))
            except Exception:
                name = None
        if name:
            e.set("src", name)
        else:
            e.tag, e.text = "span", f"[{e.get('alt')}]" if e.get("alt") else ""
            e.attrib.clear()
    for e in root.iter():
        if not isinstance(e.tag, str):
            continue
        if e.get("style"):
            e.set("style", css_clean(e.get("style")))
        for a in list(e.attrib):
            if a.startswith("on") or a in ("background", "data", "poster", "codebase") or (a == "src" and e.tag != "img"):
                del e.attrib[a]
    if skipped:
        warn(f"{skipped} picture or style link(s) outside the page's own folder were not loaded")
    out = work / "in.html"
    body = lx.tostring(root, encoding="unicode", doctype="<!DOCTYPE html>")
    body = re.sub(r"(<head[^>]*>)", r'\1<meta http-equiv="Content-Type" content="text/html; charset=utf-8">', body, count=1)
    out.write_text(body, encoding="utf-8")
    return out


def decode(b, hint=None):
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if b.startswith(bom):
            return b.decode(enc, "replace")
    for enc in ("utf-8", hint, "cp1252"):
        try:
            return b.decode(enc) if enc else b.decode("utf-8")
        except (UnicodeDecodeError, LookupError):
            pass
    return b.decode("latin-1")


# ---------- the two engines ----------

class Unusable(Exception):
    pass


class Missing(Unusable):
    pass


def fall_back(e, name="LibreOffice"):
    """Tell the user that LibreOffice does the work, in the note and in the reported tool."""
    warn(f"{e}, so LibreOffice was used instead; layout may differ slightly")
    for r in core.routes().values():
        r.tool = r.tool.replace("Microsoft Office", name)


def office(app, src, fmt, work, **job):
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, app + ".Application\\CLSID"))
    except OSError:
        raise Missing(f"Microsoft {app} is not installed")
    out = work / f"office_out.{fmt}"
    jf = work / "office_job.json"
    jf.write_text(json.dumps(dict(job, app=app, src=str(src), out=str(out), fmt=fmt)), encoding="utf-8")
    for p in ("psutil", "pywin32"):  # the helper is a separate process, without the import hook
        fetch.package(p)
    r = run([sys.executable, HERE / "_office_com.py", jf], timeout=2400, ok=(0, 1, 3),
            env={"PYTHONIOENCODING": "utf-8"})
    if r.returncode:
        msg = r.stderr.decode("utf-8", "replace").strip()[-800:]
        if r.returncode == 3:
            raise Unusable(msg)
        if app != "Excel" and re.search(r"password", msg, re.I):
            msg = "the password is missing or wrong"
        raise ConversionError(f"{app}: {msg}")
    done = json.loads(jf.read_text(encoding="utf-8"))
    for m in done["made"]:
        if not Path(m[1] if isinstance(m, list) else m).is_file():
            raise ConversionError(f"{app} reported success but wrote no file; try again")
    if done.get("fitted"):
        warn("a sheet wider than the page was shrunk to fit its width")
    if done.get("renamed"):
        warn("Excel writes spaces in sheet names as _ in ods files")
    return done["made"]


def libre(src, fmt, work, **job):
    out = work / f"libre_out.{fmt}"
    profile = work / "lo_profile"
    java = src.suffix == ".hwp"
    if not profile.exists():  # locked-down copy: no macros, no web access, extensions already registered
        shutil.copytree(tool("libreoffice/profile"), profile)
        if java:
            shutil.copytree(tool("libreoffice-hwp/user"), profile / "user", dirs_exist_ok=True)
    for k in ("page_size", "margin"):  # points to 1/100 mm
        v = job.get(k)
        job[k] = v and ([x * 2540 / 72 for x in v] if k == "page_size" else v * 2540 / 72)
    job.setdefault("landscape", None)
    job.pop("range", None)
    jf = work / "libre_job.json"
    jf.write_text(json.dumps(dict(job, src=str(src), out=str(out), fmt=fmt, profile=str(profile), java=java)),
                  encoding="utf-8")
    r = run([tool("libreoffice/program/python.exe"), HERE / "_office_lo.py", jf], timeout=1200, ok=(0, 1),
            env={"PYTHONIOENCODING": "utf-8", **({"JAVA_HOME": tool("java-jre")} if java else {})})
    if r.returncode or not out.is_file():
        raise ConversionError("LibreOffice: " + r.stderr.decode("utf-8", "replace").strip()[-800:])
    if b"fitted" in r.stdout:
        warn("a sheet wider than the page was shrunk to fit its width")
    return [str(out)]


def ole_or_zip(p):
    with open(p, "rb") as f:
        b = f.read(8)
    return "ole" if b.startswith(b"\xd0\xcf\x11\xe0") else "zip" if b.startswith(b"PK") else "other"


def prepare(src, work):
    """Copy the input under a plain name, harmless, with the extension that says what it really is."""
    fmt = core.ALIASES.get(core.detect_format(src), core.detect_format(src))
    kind = ole_or_zip(src)
    if fmt == "html":
        return clean_html(src, work), fmt
    if fmt == "csv":
        p = work / "in.xlsx"
        csv_to_xlsx(src, p)
        return p, "xlsx"
    if fmt == "txt":
        p = work / "in.txt"
        p.write_text(decode(src.read_bytes()), encoding="utf-8-sig", newline="")
        return p, fmt
    if fmt == "dot" and kind == "other" and not src.read_bytes()[:5] == b"{\\rtf":
        raise ConversionError("this .dot file is not a Word template (Graphviz graphs use the same extension)")
    if fmt in KINGSOFT:
        stream, old, new = KINGSOFT[fmt]
        if kind == "ole" and stream.encode("utf-16-le") in src.read_bytes():
            fmt = old  # WPS Office's own files are Microsoft compatible
        elif kind == "zip":
            fmt = new
    if kind == "other" and fmt in WORD | EXCEL | SLIDES:
        head = src.read_bytes()[:65536].replace(b"\0", b"").lstrip(b"\xef\xbb\xbf\xff\xfe \r\n\t").lower()
        page = re.search(rb"<(?:!doctype html|html|head|body|table|meta)[\s>]", head)
        if head.startswith(b"mime-version:") or b"\nmime-version:" in head[:2000] or not page and head.startswith(b"<?xml"):
            raise ConversionError(f"this .{fmt} is really a web archive or XML file; open it in Office and save it as a normal Office file first")
        if page and fmt in ("doc", "dot", "rtf", "xls"):
            # web exports often carry an Office extension; Office would load their remote pictures
            p = clean_html(src, work)
            if fmt != "xls":
                return p, "html"
            return Path(p.replace(work / "in.xls")), "xls"
        old = head.startswith((b"\x09", b"\xdb\xa5", b"\x9b\xa5", b"\x31\xbe")) and fmt in ("doc", "dot", "xls")  # before 1995
        raw = src.read_bytes()[:4096]
        text = raw.startswith((b"\xff\xfe", b"\xfe\xff")) or not re.search(rb"[\0-\x08\x0e-\x1a\x1c-\x1f]", raw)
        if (fmt.endswith(("x", "m")) or head.startswith(b"%pdf") or fmt == "rtf" and not head.startswith(b"{\\rtf")
                or not text and not old):
            raise ConversionError(f"this is not a valid {fmt} file")
    p = work / f"in.{fmt}"
    shutil.copyfile(src, p)
    if kind == "zip" and fmt in WORD | EXCEL | SLIDES:
        defuse_ooxml(p)
    if fmt in ("rtf", "doc", "dot") and kind == "other":
        defuse_rtf(p)
    return p, fmt


def native(p, fmt, to, work, **job):
    """Convert with the engine that owns the format. Returns the helper's list of results."""
    app = "Word" if fmt in WORD else "Excel" if fmt in EXCEL else "PowerPoint" if fmt in SLIDES else None
    if app:
        try:
            return office(app, p, to, work, **job)
        except Unusable as e:
            advice = "" if isinstance(e, Missing) else ": close it, then try again"
            if job.get("output_password"):
                raise ConversionError(f"{e}. Setting a password needs Microsoft {app}{advice}")
            if to == "xps" or job.get("pages") and to != "emf":
                raise ConversionError(f"{e}. This conversion needs Microsoft {app}{advice}")
            fall_back(e, "LibreOffice + inkscape" if to == "emf" else "LibreOffice")
            job.pop("dpi", None)
            if to == "emf":
                pages = ",".join(map(str, job.pop("pages", None) or []))
                return core.step(libre(p, "pdf", work, **job)[0], "emf", work, {"pages": pages} if pages else None)
            if to == "csv":
                return sheets_to_csv(libre(p, "xlsx", work, **dict(job, sheet=None))[0], work, job.get("sheet"))
            if to == "html" and app == "Excel":
                job.pop("sheet", None)
    return libre(p, to, work, **job)


# ---------- finishing ----------

def draw_pages(pdf, out, fmt, work, pages, password=None):
    import pypdfium2 as pdfium
    q = int(number("quality", 95, 1, 100)) if fmt == "jpg" else None
    dpi, width, height = number("dpi", 200, 10, 2400), number("width", 0, 1, 30000), number("height", 0, 1, 30000)
    gray = flag("grayscale")
    doc = pdfium.PdfDocument(str(pdf), password=password)
    made = []
    try:
        for i in page_range(pages, len(doc)) if pages else range(1, len(doc) + 1):
            page = doc[i - 1]
            w, h = page.get_size()
            s = min([v / x for v, x in ((width, w), (height, h)) if v] or [dpi / 72])
            if max(w, h) * s > 30000:
                raise ConversionError(f"page {i} would be {w * s:.0f}x{h * s:.0f} pixels; lower the dpi")
            im = page.render(scale=s, fill_color=(255, 255, 255, 255)).to_pil().convert("L" if gray else "RGB")
            made.append(save_image(im, work / f"page{i}.{fmt}", fmt, s * 72, q))
            page.close()
    finally:
        doc.close()
    return made


def save_image(im, p, fmt, dpi, quality):
    kw = dict(dpi=(dpi, dpi))
    if fmt == "jpg":
        kw.update(quality=quality, subsampling=0, optimize=True)
    im.save(p, {"jpg": "JPEG", "png": "PNG", "bmp": "BMP"}[fmt], **kw)
    return p


def finish_pdf(pdf, out, pages, title, author):
    lock = opt("output_password")
    if not (pages or title or author or lock):
        shutil.move(pdf, out)
        return
    import pikepdf
    with pikepdf.open(pdf) as d:
        if pages:
            keep = page_range(pages, len(d.pages))
            order = [d.pages[i - 1] for i in keep]
            for i in range(len(d.pages), 0, -1):
                if i not in keep:
                    del d.pages[i - 1]
            if [p.objgen for p in order] != [p.objgen for p in d.pages]:
                raise ConversionError("pages must be in rising order for PDF")
        with d.open_metadata() as m:
            if title:
                m["dc:title"] = title
            if author:
                m["dc:creator"] = [author]
        d.remove_unreferenced_resources()
        d.save(out, encryption=pikepdf.Encryption(owner=lock, user=lock) if lock else None)


def data_uri(b, mime):
    return f"data:{mime};base64,{base64.b64encode(b).decode()}"


def inline_pictures(text, folder):
    """Office writes pictures into a side folder; put them into the page."""
    mimes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".svg": "image/svg+xml"}

    def sub(m):
        p = (folder / urllib.parse.unquote(html.unescape(m[2]))).resolve()
        if folder.resolve() in p.parents and p.is_file() and p.suffix.lower() in mimes:
            return m[1] + data_uri(p.read_bytes(), mimes[p.suffix.lower()]) + '"'
        return m[0]
    return re.sub(r'(\bsrc\s*=\s*")([^"]+)"', sub, text)


def finish_sheets_html(made, title, folder):
    styles, bodies = [], []
    for name, f in made:
        t = inline_pictures(Path(f).read_text(encoding="utf-8", errors="replace"), folder)
        styles += re.findall(r"<style\b.*?</style>", t, re.S | re.I)
        body = re.search(r"<body[^>]*>(.*)</body>", t, re.S | re.I)
        bodies.append((f"<h2>{html.escape(name)}</h2>\n" if len(made) > 1 else "") + (body[1] if body else ""))
    return (f'<!DOCTYPE html>\n<html><head><meta charset="utf-8"><title>{html.escape(title)}</title>\n'
            + "\n".join(styles) + "\n</head><body>\n" + "\n".join(bodies) + "\n</body></html>\n")


def deck_html(pdf, pages, title):
    """Every slide as a sharp picture with its text on top, invisible but selectable and searchable."""
    import pypdfium2 as pdfium
    parts = []
    doc = pdfium.PdfDocument(str(pdf))
    try:
        for n in page_range(pages, len(doc)) if pages else range(1, len(doc) + 1):
            page = doc[n - 1]
            w, h = page.get_size()
            buf = io.BytesIO()
            page.render(scale=1920 / w).to_pil().convert("RGB").save(buf, "PNG", optimize=True)
            tp = page.get_textpage()
            text = []
            for i in range(tp.count_rects()):
                l, b, r, t = tp.get_rect(i)
                s = tp.get_text_bounded(l, b, r, t).strip()
                if s:
                    text.append(f'<text x="{l:.1f}" y="{h - b:.1f}" font-size="{max(t - b, 1):.1f}" '
                                f'textLength="{max(r - l, 1):.1f}" lengthAdjust="spacingAndGlyphs">{html.escape(s)}</text>')
            parts.append(f'<svg viewBox="0 0 {w:.1f} {h:.1f}" role="img" aria-label="Slide {n}">'
                         f'<image width="{w:.1f}" height="{h:.1f}" href="{data_uri(buf.getvalue(), "image/png")}"/>'
                         f'<g fill="transparent" font-family="sans-serif">{"".join(text)}</g></svg>')
    finally:
        doc.close()
    return (f'<!DOCTYPE html>\n<html><head><meta charset="utf-8"><title>{html.escape(title)}</title>\n'
            "<style>body{margin:0;background:#444}svg{display:block;width:min(96vw,1400px);margin:2vh auto}</style>\n"
            "</head><body>\n" + "\n".join(parts) + "\n</body></html>\n")


def deck_eps(pdf, work, pages):
    run([tool("ghostscript/bin/gswin64c.exe"), "-dSAFER", "-dBATCH", "-dNOPAUSE", "-q", "-sDEVICE=eps2write",
         "-dEPSCrop", *([f"-sPageList={pages}"] if pages else []), "-o", work / "slide%05d.eps", pdf])
    return sorted(work.glob("slide*.eps"))


# ---------- text, csv and markdown ----------

MD_IN = "markdown+lists_without_preceding_blankline+autolink_bare_uris+emoji+task_lists"
MD_OUT = "gfm+footnotes+tex_math_dollars"
SAFE_IMAGES = """
local function bad(s) return s:match('^%a[%w+.-]*:') and not s:match('^data:') or s:match('^[/\\\\]') or s:match('%.%.') end
function Image(i)
  if not bad(i.src) then return nil end
  if FORMAT:match('html') and i.src:match('^https?:') then i.attributes['external'] = '1'; return i end
  return i.caption
end
"""


def pandoc(src, reader, writer, out, work, *args, cwd=None):
    run([tool(PANDOC), "-f", reader, "-t", writer, "--wrap=none", "-o", out, *args, src], cwd=cwd or work)


def from_md(src, work):
    """Markdown input as a UTF-8 copy, plus the pandoc arguments that keep it local."""
    p = work / "in.md"
    p.write_text(decode(src.read_bytes()), encoding="utf-8")
    if re.search(r"!\[[^\]]*\]\(\s*<?(?:[a-z][a-z0-9+.-]*:|/|\\|[^)\s]*\.\.)(?<!data:)", p.read_text(encoding="utf-8"), re.I):
        warn("pictures from the internet or from outside the file's own folder were not embedded")
    lua = work / "safe.lua"
    lua.write_text(SAFE_IMAGES, encoding="utf-8")
    return p, ["--lua-filter", lua, "--resource-path", src.resolve().parent]


def meta(title, author):
    return [a for k, v in (("title", title), ("author", author)) if v for a in ("--metadata", f"{k}={v}")]


def to_md(p, reader, out, work):
    """Pictures go into the file itself, since the result is a single file."""
    pandoc(p, reader, MD_OUT, out, work, "--extract-media", "media")
    text = out.read_text(encoding="utf-8")
    mimes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
             ".svg": "image/svg+xml", ".emf": "image/emf", ".wmf": "image/wmf"}
    root = (work / "media").resolve()
    for f in root.rglob("*") if root.exists() else ():
        if f.is_file() and f.suffix.lower() in mimes:
            rel = f.relative_to(work.resolve()).as_posix()
            uri = data_uri(f.read_bytes(), mimes[f.suffix.lower()])
            text = text.replace("./" + rel, uri).replace(rel, uri)
    out.write_text(text, encoding="utf-8")


def read_csv(src):
    text = decode(src.read_bytes())
    try:
        d = csv.Sniffer().sniff(text[:20000], ",;\t|").delimiter
    except csv.Error:
        d = ","
    csv.field_size_limit(2 ** 31 - 1)
    return d, csv.reader(io.StringIO(text, newline=""), delimiter=d)


def csv_to_xlsx(src, out):
    """Values are typed only when nothing is lost, so 007, long ids and =formulas stay as written."""
    import datetime
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.utils import get_column_letter
    delim, rows = read_csv(src)
    rows = list(rows)
    cols = max(map(len, rows), default=0)
    if len(rows) > 1048576 or cols > 16384:
        raise ConversionError("too big for one Excel sheet (1,048,576 rows x 16,384 columns)")
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Sheet1")
    widths = [0] * cols
    for r in rows[:2000]:
        for i, v in enumerate(r):
            widths[i] = max(widths[i], max(map(len, v.split("\n"))))
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(w + 2, 6), 60)
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToHeight = 0
    if sum(min(w + 2, 60) for w in widths) > 95:
        ws.page_setup.orientation = "landscape"
    for r in rows:
        line = []
        for v in r:
            c = WriteOnlyCell(ws)
            m = re.fullmatch(r"-?(?:0|[1-9]\d*)(?:([.,])(\d+))?", v)
            if m and (m[1] != "," or delim != ",") and len(re.sub(r"\D", "", v).lstrip("0")) <= 15 and v != "-0":
                c.value = float(v.replace(",", ".")) if m[1] else int(v)
                if m[1]:
                    c.number_format = "0." + "0" * len(m[2])
            elif re.fullmatch(r"(?:19|20)\d\d-\d\d-\d\d", v):
                try:
                    c.value = datetime.date.fromisoformat(v)
                    c.number_format = "yyyy-mm-dd"
                except ValueError:
                    c.value = v
            elif v:
                if len(v) > 32767:
                    raise ConversionError("a cell is longer than Excel's limit of 32,767 characters")
                c.value = ILLEGAL_CHARACTERS_RE.sub("", v)
                c.data_type = "s"
            line.append(c)
        ws.append(line)
    wb.save(out)


def sheets_to_csv(book, work, want):
    """Exact values of each visible sheet that has data, the way the Excel helper writes them."""
    from openpyxl import load_workbook
    wb = load_workbook(book, data_only=True)
    sheets = [s for s in wb.worksheets if s.sheet_state == "visible"]
    if want:
        names = [s.title.lower() for s in wb.worksheets]
        n = names.index(want.lower()) if want.lower() in names else int(want) - 1 if want.isdigit() else -1
        if not 0 <= n < len(names):
            raise ConversionError(f"no sheet {want!r}; sheets are: " + ", ".join(s.title for s in wb.worksheets))
        sheets = [wb.worksheets[n]]
    else:
        sheets = [s for s in sheets if any(v is not None for r in s.iter_rows(values_only=True) for v in r)] or sheets[:1]

    def text(v):
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, float):
            return str(int(v)) if v == int(v) and abs(v) < 1e15 else format(v, ".15g")
        if hasattr(v, "year"):
            return str(v).removesuffix(" 00:00:00")
        if hasattr(v, "total_seconds"):
            s = round(v.total_seconds())
            return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}"
        return "" if v is None else str(v)
    made = []
    for i, s in enumerate(sheets):
        made.append(work / f"sheet{i}.csv")
        with open(made[-1], "w", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\r\n").writerows([text(v) for v in r] for r in s.iter_rows(min_row=1, min_col=1, values_only=True))
    return made


def csv_to_html(src, title):
    _, rows = read_csv(src)
    body = []
    for i, r in enumerate(rows):
        t = "th" if i == 0 else "td"
        body.append("<tr>" + "".join(f"<{t}>{html.escape(v)}</{t}>" for v in r) + "</tr>")
    return ('<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
            f"<title>{html.escape(title)}</title>\n<style>table{{border-collapse:collapse;font:14px sans-serif}}"
            "th,td{border:1px solid #bbb;padding:4px 8px;white-space:pre-wrap;text-align:left}</style></head><body>\n<table>\n"
            + "\n".join(body) + "\n</table>\n</body></html>\n")


def full_size(pdf):
    """Apple shrinks the preview to 400 points high; bring A4 and Letter pages back to their real size."""
    import pikepdf
    with pikepdf.open(pdf, allow_overwriting_input=True) as d:
        for p in d.pages:
            x, y, w, h = (float(v) for v in p.mediabox)
            long, short = max(w - x, h - y), min(w - x, h - y)
            if long > 420 or "/CropBox" in p.obj or "/Annots" in p.obj:
                return
            paper = min((841.9, 595.3), (792, 612), key=lambda a: abs(a[0] / a[1] - long / short))
            if abs(paper[0] / paper[1] - long / short) > 0.02:
                return
            k = paper[0] / long
            p.contents_add(f"q {k:.6f} 0 0 {k:.6f} 0 0 cm".encode(), prepend=True)
            p.contents_add(b"Q")
            p.mediabox = [x * k, y * k, w * k, h * k]
        d.save(pdf)


def iwork_preview(src, work):
    """Older iWork files carry Apple's own PDF of the whole document."""
    try:
        with zipfile.ZipFile(src) as z:
            for n in z.namelist():
                if n.lower().endswith("quicklook/preview.pdf") and z.getinfo(n).file_size < 500_000_000:
                    p = work / "preview.pdf"
                    p.write_bytes(z.read(n))
                    full_size(p)
                    return p
    except (zipfile.BadZipFile, RuntimeError):
        pass
    return None


# ---------- the handler ----------

def convert(src, out, work):
    src, out, work = Path(src), Path(out), Path(work)
    a = core.detect_format(src)
    a = core.ALIASES.get(a, a)
    to = out.suffix[1:]
    title, author = (opt("title"), opt("author")) if to not in IMAGES | {"txt", "md", "csv", "eps", "emf"} else (None, None)
    sheets = a in EXCEL | LO_SHEET
    job = dict(title=title, author=author)
    if a in WORD | EXCEL | SLIDES | {"csv", "md"} and to in ("doc", "docx", "xls", "xlsx", "ppt", "pptx"):
        job["output_password"] = opt("output_password")
    if a not in ("md", "txt", "csv", "html"):
        job["password"] = opt("password")
    if a in PAGED and to in IMAGES | {"pdf", "xps", "doc", "docx", "odt", "rtf"}:
        job.update(layout())
    if sheets and to in IMAGES | {"pdf", "xps", "csv", "html"} and (to != "html" or a in EXCEL):
        job["sheet"] = opt("sheet")
    pages = opt("pages") if a in DECKS or to in IMAGES | {"pdf", "xps"} else None

    if a == "csv" and to == "html":
        out.write_text(csv_to_html(src, title or ""), encoding="utf-8")
        return
    if a == "txt" and to in ("md", "html"):
        text = decode(src.read_bytes())
        if to == "html":
            text = ('<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
                    f"<title>{html.escape(title or '')}</title></head>\n"
                    f'<body><pre style="white-space:pre-wrap">{html.escape(text)}</pre></body></html>\n')
        out.write_text(text, encoding="utf-8")
        return
    if a == "md":
        p, args = from_md(src, work)
        args += meta(title, author)
        if to == "html":
            if not title and not re.match(r"---\s*\n(?:.*\n)*?title\s*:", p.read_text(encoding="utf-8")):
                args += ["--metadata", "pagetitle=Document"]
            pandoc(p, MD_IN, "html5", out, work, "-s", "--embed-resources", "--mathml", *args)
            return
        if to == "txt":
            pandoc(p, MD_IN, "plain", out, work, *args)
            return
        styled = any(v is not None for k, v in job.items() if k in ("page_size", "margin", "landscape", "output_password"))
        if to == "odt" and not styled:
            pandoc(p, MD_IN, "odt", out, work, "-s", *args)
            return
        p, fmt = work / "in.docx", "docx"
        pandoc(work / "in.md", MD_IN, "docx", p, work, *args)
        if to == "docx" and not styled:
            shutil.move(p, out)
            return
    else:
        preview = iwork_preview(src, work) if a in IWORK and to in IMAGES | {"pdf"} else None
        if preview and not any(job.get(k) for k in ("sheet", "page_size", "margin", "password")) and job.get("landscape") is None:
            warn("made from the PDF preview Apple stored in the file")
            if to == "pdf":
                return finish_pdf(preview, out, pages, title, author)
            return draw_pages(preview, out, to, work, pages)
        p, fmt = prepare(src, work)
    deck = fmt in DECKS

    if to in ("md", "epub") or (deck and to == "txt"):
        if fmt not in ("odt", "docx", "pptx") or job.get("password") or pages:
            mid = "pptx" if deck else "docx"
            p = Path(native(p, fmt, mid, work, **job, **slide_pages(fmt, pages))[0])
            if fmt in LO_SLIDES and pages:
                raise ConversionError("pages is not available for this conversion")
            fmt = mid
        reader = {"docx": "docx+styles"}.get(fmt, fmt) if to == "epub" else fmt
        if to == "md":
            to_md(p, reader, out, work)
        elif to == "epub":
            pandoc(p, "docx", "epub3", out, work, "--mathml", *meta(title or "Document", author))
        else:
            pandoc(p, reader, "plain", out, work)
        return

    if deck and fmt in SLIDES and to in ("png", "jpg", "emf"):
        return slides_to_pictures(p, fmt, to, work, job, pages)
    if to in IMAGES or to == "eps" or (deck and to == "html"):
        pdf = native(p, fmt, "pdf", work, **job)[0]
        if to == "eps":
            return deck_eps(pdf, work, ",".join(map(str, page_range(pages, None))) if pages else None)
        if to == "html":
            out.write_text(deck_html(pdf, pages, title or ""), encoding="utf-8")
            return
        return draw_pages(pdf, out, to, work, pages)

    if to == "pdf":
        return finish_pdf(native(p, fmt, "pdf", work, **job)[0], out, pages, title, author)
    if pages and not (deck and fmt in SLIDES):
        keep = page_range(pages, None)
        if to != "xps" or keep != list(range(keep[0], keep[-1] + 1)):
            raise ConversionError("this conversion takes one unbroken page range such as 2-5" if to == "xps"
                                  else "pages is not available for this conversion")
        job["range"] = (keep[0], keep[-1])
        pages = None
    if to == "xps" and fmt in LO_TEXT:  # LibreOffice cannot write XPS, Word can
        p, fmt = Path(libre(p, "docx", work, **job)[0]), "docx"
        job["password"] = None
    if to == "csv" and fmt in LO_SHEET:  # Excel reads out exact values, LibreOffice would write them as displayed
        p, fmt = Path(libre(p, "xlsx", work, **dict(job, sheet=None))[0]), "xlsx"
        job["password"] = None
    made = native(p, fmt, to, work, **job, **slide_pages(fmt, pages))
    if to == "html":
        if made and isinstance(made[0], list):
            text = finish_sheets_html(made, title or "", work)
        else:
            text = inline_pictures(Path(made[0]).read_text(encoding="utf-8", errors="replace"), work)
        out.write_text(text, encoding="utf-8")
        return
    if to == "txt":
        text = Path(made[0]).read_text(encoding="utf-8-sig", errors="replace")
        out.write_text(text, encoding="utf-8")
        return
    return [Path(m) for m in made]


def slide_pages(fmt, pages):
    return {"pages": page_range(pages, None)} if pages and fmt in SLIDES else {}


def slides_to_pictures(p, fmt, to, work, job, pages):
    from PIL import Image
    if to == "emf":
        return [Path(m) for m in native(p, fmt, "emf", work, dpi=96, **job, **slide_pages(fmt, pages))]
    q = int(number("quality", 95, 1, 100)) if to == "jpg" else None
    dpi, width, height = number("dpi", 200, 10, 600), number("width", 0, 1, 12000), number("height", 0, 1, 12000)
    gray = flag("grayscale")
    try:
        made = office("PowerPoint", p, "png", work, dpi=600 if width or height else dpi, **job, **slide_pages(fmt, pages))
    except Unusable as e:
        fall_back(e)
        return draw_pages(libre(p, "pdf", work, **job)[0], None, to, work, pages)
    if to == "png" and not (width or height or gray):
        return [Path(m) for m in made]
    done = []
    Image.MAX_IMAGE_PIXELS = None
    for i, m in enumerate(made):
        im = Image.open(m).convert("L" if gray else "RGB")
        s = min([v / x for v, x in ((width, im.width), (height, im.height)) if v] or [1])
        if s != 1:
            im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
        done.append(save_image(im, work / f"slide{i:05d}.{to}", to, dpi if s == 1 else 600 * s, q))
    return done


# ---------- routes ----------

N_LWP = "Word Pro files open in LibreOffice only, which can drop tables, pictures and formatting; check the result"
N_PUB = "complex Publisher layouts can shift; Publisher itself is the only exact reader"
N_HWP = "read by the H2Orestart extension for LibreOffice; layout can differ from Hancom Office"
N_IWORK = "Pages, Numbers and Keynote exist only on Apple devices; LibreOffice's import can lose layout or content"
N_WPD = "opened without the original program, so layout can differ from it"
N_DECK_HTML = "each slide becomes a picture with selectable text; animations are not kept"
N_MD = "Markdown cannot hold page layout; text, headings, lists, tables, notes and pictures are kept"
N_CSV = "csv holds values only; each sheet that has data becomes its own file"
N_TXT = "plain text drops formatting and pictures"

SPEC = """
abw lwp wpd wps zabw => doc docx html jpg md odt pdf png rtf txt
csv => html jpg ods pdf png xls xlsx
doc docm docx => md
dps pps ppsx => eps html jpg md odp pdf png ppt pptx txt
et => csv html jpg ods pdf png xls xlsx
md => doc docx html jpg odt png rtf txt
odg pub => bmp jpg pdf png
odp => eps html jpg md pdf png txt
ods => csv html jpg pdf png
odt => html jpg md pdf png rtf txt
ppt pptm pptx => eps html md txt
rtf => html jpg md odt pdf png txt
txt => doc docx html jpg md odt png rtf
xls xlsm xlsx => csv
doc => docx html jpg odt pdf png rtf txt xps
docm dot dotx hwp => doc docx html jpg odt pdf png rtf txt xps
docx => doc html jpg odt pdf png rtf txt xps
html => doc docx odt rtf txt
odt rtf => doc docx
pot potx pptm => emf jpg odp pdf png ppt pptx xps
ppt => emf jpg odp pdf png pptx xps
pptx => emf jpg odp pdf png ppt xps
xls => html jpg ods pdf png xlsx xps
xlsm => html jpg ods pdf png xls xlsx xps
xlsx => html jpg ods pdf png xls xps
odp => ppt pptx
ods => xls xlsx
key => jpg pdf png ppt pptx
numbers => csv jpg pdf png xls xlsx
pages => doc docx epub jpg pdf png txt
"""


def build():
    routes = {}
    for line in SPEC.strip().splitlines():
        left, right = line.split(" => ")
        for a in left.split():
            for b in right.split():
                notes = [{"lwp": N_LWP, "pub": N_PUB, "hwp": N_HWP, "wpd": N_WPD, "abw": N_WPD, "zabw": N_WPD,
                          "wps": N_WPD, "dps": N_WPD, "et": N_WPD}.get(a) or (N_IWORK if a in IWORK else "")]
                notes.append(N_MD if b == "md" and a != "txt" else N_CSV if b == "csv"
                             else N_DECK_HTML if b == "html" and a in DECKS else N_TXT if b == "txt" else "")
                name = ("Microsoft Office" if a in WORD | EXCEL | SLIDES | {"csv"} else "pandoc" if a == "md" else "LibreOffice")
                if b == "md":
                    name += " + pandoc" if name != "pandoc" else ""
                routes[a, b] = Route(convert, name, "; ".join(n for n in notes if n))
    return routes


ROUTES = build()

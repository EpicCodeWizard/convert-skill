"""Ebooks (calibre), markup (pandoc) and web pages (Chromium)."""
import html as htmllib
import io
import os
import re
import shutil
import struct
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote
from xml.etree import ElementTree

import core
from core import ConversionError, Route, flag, opt, run, tool, warn

from . import _browser

COMICS = ("cbz", "cbr", "cbc")
# LIT files lose the display property, which would flatten tables and lists
TABLE_CSS = ("table{display:table!important}thead{display:table-header-group!important}"
             "tbody{display:table-row-group!important}tr{display:table-row!important}"
             "td,th{display:table-cell!important}li{display:list-item!important}")
OFFLINE = {v: "http://127.0.0.1:9" for v in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}

# ---------------------------------------------------------------- options

UNITS = {"in": 1, "cm": 1 / 2.54, "mm": 1 / 25.4, "pt": 1 / 72, "px": 1 / 96}
PAPER = {"a0": (841, 1189), "a1": (594, 841), "a2": (420, 594), "a3": (297, 420), "a4": (210, 297),
         "a5": (148, 210), "a6": (105, 148), "b4": (250, 353), "b5": (176, 250),
         "letter": (215.9, 279.4), "legal": (215.9, 355.6), "tabloid": (279.4, 431.8),
         "ledger": (431.8, 279.4), "executive": (184.15, 266.7)}


def _length(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(in|cm|mm|pt|px)", text.strip().lower())
    if not m and text.strip() in ("0", "none"):
        return 0.0
    if not m:
        raise ConversionError(f"not a length: {text!r}. Use a unit, e.g. 1cm, 0.5in, 36pt")
    return float(m[1]) * UNITS[m[2]]


def _paper():
    """page_size option in inches, or None."""
    v = opt("page_size")
    if v is None:
        return None
    k = v.strip().lower()
    if k in PAPER:
        return tuple(x / 25.4 for x in PAPER[k])
    m = re.fullmatch(r"([\d.]+)\s*x\s*([\d.]+)\s*(in|cm|mm|pt|px)", k)
    if not m:
        raise ConversionError(f"unknown page size {v!r}. Use {', '.join(PAPER)} or e.g. 150x200mm")
    size = tuple(_length(f"{x}{m[3]}") for x in (m[1], m[2]))
    if min(size) < 0.5:
        raise ConversionError(f"page size too small: {v}")
    return size


def _margin(size, landscape):
    v = opt("margin")
    if v is None:
        return None
    m = _length(v)
    w, h = size or (8.5, 11)
    if 2 * m >= min(w, h) - 0.2:
        raise ConversionError(f"margin {v} leaves no room on the page")
    return m


def _number(name, lo, hi):
    v = opt(name)
    if v is None:
        return None
    m = re.fullmatch(r"(\d+)\s*(?:px|dpi|%)?", v.strip().lower())
    if not m or not lo <= int(m[1]) <= hi:
        raise ConversionError(f"{name} must be a whole number from {lo} to {hi}, got {v!r}")
    return int(m[1])


def _pages():
    """pages option as [(first, last or None)], or None."""
    v = opt("pages")
    if v is None:
        return None
    out = []
    for part in v.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:(-)(\d*))?", part)
        a = int(m[1]) if m else 0
        b = (int(m[3]) if m[3] else None) if m and m[2] else a
        if a < 1 or (b is not None and b < a):
            raise ConversionError(f"bad page range {v!r}. Use e.g. 1-3,7 or 5-")
        out.append((a, b))
    return out


def _meta():
    return opt("title"), opt("author")


# ------------------------------------------------------------------- pdf


def _open_pdf(path, password=""):
    import pikepdf
    try:
        return pikepdf.open(path, password=password or "")
    except pikepdf.PasswordError:
        raise ConversionError("wrong PDF password" if password else "the PDF needs a password (password=...)")
    except pikepdf.PdfError as e:
        raise ConversionError(f"not a readable PDF: {e}")


def _edit_pdf(src, out, pages=None, title=None, author=None, password=""):
    """Page selection and metadata without touching page content."""
    with _open_pdf(src, password) as pdf:
        if pages:
            n = len(pdf.pages)
            if any(a > n or (b or 0) > n for a, b in pages):
                raise ConversionError(f"the document has only {n} pages")
            keep = [i for a, b in pages for i in range(a - 1, b or n)]
            for i in keep:
                pdf.pages.append(pdf.pages[i])
            del pdf.pages[:n]
        if title or author:
            with pdf.open_metadata() as m:
                if title:
                    m["dc:title"] = title
                if author:
                    m["dc:creator"] = [author]
        pdf.save(out)


# --------------------------------------------------------------- calibre


def _calibre(src, out, work, args=()):
    cfg = Path(work) / "calibre_cfg"
    cfg.mkdir(exist_ok=True)
    env = {"CALIBRE_CONFIG_DIRECTORY": str(cfg), "CALIBRE_CACHE_DIRECTORY": str(cfg / "cache"),
           "CALIBRE_TEMP_DIR": str(work), "PYTHONUTF8": "1", **OFFLINE}
    if Path(src).suffix.lower() in (".html", ".htm"):
        # otherwise every linked local file joins the book, even from other folders
        args = [*args, "--max-levels", "0"]
    try:
        return run([tool("calibre/ebook-convert.exe"), src, out, *args], env=env, timeout=3600)
    except ConversionError as e:
        if re.search(r"\bDRM", str(e)):
            raise ConversionError("this book is locked with DRM and cannot be converted") from None
        raise


def _ebook_args(a, b, toc=True):
    args = ["--output-profile", "default" if b == "lrf" else "tablet"]  # tablet never shrinks images
    if a in COMICS:
        args.append("--no-process")
    elif b != "lrf":
        args.append("--disable-font-rescaling")
    if b == "epub":
        args += ["--no-default-epub-cover", "--preserve-cover-aspect-ratio"]
    if b == "mobi":
        args += ["--mobi-file-type", "both", "--mobi-keep-original-images"]
    if a == "lit":
        args += ["--extra-css", TABLE_CSS]
    if b == "txt":
        args += ["--txt-output-encoding", "utf-8"]
    title, author = _meta()
    if title:
        args += [f"--title={title}"]
    if author:
        args += [f"--authors={author}"]
    if toc and b not in ("lrf", "oeb"):
        t = opt("toc")
        on = flag("toc")
        if b in ("azw3", "mobi"):
            if t is not None and not on:
                args.append("--no-inline-toc")
        elif on:
            args.append("--epub-inline-toc" if b in ("epub", "pdf") else "--inline-toc")
    return args


def _pack_oeb(folder, out):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(folder.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(folder).as_posix())
    warn("Open eBook is a folder of files, so the .oeb is a zip of that folder (content.opf inside)")


def _to_ebook(src, out, work, a, b, args):
    """calibre run for any output it writes well."""
    if b == "oeb":
        folder = work / "oeb_out"
        _calibre(src, folder, work, args)
        _pack_oeb(folder, out)
        return
    if b == "pdf":
        _book_pdf(src, out, work, args)
        return
    if b == "mobi":
        fixed = _mobi_pictures(src, work, a)
        if fixed != src:
            src, args = fixed, [x for x in args if x != "--no-process"]
    if b == "pdb":
        args = args + _pdb_format(src, work, a)
    _calibre(src, out, work, args)


def _hop_args(a):
    return ["--output-profile", "tablet", "--no-process" if a in COMICS else "--disable-font-rescaling",
            *(["--extra-css", TABLE_CSS] if a == "lit" else [])]


def _mobi_pictures(src, work, a):
    """MOBI has no PNG and calibre would make 256-colour GIFs, so rich PNGs become top-quality JPEGs first."""
    from PIL import Image
    book, fixed, changed = work / "pictures.epub", work / f"{src.stem}.epub", False
    _calibre(src, book, work, _hop_args(a) + ["--no-default-epub-cover"])
    with zipfile.ZipFile(book) as z, zipfile.ZipFile(fixed, "w", zipfile.ZIP_DEFLATED) as o:
        for i in z.infolist():
            data = z.read(i)
            if data[:4] == b"\x89PNG":
                with Image.open(io.BytesIO(data)) as im:
                    im = im.convert("RGBA")
                    if im.getcolors(256) is None:
                        flat, buf = Image.new("RGB", im.size, "white"), io.BytesIO()
                        flat.paste(im, mask=im.getchannel("A"))
                        flat.save(buf, "JPEG", quality=97, subsampling=0)
                        data, changed = buf.getvalue(), True
            o.writestr(i, data)
    return fixed if changed else src


def _pdb_format(src, work, a):
    """eReader keeps pictures and styling but only Western letters; other scripts need UTF-8 text."""
    probe = work / "probe.txt"
    _calibre(src, probe, work, ["--txt-output-encoding", "utf-8"])
    text = probe.read_text("utf-8")
    lost = sum(1 for c in text if c.isalpha() and not c.encode("cp1252", "ignore"))
    if lost * 100 <= len(text):
        if lost:
            warn(f"{lost} letters outside the Western alphabet become ? in PDB")
        return ["--format", "ereader"]
    warn("the text is not in a Western alphabet, so the PDB holds plain UTF-8 text without pictures")
    return ["--format", "doc", "--pdb-output-encoding", "utf-8"]


def _book_pdf(src, out, work, args):
    """calibre reads the book, Chromium prints it (calibre's own PDF engine hangs on some PCs)."""
    book = work / "print.epub"
    _calibre(src, book, work, args + ["--no-default-epub-cover", "--no-svg-cover", "--flow-size", "0"])
    page, title, author = _one_page(book, work / "book")
    title = src.stem if title in (None, "Unknown") else title
    author = None if author == "Unknown" else author
    _print(page, out, work, page.parent, scripts=False, title=title, author=author, book=True)


def _one_page(epub, folder):
    """Join the chapters of a calibre EPUB, which share one flattened stylesheet, into one XHTML file."""
    from lxml import etree
    folder.mkdir()
    with zipfile.ZipFile(epub) as z:
        z.extractall(folder)  # written by calibre just now, extractall also strips ".."
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    opf = next(folder.rglob("*.opf"))
    book = etree.parse(str(opf), parser)
    x, dc = "{http://www.w3.org/1999/xhtml}", "{http://purl.org/dc/elements/1.1/}"
    title, author = (book.findtext(f".//{dc}{k}") or None for k in ("title", "creator"))
    items = {i.get("id"): i.get("href") for i in book.iter("{*}item")}
    files = [opf.parent / unquote(items[r.get("idref")]) for r in book.iter("{*}itemref")]
    number = {f.resolve(): n for n, f in enumerate(files)}
    root = etree.Element(x + "html", nsmap={None: x[1:-1]})
    head, body = etree.SubElement(root, x + "head"), etree.SubElement(root, x + "body")
    etree.SubElement(head, x + "title").text = title
    sheets = []

    def moved(url, base, link):
        """A relative URL inside one chapter, as seen from the joined page."""
        if re.match(r"[a-z][\w+.-]*:|[/\\]", url, re.I):
            return url
        path, _, frag = url.partition("#")
        target = (base.parent / unquote(path)).resolve() if path else base.resolve()
        if link and target in number:
            return f"#f{number[target]}" + (f"-{frag}" if frag else "")
        return quote(os.path.relpath(target, folder.resolve()).replace("\\", "/")) + (f"#{frag}" if frag else "")

    for n, f in enumerate(files):
        doc = etree.parse(str(f), parser).getroot()
        for e in doc.iter(etree.Element):
            if e.get("id"):
                e.set("id", f"f{n}-{e.get('id')}")
            for k in ("src", "href", "{http://www.w3.org/1999/xlink}href", "poster"):
                if e.get(k):
                    svg_ref = k[0] == "{" and e.get(k).startswith("#")
                    e.set(k, moved(e.get(k), f, svg_ref or e.tag == x + "a"))
        for s in doc.iter(x + "link", x + "style"):
            key = s.get("href") or s.text
            if key and key not in sheets and (s.tag == x + "style" or "stylesheet" in s.get("rel", "")):
                sheets.append(key)
                head.append(s)
        old = doc.find(x + "body")
        if old is None:
            continue
        old.tag = x + "div"
        old.set("id", f"f{n}")
        old.set("style", old.get("style", "") + ";margin-top:0" + (";break-before:page" if n else ""))
        body.append(old)
    page = folder / "joined.xhtml"
    etree.ElementTree(root).write(str(page), encoding="utf-8", xml_declaration=True)
    return page, title, author


def ebook(a, b):
    def fn(src, out, work):
        _to_ebook(src, out, work, a, b, _ebook_args(a, b))
    return fn


def pdf_to_ebook(b):
    def fn(src, out, work):
        pages, pw = _pages(), opt("password")
        with _open_pdf(src, pw) as pdf:
            locked = pdf.is_encrypted
        if pages or locked:
            clean = work / src.name
            _edit_pdf(src, clean, pages, password=pw)
            src = clean
        _to_ebook(src, out, work, "pdf", b, _ebook_args("pdf", b))
    return fn


def txt_to_ebook(b):
    def fn(src, out, work):
        plain = work / src.name
        plain.write_bytes(_text(src).encode("utf-8"))
        _to_ebook(plain, out, work, "txt", b, _ebook_args("txt", b) + ["--input-encoding", "utf-8"])
    return fn


def _name_headings(doc, out):
    """RTF headings often carry only an outline level; calibre looks for styles called "heading N"."""
    from lxml import etree
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(doc) as z:
        body, styles = (etree.fromstring(z.read(f"word/{n}.xml")) for n in ("document", "styles"))
        heads = {s.get(w + "styleId") for s in styles.iter(w + "style")
                 if s.find(w + "name") is not None and s.find(w + "name").get(w + "val", "").lower().startswith("heading")}
        made = {}
        for p in body.iter(w + "p"):
            pr = p.find(w + "pPr")
            level = pr.find(w + "outlineLvl") if pr is not None else None
            style = pr.find(w + "pStyle") if pr is not None else None
            old = style.get(w + "val") if style is not None else None
            if level is None or old in heads or not level.get(w + "val", "").isdigit() or int(level.get(w + "val")) > 5:
                continue
            n = int(level.get(w + "val")) + 1
            if (n, old) not in made:
                made[n, old] = f"OutlineHeading{n}_{len(made)}"
                new = etree.SubElement(styles, w + "style", {w + "type": "paragraph", w + "styleId": made[n, old]})
                etree.SubElement(new, w + "name", {w + "val": f"heading {n}"})
                if old:
                    etree.SubElement(new, w + "basedOn", {w + "val": old})
            if style is None:
                style = etree.Element(w + "pStyle")
                pr.insert(0, style)
            style.set(w + "val", made[n, old])
        new = {"word/document.xml": body, "word/styles.xml": styles}
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as o:
            for i in z.infolist():
                o.writestr(i.filename, etree.tostring(new[i.filename], xml_declaration=True, encoding="UTF-8",
                                                      standalone=True) if i.filename in new else z.read(i))


def rtf_to_ebook(b):
    """calibre loses RTF headings, so the office tools turn the file into DOCX first."""
    def fn(src, out, work):
        try:
            doc = core.step(src, "docx", work)[0]
        except ConversionError as e:
            warn(f"read with pandoc, so a list right before a table can move (office step: {str(e)[:150]})")
            book = work / f"{src.stem}.epub"
            _pandoc(src, book, ["-f", "rtf", "-t", "epub3", "--epub-title-page=false", "-M", f"title={src.stem}"],
                    sandbox=True)
            _to_ebook(book, out, work, "epub", b, _ebook_args("epub", b))
            return
        named = doc.with_name(f"{src.stem}.docx")
        _name_headings(doc, named)
        _to_ebook(named, out, work, "docx", b, _ebook_args("docx", b))
    return fn


# ---------------------------------------------------------------- comics


def _epub_images(epub, work):
    """Page images of a calibre comic EPUB, in reading order."""
    files = []
    with zipfile.ZipFile(epub) as z:
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container", "o": "http://www.idpf.org/2007/opf"}
        opf = ElementTree.fromstring(z.read("META-INF/container.xml")).find(".//c:rootfile", ns).get("full-path")
        root = ElementTree.fromstring(z.read(opf))
        items = {i.get("id"): i.get("href") for i in root.iterfind(".//o:item", ns)}
        for ref in root.iterfind(".//o:itemref", ns):
            page = os.path.normpath(os.path.join(os.path.dirname(opf), htmllib.unescape(unquote(items[ref.get("idref")]))))
            text = z.read(page.replace("\\", "/")).decode("utf-8")
            for m in re.finditer(r"<img\b[^>]*?\bsrc=[\"']([^\"']+)", text):
                name = os.path.normpath(os.path.join(os.path.dirname(page), unquote(htmllib.unescape(m[1]))))
                p = work / f"page{len(files):05d}{PurePosixPath(m[1]).suffix.lower()}"
                p.write_bytes(z.read(name.replace("\\", "/")))
                files.append(p)
    return files


def _comic_pages(src, work):
    """Page files as JPEG or PNG without transparency; those formats keep their original bytes."""
    from PIL import Image
    book = work / "comic.epub"
    _calibre(src, book, work, ["--no-process", "--output-profile", "tablet", "--no-default-epub-cover"])
    ready = []
    for p in _epub_images(book, work):
        with Image.open(p) as im:
            if im.format not in ("JPEG", "PNG") or im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
                im = im.convert("RGBA")
                flat = Image.new("RGB", im.size, "white")
                flat.paste(im, mask=im.getchannel("A"))
                p = p.with_suffix(".flat.png")
                flat.save(p)
        ready.append(p)
    if not ready:
        raise ConversionError("no pages found in the comic")
    return ready


def comic_to_rtf(src, out, work):
    """One original picture per page, scaled to fit the paper."""
    from PIL import Image
    title, author = _meta()
    info = "".join("{\\%s %s}" % (k, "".join(c if c.isalnum() and c.isascii() or c == " " else
                   "".join(f"\\u{int.from_bytes(u, 'little', signed=True)}?" for u in _utf16(c)) for c in v))
                   for k, v in (("title", title or src.stem), ("author", author)) if v)
    size, land = _paper() or (8.5, 11), flag("landscape")
    margin = _margin(size, land)
    margin = 0.25 if margin is None else margin
    w, h = (max(size), min(size)) if land else size
    with open(out, "w", encoding="ascii") as f:
        f.write("{\\rtf1\\ansi\\uc1{\\info%s}\\paperw%d\\paperh%d\\margl%d\\margr%d\\margt%d\\margb%d%s\n" % (
            info, w * 1440, h * 1440, *[margin * 1440] * 4, "\\landscape" if land else ""))
        for n, p in enumerate(_comic_pages(src, work)):
            with Image.open(p) as im:
                (iw, ih), kind = im.size, "jpegblip" if im.format == "JPEG" else "pngblip"
            fit = min((w - 2 * margin) / iw, (h - 2 * margin - 0.3) / ih) * 1440
            f.write("%s\\pard\\qc{\\pict\\%s\\picw%d\\pich%d\\picwgoal%d\\pichgoal%d\n%s}\\par\n" % (
                "\\page" if n else "", kind, iw, ih, iw * fit, ih * fit, p.read_bytes().hex()))
        f.write("}")


def _utf16(c):
    raw = c.encode("utf-16-le")
    return [raw[i:i + 2] for i in range(0, len(raw), 2)]


def comic_to_pdf(a):
    """Page images go into the PDF unchanged, one per page."""
    def fn(src, out, work):
        import img2pdf
        ready = [str(p) for p in _comic_pages(src, work)]
        size, land = _paper(), flag("landscape")
        m = _margin(size, land)
        kw = {}
        if size or land or m is not None:
            w, h = size or (8.5, 11)
            if land and w < h:
                w, h = h, w
            kw["layout_fun"] = img2pdf.get_layout_fun(
                (w * 72, h * 72), border=((m or 0) * 72, (m or 0) * 72) if m else None,
                fit=img2pdf.FitMode.into)
        made = work / "comic.pdf"
        with open(made, "wb") as f:
            img2pdf.convert(ready, outputstream=f, rotation=img2pdf.Rotation.ifvalid, **kw)
        title, author = _meta()
        _edit_pdf(made, out, _pages(), title or src.stem, author)
    return fn


# ------------------------------------------------------------------ azw4


def _print_replica(data):
    """The PDF inside an AZW4 (Print Replica), byte for byte, or None."""
    try:
        n, = struct.unpack_from(">H", data, 76)
        offs = [struct.unpack_from(">L", data, 78 + 8 * i)[0] for i in range(n)] + [len(data)]
        rec0 = data[offs[0]:offs[1]]
        comp, _, _, texts, _, enc = struct.unpack_from(">HHLHHH", rec0, 0)
        if enc:
            raise ConversionError("this book is locked with DRM and cannot be converted")
        hlen, = struct.unpack_from(">L", rec0, 20)
        flags = struct.unpack_from(">H", rec0, 0xF2)[0] if rec0[16:20] == b"MOBI" and hlen >= 0xE4 else 0
        raw = b""
        for i in range(1, texts + 1) if comp == 1 else ():
            raw += _untrail(data[offs[i]:offs[i + 1]], flags)
        if raw[:4] == b"%MOP":
            tables, = struct.unpack_from(">L", raw, 4)
            pos, size = struct.unpack_from(">LL", raw, 8 + 4 * tables)
            raw = raw[pos:pos + size]
        if raw[:5] == b"%PDF-":
            return raw
    except (struct.error, IndexError):
        pass
    a, b = data.find(b"%PDF-"), data.rfind(b"%%EOF")
    return data[a:b + 5] if 0 <= a < b else None


def _untrail(rec, flags):
    """Drop the per-record trailing entries that MOBI headers announce."""
    for _ in range(bin(flags >> 1).count("1")):
        size = 0
        for v in rec[-4:]:
            if v & 0x80:
                size = 0
            size = size << 7 | v & 0x7F
        rec = rec[:len(rec) - size]
    if flags & 1 and rec:
        rec = rec[:len(rec) - (rec[-1] & 3) - 1]
    return rec


def azw4(b):
    def fn(src, out, work):
        pdf = _print_replica(src.read_bytes())
        if pdf is None:
            raise ConversionError("no PDF found inside this AZW4 file")
        inner = work / f"{src.stem}.pdf"
        inner.write_bytes(pdf)
        with _open_pdf(inner):
            pass
        if b == "pdf":
            pages, (title, author) = _pages(), _meta()
            if pages or title or author:
                _edit_pdf(inner, out, pages, title, author)
            else:
                shutil.move(inner, out)
            return
        pages = _pages()
        if pages:
            cut = work / "cut" / inner.name
            cut.parent.mkdir()
            _edit_pdf(inner, cut, pages)
            inner = cut
        if b == "rtf":
            _calibre_rtf(inner, out, work, "pdf")
        else:
            _to_ebook(inner, out, work, "pdf", b, _ebook_args("pdf", b))
    return fn


# ---------------------------------------------------------------- pandoc

FILTER = r"""
-- remote pictures are never fetched; local ones are embedded
local function remote(s)
  return s:match('^%a[%w+.-]*:') and not s:match('^data:') or s:match('^[/\\]') or s:match('%.%.[/\\]')
end
function Image(i)
  if not remote(i.src) then return nil end
  if FORMAT:match('html') then
    i.attributes['data-external'] = '1'
    return i
  end
  local text = #i.caption > 0 and i.caption or { pandoc.Str(i.src) }
  return pandoc.Link(text, i.src)
end
"""
CLEAN_MD = r"""
-- layout-only wrappers mean nothing in Markdown
function Div(d) return d.content end
function Span(s) return s.content end
"""
TITLE = r"""
-- Markdown and plain text have no title block, so the title becomes the first heading
function Pandoc(d)
  local m = d.meta
  local function add(at, block) table.insert(d.blocks, at, block) end
  if m.title then
    d.blocks = d.blocks:walk({ Header = function(h) h.level = math.min(h.level + 1, 6) return h end })
    local at = 1
    add(at, pandoc.Header(1, pandoc.utils.type(m.title) == 'Inlines' and m.title or pandoc.utils.stringify(m.title)))
    local who = {}
    local list = m.author and (pandoc.utils.type(m.author) == 'List' and m.author or { m.author }) or {}
    for _, a in ipairs(list) do table.insert(who, pandoc.utils.stringify(a)) end
    if #who > 0 then at = at + 1; add(at, pandoc.Para({ pandoc.Str(table.concat(who, ', ')) })) end
    if m.date then at = at + 1; add(at, pandoc.Para({ pandoc.Str(pandoc.utils.stringify(m.date)) })) end
    if m.abstract and pandoc.utils.type(m.abstract) == 'Blocks' then
      for _, b in ipairs(m.abstract) do at = at + 1; add(at, b) end
    end
  end
  d.meta = {}
  return d
end
"""
VERBATIM = r"""
function Reader(input)
  return pandoc.Pandoc({ pandoc.CodeBlock(tostring(input)) })
end
"""


def _pandoc(src, out, args, sandbox=False, base=None):
    cmd = [tool("pandoc/pandoc.exe"), src, "-o", out, *args]
    if sandbox:
        cmd.append("--sandbox")
    if base:
        cmd += ["--resource-path", base]
    r = run(cmd, cwd=base, env=OFFLINE, timeout=900)
    lines = [x for x in r.stderr.decode("utf-8", "replace").splitlines() if x.startswith("[WARNING]")]
    for x in lines[:5]:
        warn("pandoc: " + x[10:300].strip())
    if len(lines) > 5:
        warn(f"pandoc: {len(lines) - 5} more warnings")


def _script(work, name, text):
    p = work / name
    p.write_text(text, encoding="utf-8")
    return p


def _text(src):
    """Decode a text file: BOM, then HTML charset, then UTF-8, then Windows-1252."""
    raw = src.read_bytes()
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if raw.startswith(bom):
            return raw.decode(enc, "replace")
    m = re.search(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w-]+)", raw[:4096], re.I)
    for enc in ([m[1].decode()] if m and src.suffix.lower() in (".html", ".htm") else []) + ["utf-8"]:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("cp1252", "replace")


def _as_utf8(src, work):
    text = _text(src)
    if src.read_bytes() == text.encode("utf-8"):
        return src, text
    p = work / src.name
    p.write_bytes(text.encode("utf-8"))
    return p, text


RST_INC = re.compile(r"^\s*\.\.\s+(?:\|[^|]*\|\s+)?(?:include|literalinclude)::[ \t]*(\S.*)$|^\s*:(?:file|url):[ \t]*(\S.*)$",
                     re.M | re.I)
TEX_INC = re.compile(r"\\(?:input|include|subfile|verbatiminput|lstinputlisting|inputminted|usepackage|RequirePackage"
                     r"|documentclass|bibliography|addbibresource)\b\s*(?:\[[^\]]*\])?\s*(?:\{([^}]*)\}|(\S+))")
RAW_REMOTE = re.compile(r"(?:src|href|data|poster)\s*=\s*[\"']?\s*(?:\\\\|file:)"
                        r"|(?:src|data|poster)\s*=\s*[\"']?\s*(?:[a-z]:[\\/]|[\\/](?!/)|\.\.[\\/])", re.I)


def _confined(text, base, pattern, seen=None):
    """True when every file the markup includes is inside its own folder."""
    seen = set() if seen is None else seen
    for m in pattern.finditer(text):
        for name in (m[1] or m[2]).split(","):
            name = name.strip().strip("\"'")
            if re.match(r"[\\/]|\w+:", name) or "\\" in name or os.path.normpath(name).startswith(".."):
                return False
            for f in (base / name, base / f"{name}.tex", base / f"{name}.sty"):
                if f.is_file() and f not in seen and len(seen) < 200:
                    seen.add(f)
                    if not _confined(f.read_text("utf-8", "replace"), base, pattern, seen):
                        return False
    return True


def _sealed(src, text, a):
    pattern = {"rst": RST_INC, "tex": TEX_INC}.get(a)
    if pattern is None:
        return True
    if _confined(text, src.parent, pattern) and not RAW_REMOTE.search(text):
        return False
    warn("the file includes something from outside its own folder; no other files were read")
    return True


READERS = {"md": "markdown+autolink_bare_uris+lists_without_preceding_blankline+alerts+mark",
           "tex": "latex", "rst": "rst", "html": "html"}
WRITERS = {"md": "gfm+footnotes+tex_math_dollars-tex_math_gfm", "tex": "latex", "txt": "plain"}


def markup(a, b):
    def fn(src, out, work):
        real, text = _as_utf8(src, work)
        args = ["-f", READERS[a], "-t", WRITERS.get(b, b), "--wrap", "preserve" if b in ("md", "rst") else "auto"]
        if b in ("docx", "odt", "rtf", "html"):
            args += ["-L", _script(work, "remote.lua", FILTER)]
        if b == "md":
            args += ["-L", _script(work, "clean.lua", CLEAN_MD)]
        if b == "html":
            args += ["--math-method=mathml", "--embed-resources"]
        title, author = _meta()
        flat = b in ("md", "txt")
        if flat and (a == "tex" or title or author):
            if author and not title and a != "tex":
                raise ConversionError(f"{b} has no author field; give a title as well")
            args += ["-L", _script(work, "title.lua", TITLE)]
        if not flat or flag("toc"):
            args.append("-s")
        if flag("toc"):
            args.append("--toc")
        if a == "html" and not re.search(r"<head[\s>]", text, re.I):
            # pandoc prints the title as text when the page has no head tag
            found = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            if found:
                text = text[:found.start()] + text[found.end():]
                real = _script(work, src.name, text)
                if b == "tex" and not title:
                    title = htmllib.unescape(found[1]).strip()
        if title:
            args += ["-M", f"title={title}"]
        elif b == "html":
            args += ["-M", f"pagetitle={src.stem}"]
        if author:
            args += ["-M", f"author={author}"]
        if a == "html" and b == "tex" and re.search(r"<img[^>]+src\s*=\s*[\"']?data:", text, re.I):
            warn("pictures stored inside the html cannot be carried into a .tex file")
        # the sandbox also hides local pictures, so it is off only where they are embedded
        _pandoc(real, out, args, sandbox=_sealed(src, text, a), base=src.parent)
    return fn


def rst_to_pdf(src, out, work):
    page = work / "page" / "page.html"
    page.parent.mkdir()
    real, text = _as_utf8(src, work)
    title, author = _meta()
    args = ["-f", "rst", "-t", "html", "-s", "--math-method=mathml", "--embed-resources",
            "-L", _script(work, "remote.lua", FILTER), "-V", "maxwidth=none", "-M", f"pagetitle={title or src.stem}"]
    if title:
        args += ["-M", f"title={title}"]
    if author:
        args += ["-M", f"author={author}"]
    if flag("toc"):
        args.append("--toc")
    _pandoc(real, page, args, sandbox=_sealed(src, text, "rst"), base=src.parent)
    _print(page, out, work, page.parent, scripts=False, title=title, author=author)


def txt_to_tex(src, out, work):
    text = _text(src).replace("\r\n", "\n")
    plain = work / "in.txt"
    plain.write_bytes(text.encode("utf-8"))
    args = ["-f", _script(work, "verbatim.lua", VERBATIM), "-t", "latex", "-s"]
    if "\\end{verbatim}" in text:
        args.append("--syntax-highlighting=idiomatic")
    title, author = _meta()
    if title:
        args += ["-M", f"title={title}"]
    if author:
        args += ["-M", f"author={author}"]
    _pandoc(plain, out, args)


# ------------------------------------------------------------ rtf output


def _calibre_rtf(src, out, work, a):
    """calibre's own RTF writer drops tables, links and lists, so it only goes as far as DOCX."""
    title, author = _meta()
    args = _hop_args(a)
    if not flag("toc"):
        args.append("--docx-no-toc")
    if title:
        args.append(f"--title={title}")
    if author:
        args.append(f"--authors={author}")
    doc = work / "book.docx"
    _calibre(src, doc, work, args)
    try:
        core.step(doc, "rtf", work)[0].replace(out)
    except ConversionError as e:
        warn(f"written with pandoc, so fonts, colours and layout are simplified (office step: {str(e)[:150]})")
        _pandoc(doc, out, ["-f", "docx", "-t", "rtf", "-s", "-L", _script(work, "remote.lua", FILTER)], base=work)


def ebook_to_rtf(a):
    def fn(src, out, work):
        _calibre_rtf(src, out, work, a)
    return fn


# --------------------------------------------------------------- browser


def _print(page, out, work, root, scripts, title=None, author=None, book=False):
    size, land, pages = _paper(), flag("landscape"), _pages()
    margin, side = _margin(size, land), None
    if book:
        # side margins go on the body, the page edge would clip outdented headings
        margin = 2 / 2.54 if margin is None else margin
        margin, side = (margin, 0), margin
    ranges = ",".join(str(a) if a == b else f"{a}-{b or ''}" for a, b in pages) if pages else None
    made = work / "print.pdf" if title or author else out
    _browser.to_pdf(page, made, work, root, size, land, margin, ranges, scripts, side)
    if made != out:
        _edit_pdf(made, out, None, title, author)


def html_to_pdf(src, out, work):
    title, author = _meta()
    _print(src, out, work, src.parent, True, title, author)


def html_to_image(src, out, work):
    q = _number("quality", 1, 100) if out.suffix == ".jpg" else None
    _browser.to_image(src, out, work, src.parent, _number("width", 16, 16000), _number("height", 16, 16000),
                      _number("dpi", 24, 600), q or 95)


def txt_to_pdf(src, out, work):
    title, author = _meta()
    page = work / "page" / "page.html"
    page.parent.mkdir()
    page.write_text(
        '<!doctype html><meta charset="utf-8"><title>' + htmllib.escape(title or src.stem) + "</title><style>"
        "@page{margin:2cm} pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;tab-size:8;"
        "font:10pt/1.35 Consolas,'Cascadia Mono','Courier New',monospace}</style><pre>\n"
        + htmllib.escape(_text(src).replace("\f", "\n")) + "</pre>", encoding="utf-8")
    _print(page, out, work, page.parent, scripts=False, title=title, author=author)


# ---------------------------------------------------------------- routes

N_PDF = "PDF pages are reflowed into a book, so tables, columns and exact layout can suffer"
N_PDB = "PDB is an old, limited format: tables and most styling are simplified"
N_LRF = "LRF is an old Sony format: complex layout and tables are simplified"
N_TXT = "plain text keeps no formatting or pictures"
N_COMIC_RTF = "the RTF holds the page pictures only"

FULL = "azw azw4 cbc cbr cbz chm fb2 htmlz lit pml prc rb snb tcr txtz".split()
OUTS = "azw3 epub lrf mobi oeb pdb pdf rtf txt".split()
TARGET_NOTE = {"pdb": N_PDB, "lrf": N_LRF, "txt": N_TXT}

ROUTES = {}


def _add(a, b, fn, name, *notes):
    ROUTES[a, b] = Route(fn, name, "; ".join(n for n in notes if n))


for _a in FULL + ["azw3", "epub", "lrf", "mobi", "pdb"]:
    for _b in OUTS:
        if _a == _b or (_a in COMICS and _b in ("txt", "pdb")):
            continue
        _n = TARGET_NOTE.get(_b, "")
        if _a == "azw4":
            _add(_a, _b, azw4(_b), "embedded PDF" + ("" if _b == "pdf" else " + calibre"),
                 "" if _b == "pdf" else N_PDF, _n)
        elif _b == "rtf":
            _add(_a, _b, *((comic_to_rtf, "calibre", N_COMIC_RTF) if _a in COMICS else
                           (ebook_to_rtf(_a), "calibre + office")))
        elif _a in COMICS and _b == "pdf":
            _add(_a, _b, comic_to_pdf(_a), "calibre + img2pdf")
        else:
            _add(_a, _b, ebook(_a, _b), "calibre + Chromium" if _b == "pdf" else "calibre", _n)

for _b in "azw3 epub lrf mobi oeb pdb".split():
    _n = TARGET_NOTE.get(_b, "")
    for _a in ("docx", "htm", "html", "odt"):
        _add(_a, _b, ebook(_a, _b), "calibre", _n)
    _add("txt", _b, txt_to_ebook(_b), "calibre", _n)
    _add("pdf", _b, pdf_to_ebook(_b), "calibre", N_PDF, _n)
    _add("rtf", _b, rtf_to_ebook(_b), "office + calibre", _n)

for _a, _bs in {"html": "md tex", "md": "rst tex", "rst": "docx html md odt rtf txt", "tex": "md txt"}.items():
    for _b in _bs.split():
        _add(_a, _b, markup(_a, _b), "pandoc", {
            "tex": "TikZ drawings and equation numbers are not carried over",
            "rst": "Sphinx-only roles and directives are not resolved"}.get(_a, ""))
_add("md", "md", lambda src, out, work: shutil.copyfile(src, out) and None, "copy")
_add("rst", "pdf", rst_to_pdf, "pandoc + Chromium", "Sphinx-only roles and directives are not resolved")
_add("txt", "tex", txt_to_tex, "pandoc")
_add("txt", "pdf", txt_to_pdf, "Chromium")
for _a in ("htm", "html"):
    _add(_a, "pdf", html_to_pdf, "Chromium")
    _add(_a, "jpg", html_to_image, "Chromium")
    _add(_a, "png", html_to_image, "Chromium")

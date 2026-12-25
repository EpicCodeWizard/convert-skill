"""Runs one LibreOffice job with a private profile: <LibreOffice python> _office_lo.py job.json"""
import json
import os
import subprocess
import sys
import threading
import time
import uuid

import uno
from com.sun.star.beans import PropertyValue

FILTERS = {
    "text": {"docx": "MS Word 2007 XML", "doc": "MS Word 97", "odt": "writer8", "rtf": "Rich Text Format",
             "txt": "Text (encoded)", "html": "HTML (StarWriter)", "pdf": "writer_pdf_Export"},
    "sheet": {"xlsx": "Calc MS Excel 2007 XML", "xls": "MS Excel 97", "ods": "calc8",
              "html": "HTML (StarCalc)", "pdf": "calc_pdf_Export"},
    "slides": {"pptx": "Impress MS PowerPoint 2007 XML", "ppt": "MS PowerPoint 97", "odp": "impress8",
               "pdf": "impress_pdf_Export"},
    "drawing": {"pdf": "draw_pdf_Export"},
}
LOAD = {"txt": ("Text (encoded)", "UTF8"), "html": ("HTML (StarWriter)", "")}
SERVICES = {"text": "com.sun.star.text.GenericTextDocument", "sheet": "com.sun.star.sheet.SpreadsheetDocument",
            "slides": "com.sun.star.presentation.PresentationDocument",
            "drawing": "com.sun.star.drawing.DrawingDocument"}


def pv(**kw):
    return tuple(PropertyValue(Name=k, Value=v) for k, v in kw.items())


def page_setup(doc, j):
    styles = doc.StyleFamilies.getByName("PageStyles")
    for n in styles.ElementNames:
        s = styles.getByName(n)
        w, h = j["page_size"] or (s.Width, s.Height)
        if j["landscape"] is not None and (w > h) != j["landscape"]:
            w, h = h, w
        s.IsLandscape = w > h
        s.Width, s.Height = int(w), int(h)
        if j["margin"]:
            s.TopMargin = s.BottomMargin = s.LeftMargin = s.RightMargin = int(j["margin"])


def fit_width(doc):
    """Default print setup cuts tables and charts in half between pages; shrink those sheets instead."""
    styles = doc.StyleFamilies.getByName("PageStyles")
    done = False
    for n in doc.Sheets.ElementNames:
        sheet = doc.Sheets.getByName(n)
        s = styles.getByName(sheet.PageStyle)
        used = sheet.createCursor()
        used.gotoEndOfUsedArea(False)
        a = used.RangeAddress
        width = sheet.getCellRangeByPosition(0, 0, a.EndColumn, a.EndRow).Size.Width
        shapes = sheet.DrawPage
        for i in range(shapes.Count):
            x = shapes.getByIndex(i)
            width = max(width, x.Position.X + x.Size.Width)
        room = s.Width - s.LeftMargin - s.RightMargin
        if (0.85 * room < width < 4 * room  # pages break at whole columns, so nearly full can overflow
                and s.PageScale == 100 and not s.ScaleToPages and not s.ScaleToPagesX
                and not sheet.getPrintAreas()):
            s.ScaleToPagesX, s.ScaleToPagesY = 1, 0
            done = True
    return done


def work(j, soffice):
    url = uno.systemPathToFileUrl
    ctx = uno.getComponentContext()
    resolver = ctx.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", ctx)
    for _ in range(3000):  # a busy PC can take minutes the first time
        try:
            remote = resolver.resolve(f"uno:pipe,name={j['pipe']};urp;StarOffice.ComponentContext")
            break
        except Exception:
            if soffice.poll() is not None:
                raise RuntimeError(f"LibreOffice stopped at start ({soffice.returncode})")
            time.sleep(0.2)
    else:
        raise RuntimeError("LibreOffice did not start")
    desk = remote.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", remote)
    args = dict(Hidden=True, ReadOnly=True, MacroExecutionMode=0, UpdateDocMode=0)
    if j.get("password"):
        args["Password"] = j["password"]
    kind = j["src"].rsplit(".", 1)[1]
    if kind in LOAD:  # otherwise it guesses, and opens web pages in a mode with few output formats
        args["FilterName"], args["FilterOptions"] = LOAD[kind]
    try:
        doc = desk.loadComponentFromURL(url(j["src"]), "_blank", 0, pv(**args))
    except Exception as e:
        raise RuntimeError(f"cannot open it: {getattr(e, 'Message', e)}")
    if doc is None:
        raise RuntimeError("LibreOffice cannot open this file (damaged, unsupported version, or it needs a password)")
    used = next((p.Value for p in doc.getArgs() if p.Name == "FilterName"), "")
    if (used in ("Text", "Text (encoded)") or "csv" in used) and not j["src"].lower().endswith((".txt", ".csv")):
        # LibreOffice shows bytes it does not recognise as a page of garbage instead of failing
        raise RuntimeError("the file is damaged or is not the format its name says")
    kind = next((k for k, s in SERVICES.items() if doc.supportsService(s)), None)
    name = FILTERS.get(kind, {}).get(j["fmt"])
    if not name:
        raise RuntimeError(f"this file holds a {kind or 'unknown'} document, which cannot become {j['fmt']}")
    if j["src"].endswith(".html"):  # pictures are links into the work folder until they are loaded and set again
        loader = remote.ServiceManager.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", remote)
        for n in doc.GraphicObjects.ElementNames:
            pic = doc.GraphicObjects.getByName(n)
            pic.Graphic = loader.queryGraphic(pv(URL=pic.Graphic.OriginURL))
    if j.get("title"):
        doc.DocumentProperties.Title = j["title"]
    if j.get("author"):
        doc.DocumentProperties.Author = j["author"]
    if kind in ("text", "sheet") and (j["page_size"] or j["margin"] or j["landscape"] is not None):
        page_setup(doc, j)
    if kind == "sheet" and j["fmt"] == "pdf" and fit_width(doc):
        print("fitted")
    out = dict(FilterName=name, Overwrite=True)
    if j["fmt"] == "txt":
        out["FilterOptions"] = "UTF8,CRLF"
    elif j["fmt"] == "html":
        out["FilterOptions"] = "EmbedImages"
    elif j["fmt"] == "pdf":
        data = dict(UseLosslessCompression=True, ReduceImageResolution=False, ExportBookmarks=True,
                    UseTaggedPDF=True)
        if j.get("sheet"):
            names = doc.Sheets.ElementNames
            hit = [i for i, n in enumerate(names) if n.lower() == j["sheet"].lower()]
            if not hit and j["sheet"].isdigit() and 1 <= int(j["sheet"]) <= len(names):
                hit = [int(j["sheet"]) - 1]
            if not hit:
                raise RuntimeError(f"no sheet {j['sheet']!r}; sheets are: " + ", ".join(names))
            data["Selection"] = doc.Sheets.getByIndex(hit[0])
        out["FilterData"] = uno.Any("[]com.sun.star.beans.PropertyValue", pv(**data))
    doc.storeToURL(url(j["out"]), pv(**out))


def main():
    with open(sys.argv[1], encoding="utf-8") as f:
        j = json.load(f)
    j["pipe"] = "convert" + uuid.uuid4().hex
    here = os.path.dirname(os.path.abspath(uno.__file__))
    env = dict(os.environ, SAL_DISABLE_WATCHDOG="1", SAL_DISABLESKIA="1", SAL_DISABLE_OPENCL="1")
    if j.get("java"):
        env["JAVA_TOOL_OPTIONS"] = "-Duser.home=."  # H2Orestart logs to the home folder; keep that in the profile
    p = subprocess.Popen(
        [os.path.join(here, "soffice.bin"), "--headless", "--invisible", "--nologo", "--norestore", "--nodefault",
         "--nolockcheck", "--nofirststartwizard", "-env:UserInstallation=" + uno.systemPathToFileUrl(j["profile"]),
         *(["-env:UNO_JAVA_JFW_ENV_JREHOME=true"] if j.get("java") else []),
         f"--accept=pipe,name={j['pipe']};urp;"],
        # its own watchdog kills it when a busy PC stalls; the timeout below replaces it
        env=env, cwd=j["profile"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def bark():
        time.sleep(j.get("timeout", 900))
        print("LibreOffice timed out", file=sys.stderr, flush=True)
        p.kill()
        os._exit(1)
    threading.Thread(target=bark, daemon=True).start()
    code = 0
    try:
        work(j, p)
    except Exception as e:
        print(getattr(e, "Message", None) or e, file=sys.stderr)
        code = 1
    p.kill()  # the profile is a throwaway, and closing a Writer document normally crashes 26.8.4
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        pass
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


main()

"""Runs one Word/Excel/PowerPoint job in its own hidden instance: python _office_com.py job.json

Exit codes: 0 done (output list in job["made"]), 1 failed, 3 Office cannot be used right now.
"""
import csv
import decimal
import gc
import json
import os
import re
import sys
import threading
import time
import winreg

import psutil
import pythoncom
import win32com.client
import win32event

M = pythoncom.Missing
UNUSABLE = 3
EXE = {"Word": "winword.exe", "Excel": "excel.exe", "PowerPoint": "powerpnt.exe"}
XL_ERR = {-2146826288: "#NULL!", -2146826281: "#DIV/0!", -2146826273: "#VALUE!", -2146826265: "#REF!",
          -2146826259: "#NAME?", -2146826252: "#NUM!", -2146826246: "#N/A"}
XL_PAPER = {"letter": 1, "tabloid": 3, "legal": 5, "a3": 8, "a4": 9, "a5": 11, "b4": 12, "b5": 13}
ours = None  # the Office process started by this script


class Fail(Exception):
    pass


def procs(exe):
    return {p.pid: p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == exe}


def start(name):
    """PowerPoint is single instance: starting it would hand us the user's own window, so refuse."""
    global ours
    before = procs(EXE[name])
    if name == "PowerPoint" and before:
        print("PowerPoint is open", file=sys.stderr)
        sys.exit(UNUSABLE)
    try:
        app = win32com.client.DispatchEx(name + ".Application")
    except pythoncom.com_error as e:
        print(f"{name} cannot start ({e.strerror})", file=sys.stderr)
        sys.exit(UNUSABLE)
    new = [p for i, p in procs(EXE[name]).items() if i not in before]
    if len(new) == 1:
        ours = new[0]
    app.AutomationSecurity = 3  # macros off
    return app


def stop_ours():
    try:
        if ours and ours.is_running():
            ours.kill()
    except psutil.Error:
        pass


def watchdog(seconds):
    def bark():
        time.sleep(seconds)
        print(f"Office did not finish within {seconds}s", file=sys.stderr, flush=True)
        stop_ours()
        os._exit(1)
    threading.Thread(target=bark, daemon=True).start()


def props(doc, j):
    for k in ("title", "author"):
        if j.get(k):
            doc.BuiltInDocumentProperties(k.capitalize()).Value = j[k]


def oriented(w, h, landscape):
    if landscape is not None and (w > h) != landscape:
        w, h = h, w
    return w, h


def word(j):
    app = start("Word")
    try:
        app.Visible, app.DisplayAlerts = False, 0
        links = app.Options.UpdateLinksAtOpen
        app.Options.UpdateLinksAtOpen = False
        kind = {"txt": 5, "html": 7}.get(j["src"].rsplit(".", 1)[1], 0)
        try:
            # a dummy password makes protected files fail instead of asking
            d = app.Documents.Open(j["src"], False, True, False, j.get("password") or "\u00a7none", M, False, M, M,
                                   kind, 65001 if kind else M, False, False, M, True)
        finally:
            app.Options.UpdateLinksAtOpen = links
        props(d, j)
        if j.get("margin") or j.get("page_size") or j.get("landscape") is not None:
            for s in d.Sections:
                p = s.PageSetup
                w, h = j.get("page_size") or (p.PageWidth, p.PageHeight)
                w, h = oriented(w, h, j.get("landscape"))
                p.Orientation = 1 if w > h else 0
                p.PageWidth, p.PageHeight = w, h
                if j.get("margin"):
                    p.TopMargin = p.BottomMargin = p.LeftMargin = p.RightMargin = j["margin"]
        if kind == 7:
            d.Windows(1).View.Type = 3
            p = d.PageSetup
            room = p.PageWidth - p.LeftMargin - p.RightMargin
            for s in list(d.InlineShapes):
                if s.Type == 4:
                    s.LinkFormat.SavePictureWithDocument = True
                    s.LinkFormat.BreakLink()
            for s in d.InlineShapes:
                if s.Type == 3 and s.Width > room:
                    s.LockAspectRatio = -1
                    r = room / s.Width
                    s.Height, s.Width = s.Height * r, room
        out, fmt = j["out"], j["fmt"]
        if fmt in ("pdf", "xps"):
            a, b = j.get("range") or (1, 1)
            d.ExportAsFixedFormat(out, 17 if fmt == "pdf" else 18, False, 0, 3 if j.get("range") else 0,
                                  a, b, 0, True, True, 1, True, True, False)
        elif fmt == "txt":
            # Word ignores the encoding when any argument before it is left out
            d.SaveAs2(out, 7, False, "", False, "", False, False, False, False, False, 65001, False, False, 0)
        else:
            d.Password = j.get("output_password") or ""  # otherwise the input's password stays on
            if fmt == "html":
                for x in list(d.InlineShapes):
                    if x.Type == 4 and not os.path.isfile(x.LinkFormat.SourceFullName):
                        x.Delete()  # Word cannot save HTML with a missing linked picture
                d.WebOptions.Encoding, d.WebOptions.AllowPNG = 65001, True
                d.WebOptions.PixelsPerInch = 192
            d.SaveAs2(out, {"doc": 0, "docx": 16, "rtf": 6, "odt": 23, "html": 10}[fmt], M, M, False)
        d.Close(0)
    finally:
        app.Quit(0)
    return [out]


def is_time(fmt):
    return bool(re.search(r"[hs]|\[m", re.sub(r'"[^"]*"|\\.|\[(?![hms]+\])[^\]]*\]|general', "", fmt or "", flags=re.I), re.I))


def time_columns(ws, top, end, cols):
    """Columns of this block that hold times, or a mix of formats: Excel gives times as fractions of a day."""
    out = {}
    for c in range(1, cols + 1):
        f = ws.Range(ws.Cells(top, c), ws.Cells(end, c)).NumberFormat
        if f is None or is_time(f):
            out[c] = f
    return out


def cell_text(v, ws, r, c, times):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        if c in times and is_time(times[c] or ws.Cells(r, c).NumberFormat):
            return ws.Cells(r, c).Text
        s = format(v, ".15g")
        return str(int(v)) if "e" in s and v == int(v) and abs(v) < 1e15 else s
    if isinstance(v, int):
        return XL_ERR.get(v, str(v))
    if isinstance(v, decimal.Decimal):
        return format(v.normalize(), "f")
    if hasattr(v, "year"):
        if v.year <= 1900:  # times and durations have no real date
            return ws.Cells(r, c).Text
        s = v.strftime("%Y-%m-%d %H:%M:%S")
        return s[:10] if s.endswith("00:00:00") else s
    return str(v)


def write_csv(ws, path):
    u = ws.UsedRange
    rows, cols = u.Row + u.Rows.Count - 1, u.Column + u.Columns.Count - 1
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\r\n")
        for top in range(1, rows + 1, 5000):
            end = min(top + 4999, rows)
            block = ws.Range(ws.Cells(top, 1), ws.Cells(end, cols)).Value
            if not isinstance(block, tuple):
                block = ((block,),)
            times = time_columns(ws, top, end, cols)
            for r, line in enumerate(block, top):
                w.writerow([cell_text(v, ws, r, c, times) for c, v in enumerate(line, 1)])


def pdf_printer(app):
    """Page sizes come from the active printer; this one knows A3 and never waits for a network. Our instance only."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows NT\CurrentVersion\Devices") as k:
            port = winreg.QueryValueEx(k, "Microsoft Print to PDF")[0].split(",")[1]
        app.ActivePrinter = f"Microsoft Print to PDF on {port}"
    except (OSError, IndexError, pythoncom.com_error):
        pass


def excel(j):
    app = start("Excel")
    try:
        app.Visible = app.DisplayAlerts = app.EnableEvents = app.ScreenUpdating = False
        try:  # Excel ignores the password unless a format (5 = none) comes before it
            wb = app.Workbooks.Open(j["src"], 0, True, 5, j.get("password") or "\u00a7none", "\u00a7none", True,
                                    M, M, False, False, M, False, M, 0)
        except pythoncom.com_error:
            wb = None
        if wb is None:
            raise Fail("cannot open the workbook: it is damaged, or the password is missing or wrong")
        if j["fmt"] in ("pdf", "xps"):
            pdf_printer(app)
        props(wb, j)
        out, fmt = j["out"], j["fmt"]
        made = [out]
        sheets = [s for s in wb.Worksheets if s.Visible == -1]
        if j.get("sheet"):
            want = j["sheet"]
            hit = [s for s in wb.Worksheets if s.Name.lower() == want.lower()]
            if not hit and want.isdigit() and 1 <= int(want) <= wb.Worksheets.Count:
                hit = [wb.Worksheets(int(want))]
            if not hit:
                raise Fail(f"no sheet {want!r}; sheets are: " + ", ".join(s.Name for s in wb.Worksheets))
            sheets = hit
            sheets[0].Visible = -1
        if j.get("margin") or j.get("page_size") or j.get("landscape") is not None:
            for s in sheets:
                p = s.PageSetup
                if j.get("landscape") is not None:
                    p.Orientation = 2 if j["landscape"] else 1
                if j.get("page_size"):
                    if j["page_name"] not in XL_PAPER:
                        raise Fail("Excel page sizes: " + ", ".join(XL_PAPER))
                    p.PaperSize = XL_PAPER[j["page_name"]]
                if j.get("margin"):
                    p.TopMargin = p.BottomMargin = p.LeftMargin = p.RightMargin = j["margin"]
        if fmt in ("pdf", "xps"):
            for s in sheets:  # default print setup cuts tables and charts in half between pages
                p = s.PageSetup
                if p.Zoom == 100 and not p.PrintArea and 0 < s.VPageBreaks.Count < 4:
                    p.Zoom = False
                    p.FitToPagesWide, p.FitToPagesTall = 1, False
                    j["fitted"] = True
            a, b = j.get("range") or (M, M)
            (sheets[0] if j.get("sheet") else wb).ExportAsFixedFormat(
                0 if fmt == "pdf" else 1, out, 0, True, False, a, b, False)
        elif fmt == "csv":
            if not j.get("sheet"):
                sheets = [s for s in sheets if app.WorksheetFunction.CountA(s.Cells)] or sheets[:1]
            made = []
            for i, s in enumerate(sheets):
                made.append(out if len(sheets) == 1 else f"{out[:-4]}{i}.csv")
                write_csv(s, made[-1])
        elif fmt == "html":
            wb.WebOptions.Encoding, wb.WebOptions.AllowPNG = 65001, True
            made = []
            for i, s in enumerate(sheets):
                p = f"{out[:-5]}{i}.html"
                wb.PublishObjects.Add(1, p, s.Name, "", 0, f"sheet{i}", "").Publish(True)
                made.append([s.Name, p])
        else:
            if fmt == "xls":
                for s in wb.Worksheets:
                    u = s.UsedRange
                    if u.Row + u.Rows.Count > 65537 or u.Column + u.Columns.Count > 257:
                        raise Fail(f"sheet {s.Name!r} is too big for xls (65,536 rows x 256 columns); use xlsx")
                wb.CheckCompatibility = False
            if fmt == "ods":
                j["renamed"] = any(re.search(r"\s", s.Name) for s in wb.Sheets)
            wb.Password = j.get("output_password") or ""
            wb.SaveAs(out, {"xls": 56, "xlsx": 51, "ods": 60}[fmt])
        wb.Close(False)
    finally:
        app.Quit()
    return made


def powerpoint(j):
    app = start("PowerPoint")
    p = None
    try:
        app.DisplayAlerts = 1  # ppAlertsNone
        src = j["src"] + "::" + (j.get("password") or "none") + "::"
        p = app.Presentations.Open(src, -1, 0, 0)
        n = p.Slides.Count
        if j.get("pages"):
            keep = set(j["pages"])
            if max(keep) > n:
                raise Fail(f"slide {max(keep)} does not exist, the deck has {n}")
            for i in range(n, 0, -1):
                if i not in keep:
                    p.Slides(i).Delete()
            n = p.Slides.Count
        if not n:
            raise Fail("the presentation has no slides")
        props(p, j)
        out, fmt = j["out"], j["fmt"]
        made = [out]
        if fmt in ("png", "emf"):
            w = round(p.PageSetup.SlideWidth * j["dpi"] / 72)
            h = round(p.PageSetup.SlideHeight * j["dpi"] / 72)
            made = [f"{out[:-4]}{i}.{fmt}" for i in range(1, n + 1)]
            for i, f in enumerate(made, 1):
                if fmt == "png":
                    p.Slides(i).Export(f, "PNG", w, h)
                else:
                    p.Slides(i).Export(f, "EMF")
        else:
            p.Password = j.get("output_password") or ""
            p.SaveAs(out, {"ppt": 1, "pptx": 24, "odp": 35, "pdf": 32, "xps": 33}[fmt])
    finally:
        if p is not None:
            p.Close()
        if app.Presentations.Count == 0:
            app.Quit()
    return made


def main():
    path = sys.argv[1]
    with open(path, encoding="utf-8") as f:
        j = json.load(f)
    lock = win32event.CreateMutex(None, False, "Local\\convert_office_" + j["app"])
    if win32event.WaitForSingleObject(lock, 900_000) == win32event.WAIT_TIMEOUT:
        print("another conversion is still using " + j["app"], file=sys.stderr)
        os._exit(1)
    watchdog(j.get("timeout", 900))
    pythoncom.CoInitialize()
    code = 0
    try:
        j["made"] = {"Word": word, "Excel": excel, "PowerPoint": powerpoint}[j["app"]](j)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(j, f)
    except Fail as e:
        print(e, file=sys.stderr)
        code = 1
    except pythoncom.com_error as e:
        info = e.excepinfo
        print((info and info[2]) or e.strerror or e, file=sys.stderr)
        code = 1
    except SystemExit as e:
        code = e.code
    gc.collect()
    if ours:
        try:
            ours.wait(20)
        except psutil.Error:
            stop_ours()
    sys.stderr.flush()
    os._exit(code)  # COM teardown can hang after Quit


main()

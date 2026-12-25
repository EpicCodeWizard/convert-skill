"""Drives chrome-headless-shell over CDP to print or photograph local HTML.

Nothing is fetched from the network, and local files load only from `root`.
"""
import base64
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import core

EXE = "chromium/chrome-headless-shell-win64/chrome-headless-shell.exe"
MAX_PIXELS = 400_000_000
TILE = 4096  # device pixels per capture, Chromium repeats content past 16384


def _inside(url, root):
    u = urlsplit(url)
    if u.scheme != "file":
        return u.scheme in ("data", "blob", "about")
    p = unquote(u.path).replace("/", "\\")
    if u.netloc:
        p = "\\\\" + u.netloc + p
    elif re.match(r"\\[A-Za-z]:", p):
        p = p[1:]
    # compared as text, touching a UNC path would already send credentials
    p = os.path.normcase(os.path.normpath(p))
    base = os.path.normcase(os.path.normpath(root)).rstrip("\\")
    return p.startswith(base + "\\")


class Page:
    def __init__(self, work, root, scripts=True):
        self.work, self.root, self.scripts = Path(work), str(root), scripts
        self.blocked, self.loaded, self.n = [], False, 0

    def __enter__(self):
        import websocket
        prof = self.work / "chrome"
        self.proc = subprocess.Popen([
            core.tool(EXE), "--remote-debugging-port=0", f"--user-data-dir={prof}",
            "--no-first-run", "--disable-background-networking", "--disable-sync",
            "--disable-extensions", "--disable-component-update", "--mute-audio",
            "--hide-scrollbars", "--force-color-profile=srgb", "--no-pings",
            "--host-resolver-rules=MAP * ~NOTFOUND", "--webrtc-ip-handling-policy=disable_non_proxied_udp",
            "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            f, end = prof / "DevToolsActivePort", time.time() + 60
            while True:
                lines = f.read_text().split() if f.exists() else []
                if len(lines) == 2:
                    break
                if self.proc.poll() is not None or time.time() > end:
                    raise core.ConversionError("chrome-headless-shell did not start")
                time.sleep(0.05)
            self.ws = websocket.create_connection(
                f"ws://127.0.0.1:{lines[0]}{lines[1]}", timeout=60,
                suppress_origin=True, http_no_proxy=["127.0.0.1"])
            self.sid = None
            self.call("Browser.setDownloadBehavior", behavior="deny")
            t = self.call("Target.createTarget", url="about:blank")["targetId"]
            self.sid = self.call("Target.attachToTarget", targetId=t, flatten=True)["sessionId"]
            self._guard(self.sid)
            self.call("Page.enable")
            if not self.scripts:
                self.call("Emulation.setScriptExecutionDisabled", value=True)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        if self.proc.poll() is None:
            try:
                self._send("Browser.close", {}, None)
                self.proc.wait(30)
            except Exception:
                self.proc.kill()
                try:
                    self.proc.wait(30)  # slow disks delay the exit, the result is already safe
                except subprocess.TimeoutExpired:
                    pass

    def _send(self, method, params, sid):
        self.n += 1
        m = {"id": self.n, "method": method, "params": params}
        if sid:
            m["sessionId"] = sid
        self.ws.send(json.dumps(m))
        return self.n

    def _guard(self, sid):
        self._send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}, sid)
        self._send("Target.setAutoAttach", {
            "autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, sid)

    def _pump(self, timeout):
        """Handle one message; returns it."""
        import websocket
        self.ws.settimeout(max(0.01, timeout))
        try:
            m = json.loads(self.ws.recv())
        except websocket.WebSocketTimeoutException:
            return None
        except (websocket.WebSocketException, OSError) as e:
            raise core.ConversionError(f"the browser stopped: {e}")
        p, sid = m.get("params", {}), m.get("sessionId")
        ev = m.get("method")
        if ev == "Fetch.requestPaused":
            url = p["request"]["url"]
            if _inside(url, self.root):
                self._send("Fetch.continueRequest", {"requestId": p["requestId"]}, sid)
            else:
                self.blocked.append(url)
                self._send("Fetch.failRequest", {"requestId": p["requestId"], "errorReason": "Aborted"}, sid)
        elif ev == "Target.attachedToTarget" and self.sid:
            child = p["sessionId"]
            if child != self.sid:
                self._guard(child)
                self._send("Runtime.runIfWaitingForDebugger", {}, child)
        elif ev == "Page.javascriptDialogOpening":
            self._send("Page.handleJavaScriptDialog", {"accept": True}, sid)
        elif ev == "Page.loadEventFired" and sid == self.sid:
            self.loaded = True
        return m

    def call(self, method, _timeout=300, **params):
        i, end = self._send(method, params, self.sid), time.time() + _timeout
        while time.time() < end:
            m = self._pump(end - time.time())
            if m and m.get("id") == i:
                if "error" in m:
                    raise core.ConversionError(f"browser: {method}: {m['error'].get('message')}")
                return m["result"]
        raise core.ConversionError("the page kept the browser busy too long (endless script?)")

    def eval(self, js, timeout=60):
        r = self.call("Runtime.evaluate", _timeout=timeout, expression=js,
                      awaitPromise=True, returnByValue=True)
        return r.get("result", {}).get("value")

    def open(self, path):
        self.loaded = False
        r = self.call("Page.navigate", url=Path(path).as_uri())
        if r.get("errorText"):
            raise core.ConversionError(f"the browser cannot open the page: {r['errorText']}")
        end = time.time() + 60
        while not self.loaded and time.time() < end:
            # a blocked redirect can swallow the load event
            if not self._pump(1) and self.eval("document.readyState") == "complete":
                self.loaded = True
        if not self.loaded:
            core.warn("the page was still loading after 60 s, captured as it was")
        # lazy images load now, then fonts and a short settle for scripts
        self.eval("document.querySelectorAll('[loading=lazy]').forEach(e => e.loading = 'eager')")
        end = time.time() + 15
        while time.time() < end:
            if self.eval("document.readyState == 'complete' && document.fonts.status == 'loaded'"
                         " && [...document.images].every(i => i.complete)"):
                break
            time.sleep(0.1)
        if self.scripts and self.eval("document.scripts.length > 0"):
            end = time.time() + 1
            while time.time() < end:
                self._pump(end - time.time())

    def report(self):
        if self.blocked:
            urls = list(dict.fromkeys(self.blocked))
            core.warn(f"{len(urls)} resource(s) outside the file's own folder were not loaded "
                      f"(network and other folders are off): {urls[0][:120]}")


def to_pdf(html, out, work, root, size=None, landscape=False, margin=None, pages=None, scripts=True, side=None):
    """Lengths in inches; margin is one number or (top+bottom, left+right), side pads the body.
    None keeps what the page's CSS asks for."""
    with Page(work, root, scripts) as p:
        p.open(html)
        w, h = size or (8.5, 11)
        if landscape and w < h:
            w, h = h, w
        css, extra = "", "" if side is None else f"body{{margin:0 {side}in!important}}"
        if size or landscape:
            css += f"size:{w}in {h}in!important;"
        if margin is not None:
            v, h2 = margin if isinstance(margin, tuple) else (margin, margin)
            css += f"margin:{v}in {h2}in!important;"
        if css:
            p.eval("(() => {const s = document.createElement('style');"
                   f"s.textContent = {json.dumps('@page{' + css + '}' + extra)};"
                   "document.documentElement.appendChild(s)})()")
        m = 0.4 if margin is None or isinstance(margin, tuple) else margin
        args = dict(printBackground=True, preferCSSPageSize=True, paperWidth=w, paperHeight=h,
                    marginTop=m, marginBottom=m, marginLeft=m, marginRight=m,
                    generateTaggedPDF=True, generateDocumentOutline=True,
                    transferMode="ReturnAsStream")
        if pages:
            args["pageRanges"] = pages
        s = p.call("Page.printToPDF", _timeout=600, **args)["stream"]
        with open(out, "wb") as f:
            while True:
                r = p.call("IO.read", handle=s, size=1 << 20)
                f.write(base64.b64decode(r["data"]) if r.get("base64Encoded") else r["data"].encode())
                if r["eof"]:
                    break
        p.report()


def to_image(html, out, work, root, width=None, height=None, dpi=None, quality=95):
    """Whole page, or exactly width x height pixels when height is given."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None  # our own captures
    jpg = Path(out).suffix.lower() in (".jpg", ".jpeg")
    scale = dpi / 96 if dpi else (1 if width or height else 2)
    vw = max(1, round((width or 1280) / (scale if width else 1)))
    vh = max(1, round(height / scale)) if height else 800
    with Page(work, root) as p:
        def metrics(s):
            p.call("Emulation.setDeviceMetricsOverride", width=vw, height=vh,
                   deviceScaleFactor=s, mobile=False)
        metrics(scale)
        p.open(html)
        if height:
            w, h = vw, vh
        else:
            c = p.call("Page.getLayoutMetrics")["cssContentSize"]
            w, h = (vw if width else max(vw, int(c["width"]))), max(1, int(c["height"]))
            if width and c["width"] > vw:
                core.warn(f"the page needs {int(c['width'] * scale)} px of width, the right side is cut at {width}")
        fit = min(scale, (MAX_PIXELS / (w * h)) ** 0.5, 65000 / max(w, h) if jpg else scale)
        if fit < scale:
            if fit < 0.5:
                raise core.ConversionError(f"the page is too long for one {'JPG' if jpg else 'PNG'}: {w} x {h}. Use pdf")
            core.warn(f"very long page, rendered at {fit * 96:.0f} dpi instead of {scale * 96:.0f}")
            scale = fit
            metrics(scale)
        px = (width or round(w * scale), height or round(h * scale))
        img, step = Image.new("RGB", px, "white"), max(1, int(TILE / scale))
        for y in range(0, h, step):
            th = min(step, h - y)
            r = p.call("Page.captureScreenshot", format="png", captureBeyondViewport=not height,
                       clip=dict(x=0, y=y, width=w, height=th, scale=1))
            tile = Image.open(io.BytesIO(base64.b64decode(r["data"]))).convert("RGB")
            img.paste(tile, (0, round(y * scale)))
        p.report()
    d = (scale * 96, scale * 96)
    if jpg:
        img.save(out, "JPEG", quality=quality, subsampling=0, optimize=True, dpi=d)
    else:
        img.save(out, "PNG", dpi=d)

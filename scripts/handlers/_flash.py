"""Plays a swf in Ruffle's official web build inside chrome-headless-shell and records
every frame plus the mixed sound, on a clock that only moves when we say so."""
import array
import base64
import json
import lzma
import math
import shutil
import struct
import subprocess
import zlib
from fractions import Fraction
from pathlib import Path

import core
from core import ConversionError

PAGE = """<!doctype html><meta charset=utf-8>
<style>html,body{margin:0;background:#fff;overflow:hidden}</style>
<script>
let T = 0, rafs = [], raf = 0, pending = [], made = [], filled = 0, clock = 0;
performance.now = () => T;
const day = Date.now(); Date.now = () => day + T;
window.requestAnimationFrame = f => (rafs.push([++raf, f]), raf);
window.cancelAnimationFrame = i => { rafs = rafs.filter(r => r[0] !== i); };
// Ruffle fills one of two sound buffers whenever the other "ended"; end them on our clock
function refill() {
  const n = pending.shift(); if (!n) return false;
  clock = n.at + n.buffer.length / 44100; n.onended && n.onended(); return true;
}
window.AudioContext = window.webkitAudioContext = class {
  constructor() { this.sampleRate = 44100; this.state = 'running'; this.destination = {}; }
  get currentTime() { return clock; }
  createBuffer(c, length) {
    const d = [new Float32Array(length), new Float32Array(length)];
    return {length, numberOfChannels: 2, sampleRate: 44100, duration: length / 44100, getChannelData: i => d[i]};
  }
  createBufferSource() {
    return {buffer: null, onended: null, connect() {}, disconnect() {}, stop() {}, start(at) {
      this.at = at || 0;
      const b = this.buffer, l = b.getChannelData(0), r = b.getChannelData(1), o = new Float32Array(b.length * 2);
      for (let i = 0; i < b.length; i++) { o[2 * i] = l[i]; o[2 * i + 1] = r[i]; }
      made.push(o); filled += b.length; pending.push(this);
      // twelve silent seconds make Ruffle pick its smallest buffer, which times sounds best
      if (pending.length === 2 && !warmed) queueMicrotask(warm);
    }};
  }
  resume() { return Promise.resolve(); } suspend() { return Promise.resolve(); } close() { return Promise.resolve(); }
  addEventListener() {} removeEventListener() {}
};
let warmed = false;
function warm() {
  if (warmed) return; warmed = true;
  for (let i = 0; i < 290; i++) refill();
  made = []; filled = 0;
}
const bytes = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
let blocked = 0;
window.fetch = async u => {
  if (String(u.url || u).endsWith('.wasm')) return new Response(bytes(WASM), {headers: {'Content-Type': 'application/wasm'}});
  blocked++; throw new TypeError('network is off');
};
window.open = () => null;
// keep the last picture when a tick draws nothing
const ctx = HTMLCanvasElement.prototype.getContext;
HTMLCanvasElement.prototype.getContext = function (kind, o) {
  return ctx.call(this, kind, /webgl/.test(kind) ? {...o, preserveDrawingBuffer: true} : o);
};
window.RufflePlayer = {config: CONFIG};
</script>
<script src="wasm.js"></script><script src="movie.js"></script><script src="ruffle.js"></script>
<script>
let player, shot, failed = '';
const nap = () => new Promise(r => { const c = new MessageChannel(); c.port1.onmessage = r; c.port2.postMessage(0); });
async function boot(w, h) {
  player = window.RufflePlayer.newest().createPlayer();
  player.style.cssText = `width:${w}px;height:${h}px;display:block`;
  document.body.appendChild(player);
  const up = new Promise((ok, no) => {
    player.addEventListener('loadeddata', ok);
    player.addEventListener('error', e => no(new Error(String(e.message || e.error || 'load error'))));
    setTimeout(() => no(new Error('the movie did not load')), 240000);
  });
  await player.ruffle().load({data: bytes(MOVIE), ...CONFIG});
  await up;
  const c = player.shadowRoot.querySelector('canvas');
  shot = document.createElement('canvas'); shot.width = w; shot.height = h;
  return [c.width, c.height];
}
async function step(ms, samples, click) {
  while (filled < samples && refill());
  T += ms;
  if (click) for (const t of ['pointermove', 'pointerdown', 'pointerup']) {
    const c = player.shadowRoot.querySelector('canvas'), b = c.getBoundingClientRect();
    c.dispatchEvent(new PointerEvent(t, {bubbles: true, button: 0, pointerId: 1, pointerType: 'mouse', isPrimary: true,
      clientX: b.x + b.width / 2, clientY: b.y + b.height / 2}));
  }
  const go = rafs; rafs = []; for (const [, f] of go) f(T);
  const c = player.shadowRoot.querySelector('canvas'), x = shot.getContext('2d', {alpha: false});
  x.fillStyle = '#fff'; x.fillRect(0, 0, shot.width, shot.height); x.drawImage(c, 0, 0, shot.width, shot.height);
  const url = shot.toDataURL('image/png');
  await nap();
  return url.slice(22);
}
function sound() {
  let n = 0; for (const m of made) n += m.length;
  const o = new Float32Array(n); n = 0; for (const m of made) { o.set(m, n); n += m.length; }
  made = [];
  const b = new Uint8Array(o.buffer); let s = '';
  for (let i = 0; i < b.length; i += 32768) s += String.fromCharCode(...b.subarray(i, i + 32768));
  return btoa(s);
}
</script>"""

CONFIG = {
    "autoplay": "on", "unmuteOverlay": "hidden", "splashScreen": False, "preloader": False, "letterbox": "off",
    "warnOnUnsupportedContent": False, "contextMenu": "off", "allowScriptAccess": False, "allowNetworking": "none",
    "openUrlMode": "deny", "logLevel": "error", "quality": "best", "scale": "showAll", "showSwfDownload": False,
    "upgradeToHttps": False, "publicPath": "https://ruffle.invalid/", "polyfills": False, "allowFullscreen": False,
    "maxExecutionDuration": 15,
}


def header(path):
    """(width, height, fps, frames) from the file itself."""
    raw = path.read_bytes()
    try:
        if raw[:3] == b"FWS":
            d = raw[8:200]
        elif raw[:3] == b"CWS":
            d = zlib.decompressobj().decompress(raw[8:], 200)
        elif raw[:3] == b"ZWS":
            z = lzma.LZMADecompressor(lzma.FORMAT_ALONE, memlimit=1 << 28)
            d = z.decompress(raw[12:17] + b"\xff" * 8 + raw[17:], 200)
        else:
            raise ConversionError("this is not a Flash (swf) file")
        n = d[0] >> 3
        bits = int.from_bytes(d[:17], "big")
        val = [(bits >> (136 - 5 - n * (i + 1))) & ((1 << n) - 1) for i in range(4)]
        x0, x1, y0, y1 = [v - (1 << n) if n and v >> (n - 1) else v for v in val]
        at = (5 + 4 * n + 7) // 8
        rate, frames = struct.unpack_from("<HH", d, at)
    except (IndexError, struct.error, zlib.error, lzma.LZMAError):
        raise ConversionError("the Flash file is damaged")
    w, h = (x1 - x0) / 20, (y1 - y0) / 20
    if not (1 <= w <= 8192 and 1 <= h <= 8192):
        raise ConversionError(f"the Flash file states an unusable size ({w:.0f}x{h:.0f})")
    return w, h, Fraction(rate, 256) or Fraction(12), frames


def record(src, work, seconds=None, zoom=1.0, click=False):
    """Lossless master (ffv1 + float PCM). Returns (path, whether the picture ever changed)."""
    from handlers._browser import Page
    w0, h0, fps, timeline = header(src)
    w, h = max(1, round(w0 * zoom)), max(1, round(h0 * zoom))
    frames = max(1, math.ceil(seconds * fps)) if seconds else max(1, timeline)
    root = work / ("flash_click" if click else "flash")
    root.mkdir()
    tools = Path(core.tool("ruffle/ruffle.js")).parent
    shutil.copyfile(tools / "ruffle.js", root / "ruffle.js")
    b64 = lambda p: base64.b64encode(p.read_bytes()).decode()
    # the plain build works in every engine; the other one only adds speed
    wasm = next((p for p in sorted(tools.glob("*.wasm")) if "mvp" not in p.name), None)
    if not wasm:
        raise ConversionError("tool not installed: ruffle wasm")
    (root / "wasm.js").write_text(f'const WASM="{b64(wasm)}";')
    (root / "movie.js").write_text(f'const MOVIE="{b64(src)}";')
    (root / "p.html").write_text(PAGE.replace("CONFIG}", json.dumps(CONFIG) + "}").replace("...CONFIG", "..." + json.dumps(CONFIG)), encoding="utf-8")
    picture, pcm = root / "picture.mkv", root / "sound.f32"
    log = (root / "enc.log").open("w+b")
    enc = None
    # a hair long, or rounding makes Ruffle skip a frame now and then
    ms, last, moved, loud = 1000 / float(fps) * (1 + 1e-6), None, False, False
    try:
        with Page(work / ("prof_c" if click else "prof"), root) as p, pcm.open("wb") as snd:
            p.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=False)
            p.open(root / "p.html")
            r = js(p, f"boot({w},{h})", 300)
            if r is None:
                raise ConversionError("Ruffle did not start")
            enc = subprocess.Popen(
                [core.tool("ffmpeg/bin/ffmpeg.exe"), "-hide_banner", "-y", "-v", "error", "-f", "image2pipe", "-c:v", "png",
                 "-framerate", str(fps), "-i", "pipe:0", "-c:v", "ffv1", "-level", "3", "-pix_fmt", "bgr0", f"file:{picture}"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for n in range(frames):
                due = round(n * 44100 / fps)
                png = js(p, f"step({ms!r},{due},{'true' if click and n in (1, 2) else 'false'})", 180)
                moved |= last is not None and png != last
                last = png
                enc.stdin.write(base64.b64decode(png))
                if n % 50 == 49 or n == frames - 1:
                    if n == frames - 1:
                        js(p, f"(()=>{{while(filled<{round(frames * 44100 / fps) + 512}&&refill());return 1}})()", 60)
                    d = base64.b64decode(js(p, "sound()", 60))
                    loud |= any(abs(x) > 1e-5 for x in array.array("f", d))
                    snd.write(d)
        enc.stdin.close()
        if enc.wait(300):
            log.seek(0)
            raise ConversionError("could not store the Flash frames: " + log.read().decode("utf-8", "replace")[-600:])
    except OSError as e:
        raise ConversionError(f"Flash recording stopped: {e}")
    finally:
        if enc and enc.poll() is None:
            enc.kill()
            enc.wait()
        log.close()
    master = work / ("master_c.mkv" if click else "master.mkv")
    # half a sound buffer is dropped: events land up to one buffer late, so this centres the error
    sound = ["-ss", f"{512 / 44100:.6f}", "-f", "f32le", "-ar", "44100", "-ac", "2", "-i", f"file:{pcm}",
             "-t", f"{float(frames / fps):.6f}"] if loud else []
    core.run([core.tool("ffmpeg/bin/ffmpeg.exe"), "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", f"file:{picture}", *sound,
              "-c", "copy", f"file:{master}"])
    shutil.rmtree(root, ignore_errors=True)
    return master, moved


def js(p, code, timeout):
    """Page.eval hides script errors, and here they matter."""
    r = p.call("Runtime.evaluate", _timeout=timeout, expression=code, awaitPromise=True, returnByValue=True)
    if r.get("exceptionDetails"):
        e = r["exceptionDetails"]
        raise ConversionError("Ruffle could not play the file: " + str(e.get("exception", {}).get("description") or e.get("text"))[:400])
    return r["result"].get("value")

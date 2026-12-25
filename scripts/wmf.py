"""Windows Media Foundation encoder for wmv/wma (VC-1, WMA Pro, WMA Lossless).

FFmpeg can only write the older WMV2/WMA2, so FFmpeg decodes and filters, and the
encoders built into Windows do the final encode through the MF sink writer.
Plain ctypes calls on COM vtables, no extra packages.
"""
import ctypes as C
import subprocess
import tempfile
import uuid
from ctypes import wintypes as W

from core import ConversionError

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _guid(s):
    return (C.c_ubyte * 16)(*uuid.UUID(s).bytes_le)


def _fmt(tag):
    return _guid(f"{tag:08x}-0000-0010-8000-00aa00389b71")


AUDIO, VIDEO = _guid("73647561-0000-0010-8000-00aa00389b71"), _guid("73646976-0000-0010-8000-00aa00389b71")
WMAPRO, WMALL, PCM = _fmt(0x162), _fmt(0x163), _fmt(1)
WVC1, NV12 = _fmt(int.from_bytes(b"WVC1", "little")), _fmt(int.from_bytes(b"NV12", "little"))
MAJOR, SUBTYPE = _guid("48eba18e-f8c9-4687-bf11-0a74c9f96a8f"), _guid("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
CHANNELS, RATE = _guid("37e48bf5-645e-4c5b-89de-ada9e29b696a"), _guid("5faeeae7-0290-4c31-9e8a-c534f68d9dba")
BYTERATE, ALIGN = _guid("1aab75c8-cfef-451c-ab95-ac034b8e1731"), _guid("322de230-9eeb-43bd-ab7a-ff412251541d")
BITS = _guid("f2deb57f-40fa-4764-aa33-ed4f2d1ff669")
F_SIZE, F_RATE = _guid("1652c33d-d6b2-4012-b834-72030849a37d"), _guid("c459a2e8-3d2c-4e44-b132-fee5156c7bb0")
PAR, INTERLACE = _guid("c6376a1e-8d0a-4027-be45-6d9a0ad39bb6"), _guid("e2724bb8-e676-4806-b4b2-a8d6efb44ccd")
BITRATE, STRIDE = _guid("20332624-fb0d-4d9e-bd0d-cbf6786c102e"), _guid("644b4e48-1e02-4516-b0eb-c01ca9d49ac6")
NO_THROTTLE, ENC_CONFIG = _guid("08b845d8-2b74-4afe-9d53-be16d2d5ae4f"), _guid("ad91cd04-a7cc-4ac7-99b6-a57b9a4a7c70")

VBR_ON = ("e48d9459-6abe-4eb5-9211-60080c1ab984", 20)
VBR_QUALITY = ("f97b3f3a-9eff-4ac9-8247-35b30eb925f4", 21)
WANT_VBR_QUALITY = ("6dbdf03b-b05c-4a03-8ec1-bbe63db10cb4", 25)
COMPLEXITY = ("d6e48f93-fd47-47a3-9262-8aefb5530332", 17)


def _call(obj, index, *args, check=True):
    """Call method `index` of a COM object; ints are passed as given ctypes values."""
    vt = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p))).contents
    fn = C.WINFUNCTYPE(C.c_long, C.c_void_p, *[type(a) if isinstance(a, C._SimpleCData) else C.c_void_p for a in args])(vt[index])
    hr = fn(obj, *[C.addressof(a) if isinstance(a, C.Array) else a for a in args])
    if check and hr < 0:
        raise ConversionError(f"Windows Media Foundation error 0x{hr & 0xffffffff:08X} (method {index})")
    return hr


def _ok(hr):
    if hr < 0:
        raise ConversionError(f"Windows Media Foundation error 0x{hr & 0xffffffff:08X}")


def _free(p):
    if p:
        _call(p, 2, check=False)


def _u32(o, k, v):
    _call(o, 21, k, C.c_uint32(v))


def _get32(o, k):
    v = C.c_uint32()
    return v.value if _call(o, 7, k, C.byref(v), check=False) >= 0 else 0


def _u64(o, k, hi, lo):
    _call(o, 22, k, C.c_uint64((hi << 32) | lo))


class Encoder:
    def __init__(self, path):
        for d in ("mfplat", "mfreadwrite", "propsys"):
            try:
                setattr(self, d, C.WinDLL(d, winmode=0x800))
            except OSError:
                raise ConversionError("Windows Media Foundation is missing (Windows N needs the Media Feature Pack)")
        self.ole32 = C.WinDLL("ole32", winmode=0x800)
        self.ole32.CoInitializeEx(None, 0)
        _ok(self.mfplat.MFStartup(0x20070, 0))
        a = self._attrs()
        _u32(a, NO_THROTTLE, 1)
        self.w = C.c_void_p()
        _ok(self.mfreadwrite.MFCreateSinkWriterFromURL(C.c_wchar_p(str(path)), None, a, C.byref(self.w)))

    def _attrs(self):
        a = C.c_void_p()
        _ok(self.mfplat.MFCreateAttributes(C.byref(a), 4))
        return a

    def _type(self, major, sub):
        t = C.c_void_p()
        _ok(self.mfplat.MFCreateMediaType(C.byref(t)))
        _call(t, 24, MAJOR, major)
        _call(t, 24, SUBTYPE, sub)
        return t

    def _config(self, store, props):
        for (g, pid), (vt, val) in props.items():
            key = (C.c_ubyte * 20)(*uuid.UUID(g).bytes_le, *pid.to_bytes(4, "little"))
            pv = (C.c_ubyte * 24)(*vt.to_bytes(2, "little"), *bytes(6), *(val & 0xffffffff).to_bytes(4, "little"), *bytes(12))
            _call(store, 6, key, pv)

    def _params(self, props):
        s = C.c_void_p()
        iid = _guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99")
        _ok(self.propsys.PSCreateMemoryPropertyStore(iid, C.byref(s)))
        self._config(s, props)
        a = self._attrs()
        _call(a, 27, ENC_CONFIG, s)
        return a

    def add_video(self, w, h, num, den, sar=(1, 1), quality=None, bitrate=None):
        out, inp = self._type(VIDEO, WVC1), self._type(VIDEO, NV12)
        for t in (out, inp):
            _u64(t, F_SIZE, w, h)
            _u64(t, F_RATE, num, den)
            _u64(t, PAR, *sar)
            _u32(t, INTERLACE, 2)
        _u32(inp, STRIDE, w)
        _u32(out, BITRATE, int(bitrate or 20_000_000))
        props = {COMPLEXITY: (3, 4)}
        if bitrate is None:
            props.update({VBR_ON: (11, 0xffff), VBR_QUALITY: (3, int(quality))})
        return self._add(out, inp, props)

    def _audio_target(self, inp, sub, props, bitrate):
        """The output type closest to `bitrate` (best one when None) that accepts `inp`."""
        mft, store = C.c_void_p(), C.c_void_p()
        _ok(self.ole32.CoCreateInstance(_guid("70f598e9-f4ab-495a-99e2-a7c4d3d89abf"), None, 1,
                                        _guid("bf94c121-5b05-4e6f-8000-ba598961414d"), C.byref(mft)))
        try:
            if props:
                _call(mft, 0, _guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), C.byref(store))
                self._config(store, props)
                _free(store)
            _call(mft, 15, C.c_uint32(0), inp, C.c_uint32(0))
            found, i = [], 0
            while True:
                t = C.c_void_p()
                if _call(mft, 14, C.c_uint32(0), C.c_uint32(i), C.byref(t), check=False) < 0:
                    break
                i += 1
                g = (C.c_ubyte * 16)()
                _call(t, 10, SUBTYPE, g)
                if bytes(g) == bytes(sub) and all(_get32(t, k) == _get32(inp, k) for k in (CHANNELS, RATE, BITS)):
                    found.append((_get32(t, BYTERATE) * 8, t))
            if not found:
                return None
            if bitrate:
                under = [f for f in found if f[0] <= bitrate * 1.02]
                return max(under, key=lambda f: f[0])[1] if under else min(found, key=lambda f: f[0])[1]
            return max(found, key=lambda f: f[0])[1]
        finally:
            _free(mft)

    def add_audio(self, rate, channels, bits, bitrate=None, lossless=False):
        inp = self._type(AUDIO, PCM)
        align = channels * bits // 8
        for k, v in ((CHANNELS, channels), (RATE, rate), (BITS, bits), (ALIGN, align), (BYTERATE, rate * align)):
            _u32(inp, k, v)
        props = {VBR_ON: (11, 0xffff), WANT_VBR_QUALITY: (19, 100)} if lossless else {}
        out = self._audio_target(inp, WMALL if lossless else WMAPRO, props, bitrate)
        if out is None:
            raise ConversionError(f"Windows has no {'lossless ' if lossless else ''}WMA mode for {rate} Hz, {channels} channels")
        return self._add(out, inp, props)

    def _add(self, out, inp, props):
        i = W.DWORD()
        _call(self.w, 3, out, C.byref(i))
        _call(self.w, 4, i, inp, self._params(props) if props else None)
        return i.value

    def begin(self):
        _call(self.w, 5)

    def write(self, stream, data, t, dur):
        buf, smp, p = C.c_void_p(), C.c_void_p(), C.c_void_p()
        _ok(self.mfplat.MFCreateMemoryBuffer(len(data), C.byref(buf)))
        _call(buf, 3, C.byref(p), None, None)
        C.memmove(p, data, len(data))
        _call(buf, 4)
        _call(buf, 6, C.c_uint32(len(data)))
        _ok(self.mfplat.MFCreateSample(C.byref(smp)))
        _call(smp, 42, buf)
        _call(smp, 36, C.c_int64(t))
        _call(smp, 38, C.c_int64(dur))
        try:
            _call(self.w, 6, C.c_uint32(stream), smp)
        finally:
            _free(smp)
            _free(buf)

    def close(self, ok=True):
        if self.w:
            try:
                if ok:
                    _call(self.w, 11)
            finally:
                _free(self.w)
                self.w = None
                self.mfplat.MFShutdown()


def _reader(cmd):
    err = tempfile.TemporaryFile()
    p = subprocess.Popen([str(c) for c in cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=err, creationflags=NOWIN, bufsize=0)
    return p, err


def _exact(f, n):
    got = bytearray()
    while len(got) < n:
        b = f.read(n - len(got))
        if not b:
            break
        got += b
    return bytes(got)


def encode(path, video=None, audio=None):
    """video/audio: dict with `cmd` (FFmpeg writing raw NV12 / PCM to stdout) plus the
    keyword arguments of add_video / add_audio."""
    enc, procs, done = Encoder(path), [], False
    try:
        tracks = []
        if video:
            cmd = video.pop("cmd")
            sid = enc.add_video(**video)
            size = video["w"] * video["h"] * 3 // 2
            tracks.append([sid, cmd, size, lambda n, v=video: n * 10_000_000 * v["den"] // v["num"], 1])
        if audio:
            cmd = audio.pop("cmd")
            sid = enc.add_audio(**audio)
            align = audio["channels"] * audio["bits"] // 8
            block = audio["rate"] // 10
            tracks.append([sid, cmd, block * align, lambda n, r=audio["rate"]: n * 10_000_000 // r, align])
        enc.begin()
        live = []
        for t in tracks:
            p, err = _reader(t[1])
            procs.append((p, err))
            live.append({"p": p, "sid": t[0], "size": t[2], "clock": t[3], "unit": t[4], "n": 0, "video": t[4] == 1})
        while live:
            t = min(live, key=lambda t: t["clock"](t["n"]))
            data = _exact(t["p"].stdout, t["size"])
            units = (1 if len(data) == t["size"] else 0) if t["video"] else len(data) // t["unit"]
            if not units:
                live.remove(t)
                continue
            if not t["video"]:
                data = data[: units * t["unit"]]
            at = t["clock"](t["n"])
            t["n"] += units
            enc.write(t["sid"], data, at, t["clock"](t["n"]) - at)
        for p, err in procs:
            if p.wait() != 0:
                err.seek(0)
                raise ConversionError("ffmpeg failed: " + err.read().decode("utf-8", "replace").strip()[-1500:])
        done = True
    finally:
        for p, err in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
            p.stdout.close()
            err.close()
        enc.close(done)

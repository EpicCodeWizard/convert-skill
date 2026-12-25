"""Audio and video. FFmpeg does nearly everything; wmv/wma end in the Windows encoders
(wmf.py) and Flash is recorded frame by frame from Ruffle first."""
import json
import math
import re
import shutil
from fractions import Fraction
from pathlib import Path

import core
from core import ConversionError, Route, flag, opt, warn

VIDEO_OUT = "avi flv gif mkv mov mp4 webm webp wmv".split()
AUDIO_OUT = "aac aiff flac m4a mp3 wav wma".split()
VIDEO_IN = ("3g2 3gp 3gpp avi flv mkv mov mp4 webm wmv cavs dv dvr m2ts m4v mod mpeg mpg mts mxf "
            "ogv rm rmvb swf ts vob wtv").split()
AUDIO_IN = AUDIO_OUT + "ac3 aif aifc amr au caf dss m4b oga ogg opus voc weba".split()
COPY_ONLY = {"cavs", "dss", "dvr", "rm", "rmvb", "swf"}  # nothing free can write these properly
ANIM = {"gif", "webp"}
LONG = 12 * 3600

# Playlist-type demuxers (hls, concat, dash, sdp...) are left out on purpose: a hostile file
# could use them to pull in other local files or URLs.
DEMUXERS = ("aac,ac3,aiff,amr,amrnb,amrwb,asf,au,avi,caf,cavsvideo,dhav,dss,dv,eac3,flac,flv,gif,h264,"
            "hevc,ivf,live_flv,m4v,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,mpegvideo,mxf,"
            "ogg,rm,voc,wav,w64,webp_anim,webp_pipe,wtv,xwma,avs2,avs3,ape,dts,truehd,mlp,rso,mmf,loas")

MUXER = {
    "3g2": "3g2", "3gp": "3gp", "3gpp": "3gp", "aac": "adts", "ac3": "ac3", "aif": "aiff", "aifc": "aiff",
    "aiff": "aiff", "amr": "amr", "au": "au", "avi": "avi", "caf": "caf", "dv": "dv", "flac": "flac",
    "flv": "flv", "gif": "gif", "m2ts": "mpegts", "m4a": "ipod", "m4b": "ipod", "m4v": "mp4",
    "mkv": "matroska", "mod": "vob", "mov": "mov", "mp3": "mp3", "mp4": "mp4", "mpeg": "vob", "mpg": "vob",
    "mts": "mpegts", "mxf": "mxf", "oga": "oga", "ogg": "ogg", "ogv": "ogv", "opus": "opus", "ts": "mpegts",
    "voc": "voc", "vob": "vob", "wav": "wav", "weba": "webm", "webm": "webm", "webp": "webp", "wtv": "wtv",
    "wma": "asf", "wmv": "asf",
}

_MP4V, _MP4A = "h264 hevc av1 vp9 mpeg4", "aac mp3 ac3 eac3 alac flac opus"
_PCM = "pcm_s16le pcm_s16be pcm_s24le pcm_s24be pcm_s32le pcm_s32be pcm_f32le pcm_f32be"
_TSV, _TSA = "h264 hevc mpeg2video mpeg1video", "aac ac3 eac3 mp2 mp3"
# codecs that may be copied unchanged into a container: (video, audio)
COPY = {
    "mp4": (_MP4V, _MP4A), "m4v": (_MP4V, _MP4A),
    "mov": ("h264 hevc mpeg4 prores mjpeg dvvideo", "aac mp3 ac3 eac3 alac " + _PCM),
    "mkv": ("h264 hevc av1 vp8 vp9 mpeg1video mpeg2video mpeg4 msmpeg4v3 theora mjpeg ffv1 prores vc1 wmv3 dvvideo",
            "aac mp3 mp2 ac3 eac3 dts truehd flac opus vorbis alac pcm_s16le pcm_s24le pcm_s32le pcm_f32le"),
    "webm": ("vp8 vp9 av1", "opus vorbis"), "avi": ("mpeg4 msmpeg4v3 mjpeg dvvideo", "mp3 mp2 ac3 pcm_s16le"),
    "flv": ("h264 flv1 vp6f", "aac mp3"), "wmv": ("vc1 wmv3 wmv2 wmv1 msmpeg4v3", "wmav1 wmav2 wmapro wmalossless"),
    "ts": (_TSV, _TSA), "mts": (_TSV, _TSA), "m2ts": (_TSV, "ac3 eac3"),
    "mpg": ("mpeg2video", "mp2 ac3"), "mpeg": ("mpeg2video", "mp2 ac3"), "vob": ("mpeg2video", "mp2 ac3"),
    "mod": ("mpeg2video", "mp2 ac3"), "3gp": ("h264", "aac amr_nb"), "3gpp": ("h264", "aac amr_nb"),
    "3g2": ("h264", "aac amr_nb"), "mxf": ("mpeg2video", "pcm_s16le pcm_s24le"), "ogv": ("theora", "vorbis"),
    "wtv": ("mpeg2video", "mp2 ac3"), "dv": ("dvvideo", "pcm_s16le"),
    "aac": ("", "aac"), "ac3": ("", "ac3"), "amr": ("", "amr_nb"), "flac": ("", "flac"), "m4a": ("", "aac alac"),
    "m4b": ("", "aac alac"), "mp3": ("", "mp3"), "oga": ("", "vorbis opus flac"), "ogg": ("", "vorbis opus"),
    "opus": ("", "opus"), "weba": ("", "opus vorbis"), "wma": ("", "wmav1 wmav2 wmapro wmalossless"),
    "wav": ("", "pcm_s16le pcm_s24le pcm_s32le pcm_f32le"), "aiff": ("", "pcm_s16be pcm_s24be pcm_s32be"),
    "aif": ("", "pcm_s16be pcm_s24be pcm_s32be"), "aifc": ("", "pcm_s16le"), "au": ("", "pcm_s16be pcm_s24be"),
    "caf": ("", "pcm_s16le pcm_s24le pcm_s16be pcm_s24be alac"), "voc": ("", "pcm_s16le pcm_u8"),
}
# default encoders: (video, audio)
ENC = {
    "avi": ("h264", "mp3"), "webm": ("vp9", "opus"), "ogv": ("theora", "vorbis"), "wmv": ("vc1", "wmapro"),
    "mpg": ("mpeg2", "mp2"), "mpeg": ("mpeg2", "mp2"), "vob": ("mpeg2", "ac3"), "mod": ("mpeg2", "ac3"),
    "m2ts": ("h264", "ac3"), "mxf": ("mpeg2", "pcm"), "wtv": ("mpeg2", "ac3"), "dv": ("dv", "pcm"),
    "mp3": ("", "mp3"), "ac3": ("", "ac3"), "amr": ("", "amr"), "flac": ("", "flac"), "oga": ("", "vorbis"),
    "ogg": ("", "vorbis"), "opus": ("", "opus"), "weba": ("", "opus"), "wma": ("", "wmapro"),
    **{f: ("", "pcm") for f in "wav aiff aif aifc au caf voc".split()},
}
# codecs a user may ask for with video_codec / audio_codec
VCHOICE = {
    "mp4": "h264 hevc av1 vp9 mpeg4", "m4v": "h264 hevc mpeg4", "mov": "h264 hevc prores mpeg4",
    "mkv": "h264 hevc av1 vp8 vp9 mpeg4 mpeg2 ffv1 prores theora", "webm": "vp9 av1 vp8", "avi": "h264 mpeg4 mjpeg ffv1",
    "ts": "h264 hevc mpeg2", "mts": "h264 hevc mpeg2", "m2ts": "h264 hevc mpeg2", "3gp": "h264 mpeg4", "3gpp": "h264 mpeg4",
    "3g2": "h264 mpeg4", "flv": "h264",
}
ACHOICE = {
    "mp4": "aac mp3 ac3 alac opus flac", "m4v": "aac ac3 alac", "mov": "aac mp3 ac3 alac pcm",
    "mkv": "aac mp3 ac3 opus vorbis flac alac pcm", "webm": "opus vorbis", "avi": "mp3 ac3 pcm", "flv": "aac mp3",
    "ts": "aac ac3 mp2 mp3", "mts": "aac ac3 mp2", "m2ts": "ac3", "mpg": "mp2 ac3", "mpeg": "mp2 ac3", "vob": "ac3 mp2",
    "mod": "ac3 mp2", "m4a": "aac alac", "m4b": "aac alac", "oga": "vorbis opus flac", "ogg": "vorbis opus",
    "weba": "opus vorbis", "caf": "pcm alac", "3gp": "aac amr", "3gpp": "aac amr", "3g2": "aac amr",
}
CODEC_ALIAS = {"x264": "h264", "avc": "h264", "h.264": "h264", "x265": "hevc", "h265": "hevc", "h.265": "hevc",
               "mpeg2video": "mpeg2", "libopus": "opus", "libvorbis": "vorbis", "libmp3lame": "mp3", "wav": "pcm"}
NO_TAGS = {"aac", "ac3", "amr", "dv", "gif", "webp", "voc", "au", "mpg", "mpeg", "vob", "mod"}
COVER = {"mp3", "m4a", "m4b", "flac"}
MPEG_RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30), Fraction(50),
              Fraction(60000, 1001), Fraction(60)]


def ffmpeg():
    return core.tool("ffmpeg/bin/ffmpeg.exe")


def probe(path, demux=()):
    try:
        r = core.run([core.tool("ffmpeg/bin/ffprobe.exe"), "-v", "error", *guard(path, demux), "-show_streams",
                      "-show_format", "-show_chapters", "-of", "json", "-i", f"file:{path}"], timeout=300)
    except ConversionError as e:
        raise ConversionError("this is not a readable audio or video file: " + str(e).rsplit("\n", 1)[-1][-200:])
    d = json.loads(r.stdout)
    if not d.get("streams"):
        raise ConversionError("no audio or video found in the input")
    return d


def guard(path, demux=()):
    """Input flags for untrusted files: local file only, known containers only."""
    return ["-protocol_whitelist", "file,pipe", "-format_whitelist", DEMUXERS, *demux]


# ---------------------------------------------------------------- option parsing

def seconds(v, name):
    s = str(v).strip().lower().rstrip("s")
    try:
        parts = [float(x) for x in s.split(":")]
        if not 1 <= len(parts) <= 3 or any(p < 0 or not math.isfinite(p) for p in parts):
            raise ValueError
    except ValueError:
        raise ConversionError(f"{name}={v} is not a time (use seconds or HH:MM:SS.ms)")
    t = 0.0
    for p in parts:
        t = t * 60 + p
    return t


def number(v, name, lo, hi, whole=False):
    try:
        x = float(str(v).strip().rstrip("%x"))
    except ValueError:
        raise ConversionError(f"{name}={v} is not a number")
    if not lo <= x <= hi or (whole and x != int(x)):
        raise ConversionError(f"{name}={v} is out of range ({lo} to {hi}{', whole number' if whole else ''})")
    return int(x) if whole else x


def rate(v, name):
    m = re.fullmatch(r"\s*([\d.]+)\s*([kKmM]?)(?:bps|b/s|bit/s|bits?)?\s*", str(v))
    try:
        x = float(m[1]) * {"": 1, "k": 1e3, "m": 1e6}[m[2].lower()]
    except (TypeError, ValueError):
        raise ConversionError(f"{name}={v} is not a bitrate (use e.g. 192k or 4M)")
    if not 4000 <= x <= 1e9:
        raise ConversionError(f"{name}={v} is out of range (4k to 1000M)")
    return int(x)


def byte_size(v):
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmg]?)i?b?\s*", str(v).lower())
    try:
        x = float(m[1]) * {"": 1, "k": 1e3, "m": 1e6, "g": 1e9}[m[2]]
    except (TypeError, ValueError):
        raise ConversionError(f"target_size={v} is not a size (use e.g. 8MB)")
    if x < 1000:
        raise ConversionError(f"target_size={v} is too small")
    return int(x)


def codec_name(v, allowed, name, fmt):
    c = CODEC_ALIAS.get(v.lower(), v.lower())
    if c != "copy" and c not in allowed:
        raise ConversionError(f"{name}={v} does not fit in {fmt}. Choices: {', '.join(allowed)}, copy")
    return c


def color(v):
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}|[a-zA-Z]{3,24}", v):
        raise ConversionError(f"background={v} is not a colour (use a name or #rrggbb)")
    return "0x" + v[1:] if v.startswith("#") else v


def frac(s, default=None):
    try:
        f = Fraction(s)
        return f if f > 0 else default
    except (ValueError, ZeroDivisionError, TypeError):
        return default


# ---------------------------------------------------------------- source facts

class Source:
    def __init__(self, path, a_in):
        self.path, self.fmt = path, a_in
        self.demux = ()
        if a_in == "webp":
            head = path.open("rb").read(4096)
            self.demux = ("-f", "webp_anim" if b"ANIM" in head else "webp_pipe")
        d = probe(path, self.demux)
        st = d["streams"]
        pic = lambda s: s.get("disposition", {}).get("attached_pic")
        self.v = next((s for s in st if s["codec_type"] == "video" and not pic(s)), None)
        self.cover = next((s for s in st if s["codec_type"] == "video" and pic(s) and s.get("codec_name") in ("mjpeg", "png")), None)
        self.audio = [s for s in st if s["codec_type"] == "audio" and int(s.get("sample_rate") or 0) > 0]
        self.a = max(self.audio, key=lambda s: s.get("disposition", {}).get("default", 0), default=None)
        self.subs = [s for s in st if s["codec_type"] == "subtitle"]
        self.chapters = d.get("chapters")
        self.duration = float(d["format"].get("duration") or 0) or max(
            [float(s.get("duration") or 0) for s in st] or [0])
        self.still = False
        if self.v:
            v = self.v
            self.fps = frac(v.get("avg_frame_rate")) or frac(v.get("r_frame_rate")) or Fraction(25)
            if self.fps > 240:
                self.fps = frac(v.get("r_frame_rate"), Fraction(25))
            if self.fps > 240:
                self.fps = Fraction(30)
            self.rot = 0
            for sd in v.get("side_data_list", []):
                self.rot = int(sd.get("rotation", self.rot) or 0)
            w, h = int(v.get("width") or 0), int(v.get("height") or 0)
            if not w or not h:
                raise ConversionError("the video stream has no picture size, the file is damaged or unsupported")
            sar = frac((v.get("sample_aspect_ratio") or "1:1").replace(":", "/"), Fraction(1))
            if self.rot % 180:
                w, h, sar = h, w, 1 / sar
            self.w, self.h, self.sar = w, h, sar
            self.interlaced = v.get("field_order") in ("tt", "bb", "tb", "bt")
            self.pix = v.get("pix_fmt") or ""
            self.rgb = v.get("color_space") == "gbr" or bool(re.match(r"(rgb|bgr|gbr|argb|abgr|0rgb|0bgr|pal8|rgba|bgra)", self.pix))
            self.alpha = a_in in ANIM or bool(re.match(r"(yuva|rgba|bgra|argb|abgr|gbrap|ya|pal8)", self.pix))
            self.hdr = v.get("color_transfer") in ("smpte2084", "arib-std-b67")
            if a_in in ANIM:
                self.count_frames()

    def count_frames(self):
        r = core.run([core.tool("ffmpeg/bin/ffprobe.exe"), "-v", "error", *guard(self.path, self.demux),
                      "-select_streams", "v:0", "-show_entries", "packet=pts_time,duration_time", "-of", "json",
                      "-i", f"file:{self.path}"], timeout=600)
        p = json.loads(r.stdout).get("packets", [])
        self.still = len(p) < 2
        if not self.still:
            self.duration = max(float(x.get("pts_time") or 0) + float(x.get("duration_time") or 0) for x in p)
            steps = [float(x["duration_time"]) for x in p if float(x.get("duration_time") or 0) > 0]
            if steps:
                self.fps = min(Fraction(1 / min(steps)).limit_denominator(1001), Fraction(100))


# ---------------------------------------------------------------- plan

class Plan:
    """Everything the user asked for, validated. Options are read only if this output can apply them."""

    def __init__(self, src, fmt):
        self.src, self.fmt = src, fmt
        self.anim = fmt in ANIM
        self.video_out = fmt in VIDEO_OUT or fmt in VIDEO_IN
        self.has_v = self.video_out and src.v is not None
        if self.video_out and not self.has_v:
            raise ConversionError(f"the input has no picture, so it cannot become {fmt}")
        if not self.video_out and not src.a:
            raise ConversionError("the input has no audio track")
        self.has_a = bool(src.a) and not self.anim
        if self.video_out and flag("mute"):
            self.has_a = False
        self.times()
        self.speed = number(opt("speed", 1), "speed", 0.05, 100)
        self.target = byte_size(opt("target_size")) if opt("target_size") else None
        self.out_dur = self.length / self.speed if self.length else 0
        self.touch_all = self.start > 0 or self.stop is not None or self.speed != 1 or self.target is not None
        ladder = fmt not in ("wav aiff aif aifc au voc dv mxf caf flac amr".split())
        self.quality = number(opt("quality"), "quality", 1, 100) if ladder and opt("quality") else None
        can_ll = fmt in ("mp4", "m4v", "mov", "mkv", "webm", "avi", "webp", "m4a", "m4b", "wma", "flac", "wav", "aiff", "aif", "caf")
        self.lossless = can_ll and flag("lossless")
        if self.lossless and (self.quality or self.target):
            raise ConversionError("lossless cannot be combined with quality or target_size")
        self.video()
        self.sound()
        self.tags()
        if self.target and not self.out_dur:
            raise ConversionError("target_size needs a known duration, and this file does not state one")

    def times(self):
        s = self.src
        self.start = seconds(opt("start", 0), "start")
        end, dur = opt("end"), opt("duration")
        if end is not None and dur is not None:
            raise ConversionError("give either end or duration, not both")
        self.stop = None
        if s.still:
            self.length = seconds(dur or end or 5, "duration")
            if not dur and not end:
                warn("the input is a single still image, so the video shows it for 5 seconds (set duration to change)")
            return
        if end is not None:
            self.stop = seconds(end, "end")
        elif dur is not None:
            self.stop = self.start + seconds(dur, "duration")
        if self.stop is not None and self.stop <= self.start:
            raise ConversionError("the trim end must come after the start")
        if s.duration and self.seekable():  # stream formats often state a wrong length
            if self.start >= s.duration:
                raise ConversionError(f"start is past the end of the file ({s.duration:.2f}s long)")
            if self.stop is not None and self.stop > s.duration + 0.1:
                warn(f"the requested end is past the end of the file ({s.duration:.2f}s long)")
                self.stop = None
        last = self.stop if self.stop is not None else s.duration
        self.length = max(last - self.start, 0) if last else 0

    def video(self):
        fmt, s = self.fmt, self.src
        self.vcopy = self.vcodec = None
        self.asked_copy = False
        if not self.has_v:
            return
        self.crop = None
        if opt("crop"):
            m = re.fullmatch(r"(\d+)x(\d+)(?:\+(\d+)\+(\d+))?", opt("crop").strip())
            if not m:
                raise ConversionError("crop must look like WxH+X+Y, e.g. 640x360+0+0")
            w, h = int(m[1]), int(m[2])
            x = int(m[3]) if m[3] else (s.w - w) // 2
            y = int(m[4]) if m[4] else (s.h - h) // 2
            if w < 2 or h < 2 or x < 0 or y < 0 or x + w > s.w or y + h > s.h:
                raise ConversionError(f"crop does not fit inside the {s.w}x{s.h} picture")
            self.crop = (w, h, x, y)
        self.rotate = number(opt("rotate", 0), "rotate", -3600, 3600) % 360
        self.width = number(opt("width"), "width", 2, 16384, True) if opt("width") else None
        self.height = number(opt("height"), "height", 2, 16384, True) if opt("height") else None
        self.scale = number(opt("scale"), "scale", 0.1, 2000) if opt("scale") else None
        if self.scale:
            self.scale /= s.zoom
        if self.scale and (self.width or self.height):
            raise ConversionError("use either scale or width/height, not both")
        self.fps = None if opt("fps") is None else frac(opt("fps").strip())
        if opt("fps") is not None and (self.fps is None or not Fraction(1, 100) <= self.fps <= 1000):
            raise ConversionError(f"fps={opt('fps')} is not a usable frame rate")
        self.gray = flag("grayscale")
        self.background = color(opt("background")) if s.alpha and opt("background") else None
        self.loop = None
        if opt("loop") is not None:
            self.loop = number(opt("loop"), "loop", 0, 65535, True)
            if self.loop == 0 and not self.anim:
                raise ConversionError(f"{fmt} cannot loop forever; give the number of repeats")
        self.bitrate = None
        if not self.anim and fmt not in ("dv", "mxf"):
            self.bitrate = rate(opt("bitrate"), "bitrate") if opt("bitrate") else None
        if self.bitrate and (self.quality or self.lossless or self.target):
            raise ConversionError("use only one of bitrate, quality, lossless and target_size")
        if self.anim:
            self.vcodec = fmt
            return
        want = None
        if fmt in VCHOICE and opt("video_codec"):
            want = codec_name(opt("video_codec"), VCHOICE[fmt].split(), "video_codec", fmt)
        edits = [n for n, x in dict(crop=self.crop, rotate=self.rotate, width=self.width, height=self.height,
                 scale=self.scale, fps=self.fps, grayscale=self.gray, background=self.background, bitrate=self.bitrate,
                 quality=self.quality).items() if x]
        busy = self.touch_all or edits
        name = s.v.get("codec_name")
        fits = name in COPY[fmt][0].split() and s.fmt not in ANIM
        if s.rot and fmt not in ("mp4", "m4v", "mov", "mkv", "3gp", "3gpp", "3g2"):
            fits = False
        if want == "copy":
            if busy or not fits:
                raise ConversionError(f"video_codec=copy is not possible: " + (
                    "trimming, speed or picture changes need a re-encode" if busy else f"{fmt} cannot hold {name}"))
            self.vcopy = self.asked_copy = True
        elif fits and not busy and want in (None, {"mpeg2video": "mpeg2"}.get(name, name)):
            self.vcopy = True
        self.vcodec = "copy" if self.vcopy else want or ENC.get(fmt, ("h264",))[0]
        if self.lossless and not self.vcopy and self.vcodec not in ("h264", "hevc", "vp9", "ffv1"):
            raise ConversionError(f"{self.vcodec} has no lossless mode here")

    def sound(self):
        fmt, s = self.fmt, self.src
        self.acopy = self.acodec = None
        if not self.has_a:
            return
        only = not self.video_out
        self.volume = None
        if opt("volume"):
            m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(db|%)?", opt("volume").strip().lower())
            if not m or (m[2] != "db" and float(m[1]) < 0):
                raise ConversionError(f"volume={opt('volume')} is not valid (use 0.5 or -6dB)")
            self.volume = f"{m[1]}dB" if m[2] == "db" else str(float(m[1]) / (100 if m[2] else 1))
        self.abitrate = None
        if fmt not in "wav aiff aif aifc au voc caf flac dv mxf amr".split():
            v = opt("audio_bitrate")
            if only and opt("bitrate"):
                v = v or opt("bitrate")
            self.abitrate = rate(v, "audio_bitrate") if v else None
        if self.abitrate and (self.lossless or self.target or (only and self.quality)):
            raise ConversionError("audio_bitrate cannot be combined with lossless, quality or target_size")
        self.srate = self.channels = None
        if fmt not in ("amr", "dv", "mxf"):
            self.srate = number(opt("sample_rate"), "sample_rate", 4000, 384000, True) if opt("sample_rate") else None
            self.channels = number(opt("channels"), "channels", 1, 8, True) if opt("channels") else None
        want = None
        if fmt in ACHOICE and opt("audio_codec"):
            want = codec_name(opt("audio_codec"), ACHOICE[fmt].split(), "audio_codec", fmt)
        name = s.a.get("codec_name")
        busy = self.touch_all or self.volume or self.abitrate or self.srate or self.channels or (only and self.quality)
        fits = name in COPY[fmt][1].split()
        ll_src = name.startswith("pcm") or name in ("flac", "alac", "wmalossless", "truehd")
        if name in ("mp3", "mp2") and fmt == "flv" and int(s.a["sample_rate"]) not in (11025, 22050, 44100):
            fits = False
        if fmt == "aac" and s.a.get("profile") not in ("LC", "HE-AAC", "HE-AACv2"):
            fits = False
        if want == "copy":
            if busy or not fits:
                raise ConversionError("audio_codec=copy is not possible: " + (
                    "trimming, speed, volume or format changes need a re-encode" if busy else f"{fmt} cannot hold {name}"))
            self.acopy = self.asked_copy = True
        elif fits and not busy and want in (None, name if not name.startswith("pcm") else "pcm") and (ll_src or not self.lossless):
            self.acopy = True
        c = want or ENC.get(fmt, ("", "aac"))[1]
        if self.lossless and not want:
            c = {"mkv": "flac", "mov": "alac", "mp4": "alac", "m4v": "alac", "m4a": "alac", "m4b": "alac",
                 "avi": "pcm", "wma": "wmalossless"}.get(fmt, c)
            if fmt == "webm":
                warn("webm has no lossless audio, so the sound is high-bitrate Opus")
        self.acodec = "copy" if self.acopy else c

    def tags(self):
        self.meta = []
        if self.fmt in NO_TAGS:
            return
        self.strip = flag("strip_metadata")
        for name, keys in (("title", ["title"]), ("author", ["artist", "author"] if self.fmt in ("wmv", "wma", "mkv") else ["artist"])):
            v = opt(name)
            if v is not None:
                for k in keys:
                    self.meta += ["-metadata", f"{k}={v}"]
        if self.strip:
            self.meta = ["-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1", "-fflags", "+bitexact"] + self.meta

    # ------------------------------------------------------------ filters

    def size(self):
        """Output picture size after crop, rotation and scaling."""
        s = self.src
        w, h = (self.crop[:2] if self.crop else (s.w, s.h))
        sar = s.sar
        if self.rotate in (90, 270):
            w, h, sar = h, w, 1 / sar
        elif self.rotate not in (0, 180):
            r = math.radians(self.rotate)
            w = w * float(sar)
            sar = Fraction(1)
            w, h = abs(w * math.cos(r)) + abs(h * math.sin(r)), abs(w * math.sin(r)) + abs(h * math.cos(r))
        square = self.anim or self.width or self.height or self.fmt == "flv"
        if square:
            w, sar = w * float(sar), Fraction(1)
        if self.scale:
            w, h = w * self.scale / 100, h * self.scale / 100
        elif self.width and self.height:
            w, h = self.width, self.height
        elif self.width:
            w, h = self.width, h * self.width / w
        elif self.height:
            w, h = w * self.height / h, self.height
        if (not self.anim):
            w, h = 2 * round(w / 2), 2 * round(h / 2)
        return max(round(w), 2 if (not self.anim) else 1), max(round(h), 2 if (not self.anim) else 1), sar

    def seekable(self):
        return self.src.fmt in ("mp4", "mov", "m4v", "m4a", "m4b", "mkv", "webm", "weba", "wav", "flac", "3gp", "3g2", "3gpp")

    def input(self):
        """Input arguments. Indexed containers seek (exact, since we always decode); others are cut by filters."""
        s, pre = self.src, []
        self.filter_trim = False
        if self.start or self.stop is not None:
            if self.seekable():
                if self.start:
                    pre += ["-ss", f"{self.start:.6f}"]
                if self.stop is not None:
                    pre += ["-t", f"{self.stop - self.start:.6f}"]
            else:
                self.filter_trim = True
        return [*guard(s.path, s.demux), *pre, "-i", f"file:{s.path}"]

    def trim(self, a=""):
        if not self.filter_trim:
            return []
        t = f"{a}trim=start={self.start:.6f}" + (f":end={self.stop:.6f}" if self.stop is not None else "")
        return [t, f"{a}setpts=PTS-{self.start:.6f}/TB"]

    def out_fps(self):
        s, f = self.src, self.fps
        if self.anim:
            f = f or min(s.fps, Fraction(50))
            if self.fmt == "gif" and f > 50:
                raise ConversionError("gif cannot play faster than 50 frames per second")
            return f
        if f is None and (s.fmt in ANIM or self.vcodec in ("mpeg2", "theora", "vc1", "dv", "mpeg4")):
            f = s.fps * (2 if self.fields() else 1)
        if self.vcodec == "dv":
            return Fraction(25) if f in (25, 50) else Fraction(30000, 1001)
        if self.vcodec == "mpeg2" and f not in MPEG_RATES:
            f = next((r for r in MPEG_RATES if r >= f * Fraction(999, 1000)), Fraction(60))
        return f

    def fields(self):
        """Interlaced source shown as one full frame per field, which keeps all motion."""
        return self.src.interlaced and not self.anim and self.src.fps <= 30 and self.vcodec != "dv"

    def vf(self):
        s = self.src
        f = self.trim()
        if s.still:
            f.append(f"tpad=stop_mode=clone:stop_duration={self.length:.3f},trim=end={self.length:.3f}")
        if s.interlaced and self.vcodec != "dv":
            f.append(f"bwdif=mode={'send_field' if self.fields() else 'send_frame'}")
            warn("the source is interlaced, so it was deinterlaced")
        w, h, sar = self.size()
        pre = "format=rgba," if s.alpha else ""
        if self.crop:
            f.append("crop={}:{}:{}:{}:exact=1".format(*self.crop))
        if self.rotate in (90, 270):
            f.append(f"transpose={'clock' if self.rotate == 90 else 'cclock'}")
        elif self.rotate == 180:
            f.append("hflip,vflip")
        elif self.rotate:
            if s.sar != 1:
                f.append("scale=iw*sar:ih,setsar=1")
            f.append(f"{pre}rotate={self.rotate}*PI/180:ow='rotw({self.rotate}*PI/180)':oh='roth({self.rotate}*PI/180)':c="
                     + ("black@0" if s.alpha else "black"))
        if s.hdr and self.vcodec not in ("hevc", "av1", "ffv1"):
            f.append("zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
                     "zscale=t=bt709:m=bt709:r=tv,format=yuv420p10le")
            warn("HDR video was tone-mapped to standard range (use video_codec=hevc in mp4/mkv to keep HDR)")
        if self.speed != 1:
            f.append(f"setpts=PTS/{self.speed}")
        fps = self.out_fps()
        if fps:
            f.append(f"fps={fps}")
        if self.vcodec == "dv":
            dar = Fraction(s.w, s.h) * s.sar if not self.crop else Fraction(*self.crop[:2])
            box, tall = (Fraction(16, 9) if dar > 1.55 else Fraction(4, 3)), (576 if fps == 25 else 480)
            pw = 2 * round(720 * min(1, float(dar / box)) / 2)
            ph = 2 * round(tall * min(1, float(box / dar)) / 2)
            f.append(f"scale={pw}:{ph}:flags=lanczos,pad=720:{tall}:(ow-iw)/2:(oh-ih)/2,setdar={box}")
        else:
            now = self.crop[:2] if self.crop else (s.w, s.h)
            if self.rotate in (90, 270):
                now = now[::-1]
            if self.rotate not in (0, 90, 180, 270) or (w, h) != tuple(now):
                f.append(f"scale={w}:{h}:flags=lanczos+accurate_rnd+full_chroma_int")
            f.append(f"setsar={sar}")
        if self.gray:
            f.append("hue=s=0" if not (s.rgb or s.alpha) else "format=gbrap,colorchannelmixer=.2126:.7152:.0722:0:.2126:.7152:.0722:0:.2126:.7152:.0722")
        return f

    def keeps_alpha(self):
        return self.anim or (self.vcodec == "vp9" and not self.lossless)

    def graph(self, tail=()):
        """Filter graph for the picture, ending in label [v]."""
        s = self.src
        chain = self.vf() + list(tail)
        src = f"[0:{s.v['index']}]"
        flat = s.alpha and (self.background or not self.keeps_alpha())
        if not flat:
            return src + ",".join(chain or ["null"]) + "[v]"
        bg = self.background or "white"
        if not self.background and s.fmt in ANIM:
            warn(f"{self.fmt} has no transparency, so transparent areas (if any) became white (set background to change)")
        body, end = self.vf(), list(tail)
        return (f"{src}{','.join(body + ['format=rgba'])},split[fg][k];[k]format=rgb24,drawbox=c={bg}:t=fill[bg];"
                f"[bg][fg]overlay=format=gbrp:shortest=1[m];[m]{','.join(end or ['null'])}[v]")

    def pixel_tail(self, pix, matrix="bt709"):
        """To the encoder's pixel format, with the colour matrix written down for RGB sources."""
        if self.src.rgb or self.src.alpha:
            tag = {"bt709": "bt709:color_primaries=bt709:color_trc=bt709",
                   "smpte170m": "smpte170m:color_primaries=smpte170m:color_trc=smpte170m"}[matrix]
            return [f"scale=out_color_matrix={matrix}:out_range=tv:flags=lanczos+accurate_rnd+full_chroma_int",
                    f"format={pix}", f"setparams=range=tv:colorspace={tag}"]
        if self.src.v.get("color_range") == "pc" or self.src.pix.startswith("yuvj"):
            return ["scale=in_range=pc:out_range=tv:flags=lanczos+accurate_rnd+full_chroma_int", f"format={pix}"]
        return [f"format={pix}"]

    def af(self):
        f = self.trim("a")
        x = self.speed
        while x > 2:
            f.append("atempo=2")
            x /= 2
        while x < 0.5:
            f.append("atempo=0.5")
            x /= 0.5
        if x != 1:
            f.append(f"atempo={x}")
        if self.volume:
            f.append(f"volume={self.volume}:precision=double")
            if self.boosts():
                f.append("alimiter=level=0:limit=0.98")
        return f

    def boosts(self):
        v = self.volume
        return (float(v[:-2]) > 0) if v.endswith("dB") else float(v) > 1

    # ------------------------------------------------------------ encoders

    def video_args(self, bits=None):
        """Encoder arguments. `bits` forces an average bitrate (target_size or the bitrate option)."""
        c, q, s = self.vcodec, self.quality, self.src
        bits = bits or self.bitrate
        lose = 100 - q if q else 0
        deep = s.hdr or bool(re.search(r"1[02]le|1[02]be|p010", s.pix))
        pix = "yuv420p"
        if c == "h264":
            a = ["-c:v", "libx264", "-preset", "slow"]
            if self.lossless:
                pix = self.lossless_pix(("yuv420p", "yuv422p", "yuv444p", "yuv420p10le", "yuv422p10le", "yuv444p10le"))
                a += ["-qp", "0"]
            else:
                a += ["-b:v", str(bits)] if bits else ["-crf", f"{16 + lose * 0.24:.1f}"]
            if self.fmt == "avi":
                a += ["-bf", "0"]
            if self.fmt in ("3gp", "3gpp", "3g2"):
                a += ["-profile:v", "main"]
        elif c == "hevc":
            pix = "yuv420p10le" if deep else pix
            if self.lossless:
                pix = self.lossless_pix(("yuv420p", "yuv422p", "yuv444p", "yuv420p10le", "yuv422p10le", "yuv444p10le"))
            a = ["-c:v", "libx265", "-preset", "medium", "-x265-params", "log-level=error" + (":lossless=1" if self.lossless else "")]
            if not self.lossless:
                a += ["-b:v", str(bits)] if bits else ["-crf", f"{18 + lose * 0.24:.1f}"]
            if self.fmt in ("mp4", "mov", "m4v"):
                a += ["-tag:v", "hvc1"]
        elif c == "av1":
            pix = "yuv420p10le"
            a = ["-c:v", "libsvtav1", "-preset", "5"] + (["-b:v", str(bits)] if bits else ["-crf", f"{20 + lose * 0.36:.0f}"])
        elif c == "vp9":
            if self.lossless:
                pix = self.lossless_pix(("yuv420p", "yuv422p", "yuv444p"))
            elif s.alpha and not self.background:
                pix = "yuva420p"
            a = ["-c:v", "libvpx-vp9", "-deadline", "good", "-cpu-used", "2", "-row-mt", "1", "-g", "240"]
            a += ["-lossless", "1"] if self.lossless else (["-b:v", str(bits)] if bits else ["-crf", f"{18 + lose * 0.4:.0f}", "-b:v", "0"])
        elif c == "vp8":
            a = ["-c:v", "libvpx", "-deadline", "good", "-cpu-used", "1", "-qmin", "0"]
            a += ["-b:v", str(bits)] if bits else ["-crf", f"{6 + lose * 0.5:.0f}", "-b:v", "50M"]
        elif c == "ffv1":
            pix = self.lossless_pix(("yuv420p", "yuv422p", "yuv444p", "yuv420p10le", "yuv422p10le", "yuv444p10le", "bgr0"))
            a = ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slicecrc", "1"]
        elif c == "prores":
            pix = "yuv422p10le"
            a = ["-c:v", "prores_ks", "-profile:v", "3", "-vendor", "apl0"]
        elif c == "theora":
            a = ["-c:v", "libtheora"] + (["-b:v", str(bits)] if bits else ["-q:v", f"{max(10 - lose * 0.1, 0):.1f}"])
        elif c == "dv":
            pix = "yuv420p" if self.out_fps() == 25 else "yuv411p"
            a = ["-c:v", "dvvideo"]
        elif c == "mpeg2" and self.fmt == "mxf":
            pix = "yuv422p"
            a = ["-c:v", "mpeg2video", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M", "-bufsize", "17825792",
                 "-g", "1", "-qmin", "1", "-qmax", "12", "-dc", "10", "-intra_vlc", "1", "-non_linear_quant", "1"]
        else:
            enc = {"mpeg2": "mpeg2video", "mpeg4": "mpeg4", "mjpeg": "mjpeg"}[c]
            pix = "yuvj420p" if c == "mjpeg" else pix
            a = ["-c:v", enc] + (["-b:v", str(bits)] if bits else ["-q:v", f"{2 + lose * 0.29:.1f}", "-qmin", "1"])
            if c != "mjpeg":
                a += ["-g", "15", "-bf", "2", "-mbd", "rd", "-trellis", "2"]
            if c == "mpeg2" and self.fmt in ("mpg", "mpeg", "vob", "mod"):
                a += ["-maxrate", str(max(int(bits or 0) * 2, 40_000_000)), "-bufsize", "9781248"]
        return a, pix

    def lossless_pix(self, allowed):
        p = self.src.pix.replace("yuvj", "yuv")
        if p in allowed:
            return p
        if self.src.rgb or self.src.alpha:
            warn("RGB pixels were stored as 4:4:4 YUV, which can differ by one rounding step")
        return next((a for a in allowed if a == "yuv444p"), allowed[0])

    def bits_deep(self):
        """Bit depth worth keeping for lossless audio: (bits, is_float)."""
        a = self.src.a
        name, sf = a.get("codec_name", ""), a.get("sample_fmt", "")
        raw = int(a.get("bits_per_raw_sample") or a.get("bits_per_sample") or 0)
        if name.startswith("pcm_f"):
            return 32, True
        lossless = name.startswith("pcm") or name in ("flac", "alac", "wmalossless", "truehd", "ape")
        if lossless and (raw > 16 or (not raw and sf.startswith("s32"))):
            return 24 if raw <= 24 else 32, False
        return 16, False

    def out_channels(self):
        return self.channels or int(self.src.a.get("channels") or 2)

    def audio_args(self, bits=None):
        c, a = self.acodec, self.src.a
        ch, sr = self.out_channels(), self.srate or int(a["sample_rate"])
        q = self.quality / 100 if self.quality else 1
        bits = bits or self.abitrate
        deep, isfloat = self.bits_deep()
        ar = []

        def per(full, cap_ch=None, low=16000):
            n = min(ch, cap_ch) if cap_ch else ch
            return str(int(bits or max(full * n * q, low * n)))

        if c == "aac":
            o = ["-c:a", "aac", "-b:a", str(min(int(per(160000)), 6 * sr * ch))]
        elif c == "mp3":
            if sr > 48000 or sr not in (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000):
                sr = 44100 if sr % 11025 == 0 else 48000
            if self.fmt == "flv" and sr not in (11025, 22050, 44100):
                sr = 44100
            top = 320000 if sr >= 32000 else 160000 if sr >= 16000 else 64000
            o = ["-c:a", "libmp3lame", "-b:a", str(min(int(bits or max(320000 * q, 32000)), top)), "-compression_level", "0"]
            ch = min(ch, 2)
        elif c == "mp2":
            sr = sr if sr in (32000, 44100, 48000) else 48000
            o, ch = ["-c:a", "libtwolame", "-b:a", str(self.step_rate(bits or 384000 * q, ch))], min(ch, 2)
        elif c == "ac3":
            sr = sr if sr in (32000, 44100, 48000) else 48000
            ch = min(ch, 6)
            std = [k * 1000 for k in (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640)]
            want = bits or 640000 * q
            o = ["-c:a", "ac3", "-b:a", str(max([k for k in std if k <= want] or std[:1]))]
            if self.fmt in ("vob", "mod"):
                o[-1] = str(min(int(o[-1]), 448000))
        elif c == "opus":
            sr = 48000
            o = ["-c:a", "libopus", "-b:a", str(min(int(per(128000 if ch <= 2 else 96000)), 256000 * ch)), "-vbr", "on"]
            if ch > 2:
                o += ["-mapping_family", "1"]
        elif c == "vorbis":
            o = ["-c:a", "libvorbis"] + (["-b:a", str(bits)] if bits else ["-q:a", f"{max(9 * q, 0):.1f}"])
        elif c == "amr":
            sr, ch = 8000, 1
            o = ["-c:a", "libopencore_amrnb", "-b:a", "12.2k"]
            warn("AMR is a phone-speech format: sound becomes 8 kHz mono")
        elif c == "flac":
            o = ["-c:a", "flac", "-compression_level", "12", "-sample_fmt", "s16" if deep == 16 else "s32"]
            if deep == 32 or isfloat:
                o += ["-bits_per_raw_sample", "24"]
        elif c == "alac":
            o = ["-c:a", "alac", "-sample_fmt", "s16p" if deep == 16 else "s32p"]
        elif c == "pcm":
            be = "be" if self.fmt in ("aiff", "aif", "au") else "le"
            if self.fmt in ("voc", "aifc", "dv", "avi"):
                kind = "s16"
            elif isfloat and self.fmt in ("wav", "mov", "mkv", "caf"):
                kind = "f32"
            else:
                kind = "s16" if deep == 16 else "s24" if deep == 24 or self.fmt == "mxf" else "s32"
            if self.fmt in ("dv", "mxf"):
                sr = 48000
            if self.fmt == "dv":
                ch = 2
            if self.fmt == "voc":
                ch = min(ch, 2)
            o = ["-c:a", f"pcm_{kind}{be}"]
        ar += ["-ar", str(sr), "-ac", str(ch)]
        f = self.af()
        wide = a.get("sample_fmt", "").startswith(("flt", "dbl", "s32")) or f
        soft = "aresample=resampler=soxr:precision=28"
        if (c == "pcm" and "s16" in o[1]) or (c in ("flac", "alac") and deep == 16):
            soft += ":dither_method=triangular" if wide else ""
        if sr != int(a["sample_rate"]) or "dither" in soft:
            f.append(soft)
        return o + ar, f

    @staticmethod
    def step_rate(want, ch):
        std = [k * 1000 for k in (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384)]
        ok = [k for k in std if k <= want and (ch == 1 and k <= 192 or ch > 1 and k >= 64)]
        return max(ok or [64000])


# ---------------------------------------------------------------- running

def ff(args, cwd=None):
    core.run([ffmpeg(), "-hide_banner", "-nostdin", "-y", "-v", "error", *args], cwd=cwd, timeout=LONG)


def encode(p, out, vbits=None, abits=None, passes=1, work=None):
    """One full FFmpeg encode or remux into `out`."""
    s, fmt = p.src, p.fmt
    base = p.input()
    a, tail, graph = [], [], []
    if p.has_v:
        if p.vcopy:
            a += ["-map", f"0:{s.v['index']}", "-c:v", "copy"]
            if fmt in ("mp4", "m4v") and s.v["codec_name"] in ("vp9", "av1"):
                warn(f"the {s.v['codec_name'].upper()} video was kept unchanged, without quality loss; if a player cannot show it, use video_codec=h264")
            if s.v["codec_name"] == "hevc" and fmt in ("mp4", "mov", "m4v"):
                a += ["-tag:v", "hvc1"]
        else:
            va, pix = p.video_args(vbits)
            tail = p.pixel_tail(pix, "smpte170m" if p.vcodec in ("dv", "mpeg2", "theora") else "bt709")
            graph.append(p.graph(tail))
            a += ["-map", "[v]", *va]
            if p.vcodec == "dv":
                a += ["-aspect", "16:9" if "16/9" in graph[0] else "4:3"]
    else:
        a += ["-vn"]
    if p.has_a:
        many = fmt in ("mkv", "mp4", "mov", "m4v") and len(s.audio) > 1 and p.acopy and all(
            x.get("codec_name") in COPY[fmt][1].split() for x in s.audio)
        tracks = s.audio if many else [s.a]
        if len(s.audio) > len(tracks):
            warn(f"only one of the {len(s.audio)} audio tracks was kept")
        for t in tracks:
            a += ["-map", f"0:{t['index']}"]
        if p.acopy:
            a += ["-c:a", "copy"]
        else:
            aa, af = p.audio_args(abits)
            a += aa + (["-af", ",".join(af)] if af else [])
    if s.subs and p.has_v:
        text = [x for x in s.subs if x.get("codec_name") in ("subrip", "ass", "ssa", "mov_text", "webvtt", "text")]
        keep = [] if p.touch_all else s.subs if fmt == "mkv" else text if fmt in ("mp4", "mov", "m4v") else []
        for x in keep:
            a += ["-map", f"0:{x['index']}"]
        if keep:
            a += ["-c:s", "mov_text" if fmt != "mkv" else "copy"]
            if fmt == "mkv":
                for i, x in enumerate(keep):
                    if x.get("codec_name") == "mov_text":
                        a += [f"-c:s:{i}", "subrip"]
        if len(keep) < len(s.subs):
            warn("some subtitle tracks could not be kept")
    if s.cover and fmt in COVER and not (p.fmt not in NO_TAGS and p.strip):
        a += ["-map", f"0:{s.cover['index']}", "-c:v", "copy", "-disposition:v", "attached_pic"]
        a = [x for x in a if x != "-vn"]
    a += p.meta
    if (p.filter_trim or p.speed != 1) and "-map_chapters" not in a:
        a += ["-map_chapters", "-1"]
    if fmt in ("mp4", "mov", "m4v", "m4a", "m4b"):
        a += ["-movflags", "+faststart"]
    if fmt == "m2ts":
        a += ["-mpegts_m2ts_mode", "1"]
    if fmt in ("aiff", "aif"):
        a += ["-write_id3v2", "1"]
    if fmt in ("mpg", "mpeg", "vob", "mod"):
        a += ["-packetsize", "2048"]
    if fmt == "avi":  # otherwise the mp3 start delay leaves a hole after the first frame
        a += ["-avoid_negative_ts", "disabled"]
        if p.has_v and not p.vcopy:
            a += ["-fps_mode", "cfr"]
    if graph:
        a = ["-filter_complex", ";".join(graph), *a]
    end = ["-f", MUXER[fmt], f"file:{out}"]
    if passes == 2:
        log = str(work / "pass")
        one = ["-filter_complex", ";".join(graph), "-map", "[v]", *p.video_args(vbits)[0]]
        two = list(a)
        if p.vcodec == "hevc":
            one = [x + ":pass=1" if x.startswith("log-level") else x for x in one]
            two = [x + ":pass=2" if x.startswith("log-level") else x for x in two]
            ff([*base, *one, "-an", "-f", "null", "-"], cwd=work)
            ff([*base, *two, *end], cwd=work)
        else:
            ff([*base, *one, "-pass", "1", "-passlogfile", log, "-an", "-f", "null", "-"], cwd=work)
            ff([*base, *two, "-pass", "2", "-passlogfile", log, *end], cwd=work)
    else:
        ff([*base, *a, *end], cwd=work)


def to_size(p, out, work, run_once):
    """Encode, measure, and lower the bitrate until the file fits the requested size."""
    goal = p.target
    repeats = p.loop if p.has_v and p.loop else 1
    total = goal * 8 * 0.98 / (p.out_dur * repeats)
    abits = 0
    if p.has_a:
        abits = total * 0.97 if not p.has_v else min(max(total * 0.12, 24000), 192000)
    vbits = total - abits if p.has_v else 0
    if p.has_v and vbits < 20000 or p.has_a and not p.has_v and abits < 6000:
        raise ConversionError(f"target_size is too small for {p.out_dur:.0f} seconds; trim it or allow a larger file")
    for _ in range(5):
        run_once(int(vbits) or None, int(abits) or None)
        got = out.stat().st_size * repeats
        if got <= goal:
            break
        k = goal / got * 0.97
        vbits, abits = vbits * k, abits * (k if not p.has_v else 1)
    else:
        raise ConversionError(f"could not get below target_size (reached {got / 1e6:.2f} MB)")
    if p.has_v and vbits / max(p.size()[0] * p.size()[1], 1) < 0.35:
        warn("the size limit is tight for this picture size; a smaller width would look better")


def make_gif(p, out, work):
    colors = max(4, round(256 * (p.quality or 100) / 100))
    if p.quality and p.quality < 100:
        warn(f"gif quality was lowered by using {colors} colours")
    # one palette per frame gives the most accurate colours
    chain = (f"split[a][b];[a]palettegen=max_colors={colors}:stats_mode=single[pal];"
             "[b][pal]paletteuse=new=1:dither=sierra2_4a:diff_mode=rectangle")
    loop = -1 if p.loop == 1 else (p.loop or 1) - 1
    ff([*p.input(), "-filter_complex", p.graph([chain]), "-map", "[v]", "-an", "-loop", str(loop), "-f", "gif", f"file:{out}"])


def make_webp(p, out, work):
    q = p.quality or 95
    a = ["-lossless", "1", "-quality", "90"] if p.lossless else ["-lossless", "0", "-quality", f"{q:.0f}"]
    pix = "bgra" if p.lossless or p.src.alpha else "yuv420p"
    tail = ["format=bgra"] if pix == "bgra" else p.pixel_tail(pix)
    ff([*p.input(), "-filter_complex", p.graph(tail), "-map", "[v]", "-an", "-c:v", "libwebp_anim", *a,
        "-compression_level", "5", "-loop", str(p.loop or 0), "-f", "webp", f"file:{out}"])


def shrink_anim(p, out, work, make):
    """gif/webp have no bitrate control: lower quality first (webp), then the picture size."""
    goal = p.target
    make(p, out, work)
    first = (p.width, p.height, p.scale)
    for _ in range(10):
        got = out.stat().st_size
        if got <= goal:
            break
        if p.fmt == "webp" and (p.quality or 95) > 45:
            p.quality = max(40, (p.quality or 95) * max(0.5, min(goal / got, 0.85)))
        else:
            w, h, _s = p.size()
            k = min(math.sqrt(goal / got) * 0.95, 0.95)
            p.scale = None
            p.width, p.height = max(round(w * k), 16), max(round(h * k), 16)
        make(p, out, work)
    if out.stat().st_size > goal:
        raise ConversionError("could not get below target_size; trim it or lower the fps")
    if (p.width, p.height, p.scale) != first:
        warn("the picture was scaled down to {}x{} to meet target_size".format(*p.size()[:2]))


def make_wm(p, out, work, vbits=None, abits=None):
    """wmv/wma through Windows Media Foundation. FFmpeg decodes, filters and feeds raw data."""
    import wmf
    base = [ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", *p.input()]
    raw = work / "mf.asf"
    video = audio = None
    if p.has_v:
        w, h, sar = p.size()
        fps = p.out_fps()
        tail = p.pixel_tail("nv12") + ["pad=ceil(iw/2)*2:ceil(ih/2)*2"]
        q = p.quality or 100
        video = dict(cmd=[*base, "-filter_complex", p.graph(tail), "-map", "[v]", "-an", "-fps_mode", "passthrough",
                          "-f", "rawvideo", "-"],
                     w=w, h=h, num=fps.numerator, den=fps.denominator, sar=(sar.numerator, sar.denominator))
        if vbits or p.bitrate:
            video["bitrate"] = vbits or p.bitrate
        else:
            video["quality"] = max(1, round(98 * q / 100))
    if p.has_a:
        sr0 = p.srate or int(p.src.a["sample_rate"])
        ch = 6 if p.out_channels() >= 6 else 2
        if p.out_channels() not in (2, 6) and p.channels:
            raise ConversionError("Windows Media audio at this quality is 2 or 6 channels")
        sr = sr0 if sr0 in (44100, 48000, 88200, 96000) else 44100 if sr0 % 11025 == 0 else 48000
        if p.srate and sr != p.srate:
            raise ConversionError("Windows Media audio supports 44100, 48000, 88200 or 96000 Hz")
        ll = p.acodec == "wmalossless"
        bits = 24 if not ll or p.bits_deep()[0] > 16 or sr > 48000 else 16
        want = abits or p.abitrate
        if want and want < 256000 and ch == 2 and sr <= 48000:
            bits = 16
        if p.quality and not p.has_v:
            want = int(440000 * p.quality / 100)
            bits = 16 if want < 256000 and sr <= 48000 and ch == 2 else 24
        dith = ":dither_method=triangular" if bits == 16 and not (ll and not p.af()) else ""
        af = p.af() + [f"aresample=resampler=soxr:precision=28{dith}"]
        audio = dict(cmd=[*base, "-map", f"0:{p.src.a['index']}", "-vn", "-af", ",".join(af), "-ar", str(sr), "-ac", str(ch),
                          "-c:a", f"pcm_s{bits}le", "-f", f"s{bits}le", "-"],
                     rate=sr, channels=ch, bits=bits, bitrate=want, lossless=ll)
    wmf.encode(raw, video, audio)
    # Media Foundation writes no tags, so FFmpeg adds the source's without touching the streams
    ff(["-i", f"file:{raw}", *guard(p.src.path, p.src.demux), "-i", f"file:{p.src.path}", "-map", "0", "-c", "copy",
        *(["-map_metadata", "1"] if not p.strip else []), *p.meta, "-map_chapters", "-1", "-f", "asf", f"file:{out}"])
    raw.unlink()


def verify(p, out):
    """Catch damaged sources: FFmpeg can stop early and still report success."""
    r = core.run([core.tool("ffmpeg/bin/ffprobe.exe"), "-v", "error", "-show_streams", "-show_format", "-of", "json",
                  "-i", f"file:{out}"], timeout=300, ok=range(-1 << 31, 1 << 32))  # a file without frames may not even parse
    d = json.loads(r.stdout or "{}")
    kinds = [s["codec_type"] for s in d.get("streams", [])]
    if p.has_v and "video" not in kinds or p.has_a and "audio" not in kinds:
        raise ConversionError("nothing could be decoded from the input" + (" (AVS+ and broadcast profiles of cavs are not supported)" if p.src.fmt == "cavs" else "") + ", or the chosen part is empty")
    got = float(d.get("format", {}).get("duration") or 0)
    if got and p.out_dur > 1 and got < p.out_dur * 0.9 - 0.5:
        warn(f"the result is {got:.1f}s long but {p.out_dur:.1f}s was expected; the input may be damaged or cut short")


def av(src, out, work):
    fmt, a_in = core.detect_format(out), core.detect_format(src)
    if fmt == a_in and not core._opts[-1]:
        shutil.copyfile(src, out)
        return
    if fmt in COPY_ONLY:
        raise ConversionError(f"{fmt} can only be copied unchanged: no encoder for it is available, so options cannot be applied")
    zoom = 1.0
    if a_in == "swf":
        src, zoom = render_swf(src, work)
    s = Source(src, a_in if a_in != "swf" else "mkv")
    s.zoom = zoom
    p = Plan(s, fmt)
    if fmt == "gif" or fmt == "webp":
        make = make_gif if fmt == "gif" else make_webp
        shrink_anim(p, out, work, make) if p.target else make(p, out, work)
        return verify_anim(p, out)
    windows = (p.vcodec == "vc1") or p.acodec in ("wmapro", "wmalossless")
    if windows:
        if p.vcopy or (p.has_v and p.acopy):  # the sink writer cannot mix copied and new streams
            p.vcopy, p.acopy = None, None
            p.vcodec = "vc1" if p.has_v else None
            p.acodec = "wmapro" if p.has_a else None
        once = lambda v, a: make_wm(p, out, work, v, a)
    else:
        two = p.has_v and not p.vcopy and p.vcodec in ("h264", "hevc", "vp9", "vp8", "mpeg2", "mpeg4", "theora")
        once = lambda v, a: encode(p, out, v, a, 2 if two and v else 1, work)
    if p.target:
        to_size(p, out, work, once)
    else:
        try:
            once(p.bitrate if p.has_v and not p.vcopy else None, None)
        except ConversionError:
            if p.asked_copy or not (p.vcopy or p.acopy):
                raise
            # some streams cannot be moved as they are even though the codec fits
            p.vcopy = p.acopy = None
            p.vcodec, p.acodec = (ENC.get(fmt, ("h264", "aac"))[0] if p.has_v else None), (ENC.get(fmt, ("", "aac"))[1] if p.has_a else None)
            once(None, None)
    verify(p, out)
    if p.has_v and p.loop and p.loop > 1:
        one = work / f"once.{fmt}"
        out.replace(one)
        ff(["-stream_loop", str(p.loop - 1), "-i", f"file:{one}", "-map", "0", "-c", "copy", "-f", MUXER[fmt], f"file:{out}"])


def verify_anim(p, out):
    if not out.is_file() or out.stat().st_size < 30:
        raise ConversionError("no frames were written")


# ---------------------------------------------------------------- flash

def render_swf(src, work):
    """Record the Flash movie into a lossless master. Returns (path, zoom used for the scale option)."""
    from handlers import _flash
    w, h, fps, timeline = _flash.header(src)
    end, dur = opt("end"), opt("duration")
    until = seconds(end, "end") if end else seconds(opt("start", 0), "start") + seconds(dur, "duration") if dur else None
    if until:
        until += 1 / float(fps)
    elif timeline <= 1:
        until = 10
        warn("this Flash file is driven by script or nested clips and states no length, so 10 seconds were recorded (set duration to change)")
    if (until or timeline / fps) > 3600:
        raise ConversionError("the Flash recording would be longer than an hour; set a duration")
    # vectors: draw at the final size instead of enlarging pixels later
    zoom = 1.0
    if opt("scale"):
        zoom = number(opt("scale"), "scale", 0.1, 2000) / 100
    elif opt("width"):
        zoom = number(opt("width"), "width", 2, 16384) / w
    elif opt("height"):
        zoom = number(opt("height"), "height", 2, 16384) / h
    zoom = 1.0 if opt("crop") else min(max(zoom, 1.0), max(1.0, 4096 / max(w, h)))
    master, moved = _flash.record(src, work, until, zoom)
    if not moved and (timeline > 1 or until):
        again, moved = _flash.record(src, work, until, zoom, click=True)
        if moved:
            master = again
            warn("the Flash movie waits at the start, so one click in the middle was simulated")
        else:
            warn("the picture never changes; the Flash file may be a still or need interaction, which cannot be recorded")
    return master, zoom if opt("scale") else 1.0


# ---------------------------------------------------------------- routes

_SWF = ("Flash is rendered by Ruffle: interactive content is not played, H.264 video inside the swf is not shown, "
        "and rare ActionScript 3 features can look wrong")
_DSS = "FFmpeg reads only standard-play DSS; DS2 and some long-play recordings are refused"
_CAVS = "FFmpeg 9.1 decodes the basic AVS1 (Jizhun) profile only; AVS+ and broadcast-profile files are refused"
_DVR = "only Microsoft DVR-MS and Dahua-type .dvr files are readable; other recorders need the maker's own exporter"


def _routes():
    r = {}
    for i in VIDEO_IN:
        for o in dict.fromkeys(VIDEO_OUT + AUDIO_OUT + [i]):
            note = "" if o == i else _SWF if i == "swf" else _DVR if i == "dvr" else _CAVS if i == "cavs" else ""
            name = "copy" if o == i and i in COPY_ONLY else "ruffle + chromium + ffmpeg" if i == "swf" else "ffmpeg"
            if o in ("wmv", "wma") and o != i:
                name += " + windows media foundation"
            r[i, o] = Route(av, name, note)
    for i in ANIM:
        for o in VIDEO_OUT:
            if o not in ANIM:
                r[i, o] = Route(av, "ffmpeg" + (" + windows media foundation" if o == "wmv" else ""))
    for i in AUDIO_IN:
        for o in dict.fromkeys(AUDIO_OUT + [i]):
            r[i, o] = Route(av, "copy" if o == i and i in COPY_ONLY else "ffmpeg" + (" + windows media foundation" if o == "wma" != i else ""),
                            _DSS if i == "dss" and o != i else "")
    return r


ROUTES = _routes()

"""Shared engine for convert.py.

Each handlers/<domain>.py defines ROUTES: {(in_fmt, out_fmt): Route or function}.
A handler is fn(src: Path, out: Path, work: Path). It writes `out`, or returns a
list of Paths when one input gives several files (pages, slides, sheets).
"""
import atexit
import contextlib
import functools
import gc
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import fetch


class ConversionError(Exception):
    pass


@dataclass
class Route:
    fn: Callable
    tool: str
    note: str = ""  # quality warning shown to the user, empty when full quality


# spellings that mean exactly the same format
ALIASES = {
    "jpeg": "jpg", "jpe": "jpg", "jfif": "jpg", "tif": "tiff", "htm": "html",
    "tbz": "tar.bz2", "tbz2": "tar.bz2", "tar.bz": "tar.bz2", "tgz": "tar.gz",
    "taz": "tar.z", "tz": "tar.z", "txz": "tar.xz", "tzo": "tar.lzo",
    "bz": "bz2", "markdown": "md", "aif": "aiff",
}

# option name -> what it means; the skill turns plain language into these
OPTIONS = {
    "quality": "1-100, higher is better (50% lossy = 50)",
    "lossless": "true for lossless compression where the format has it",
    "level": "0-9 archive or PNG compression effort",
    "target_size": "aim for this output size, e.g. 8MB",
    "start": "trim start, seconds or HH:MM:SS.ms", "end": "trim end, same format",
    "duration": "length to keep, instead of end",
    "speed": "playback speed factor, e.g. 1.5", "volume": "volume factor or dB, e.g. 0.5 or -6dB",
    "fps": "frame rate", "loop": "animation loops, 0 = forever",
    "bitrate": "video bitrate, e.g. 4M", "audio_bitrate": "e.g. 192k",
    "sample_rate": "Hz, e.g. 44100", "channels": "1 mono, 2 stereo",
    "mute": "true to drop the audio", "video_codec": "e.g. h264, hevc, av1, copy",
    "audio_codec": "e.g. aac, opus, copy",
    "width": "pixels", "height": "pixels", "scale": "percent of original size",
    "crop": "WxH+X+Y", "rotate": "degrees clockwise", "grayscale": "true",
    "background": "colour behind transparent areas", "strip_metadata": "true",
    "dpi": "resolution for rendering pages or vectors",
    "pages": "page or slide range, e.g. 1-3,7", "sheet": "sheet name or number",
    "page_size": "e.g. A4, Letter", "landscape": "true", "margin": "e.g. 1cm",
    "password": "password to open the input", "output_password": "password to put on the output",
    "title": "document title metadata", "author": "document author metadata",
    "toc": "true to add a table of contents",
}

_opts = [{}]
_used = set()


def opt(name, default=None):
    """Value of a user option (always a string) or default. Reading it marks it as applied."""
    if name not in OPTIONS:
        raise KeyError(f"undeclared option {name}")
    if name in _opts[-1]:
        _used.add(name)
        return _opts[-1][name]
    return default


def flag(name):
    return str(opt(name, "false")).lower() in ("true", "1", "yes", "on")


_routes = None
_warnings = []


def warn(msg):
    if msg and msg not in _warnings:
        _warnings.append(msg)


def tool(rel):
    """Absolute path of a file in the tool cache. The tool is downloaded on first use."""
    try:
        return str(fetch.path_of(rel))
    except fetch.FetchError as e:
        raise ConversionError(str(e))


def kill_tree(p):
    """Stop a process we started together with its children."""
    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    p.kill()
    p.wait()


def run(cmd, cwd=None, timeout=1800, env=None, ok=(0,), input=None):
    """Run a command without a shell. Raises ConversionError with its last output."""
    cmd = [str(c) for c in cmd]
    try:
        p = subprocess.Popen(
            cmd, cwd=cwd, env={**os.environ, **(env or {})},
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError) as e:
        raise ConversionError(f"cannot start {cmd[0]}: {e}")
    try:
        r = subprocess.CompletedProcess(cmd, None, *p.communicate(input, timeout))
        r.returncode = p.returncode
    except BaseException as e:
        kill_tree(p)
        if isinstance(e, subprocess.TimeoutExpired):
            raise ConversionError(f"{Path(cmd[0]).name} timed out after {timeout}s")
        raise
    if r.returncode not in ok:
        tail = (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-1500:]
        raise ConversionError(f"{Path(cmd[0]).name} failed ({r.returncode}): {tail}")
    return r


def routes():
    """The whole catalog, from catalog.json. Handler code loads only when a route runs."""
    global _routes
    if _routes is None:
        cat = json.loads((Path(__file__).resolve().parent / "catalog.json").read_text("utf-8"))
        _routes = {}
        for i, outs in cat["routes"].items():
            for o, (module, tool_name, note) in outs.items():
                _routes[i, o] = Route(functools.partial(_call, module, i, o), tool_name, cat["notes"][note])
    return _routes


def _call(module, i, o, *args):
    r = importlib.import_module(f"handlers.{module}").ROUTES[i, o]
    return (r.fn if isinstance(r, Route) else r)(*args)


def route_key(a, b):
    """The (input, output) pair in the table that serves a -> b: exact names first, then aliases. Or None."""
    rs = routes()
    for x in (a, ALIASES.get(a, a)):
        for y in (b, ALIASES.get(b, b)):
            if (x, y) in rs:
                return x, y
    return None


def find_route(a, b):
    key = route_key(a, b)
    return routes()[key] if key else None


def detect_format(path):
    name = Path(path).name.lower()
    parts = name.split(".")
    if len(parts) > 2 and parts[-2] == "tar":
        return "tar." + parts[-1]
    return parts[-1] if len(parts) > 1 else ""


def step(src, fmt, work, opts=None):
    """Convert src to fmt inside work, for chained handlers. Returns a list of Paths.

    User options are NOT passed on unless given in opts, so nothing is applied twice.
    Read them with opt() in the calling handler and pass the ones this step should apply.
    """
    src = Path(src)
    a = detect_format(src)
    key = route_key(a, fmt)
    if key is None:
        raise ConversionError(f"no route {a} -> {fmt}")
    r, fmt = routes()[key], key[1]  # handlers choose their encoder by extension, so give them the main spelling
    sub = Path(tempfile.mkdtemp(prefix="step_", dir=work))
    out = sub / f"out.{fmt}"
    warn(r.note)
    _opts.append(dict(opts or {}))
    try:
        made = r.fn(src, out, sub) or [out]
    finally:
        _opts.pop()
    made = [Path(p) for p in made]
    for p in made:
        if not p.is_file() or p.stat().st_size == 0:
            raise ConversionError(f"{r.tool} produced no output for {a} -> {fmt}")
    return made


def stem_of(path):
    path = Path(path)
    fmt = detect_format(path)
    return path.name[: -len(fmt) - 1] if fmt else path.name


def remove_folder(path):
    """Delete a work folder. Helper programs can hold files for a moment after they end."""
    for wait in (0, 0.2, 0.5, 1, 2, 4, 8):
        time.sleep(wait)
        gc.collect()  # closes files that finished handlers still refer to
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return


@contextlib.contextmanager
def work_folder():
    w = tempfile.mkdtemp(prefix="convert_")
    atexit.register(remove_folder, w)  # copies of the user's files must not stay behind
    # LibreOffice leaves folders in TEMP, and Inkscape and GIMP write recent files and folders to the user's profile
    junk = os.path.join(w, "temp")
    os.mkdir(junk)
    os.environ.update(TEMP=junk, TMP=junk, XDG_DATA_HOME=junk)
    try:
        yield w
    finally:
        shutil.rmtree(w, ignore_errors=True)


def file_numbers(pages, count):
    """Numbers for the files of a result: the real page numbers when the pages option tells them, else 1, 2, 3..."""
    got = []
    for a, dash, b in re.findall(r"(\d+)(-?)(\d*)", (pages or "").replace(" ", "")):
        last = int(b) if b else int(a) + count - len(got) - 1 if dash else int(a)
        got += range(int(a), min(last, int(a) + count) + 1)
    return got if len(got) == count and got == sorted(set(got)) else list(range(1, count + 1))


def convert(src, fmt, out_dir=None, force=False, opts=None):
    """Returns (output path or folder, route, warnings, number of files)."""
    src = Path(src).resolve()
    fmt = fmt.lower().lstrip(".")
    if not src.is_file():
        raise ConversionError(f"input file not found: {src}")
    if not src.stat().st_size:
        raise ConversionError(f"the input file is empty: {src}")
    a = detect_format(src)
    r = find_route(a, fmt)
    if r is None:
        outs = sorted(o for i, o in routes() if i in (a, ALIASES.get(a, a)))
        raise ConversionError(
            f"no route {a or '(no extension)'} -> {fmt}. "
            + (f"{a} converts to: {', '.join(dict.fromkeys(outs))}" if outs
               else f"{a} is not a supported input" if a else "Add the right extension to the file name first"))
    out_dir = Path(out_dir).resolve() if out_dir else src.parent
    dest = out_dir / f"{stem_of(src)}.{fmt}"
    if dest == src:
        dest = out_dir / f"{stem_of(src)}.converted.{fmt}"
    opts = dict(opts or {})
    bad = [k for k in opts if k not in OPTIONS]
    if bad:
        raise ConversionError(f"unknown option: {', '.join(bad)}. Known: {', '.join(OPTIONS)}")
    _warnings.clear()
    _used.clear()
    with work_folder() as w:
        made = step(src, fmt, Path(w), opts)
        unused = [k for k in opts if k not in _used]
        if unused:
            raise ConversionError(f"{a} -> {fmt} cannot apply: {', '.join(unused)}. Nothing was written.")
        if len(made) > 1:
            dest = out_dir / f"{stem_of(src)}_{fmt}"
        if dest.exists() and not force:
            raise ConversionError(f"output already exists: {dest} (use --force to replace it)")
        if dest.exists() and dest.is_dir() != (len(made) > 1):
            raise ConversionError(f"cannot replace {dest}: it is a {'folder' if dest.is_dir() else 'file'}. Rename it or use --out-dir")
        out_dir.mkdir(parents=True, exist_ok=True)
        if len(made) == 1:
            tmp = dest.with_name(f"{dest.name}.{os.getpid()}.part")
            try:
                shutil.move(str(made[0]), tmp)
                os.replace(tmp, dest)
            except PermissionError:
                raise ConversionError(f"cannot write {dest}: it is open in another program or the folder is read-only")
            finally:
                tmp.unlink(missing_ok=True)
        else:
            dest.mkdir(exist_ok=True)
            # pages of an earlier, longer result would mix with the new ones
            old = re.compile(re.escape(stem_of(src)) + r"-\d+\." + re.escape(fmt), re.I)
            for p in list(dest.iterdir()):
                if p.is_file() and old.fullmatch(p.name):
                    p.unlink()
            numbers = file_numbers(opts.get("pages"), len(made))
            width = len(str(numbers[-1]))
            for i, p in zip(numbers, made):
                shutil.move(str(p), dest / f"{stem_of(src)}-{i:0{width}d}.{fmt}")
    return dest, r, list(_warnings), len(made)

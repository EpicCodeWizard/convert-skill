"""Archives: read any archive into a list of entries, then write 7z, zip, tar.* or rar.

A tar layer is never unpacked to disk, so modes, links and odd names survive.
Other formats are streamed out of 7-Zip in listing order, which also rules out
path traversal: no name from an archive is used as a path unless cleaned first.
"""
import bz2
import io
import lzma
import os
import re
import shutil
import stat
import struct
import subprocess
import tarfile
import time
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import core
from core import ConversionError, Route

SEVEN = "7zip/7z.exe"
STREAMS = {"gzip", "bzip2", "xz", "lzma", "lzma86", "Z", "zstd"}
DISKS = {"Dmg", "GPT", "MBR", "APM", "VHD", "VHDX", "VMDK", "VDI", "QCOW"}
TAR_NAMES = {"tar", "tbz", "tbz2", "tgz", "tz", "tzo", "taz", "txz"}
CHUNK = 1 << 20
SKIP = ["-x![BOOT]", "-x![SYS]"]  # boot code and file system journals, not user files


@dataclass
class Entry:
    name: str
    kind: str  # file, dir, link
    size: int = 0
    open: Callable = lambda: io.BytesIO()
    mode: int | None = None  # permission bits, None when the source has none
    mtime: float | None = None
    link: str = ""
    owner: tuple = (0, 0, "", "")


@dataclass
class Archive:
    entries: list
    tar: Path | None = None  # the plain tar layer, when it can be passed on exactly as it is
    skipped: int = 0  # device and pipe entries, which only a tar can hold


class Slice(io.RawIOBase):
    """Read-only window of a file."""

    def __init__(self, path, start, size):
        self.f, self.start, self.size, self.pos = open(path, "rb"), start, size, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        self.pos = max(0, off + (0, self.pos, self.size)[whence])
        return self.pos

    def readinto(self, b):
        n = max(0, min(len(b), self.size - self.pos))
        self.f.seek(self.start + self.pos)
        data = self.f.read(n)
        b[:len(data)] = data
        self.pos += len(data)
        return len(data)

    def close(self):
        self.f.close()
        super().close()


def slicer(path, start, size):
    return lambda: io.BufferedReader(Slice(path, start, size), CHUNK)


def tmp(work, name):
    """A fresh file path inside work."""
    i = 0
    while (p := work / f"{i}_{name}").exists():
        i += 1
    return p


# ---------------------------------------------------------------- names

def clean(name):
    """Relative path with / separators and no way out of the target folder."""
    name = re.sub(r"^[A-Za-z]:(?=[\\/])", "", name).replace("\\", "/")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        core.warn(f"unsafe path in the archive was made relative: {name[:120]}")
        parts = [p for p in parts if p != ".."]
    # 7-Zip shows characters Windows forbids as private-use code points
    return "/".join(parts).replace("\uf05c", "_")


RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(\.|$)", re.I)


def windows_name(name, taken):
    """name as a path Windows can store, unique in taken (lower-case set)."""
    out = []
    for p in name.split("/"):
        p = re.sub(r'[<>:"|?*\x00-\x1f\ud800-\udfff]', "_", p)
        p = re.sub(r"[. ]+$", lambda m: "_" * len(m[0]), p)
        out.append("_" + p if RESERVED.match(p) else p)
    base = cand = "/".join(out)
    stem, dot, ext = base.rpartition(".") if "." in out[-1][1:] else (base, "", "")
    i = 2
    while cand.lower() in taken:
        cand = f"{stem}~{i}{dot}{ext}"
        i += 1
    taken.add(cand.lower())
    return cand


# ---------------------------------------------------------------- readers

def stream_out(cmd, dest, ok=(0,)):
    """Run cmd with stdout going to dest (core.run would hold it all in memory)."""
    with open(dest, "wb") as f, open(f"{dest}.err", "w+b") as err:
        try:
            r = subprocess.run([str(c) for c in cmd], stdin=subprocess.DEVNULL, stdout=f, stderr=err,
                               timeout=7200, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise ConversionError(f"{Path(cmd[0]).name} timed out")
        err.seek(0)
        msg = err.read().decode("utf-8", "replace").strip()
    if r.returncode not in ok:
        explain(msg)
        raise ConversionError(f"{Path(cmd[0]).name} failed ({r.returncode}): {msg[-1500:]}")
    return r.returncode, msg


def explain(msg):
    if re.search(r"wrong password|encrypted (archive|file)|password", msg, re.I):
        raise ConversionError("the archive is encrypted: the password is missing or wrong")


def seven_list(src, pw):
    """(archive type, item property dicts) from 7-Zip's technical listing."""
    r = core.run([core.tool(SEVEN), "l", "-slt", "-sccUTF-8", f"-p{pw}", "--", src], ok=(0, 1, 2))
    text = r.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    if r.returncode == 2:
        msg = text + r.stderr.decode("utf-8", "replace")
        explain(msg)
        if "----------\n" not in text:
            raise ConversionError(f"7-Zip cannot open {src.name}: not a supported or intact archive")
        raise ConversionError(f"the archive is damaged: {msg.strip()[-600:]}")
    head, _, body = text.partition("----------\n")
    types = re.findall(r"^Type = (.+)$", head, re.M)
    items = []
    for block in re.split(r"\n\n+(?=Path = )", body.strip()):
        d = dict(m.groups() for m in re.finditer(r"^([A-Z][A-Za-z -]*) = ?(.*)$", block, re.M))
        if "Path" in d:
            items.append(d)
    return types[-1] if types else "", items


def unix_mode(d):
    """Unix mode string of a listing item as (type char, permission bits)."""
    m = re.search(r"([-dlcbps])([r-][w-][xsS-][r-][w-][xsS-][r-][w-][xtT-])$",
                  d.get("Mode", "") or d.get("Attributes", ""))
    if not m:
        return None, None
    s, bits = m[2], 0
    for i, c in enumerate(s):
        if c in "rwxst":
            bits |= 0o400 >> i
    for i, flag in ((2, 0o4000), (5, 0o2000), (8, 0o1000)):
        if s[i] in "sStT":
            bits |= flag
    return m[1], bits


def when(text):
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def seven_read(src, pw, work):
    """Archive through 7-Zip. Returns (type, entries)."""
    kind, items = seven_list(src, pw)
    if kind in STREAMS:
        return kind, None
    items = [d for d in items if d.get("Alternate Stream") != "+" and not d["Path"].startswith(("[BOOT]", "[SYS]"))]
    data = tmp(work, "data")
    # -sns- drops alternate streams, -spd takes names literally
    linked = any(d.get("Hard Link") or d.get("Copy Link") for d in items)  # 7-Zip cannot stream those
    code, msg = stream_out([core.tool(SEVEN), "x", "-so", "-sns-", "-spd", *SKIP, f"-p{pw}", "--", src],
                           data, ok=(0, 1, 2) if linked else (0, 1))
    if code == 1:
        core.warn(f"7-Zip warning: {msg[-200:]}")
    entries, pos = [], 0
    for d in items:
        t, bits = unix_mode(d)
        path = d["Path"]
        if kind == "Arj" and not path.isascii():
            try:  # ARJ names carry no encoding; Linux tools write UTF-8
                path = path.encode("oem").decode("utf-8")
            except UnicodeError:
                pass
        ids = [int(d.get(k) or 0) if (d.get(k) or "0").isdigit() else 0 for k in ("User ID", "Group ID")]
        e = Entry(clean(path), "file", mode=bits, mtime=when(d.get("Modified", "")), owner=(*ids, "", ""))
        if d.get("Folder") == "+" or t == "d" or d.get("Attributes", "").startswith("D"):
            e.kind = "dir"
        else:
            e.size = int(d.get("Size") or 0)
            hard = d.get("Hard Link") or d.get("Copy Link")
            if hard:
                same = next((x for x in entries if x.name == clean(hard)), None)
                if same is None:
                    raise ConversionError(f"hard link without its target: {d['Path']}")
                e.size, e.open = same.size, same.open
            else:
                link = d.get("Symbolic Link", "")
                if t == "l" or link:
                    e.kind = "link"
                    e.link = link
                e.open = slicer(data, pos, e.size)
                pos += e.size
                if e.kind == "link" and not e.link:
                    e.link = e.open().read(65536).decode("utf-8", "replace")
                e.link = e.link.replace("\\", "/")
        if e.name:
            entries.append(e)
    empty = sum(e.kind == "file" and not e.size and e.mode is None for e in entries)
    if kind == "Iso" and empty:
        with open(src, "rb") as f:
            if b"RRIP" in f.read(4 << 20):
                core.warn(f"{empty} empty files in the ISO may really be symbolic links, which 7-Zip cannot read here")
    if code == 2 or pos != data.stat().st_size:
        return kind, seven_disk(src, pw, work, entries)
    return kind, entries


def seven_disk(src, pw, work, listed):
    """Fallback for formats whose stream does not match the listing: extract to a folder."""
    links = {e.name.lower() for e in listed if e.kind == "link"}
    d = work / "x"
    d.mkdir()
    r = core.run([core.tool(SEVEN), "x", "-y", "-sns-", "-spd", *SKIP, f"-o{d}", f"-p{pw}", "--", src],
                 ok=(0, 1, 2))
    if r.returncode == 2:
        msg = r.stderr.decode("utf-8", "replace")
        # links need a Windows privilege; anything else is a real failure
        rest = [x for x in msg.splitlines() if x.startswith("ERROR") and "symbolic link" not in x.lower()]
        if rest or not links:
            explain(msg)
            raise ConversionError(f"7-Zip failed: {msg.strip()[-800:]}")
    meta = {e.name.lower(): e for e in listed}
    out = [e for e in listed if e.kind == "link" and e.link]
    for e in folder(d):
        m = meta.get(e.name.lower())
        if m is not None and m.kind == "link":
            continue
        if m is not None:
            e.mode, e.mtime = m.mode, m.mtime or e.mtime
        out.append(e)
    missing = {e.name.lower() for e in listed if e.kind == "file"} - {e.name.lower() for e in out}
    if missing:
        raise ConversionError(f"{len(missing)} files could not be extracted, for example {sorted(missing)[0]}")
    return out


def folder(root):
    """Entries of an extracted folder, never following links."""
    out = []
    root = "\\\\?\\" + str(Path(root).resolve())
    for base, dirs, files in os.walk(root):
        for n in sorted(dirs) + sorted(files):
            p = os.path.join(base, n)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                core.warn(f"link skipped: {n}")
                if n in dirs:
                    dirs.remove(n)
                continue
            rel = os.path.relpath(p, root).replace("\\", "/")
            if stat.S_ISDIR(st.st_mode):
                out.append(Entry(rel, "dir", mtime=st.st_mtime))
            else:
                out.append(Entry(rel, "file", st.st_size, slicer(p, 0, st.st_size), mtime=st.st_mtime))
    return out


def tar_read(path):
    try:
        t = tarfile.open(path, "r:", errors="surrogateescape")
        members = t.getmembers()
    except (tarfile.TarError, EOFError) as e:
        raise ConversionError(f"damaged tar: {e}")
    out, skipped = [], 0
    unsafe = any(re.match(r"[\\/]|[A-Za-z]:[\\/]", m.name) or ".." in re.split(r"[\\/]", m.name) for m in members)
    for m in members:
        name = clean(m.name)
        if not name:
            continue
        e = Entry(name, "file", mode=m.mode & 0o7777, mtime=m.mtime, owner=(m.uid, m.gid, m.uname, m.gname))
        if m.isdir():
            e.kind = "dir"
        elif m.issym():
            e.kind, e.link = "link", m.linkname
            data = m.linkname.encode("utf-8", "surrogateescape")
            e.size, e.open = len(data), lambda data=data: io.BytesIO(data)
        elif m.isfile() or m.islnk():
            try:
                real = m
                for _ in range(len(members)):
                    if not real.islnk():
                        break
                    real = t._find_link_target(real)
            except KeyError:
                raise ConversionError(f"hard link without its target in the tar: {name}")
            e.size, e.open = real.size, lambda real=real: t.extractfile(real)
        else:
            skipped += 1
            continue
        out.append(e)
    return Archive(out, None if unsafe else path, skipped)


def is_tar(path):
    with open(path, "rb") as f:
        h = f.read(512)
    if len(h) < 512 or not any(h):
        return False
    try:
        return int(h[148:156].strip(b" \0") or b"-1", 8) == sum(h[:148]) + 256 + sum(h[156:])
    except ValueError:
        return False


def lzip_out(src, dest):
    with open(src, "rb") as f, open(dest, "wb") as o:
        buf, first = f.read(CHUNK), True
        while True:
            while len(buf) < 6 and (more := f.read(CHUNK)):
                buf += more
            if not buf.startswith(b"LZIP") or len(buf) < 6:
                if first or buf.startswith(b"LZIP"):
                    raise ConversionError("damaged lzip file")
                if buf.strip(b"\0"):
                    core.warn("data after the end of the lzip file was ignored")
                return
            if buf[4] != 1:
                raise ConversionError(f"lzip version {buf[4]} is not supported")
            size = 1 << (buf[5] & 31)
            size -= size // 16 * (buf[5] >> 5)
            if not 4096 <= size <= 1 << 29:
                raise ConversionError("damaged lzip header")
            dec = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[
                {"id": lzma.FILTER_LZMA1, "dict_size": size, "lc": 3, "lp": 0, "pb": 2}])
            data, crc, n, packed = buf[6:], 0, 0, 6
            while not dec.eof:
                packed += len(data)
                try:
                    out = dec.decompress(data)
                except lzma.LZMAError as e:
                    raise ConversionError(f"damaged lzip data: {e}")
                crc, n = zlib.crc32(out, crc), n + len(out)
                o.write(out)
                if not dec.eof and not (data := f.read(CHUNK)):
                    raise ConversionError("the lzip file is cut short")
            buf = dec.unused_data
            packed -= len(buf)
            while len(buf) < 20 and (more := f.read(CHUNK)):
                buf += more
            if len(buf) < 20 or struct.unpack("<IQQ", buf[:20]) != (crc, n, packed + 20):
                raise ConversionError("lzip checksum mismatch: the file is damaged")
            buf, first = buf[20:], False


def rzip_out(src, dest):
    """rzip 2.x: per chunk, stream 0 holds copy commands and stream 1 the literal bytes."""
    bad = ConversionError("damaged rzip file")
    with open(src, "rb") as f, open(dest, "wb") as o:
        head = f.read(24)
        if len(head) < 24 or head[4] != 2:
            raise ConversionError("not an rzip 2.x file")
        total = int.from_bytes(head[6:10], "big")
        if head[5] >= 1:
            total |= int.from_bytes(head[10:14], "big") << 32
        end, done = src.stat().st_size, 0

        def exact(n):
            b = f.read(n)
            if len(b) != n:
                raise bad
            return b

        while done < total:
            base = f.tell()
            nexts, used = [], 26
            for i in range(2):
                kind, a, b, last = struct.unpack("<BIII", exact(13))
                if i == 0 and (kind, a, b, last) == (3, 0, 0, 0) and total:
                    # rzip writes a blank header first in some versions
                    save = f.tell()
                    k2 = struct.unpack("<BIII", exact(13))
                    k3 = f.read(13)
                    if len(k3) == 13 and struct.unpack("<BIII", k3)[:3] == (3, 0, 0) and k2[:3] == (3, 0, 0) and k2[3]:
                        base += 13
                        kind, a, b, last = k2
                        f.seek(save + 13)
                    else:
                        f.seek(save)
                if (kind, a, b) != (3, 0, 0):
                    raise bad
                nexts.append(last)
            bufs = [memoryview(b""), memoryview(b"")]

            def need(s, n):
                """n bytes of stream s."""
                nonlocal used
                parts = []
                while n:
                    if not bufs[s]:
                        if not nexts[s] or base + nexts[s] >= end:
                            raise bad
                        f.seek(base + nexts[s])
                        kind, c_len, u_len, nexts[s] = struct.unpack("<BIII", exact(13))
                        raw = exact(c_len)
                        used += 13 + c_len
                        if kind == 4:
                            d = bz2.BZ2Decompressor()
                            try:
                                raw = d.decompress(raw, u_len + 1)
                            except (OSError, ValueError):
                                raise bad
                        elif kind != 3:
                            raise bad
                        if len(raw) != u_len or not raw:
                            raise bad
                        bufs[s] = memoryview(raw)
                    parts.append(bufs[s][:n])
                    n -= len(parts[-1])
                    bufs[s] = bufs[s][len(parts[-1]):]
                return parts[0] if len(parts) == 1 else memoryview(b"".join(parts))

            out = bytearray()
            while True:
                op, n = struct.unpack("<BH", need(0, 3))
                if op == 0 and n == 0:
                    break
                if op == 0:
                    out += need(1, n)
                else:
                    off = struct.unpack("<I", need(0, 4))[0]
                    at = len(out) - off
                    if not off or at < 0:
                        raise bad
                    if off >= n:
                        out += out[at:at + n]
                    else:
                        out += (bytes(out[at:]) * (n // off + 1))[:n]
                if done + len(out) > total:
                    raise bad
            crc = struct.unpack("<I", need(0, 4))[0]
            if crc not in (zlib.crc32(out), zlib.crc32(out, 0xFFFFFFFF) ^ 0xFFFFFFFF):
                raise ConversionError("rzip checksum mismatch: the file is damaged")
            if not out:
                raise bad
            o.write(out)
            done += len(out)
            f.seek(base + used)


def lzop_out(src, dest):
    import lzo
    try:
        dest.write_bytes(lzo.lzop_decompress(src.read_bytes()))
    except (lzo.error, ValueError) as e:
        raise ConversionError(f"damaged lzop file: {e}")
    except MemoryError:
        raise ConversionError("the lzop file is too large for the memory available")


def ace_read(src, pw, work):
    import acefile
    data, out = tmp(work, "data"), []
    try:
        with acefile.open(str(src)) as a, open(data, "wb") as f:
            for m in a:
                name = clean(m.filename)
                t = m.datetime.timestamp() if m.datetime.year >= 1980 else None
                if m.is_dir():
                    out.append(Entry(name, "dir", mtime=t))
                    continue
                start = f.tell()
                for b in a.readblocks(m, pwd=pw or None):
                    f.write(b)
                out.append(Entry(name, "file", f.tell() - start, slicer(data, start, f.tell() - start), mtime=t))
    except acefile.EncryptedArchiveError:
        raise ConversionError("the archive is encrypted: the password is missing or wrong")
    except acefile.AceError as e:
        if pw:
            raise ConversionError(f"the ACE archive is damaged or the password is wrong: {e}")
        raise ConversionError(f"cannot read the ACE archive: {type(e).__name__} {e}")
    return out


def freearc_read(src, pw, work):
    tool = core.tool("freearc/Arc.exe")
    src = shutil.copy(src, tmp(work, "in.arc"))
    # -cfg- and no arc.ini: an archive cannot make it start an external packer
    pwd = [f"-p{pw or '-'}", "-op-"]  # -op- stops it asking for a password
    r = core.run([tool, "lb", "-cfg-", *pwd, src], ok=range(256))
    if r.returncode:
        msg = (r.stdout + r.stderr).decode("utf-8", "replace")
        explain("wrong password" if r.returncode == 21 else msg)
        raise ConversionError(f"FreeArc cannot read the archive: {msg.strip()[-400:]}")
    for n in r.stdout.decode("utf-8", "replace").splitlines():
        if re.search(r"(^|[\\/])\.\.([\\/]|$)|^[\\/]|^[A-Za-z]:|:", n.strip()):
            raise ConversionError(f"unsafe path in the FreeArc archive: {n[:120]}")
    d = work / "arc"
    d.mkdir()
    r = core.run([tool, "x", "-cfg-", "-y", *pwd, f"-dp{d}", src], ok=range(256))
    if r.returncode:
        msg = (r.stdout + r.stderr).decode("utf-8", "replace")
        explain("wrong password" if r.returncode == 21 else msg)
        raise ConversionError(f"FreeArc failed: {msg.strip()[-400:]}")
    return folder(d)


def unar_read(src, pw, work, ext):
    src = shutil.copy(src, tmp(work, f"in.{ext}"))
    d = work / "unar"
    d.mkdir()
    r = core.run([core.tool("unar/unar.exe"), "-q", "-f", "-D", "-k", "skip", "-o", d, "-p", pw, src],
                 ok=range(256))
    if r.returncode:
        msg = (r.stdout + r.stderr).decode("utf-8", "replace")
        explain(msg)
        raise ConversionError(f"unar failed: {msg.strip()[-400:]}")
    return folder(d)


def deb_read(src, work):
    """The files a .deb installs: its data.tar member."""
    with open(src, "rb") as f:
        f.seek(8)
        while len(h := f.read(60)) == 60:
            name = h[:16].decode("ascii", "replace").strip().rstrip("/")
            try:
                size = int(h[48:58])
            except ValueError:
                break
            if size < 0:
                break
            if name.startswith("data.tar"):
                core.warn("only the files the package installs are converted, not its control scripts")
                p = tmp(work, re.sub(r"[^\w.]", "_", name))
                with open(p, "wb") as o:
                    o.write(f.read(size))
                return read(p, core.detect_format(p), work)
            f.seek(size + size % 2, 1)
    return None


def one_stream(path, src, work):
    """A decompressed single stream: the tar inside it, or one file named after src."""
    if is_tar(path):
        return tar_read(path)
    with open(src, "rb") as f:
        if f.read(4) == b"\xed\xab\xee\xdb":  # rpm: 7-Zip already unpacked the outer layers
            core.warn("only the files the package installs are converted, not its control scripts")
            return read(path, "cpio", work)
    name = core.stem_of(src) or "data"
    if core.detect_format(src).startswith("tar.") or core.detect_format(src) in TAR_NAMES:
        core.warn("there is no tar inside, so the single file was converted")
    size = path.stat().st_size
    return Archive([Entry(clean(name) or "data", "file", size, slicer(path, 0, size), mtime=src.stat().st_mtime)])


def password():
    return core.opt("password", "")


def read(src, fmt, work):
    with open(src, "rb") as f:
        head = f.read(64)
    inner = tmp(work, "inner")
    if head.startswith(b"LZIP"):
        lzip_out(src, inner)
        return one_stream(inner, src, work)
    if head.startswith(b"RZIP"):
        rzip_out(src, inner)
        return one_stream(inner, src, work)
    if head.startswith(b"\x89LZO\0\r\n\x1a\n"):
        lzop_out(src, inner)
        return one_stream(inner, src, work)
    if head.startswith(b"ArC\x01"):
        return Archive(freearc_read(src, password(), work))
    if fmt == "ace" or head[7:14] == b"**ACE**":
        return Archive(ace_read(src, password(), work))
    if head.startswith(b"ALZ\x01"):
        return Archive(unar_read(src, password(), work, "alz"))
    if fmt == "arc":
        if head[:1] != b"\x1a":
            raise ConversionError("this .arc file is neither a FreeArc nor a SEA ARC archive")
        return Archive(unar_read(src, password(), work, "arc"))
    if head.startswith(b"!<arch>\n") and (a := deb_read(src, work)):
        return a
    if fmt not in ("iso", "img", "dmg") and is_tar(src):
        return tar_read(src)

    encrypted = fmt in ("7z", "zip", "jar", "rar", "arj", "tar.7z") or head[:2] in (b"PK", b"7z", b"Ra")
    pw = password() if encrypted else ""
    kind, entries = seven_read(src, pw, work)
    if entries is None:
        code, msg = stream_out([core.tool(SEVEN), "x", "-so", "--", src], inner, ok=(0, 1))
        if code:
            core.warn(f"7-Zip warning: {msg[-200:]}")
        return one_stream(inner, src, work)
    files = [e for e in entries if e.kind == "file"]
    if len(entries) == 1 and files:
        e = files[0]
        nested = tmp(work, "nested")
        if fmt == "tar.7z":
            save(e, nested)
            if is_tar(nested):
                return tar_read(nested)
    if kind in DISKS:
        return Archive(partitions(files, work))
    return Archive(entries)


def partitions(files, work):
    """Open each partition of a disk image; several partitions become several folders."""
    found = []
    for i, e in enumerate(files):
        p, sub = tmp(work, "part"), work / f"part{i}"
        sub.mkdir()
        save(e, p)
        try:
            found.append((e, read(p, "img", sub).entries))
        except ConversionError:
            found.append((e, None))
    good = [(e, x) for e, x in found if x]
    if not good:
        raise ConversionError("no readable file system found in the disk image")
    for e, x in found:
        if x is None:
            core.warn(f"partition without a readable file system left out: {e.name}")
    if len(good) == 1:
        return good[0][1]
    out = []
    for e, x in good:
        for y in x:
            y.name = f"{e.name}/{y.name}"
        out += x
    return out


# ---------------------------------------------------------------- writers

def save(e, path):
    with e.open() as f, open(path, "wb") as o:
        shutil.copyfileobj(f, o, CHUNK)


def level(default=7):
    v = core.opt("level")
    if v is None:
        return default
    if not re.fullmatch(r"[0-9]", v):
        raise ConversionError("level must be a whole number from 0 to 9")
    return int(v)


def output_password():
    v = core.opt("output_password")
    if v == "":
        raise ConversionError("output_password is empty")
    if v and '"' in v:  # 7-Zip drops quotes from its command line, so the archive would get another password
        raise ConversionError('output_password cannot contain a " for archives')
    return v


def unpack(entries, root, links_as_text):
    """Write entries under root. Returns {stored relative name: entry}."""
    base = "\\\\?\\" + str(root.resolve())
    taken, names, dirs = set(), {}, {"": ""}
    files = {e.name: e for e in entries if e.kind == "file"}
    listed = {e.name: e for e in entries if e.kind == "dir"}
    renamed = lost = 0

    def folder_for(name):
        if name not in dirs:
            parent, _, leaf = name.rpartition("/")
            up = folder_for(parent)
            real = windows_name(f"{up}/{leaf}" if up else leaf, taken)
            os.makedirs(os.path.join(base, real.replace("/", "\\")), exist_ok=True)
            dirs[name] = real
            if name in listed:
                names[real] = listed[name]
        return dirs[name]

    last = {e.name: i for i, e in enumerate(entries)}  # a later copy replaces an earlier one
    for i, e in enumerate(entries):
        if e.kind == "dir":
            folder_for(e.name)
            continue
        if last[e.name] != i:
            continue
        src = e
        if e.kind == "link" and not links_as_text:
            parts = e.name.split("/")[:-1]
            for p in e.link.split("/"):
                if p == "..":
                    parts = parts[:-1]
                elif p not in ("", "."):
                    parts.append(p)
            src = None if e.link.startswith("/") else files.get("/".join(parts))
            if src is None:
                lost += 1
                continue
        parent, _, leaf = e.name.rpartition("/")
        up = folder_for(parent)
        want = f"{up}/{leaf}" if up else leaf
        real = windows_name(want, taken)
        renamed += real != want
        path = os.path.join(base, real.replace("/", "\\"))
        save(src, path)
        names[real] = e
        if e.mtime and e.mtime > 0:
            try:
                os.utime(path, (e.mtime, e.mtime))
            except OSError:
                pass
    for name, e in listed.items():
        if e.mtime and e.mtime > 0 and name in dirs:
            try:
                os.utime(os.path.join(base, dirs[name].replace("/", "\\")), (e.mtime, e.mtime))
            except OSError:
                pass
    return names, renamed, lost


def attributes(e):
    """Unix mode in the form zip and 7z store it, or None."""
    kind = {"file": stat.S_IFREG, "dir": stat.S_IFDIR, "link": stat.S_IFLNK}[e.kind]
    if e.mode is None and e.kind != "link":
        return None
    return kind | (0o777 if e.mode is None else e.mode)


def tree(entries, work, **kw):
    d = work / "tree"
    d.mkdir()
    return d, *unpack(entries, d, **kw)


def seven_add(kind, d, out, extra):
    core.run([core.tool(SEVEN), "a", f"-t{kind}", "-sccUTF-8", "-y", "-r", *extra, "--", out.resolve(), "*"],
             cwd=d, timeout=7200)


def files_info_class():
    from py7zr import archiveinfo as ai

    class FilesInfo(ai.FilesInfo):
        """py7zr reads the 'empty file' flags but never writes them, turning empty files into folders."""
        __slots__ = ()

        def _write_names(self, file):
            if any(self.emptyfiles):
                ai.write_byte(file, ai.PROPERTY.EMPTY_FILE)
                ai.write_uint64(file, ai.bits_to_bytes(len(self.emptyfiles)))
                ai.write_boolean(file, self.emptyfiles, all_defined=False)
            super()._write_names(file)

    return FilesInfo


def write_7z(a, out, work):
    import py7zr
    lvl, pw = level(), output_password()
    d, names, renamed, lost = tree(a.entries, work, links_as_text=True)
    seven_add("7z", d, out, [f"-mx={lvl}", *([f"-p{pw}", "-mhe=on"] if pw else [])])
    if any(attributes(e) is not None for e in names.values()) or renamed:
        # 7-Zip on Windows stores no Unix modes, so rewrite the header; the packed data stays as is
        z = py7zr.SevenZipFile(out, "a", password=pw, header_encryption=bool(pw))
        z.header.files_info.__class__ = files_info_class()
        for f in z.header.files_info.files:
            e = names.get(f["filename"])
            if e is None:
                continue
            f["filename"] = e.name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            mode = attributes(e)
            if mode is not None:
                f["attributes"] = (mode << 16) | 0x8000 | (0x10 if e.kind == "dir" else 0x20)
        z.close()
        with open(out, "r+b") as f:
            f.seek(12)
            pos, size = struct.unpack("<QQ", f.read(16))
            f.truncate(32 + pos + size)
        core.run([core.tool(SEVEN), "t", f"-p{pw or ''}", "--", out], timeout=7200)


def write_zip(a, out, work):
    lvl, pw = level(), output_password()
    if pw:
        d, names, renamed, _ = tree(a.entries, work, links_as_text=True)
        seven_add("zip", d, out, [f"-mx={lvl}", "-mem=AES256", "-mcu=on", f"-p{pw}"])
        if renamed:
            core.warn(f"{renamed} names that Windows does not allow were changed")
        zip_modes(out, names)
        return
    seen = {e.name: i for i, e in enumerate(a.entries)}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED if lvl else zipfile.ZIP_STORED,
                         compresslevel=lvl or None) as z:
        for i, e in enumerate(a.entries):
            if seen[e.name] != i:
                continue
            t = time.localtime(e.mtime if e.mtime and e.mtime > 0 else time.time())[:6]
            name = e.name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            info = zipfile.ZipInfo(name + ("/" if e.kind == "dir" else ""),
                                   min(max(t, (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 58)))
            info.compress_type = z.compression if e.kind == "file" else zipfile.ZIP_STORED
            mode = attributes(e)
            info.create_system = 0 if mode is None else 3
            info.external_attr = ((mode or 0) << 16) | (0x10 if e.kind == "dir" else 0x20 if mode is None else 0)
            if e.kind == "dir":
                z.writestr(info, b"")
                continue
            info.file_size = e.size
            with e.open() as f, z.open(info, "w") as o:
                shutil.copyfileobj(f, o, CHUNK)


def zip_modes(path, names):
    """Put Unix modes into the central directory of a zip that 7-Zip wrote."""
    with zipfile.ZipFile(path) as z:
        start = z.start_dir
        n = len(z.infolist())
    with open(path, "r+b") as f:
        for _ in range(n):
            f.seek(start)
            h = f.read(46)
            nl, xl, cl = struct.unpack("<HHH", h[28:34])
            e = names.get(f.read(nl).decode("utf-8", "replace").rstrip("/"))
            mode = attributes(e) if e else None
            if mode is not None:
                f.seek(start + 5)
                f.write(b"\x03")
                f.seek(start + 38)
                f.write(struct.pack("<I", (mode << 16) | (0x10 if e.kind == "dir" else 0)))
            start += 46 + nl + xl + cl


def write_tar(a, out):
    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT, encoding="utf-8", errors="surrogateescape") as t:
        for e in a.entries:
            m = tarfile.TarInfo(e.name)
            m.mtime = int(e.mtime) if e.mtime and e.mtime > 0 else 0
            m.uid, m.gid, m.uname, m.gname = e.owner
            m.mode = e.mode if e.mode is not None else 0o644 if e.kind == "file" else 0o755
            if e.kind == "file":
                m.size = e.size
                with e.open() as f:
                    t.addfile(m, f)
                continue
            m.type = tarfile.DIRTYPE if e.kind == "dir" else tarfile.SYMTYPE
            m.linkname = e.link
            t.addfile(m)


def write_tar_any(a, out, work, fmt):
    if fmt == "tar":
        if a.tar:
            shutil.copyfile(a.tar, out)
        else:
            write_tar(a, out)
        return
    lvl = level()
    if fmt == "tar.bz2" and lvl == 0:
        raise ConversionError("bzip2 has no level 0, use 1 to 9")
    # a plain name, because gzip stores it in the header
    d = work / "tar"
    d.mkdir()
    t = d / "archive.tar"
    if a.tar:
        shutil.copyfile(a.tar, t)
    else:
        write_tar(a, t)
    core.run([core.tool(SEVEN), "a", "-tgzip" if fmt == "tar.gz" else "-tbzip2", f"-mx={lvl}", "-y", "--",
              out.resolve(), t.name], cwd=d, timeout=7200)


def write_rar(a, out, work):
    lvl, pw = level(9), output_password()
    d, names, renamed, lost = tree(a.entries, work, links_as_text=False)
    if not names:
        raise ConversionError("nothing in the archive can be stored in a RAR file")
    r = core.run([core.tool("rar/Rar.exe"), "a", "-cfg-", "-idq", "-y", "-r", f"-m{(lvl + 1) // 2}",
                  *([f"-hp{pw}"] if pw else []), "--", out.resolve(), "*"], cwd=d, timeout=7200, ok=range(256))
    if r.returncode:
        raise ConversionError(f"Rar.exe failed ({r.returncode}): {(r.stderr or r.stdout).decode('utf-8', 'replace')[-600:]}")
    if renamed:
        core.warn(f"{renamed} names that Windows does not allow were changed")
    if lost:
        core.warn(f"{lost} symbolic links to folders or outside files were left out")
    if any(e.kind == "link" for e in names.values()):
        core.warn("symbolic links were replaced by copies of their files")
    if any((e.mode or 0) & 0o111 for e in a.entries if e.kind == "file"):
        core.warn("RAR for Windows does not keep Unix permissions such as the executable bit")


SAME = {"tar.bz": "tar.bz2", "tbz": "tar.bz2", "tbz2": "tar.bz2", "tgz": "tar.gz", "jar": "zip"}


def convert(src, out, work):
    a, b = core.detect_format(src), core.detect_format(out)
    # only a new name for the same bytes, unless the user wants it packed again
    if SAME.get(a) == b and core.opt("level") is None and core.opt("output_password") is None:
        with open(src, "rb") as f:
            if f.read(3).startswith({"zip": b"PK", "tar.gz": b"\x1f\x8b"}.get(b, b"BZh")):
                shutil.copyfile(src, out)
                return
    data = read(src, a, work)
    if not data.entries:
        raise ConversionError("the archive is empty")
    if data.skipped and not (data.tar and b.startswith("tar")):
        core.warn(f"{data.skipped} device or pipe entries were left out")
    if b == "7z":
        write_7z(data, out, work)
    elif b == "zip":
        write_zip(data, out, work)
    elif b == "rar":
        write_rar(data, out, work)
    else:
        write_tar_any(data, out, work, b)


ALL = "7z rar tar tar.bz2 tar.gz zip"
TABLE = {
    "7z": ALL, "tar": ALL, "tar.bz2": ALL, "tar.gz": ALL, "zip": ALL, "rar": ALL,
    **{i: ALL for i in (
        "ace alz arc arj bz bz2 cab cpio deb gz jar lha lz lzma lzo rpm rz tar.7z tar.bz tar.lzo tar.xz tar.z "
        "tbz tbz2 tgz tz tzo xz z dmg img iso "
        # not in the list, but the same data under names people really have
        "lzh zst tar.lz tar.lzma tar.rz tar.zst taz txz").split()},
}
READER = {"ace": "acefile", "alz": "unar", "arc": "unar/FreeArc", "lzo": "python-lzo", "tar.lzo": "python-lzo",
          "tzo": "python-lzo", "rz": "built-in rzip reader", "tar.rz": "built-in rzip reader",
          "lz": "built-in lzip reader", "tar.lz": "built-in lzip reader"}
NOTES = {"rar": "made with RAR for Windows, which is shareware: buy a licence after the 40-day trial"}

ROUTES = {
    (i, o): Route(convert, " + ".join(dict.fromkeys((READER.get(i, "7-Zip"), "RAR" if o == "rar" else "7-Zip"))),
                  NOTES.get(o, ""))
    for i, outs in TABLE.items() for o in outs.split() if i != o
}

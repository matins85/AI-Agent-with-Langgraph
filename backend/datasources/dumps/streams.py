"""Reading dump files: through any compression layers, with progress, and
unpacking zip/tar archives safely.

Compression is recognised by each format's magic bytes, so a file's name
or extension never matters. Everything streams: a multi-gigabyte dump is
never loaded into memory.
"""
from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import shutil
import tarfile
import zipfile
from typing import BinaryIO, Callable, List, Optional, Tuple

# Compression formats: (name, magic bytes at the very start)
_COMPRESSIONS = [
    ("gzip", b"\x1f\x8b"),
    ("bzip2", b"BZh"),
    ("xz", b"\xfd7zXZ\x00"),
    ("zstd", b"\x28\xb5\x2f\xfd"),
]
ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06")
UNSUPPORTED_ARCHIVES = [
    (b"7z\xbc\xaf\x27\x1c", "7-Zip"),
    (b"Rar!\x1a\x07", "RAR"),
]
MAX_LAYERS = 3


class CountingReader(io.RawIOBase):
    """Wraps the uploaded file and counts the bytes read from it, so
    progress can be measured however many compression layers sit on top."""

    def __init__(self, f: BinaryIO):
        self._f = f
        self.count = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        n = self._f.readinto(b)
        self.count += n or 0
        return n

    def close(self) -> None:
        try:
            self._f.close()
        finally:
            super().close()


def _wrap(kind: str, stream: BinaryIO) -> BinaryIO:
    if kind == "gzip":
        return gzip.GzipFile(fileobj=stream, mode="rb")
    if kind == "bzip2":
        return bz2.BZ2File(stream, mode="rb")
    if kind == "xz":
        return lzma.LZMAFile(stream, mode="rb")
    if kind == "zstd":
        import zstandard
        return zstandard.ZstdDecompressor().stream_reader(stream, read_across_frames=True)
    raise ValueError(kind)


def compression_of(head: bytes) -> Optional[str]:
    for name, magic in _COMPRESSIONS:
        if head.startswith(magic):
            return name
    return None


def open_layers(path: str, layers: List[str]) -> Tuple[BinaryIO, CountingReader]:
    """The file with the given compression layers undone, as one stream,
    plus the counter of raw bytes read (for progress)."""
    raw = CountingReader(open(path, "rb"))
    stream: BinaryIO = io.BufferedReader(raw, buffer_size=1024 * 1024)
    for kind in layers:
        stream = io.BufferedReader(_wrap(kind, stream), buffer_size=1024 * 1024)
    return stream, raw


def peel(path: str, head_size: int = 262144) -> Tuple[List[str], bytes]:
    """Find the compression layers wrapped around a file (outermost first)
    and the first bytes of what is inside them."""
    layers: List[str] = []
    while True:
        stream, raw = open_layers(path, layers)
        try:
            head = _read_up_to(stream, head_size)
        except (OSError, EOFError, lzma.LZMAError) as exc:
            raise ValueError(f"The file looks compressed ({layers[-1] if layers else 'unknown'}) "
                             f"but could not be read: it may be damaged or incomplete ({exc}).")
        finally:
            stream.close()
        kind = compression_of(head)
        if kind is None or len(layers) >= MAX_LAYERS:
            return layers, head
        layers.append(kind)


def _read_up_to(stream: BinaryIO, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        b = stream.read(n - len(out))
        if not b:
            break
        out += b
    return bytes(out)


def is_tar(head: bytes) -> bool:
    return len(head) >= 262 and head[257:262] == b"ustar"


def tar_first_member(head: bytes) -> str:
    return head[:100].split(b"\x00", 1)[0].decode("utf-8", "replace") if is_tar(head) else ""


def copy_out(path: str, layers: List[str], dest: str,
             on_progress: Optional[Callable[[int], None]] = None,
             should_stop: Optional[Callable[[], bool]] = None) -> None:
    """Write the file, with its compression undone, to dest (streamed)."""
    stream, raw = open_layers(path, layers)
    try:
        with open(dest, "wb") as out:
            while True:
                if should_stop and should_stop():
                    raise InterruptedError()
                block = stream.read(4 * 1024 * 1024)
                if not block:
                    break
                out.write(block)
                if on_progress:
                    on_progress(raw.count)
    finally:
        stream.close()


def extract_archive(path: str, layers: List[str], head: bytes, dest: str,
                    on_progress: Optional[Callable[[int], None]] = None,
                    should_stop: Optional[Callable[[], bool]] = None) -> None:
    """Unpack a zip or tar archive into dest, refusing anything that would
    land outside dest (absolute paths, '..', links, devices)."""
    os.makedirs(dest, exist_ok=True)
    root = os.path.realpath(dest)
    if not layers and head.startswith(ZIP_MAGIC):
        with zipfile.ZipFile(path) as zf:
            total = sum(i.file_size for i in zf.infolist()) or 1
            done = 0
            for info in zf.infolist():
                if should_stop and should_stop():
                    raise InterruptedError()
                name = info.filename
                if info.is_dir() or name.endswith("/"):
                    continue
                # Unix symlinks are stored with mode 0o120000 in the top bits.
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    continue
                target = os.path.realpath(os.path.join(root, name))
                if not target.startswith(root + os.sep):
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 4 * 1024 * 1024)
                done += info.file_size
                if on_progress:
                    on_progress(int(os.path.getsize(path) * done / total))
        return
    stream, raw = open_layers(path, layers)
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for member in tf:
                if should_stop and should_stop():
                    raise InterruptedError()
                if not member.isreg():
                    if member.isdir():
                        continue
                    continue           # links, devices, fifos: never extracted
                tf.extract(member, root, filter="data")
                if on_progress:
                    on_progress(raw.count)
    finally:
        stream.close()


def walk_files(folder: str) -> List[str]:
    """Regular files under folder, skipping hidden files and OS clutter."""
    out = []
    for base, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__MACOSX"]
        for f in files:
            if f.startswith("."):
                continue
            out.append(os.path.join(base, f))
    return sorted(out)

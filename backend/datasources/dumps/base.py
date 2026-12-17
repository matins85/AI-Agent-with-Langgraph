"""Shared pieces for the restorers: the job context (progress, warnings,
cancel), and running a restore tool as a subprocess safely."""
from __future__ import annotations

import os
import re
import subprocess
import threading
from collections import OrderedDict
from typing import BinaryIO, Callable, Iterable, List, Optional


class Cancelled(Exception):
    pass


class RestoreFailed(Exception):
    """The restore could not be done at all (not just a skipped statement)."""


class Ctx:
    """What a restorer needs from the job: report progress, collect
    warnings (statements the database refused, which the restore skips
    over), and check whether the user cancelled."""

    def __init__(self, on_progress: Callable[[float, str], None],
                 should_stop: Callable[[], bool], workdir: str):
        self._on_progress = on_progress
        self._should_stop = should_stop
        self.workdir = workdir
        self.warnings: "OrderedDict[str, int]" = OrderedDict()
        self.warning_count = 0
        self.info: List[str] = []

    def progress(self, fraction: float, stage: str = "") -> None:
        self._on_progress(max(0.0, min(1.0, fraction)), stage)

    def check(self) -> None:
        if self._should_stop():
            raise Cancelled()

    def warn(self, message: str) -> None:
        msg = re.sub(r"\s+", " ", message).strip()
        # The same problem repeated on many rows is one warning with a count.
        key = re.sub(r"\b(at )?line \d+\b|:\d+:|\b\d{3,}\b", "", msg)[:300]
        self.warning_count += 1
        if key in self.warnings or len(self.warnings) < 40:
            self.warnings[key] = self.warnings.get(key, 0) + 1


def run_tool(cmd: List[str], ctx: Ctx, env: Optional[dict] = None,
             stdin_chunks: Optional[Iterable[bytes]] = None,
             on_stderr_line: Optional[Callable[[str], None]] = None,
             tick: Optional[Callable[[], None]] = None) -> int:
    """Run a restore tool. stdin_chunks (if given) is streamed into it;
    stderr is read line by line on a separate thread so neither pipe can
    fill up and block. Cancelling stops the tool. Returns its exit code."""
    full_env = dict(os.environ)
    full_env.update(env or {})
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_chunks is not None else subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=full_env)

    def _read_err():
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if line and on_stderr_line:
                on_stderr_line(line)

    reader = threading.Thread(target=_read_err, daemon=True)
    reader.start()
    try:
        if stdin_chunks is not None:
            try:
                for chunk in stdin_chunks:
                    if ctx._should_stop():
                        raise Cancelled()
                    proc.stdin.write(chunk)
                    if tick:
                        tick()
            except BrokenPipeError:
                pass                      # the tool exited; its stderr says why
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
        while True:
            try:
                proc.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                if ctx._should_stop():
                    raise Cancelled()
                if tick:
                    tick()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        reader.join(timeout=10)
    return proc.returncode


def batched(lines: Iterable[bytes], size: int = 1024 * 1024) -> Iterable[bytes]:
    """Group lines into ~1 MB writes (fewer, larger pipe writes)."""
    buf: List[bytes] = []
    n = 0
    for line in lines:
        buf.append(line)
        n += len(line)
        if n >= size:
            yield b"".join(buf)
            buf, n = [], 0
    if buf:
        yield b"".join(buf)


def read_lines(stream: BinaryIO) -> Iterable[bytes]:
    while True:
        line = stream.readline()
        if not line:
            return
        yield line

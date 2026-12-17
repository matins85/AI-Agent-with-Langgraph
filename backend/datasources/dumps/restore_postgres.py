"""Restoring PostgreSQL dumps (pg_dump / pg_dumpall output).

Plain SQL goes through psql, the other formats through pg_restore; both
connect as the restricted role created for this restore (targets.py).

Plain SQL is filtered on the way in: psql also runs client commands
written in the file (lines starting with a backslash, e.g. \\! runs a
shell command, \\o and \\copy write files, \\connect switches database).
Those run on THIS server, so they are removed. The filter follows the
dump's structure: COPY data blocks (where a data line may start with \\N)
and text inside dollar-quoted function bodies pass through untouched.
Ownership and permission statements, which a restricted role cannot run,
are left out (pg_restore does the same with --no-owner --no-privileges).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Iterable

from . import streams
from .base import Ctx, RestoreFailed, batched, read_lines, run_tool
from .detect import Step
from .targets import Target

_EXPECTED_META = re.compile(rb"^\\(restrict|unrestrict|connect|c)\b")
_COPY_START = re.compile(rb"^COPY\s.+\sFROM\s+stdin;", re.I)
_DOLLAR = re.compile(rb"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_SKIP = re.compile(rb"^\s*(ALTER\s+[A-Z ]+?\s.*\sOWNER\s+TO\s|GRANT\s|REVOKE\s|"
                   rb"COMMENT\s+ON\s+EXTENSION\s|SECURITY\s+LABEL\s)", re.I)


def tool(name: str) -> str:
    """The newest installed version of a PostgreSQL client tool."""
    found = shutil.which(name)
    if not found:
        raise RestoreFailed(f"The PostgreSQL restore tool ({name}) is not installed on the server.")
    return found


def _env(t: Target) -> dict:
    return {"PGPASSWORD": t.password, "PGCONNECT_TIMEOUT": "15",
            # No time limits for the restore session itself.
            "PGOPTIONS": "-c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0"}


_CREATE_EXT = re.compile(rb'^CREATE EXTENSION (?:IF NOT EXISTS )?"?([A-Za-z0-9_\-]+)"?'
                         rb'(?: WITH SCHEMA "?([A-Za-z0-9_]+)"?)?', re.I)
_HARMLESS = (
    # A dump from a newer PostgreSQL sets options this server doesn't have.
    ("unrecognized configuration parameter",
     "The dump was made by a newer PostgreSQL than this server; settings this "
     "server doesn't have were skipped (harmless)."),
    # Comments on extensions belong to their (admin) owner.
    ("must be owner of extension", None),
)


def _is_harmless(msg: str, ctx: Ctx) -> bool:
    for text_, note in _HARMLESS:
        if text_ in msg:
            if note and note not in ctx.info:
                ctx.info.append(note)
            return True
    return False


def _extensions_in(lines: Iterable[bytes], limit_bytes: int = 64 * 1024 * 1024):
    found, seen = [], 0
    for line in lines:
        seen += len(line)
        m = _CREATE_EXT.match(line)
        if m:
            found.append((m.group(1).decode(), (m.group(2) or b"").decode() or None))
        if seen > limit_bytes:
            break
    return found


def _prepare_extensions(wanted, t: Target, ctx: Ctx) -> None:
    """Install the extensions the dump needs before restoring as the
    restricted role (which isn't allowed to install them itself)."""
    from .targets import install_pg_extensions
    if not wanted:
        return
    r = install_pg_extensions(t.database, wanted)
    if r["installed"]:
        ctx.info.append("Installed the extensions the dump uses: " + ", ".join(r["installed"]) + ".")
    for ext in r["unavailable"]:
        ctx.warn(f'The dump needs the "{ext}" extension, which isn\'t installed on this '
                 "database server: tables that use it may be missing.")
    for ext in r["not_allowed"]:
        ctx.warn(f'The dump needs the "{ext}" extension, which is not installed for uploaded '
                 "dumps for safety (it can reach files or other servers): objects that use it "
                 "may be missing.")


def filter_plain(lines: Iterable[bytes], ctx: Ctx) -> Iterable[bytes]:
    in_copy = False
    dollar = None
    removed = 0
    for line in lines:
        if in_copy:
            yield line
            if line.rstrip(b"\r\n") == b"\\.":
                in_copy = False
            continue
        if dollar is None:
            stripped = line.lstrip()
            if stripped.startswith(b"\\"):
                # pg_dump's own markers (\restrict / \unrestrict) and database
                # switches (\connect, from pg_dumpall) are expected; anything
                # else (shell, file reads/writes) is worth telling the user.
                if not _EXPECTED_META.match(stripped):
                    removed += 1
                continue
            if _SKIP.match(line):
                continue
        for m in _DOLLAR.finditer(line):
            tag = m.group(0)
            if dollar is None:
                dollar = tag
            elif tag == dollar:
                dollar = None
        if dollar is None and _COPY_START.match(line):
            in_copy = True
        yield line
    if removed:
        ctx.info.append(f"Left out {removed} command line(s) that would have run programs or "
                        "touched files on the server instead of loading data.")


def restore_plain(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    head, _ = streams.open_layers(step.path, step.layers)
    try:
        _prepare_extensions(_extensions_in(read_lines(head)), t, ctx)
    finally:
        head.close()
    stream, raw = streams.open_layers(step.path, step.layers)

    def _tick():
        ctx.progress(raw.count / max(size, 1))

    def _err(line: str):
        m = re.search(r"(ERROR|FATAL):\s+(.*)", line)
        if m and not _is_harmless(m.group(2), ctx):
            ctx.warn(m.group(2))

    cmd = [tool("psql"), "--no-psqlrc", "-X", "-q", "-v", "ON_ERROR_STOP=0",
           "-h", t.host, "-p", str(t.port), "-U", t.username, "-d", t.database]
    try:
        code = run_tool(cmd, ctx, env=_env(t),
                        stdin_chunks=batched(filter_plain(read_lines(stream), ctx)),
                        on_stderr_line=_err, tick=_tick)
    finally:
        stream.close()
    if code not in (0, 3):           # 3 = a statement failed (we continue past those)
        raise RestoreFailed(_first_warning(ctx) or f"psql stopped with code {code}.")


def _toc_items(path: str, fmt_flag: str) -> int:
    out = subprocess.run([tool("pg_restore"), "-l", fmt_flag, path],
                         capture_output=True, timeout=600)
    if out.returncode != 0:
        msg = out.stderr.decode("utf-8", "replace").strip()
        if "unsupported version" in msg:
            raise RestoreFailed("This dump was made by a newer PostgreSQL than the restore tool on "
                                f"this server ({msg.splitlines()[-1]}). Update the backend image "
                                "so it has the latest PostgreSQL client.")
        raise RestoreFailed(f"The dump could not be read: {msg[-300:]}")
    return sum(1 for l in out.stdout.decode("utf-8", "replace").splitlines()
               if l.strip() and not l.startswith(";"))


def restore_archive(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    path = step.path
    if step.layers:
        # Compressed custom/tar file: pg_restore needs the plain file (and
        # a seekable one, to restore tables in parallel).
        unpacked = os.path.join(ctx.workdir, "pg_archive")
        ctx.progress(0, "Unpacking the dump")
        streams.copy_out(path, step.layers, unpacked,
                         on_progress=lambda n: ctx.progress(n / max(size, 1), "Unpacking the dump"),
                         should_stop=ctx._should_stop)
        path = unpacked
    fmt = {"postgres_custom": "-Fc", "postgres_tar": "-Ft", "postgres_directory": "-Fd"}[step.kind]
    total = max(_toc_items(path, fmt), 1)
    _prepare_extensions(_archive_extensions(path, fmt), t, ctx)
    done = [0]
    last_error = [""]

    def _err(line: str):
        if re.match(r"pg_restore: (creating|processing|executing|launching item|finished item)\b", line):
            done[0] += 1
            ctx.progress(min(done[0] / total, 0.99), "Restoring")
        elif "error:" in line or line.startswith("ERROR"):
            msg = re.sub(r"^pg_restore: (error: )?", "", line)
            msg = re.sub(r"^(could not execute query|from TOC entry [^:]*): ", "", msg)
            if msg.strip() and not msg.startswith("while PROCESSING TOC") \
                    and not _is_harmless(msg, ctx):
                last_error[0] = msg
                ctx.warn(msg)

    jobs = [] if step.kind == "postgres_tar" else ["-j", str(max(1, _jobs()))]
    cmd = [tool("pg_restore"), fmt, "--no-owner", "--no-privileges", "--no-tablespaces",
           "--no-security-labels", "--no-subscriptions", "--no-publications", "--verbose",
           *jobs, "-h", t.host, "-p", str(t.port), "-U", t.username, "-d", t.database, path]
    ctx.progress(0, "Restoring")
    code = run_tool(cmd, ctx, env=_env(t), on_stderr_line=_err)
    if code != 0 and done[0] == 0:
        raise RestoreFailed(last_error[0] or f"pg_restore stopped with code {code}.")


def _archive_extensions(path: str, fmt: str):
    """Extensions (and their schemas) in a custom/tar/directory dump, read
    from the SQL of its first section (no data is read)."""
    proc = subprocess.Popen([tool("pg_restore"), fmt, "--section=pre-data", "-f", "-", path],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        return _extensions_in(iter(proc.stdout.readline, b""), limit_bytes=1 << 40)
    finally:
        proc.stdout.close()
        proc.wait()


def _jobs() -> int:
    from django.conf import settings
    return int(getattr(settings, "DUMP_RESTORE_JOBS", 4))


def _first_warning(ctx: Ctx) -> str:
    return next(iter(ctx.warnings), "")


def restore(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    if step.kind == "postgres_plain":
        restore_plain(step, t, ctx, size)
    else:
        restore_archive(step, t, ctx, size)

"""Restoring MySQL / MariaDB dumps (mysqldump / mariadb-dump output) into
the MariaDB service, as the restricted user created for this restore.

Safety: the mysql/mariadb client runs its own commands written in the file
(\\! and "system" run a shell command, "source" reads a file, "tee" writes
one). The client is started in --sandbox mode, which refuses all of those,
with LOAD DATA LOCAL turned off; lines that are client commands are also
removed before they reach it.

Compatibility: a MySQL 8 dump is loaded into MariaDB with three standard
adjustments made on the way in:
  * /*!80xxx ... */ comments hold MySQL-8-only syntax. MariaDB runs any
    /*!NNNNN */ comment whose version is below its own, so these would fail;
    they are turned into plain comments.
  * MySQL 8 collations (utf8mb4_0900_*) are mapped to MariaDB's closest
    Unicode collation, only if this MariaDB doesn't support them.
  * DEFINER=user@host clauses are removed so views, triggers and routines
    belong to the restore user (setting another definer needs admin rights).
Statements that need server-wide rights (GTID / binlog settings, CREATE
DATABASE, USE) are left out: everything goes into this restore's database.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from typing import Iterable

from . import streams
from .base import Ctx, RestoreFailed, batched, read_lines, run_tool
from .detect import Step
from .targets import Target

_CLIENT_CMD = re.compile(
    rb"^\s*(\\[!.oOPpRrTtUuCe]|(system|source|use|connect|tee|notee|pager|nopager|edit|"
    rb"charset|rehash|prompt|resetconnection)(\s|;|$))", re.I)
_EXPECTED_CMD = re.compile(rb"^\s*(use|connect)(\s|;|$)", re.I)
_SKIP = re.compile(rb"^\s*(SET\s+@@GLOBAL\.|SET\s+@@SESSION\.SQL_LOG_BIN|"
                   rb"SET\s+@MYSQLDUMP_TEMP_LOG_BIN|CREATE\s+DATABASE\s)", re.I)
_MYSQL8_COMMENT = re.compile(rb"/\*!(?=[89]\d{4})")
_DEFINER = re.compile(rb"DEFINER\s*=\s*(`[^`]*`|'[^']*'|\"[^\"]*\"|[\w.$]+)\s*@\s*"
                      rb"(`[^`]*`|'[^']*'|\"[^\"]*\"|[\w.%:$-]+)", re.I)
_COLL_0900 = re.compile(rb"utf8mb4_0900_\w+")


def client() -> str:
    for name in ("mariadb", "mysql"):
        found = shutil.which(name)
        if found:
            return found
    raise RestoreFailed("The MariaDB/MySQL client is not installed on the server.")


def supports_sandbox(binary: str) -> bool:
    try:
        out = subprocess.run([binary, "--help"], capture_output=True, timeout=30)
        return b"--sandbox" in out.stdout
    except Exception:
        return False


def _server_has_0900(t: Target) -> bool:
    import pymysql
    try:
        conn = pymysql.connect(host=t.host, port=t.port, user=t.username, password=t.password,
                               database=t.database, connect_timeout=15)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM information_schema.COLLATIONS "
                        "WHERE COLLATION_NAME = 'utf8mb4_0900_ai_ci'")
            has = cur.fetchone()[0] > 0
        conn.close()
        return has
    except Exception:
        return False


def filter_sql(lines: Iterable[bytes], ctx: Ctx, map_0900: bool) -> Iterable[bytes]:
    yield b"SET FOREIGN_KEY_CHECKS=0;\nSET UNIQUE_CHECKS=0;\n"
    removed = 0
    for line in lines:
        if _CLIENT_CMD.match(line):
            # USE / connect lines are expected (everything goes into this
            # restore's database); others (shell, files) are worth reporting.
            if not _EXPECTED_CMD.match(line):
                removed += 1
            continue
        if _SKIP.match(line):
            continue
        if b"/*!8" in line or b"/*!9" in line:
            line = _MYSQL8_COMMENT.sub(b"/* ", line)
        if b"DEFINER" in line or b"definer" in line:
            line = _DEFINER.sub(b"", line)
        if map_0900 and b"_0900_" in line:
            line = _COLL_0900.sub(b"utf8mb4_unicode_520_ci", line)
        yield line
    yield b"\nSET FOREIGN_KEY_CHECKS=1;\nSET UNIQUE_CHECKS=1;\n"
    if removed:
        ctx.info.append(f"Left out {removed} command line(s) that would have run programs or "
                        "touched files on the server instead of loading data.")


def restore(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    binary = client()
    if not supports_sandbox(binary):
        raise RestoreFailed("The MariaDB client on the server is too old to restore dumps safely "
                            "(it has no --sandbox mode). Rebuild the backend image.")
    map_0900 = not _server_has_0900(t)
    # Password in a private option file, not on the command line.
    fd, cnf = tempfile.mkstemp(dir=ctx.workdir, suffix=".cnf")
    with os.fdopen(fd, "w") as f:
        f.write(f"[client]\npassword=\"{t.password}\"\n")
    os.chmod(cnf, 0o600)
    stream, raw = streams.open_layers(step.path, step.layers)

    def _tick():
        ctx.progress(raw.count / max(size, 1))

    fatal = []

    def _err(line: str):
        m = re.match(r"ERROR \d+ \(\w+\)( at line \d+)?: (.*)", line)
        if m and m.group(1):
            ctx.warn(m.group(2))            # one statement refused; the rest continue
        elif m:
            fatal.append(m.group(2))        # no line number: connection-level failure
        elif line.startswith("ERROR"):
            # e.g. "ERROR : Unknown command '\!'." - refused by the sandbox
            ctx.warn(re.sub(r"^ERROR[\s:]*", "", line))
        # Other output (the client echoing a failed statement between
        # dashed lines) is context, not a separate problem.

    cmd = [binary, f"--defaults-extra-file={cnf}", "--sandbox", "--batch", "--force",
           "--binary-mode", "--local-infile=0", "--max-allowed-packet=1G",
           "--default-character-set=utf8mb4",
           f"--host={t.host}", f"--port={t.port}", f"--user={t.username}", f"--database={t.database}"]
    try:
        code = run_tool(cmd, ctx, stdin_chunks=batched(filter_sql(read_lines(stream), ctx, map_0900)),
                        on_stderr_line=_err, tick=_tick)
    finally:
        stream.close()
        os.remove(cnf)
    if fatal:
        raise RestoreFailed(f"Could not restore into MariaDB: {fatal[0]}")
    if code != 0 and not ctx.warnings:
        raise RestoreFailed(f"The MariaDB client stopped with code {code}.")

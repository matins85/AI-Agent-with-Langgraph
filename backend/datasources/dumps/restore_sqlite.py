"""Restoring SQLite: a database file is unpacked and checked; an SQL dump
(sqlite3 .dump, or plain generic SQL) is replayed statement by statement
into a new file.

Safety: ATTACH / DETACH are refused (an attached file is created or opened
anywhere on this server), and SQLite extensions can't be loaded (off by
default in Python). Statements run inside transactions, committed in
batches, so a large dump doesn't commit row by row.
"""
from __future__ import annotations

import os
import sqlite3

from . import streams
from .base import Ctx, RestoreFailed
from .detect import Step
from .targets import Target

_BATCH = 20000


def _deny_attach(action, *args):
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def restore_file(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    ctx.progress(0, "Unpacking the database file" if step.layers else "Copying the database file")
    streams.copy_out(step.path, step.layers, t.database,
                     on_progress=lambda n: ctx.progress(n / max(size, 1)),
                     should_stop=ctx._should_stop)
    try:
        conn = sqlite3.connect(f"file:{t.database}?mode=ro", uri=True)
        n = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        bad = conn.execute("PRAGMA quick_check(5)").fetchall() \
            if os.path.getsize(t.database) < 2 * 1024 ** 3 else [("ok",)]
        conn.close()
    except sqlite3.DatabaseError as exc:
        raise RestoreFailed(f"The SQLite file can't be opened: {exc}. It may be damaged or incomplete.")
    if bad and bad[0][0] != "ok":
        ctx.warn("The database file has damage: " + "; ".join(r[0] for r in bad))
    if n == 0:
        raise RestoreFailed("The SQLite file holds no tables.")


def _run(conn: sqlite3.Connection, sql: str, ctx: Ctx) -> None:
    """Run one or more complete statements, splitting when there are several."""
    try:
        if not conn.in_transaction and not sql.lstrip().upper().startswith(("BEGIN", "COMMIT", "END")):
            conn.execute("BEGIN")
        conn.execute(sql)
        return
    except sqlite3.ProgrammingError as exc:
        if "one statement at a time" not in str(exc):
            ctx.warn(str(exc))
            return
    except sqlite3.OperationalError as exc:
        if "within a transaction" in str(exc) or "no transaction is active" in str(exc):
            return             # the dump's own BEGIN/COMMIT, inside ours
        ctx.warn(f"{exc} (in: {sql.strip()[:120]})")
        return
    except sqlite3.DatabaseError as exc:
        ctx.warn(f"{exc} (in: {sql.strip()[:120]})")
        return
    # Several statements together: find the first complete one, run it,
    # then the rest.
    start = 0
    for i, ch in enumerate(sql):
        if ch == ";" and sqlite3.complete_statement(sql[start:i + 1]):
            piece = sql[start:i + 1]
            if piece.strip(" \t\r\n;"):
                _run(conn, piece, ctx)
            start = i + 1
    rest = sql[start:]
    if rest.strip(" \t\r\n;"):
        _run(conn, rest, ctx)


def restore_sql(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    conn = sqlite3.connect(t.database, isolation_level=None)
    conn.set_authorizer(_deny_attach)
    stream, raw = streams.open_layers(step.path, step.layers)
    buf, done, bad_bytes = [], 0, False
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            try:
                text = line.decode("utf-8")
            except UnicodeDecodeError:
                text = line.decode("utf-8", "replace")
                if not bad_bytes:
                    bad_bytes = True
                    ctx.warn("Some text in the dump isn't valid UTF-8; those characters were replaced.")
            buf.append(text)
            if ";" in text and sqlite3.complete_statement("".join(buf)):
                _run(conn, "".join(buf), ctx)
                buf = []
                done += 1
                if done % _BATCH == 0:
                    if conn.in_transaction:
                        conn.execute("COMMIT")
                    ctx.check()
                    ctx.progress(raw.count / max(size, 1))
        if "".join(buf).strip():
            _run(conn, "".join(buf), ctx)
        if conn.in_transaction:
            conn.execute("COMMIT")
    finally:
        stream.close()
        conn.close()
    conn = sqlite3.connect(t.database)
    n = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    conn.close()
    if n == 0:
        raise RestoreFailed("No tables were created from this SQL file. "
                            + (next(iter(ctx.warnings), "") or ""))


def restore(step: Step, t: Target, ctx: Ctx, size: int) -> None:
    if step.kind == "sqlite_file":
        restore_file(step, t, ctx, size)
    else:
        restore_sql(step, t, ctx, size)

"""What kind of database dump is this? Decided from the file's contents.

Each check uses a published file-format signature (magic bytes, or the
header line each dump tool writes), never the file name, so a renamed
file is still recognised. Compressed files and zip/tar archives are
looked inside (see streams.py).

The result is a Plan: which database engine to restore into, and the
file(s) to restore, in order.
"""
from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from typing import List, Optional

from . import streams

# PostgreSQL archive header: b"PGDMP", 3 version bytes, int size, offset
# size, then a format byte. Checked on real pg_dump output: it is 1 for a
# custom-format file, and 3 in the toc.dat of BOTH tar and directory
# formats - those two are told apart by what surrounds toc.dat (a tar
# file whose first member is toc.dat, or a folder of data files).
PG_MAGIC = b"PGDMP"
SQLITE_MAGIC = b"SQLite format 3\x00"
MONGO_ARCHIVE_MAGIC = b"\x6d\xe2\x99\x81"           # 0x8199e26d, little-endian
MSSQL_BACKUP_MAGIC = b"TAPE"                         # Microsoft Tape Format (.bak)


class UnsupportedDump(ValueError):
    """A file we can recognise but can't restore, or can't recognise at all."""


@dataclass
class Step:
    kind: str            # e.g. postgres_plain, postgres_custom, mysql_sql, mongo_archive …
    path: str            # file (or folder) to restore from
    layers: List[str] = field(default_factory=list)   # compression to undo while reading
    label: str = ""      # plain description


@dataclass
class Plan:
    engine: str          # postgres / mysql / sqlite / mongodb
    steps: List[Step]
    needs_unpacking: bool = False      # the upload is a zip/tar archive
    archive_layers: List[str] = field(default_factory=list)
    archive_head: bytes = b""
    notes: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return ", ".join(dict.fromkeys(s.label for s in self.steps))


ENGINE_OF = {
    "postgres_plain": "postgres", "postgres_custom": "postgres",
    "postgres_tar": "postgres", "postgres_directory": "postgres",
    "mysql_sql": "mysql",
    "sqlite_file": "sqlite", "sqlite_sql": "sqlite",
    "mongo_archive": "mongodb", "mongo_directory": "mongodb", "mongo_bson": "mongodb",
}
LABELS = {
    "postgres_plain": "PostgreSQL SQL dump",
    "postgres_custom": "PostgreSQL custom-format dump",
    "postgres_tar": "PostgreSQL tar-format dump",
    "postgres_directory": "PostgreSQL directory-format dump",
    "mysql_sql": "MySQL / MariaDB SQL dump",
    "sqlite_file": "SQLite database file",
    "sqlite_sql": "SQLite SQL dump",
    "mongo_archive": "MongoDB archive (mongodump --archive)",
    "mongo_directory": "MongoDB dump folder (mongodump)",
    "mongo_bson": "MongoDB BSON file",
}


def pg_archive_format(head: bytes) -> Optional[str]:
    """'custom' for a custom-format file, 'toc' for the table of contents
    of a tar/directory dump, None if not a PostgreSQL archive."""
    if not head.startswith(PG_MAGIC) or len(head) < 11:
        return None
    return "custom" if head[10] == 1 else "toc"


def _looks_like_bson(head: bytes) -> bool:
    """A BSON document: little-endian length, then typed fields, ending in 0."""
    if len(head) < 5:
        return False
    (size,) = struct.unpack("<i", head[:4])
    if not 5 <= size <= 16 * 1024 * 1024:
        return False
    if size <= len(head) and head[size - 1] != 0:
        return False
    return head[4] in (0x01, 0x02, 0x03, 0x04, 0x05, 0x07, 0x08, 0x09, 0x0A,
                       0x10, 0x11, 0x12, 0x13, 0x7F, 0xFF)


def classify_sql(text: str) -> Optional[str]:
    """Which database wrote this SQL. Uses the header line each dump tool
    writes, then the dialect's own syntax (quoting, COPY blocks, engine
    clauses) when there is no header."""
    t = text[:262144]
    if re.search(r"^--\s*PostgreSQL database (cluster )?dump", t, re.M):
        return "postgres_plain"
    if re.search(r"^--\s*(MySQL|MariaDB) dump", t, re.M):
        return "mysql_sql"
    pg = (len(re.findall(r"^COPY\s+\S+.*FROM\s+stdin;", t, re.M | re.I)) * 3
          + len(re.findall(r"pg_catalog\.set_config\(|SET\s+standard_conforming_strings", t)) * 3
          + len(re.findall(r"::(regclass|text|integer|numeric|timestamp)", t))
          + len(re.findall(r'CREATE\s+(TABLE|SEQUENCE)\s+(public|"\w+")\.', t, re.I)))
    my = (len(re.findall(r"/\*!\d{5}", t)) * 3
          + len(re.findall(r"ENGINE\s*=\s*\w+", t, re.I)) * 3
          + len(re.findall(r"LOCK TABLES `", t)) * 3
          + len(re.findall(r"`\w+`", t)) // 20)
    lite = (len(re.findall(r"^PRAGMA\s+\w+", t, re.M | re.I)) * 3
            + len(re.findall(r"^BEGIN TRANSACTION;", t, re.M)) * 2
            + len(re.findall(r"sqlite_sequence|AUTOINCREMENT", t, re.I)) * 2)
    best = max((pg, "postgres_plain"), (my, "mysql_sql"), (lite, "sqlite_sql"))
    if best[0] > 0:
        return best[1]
    if re.search(r"\b(CREATE\s+TABLE|INSERT\s+INTO)\b", t, re.I):
        # Plain SQL with no dialect marks: SQLite accepts the widest range
        # of generic SQL and needs no server.
        return "sqlite_sql"
    return None


def _classify_head(head: bytes, name: str) -> str:
    """Kind of a single (already decompressed) stream, or raise."""
    fmt = pg_archive_format(head)
    if fmt == "custom":
        return "postgres_custom"
    if fmt == "toc":
        raise UnsupportedDump(
            "This is only the table-of-contents file (toc.dat) of a PostgreSQL directory-format "
            "dump. Upload the whole dump folder, packed as .zip or .tar.gz.")
    if head.startswith(SQLITE_MAGIC):
        return "sqlite_file"
    if head.startswith(MONGO_ARCHIVE_MAGIC):
        return "mongo_archive"
    if head.startswith(MSSQL_BACKUP_MAGIC):
        raise UnsupportedDump(
            "This is a Microsoft SQL Server backup (.bak). Restoring it needs a SQL Server, "
            "which isn't part of this setup. Export the database from SQL Server as a .sql "
            "script, or to CSV, and upload that instead.")
    if b"EXPORT:V" in head[:512]:
        raise UnsupportedDump(
            "This is an Oracle export (.dmp). It can only be read by Oracle's own tools. "
            "Export the data from Oracle as SQL or CSV and upload that instead.")
    for magic, what in streams.UNSUPPORTED_ARCHIVES:
        if head.startswith(magic):
            raise UnsupportedDump(f"{what} archives can't be opened here. Unpack it and upload "
                                  "the file inside, or pack it as .zip or .tar.gz.")
    if _looks_like_bson(head) and name.lower().endswith((".bson", ".bson.gz")):
        return "mongo_bson"
    text = head.decode("utf-8", "ignore")
    kind = classify_sql(text)
    if kind:
        return kind
    if _looks_like_bson(head):
        return "mongo_bson"
    raise UnsupportedDump(
        "This file doesn't look like a database dump this app can restore. Supported: "
        "PostgreSQL (pg_dump: SQL, custom, tar or directory), MySQL / MariaDB (mysqldump), "
        "SQLite (database file or .dump), and MongoDB (mongodump archive or folder), "
        "optionally compressed (gz, bz2, xz, zstd) or packed in zip / tar. "
        "Spreadsheets and CSV files go on the Documents page.")


def detect(path: str, name: str = "") -> Plan:
    """Plan for an uploaded file. Archives (zip/tar) are planned in
    plan_folder() after unpacking; here they come back with needs_unpacking."""
    layers, head = streams.peel(path)
    if not head:
        raise UnsupportedDump("The file is empty.")
    if not layers and head.startswith(streams.ZIP_MAGIC):
        if b"[Content_Types].xml" in head[:4096]:
            raise UnsupportedDump("This is an Office file (Excel/Word), not a database dump. "
                                  "Upload spreadsheets on the Documents page.")
        return Plan(engine="", steps=[], needs_unpacking=True, archive_layers=layers, archive_head=head)
    if streams.is_tar(head):
        first = streams.tar_first_member(head)
        if os.path.basename(first) == "toc.dat":
            # pg_dump --format=tar: pg_restore reads the tar file itself.
            return Plan(engine="postgres", steps=[Step("postgres_tar", path, layers, LABELS["postgres_tar"])])
        return Plan(engine="", steps=[], needs_unpacking=True, archive_layers=layers, archive_head=head)
    kind = _classify_head(head, name or path)
    plan = Plan(engine=ENGINE_OF[kind], steps=[Step(kind, path, layers, LABELS[kind])])
    if kind == "postgres_plain" and "PostgreSQL database cluster dump" in head.decode("utf-8", "ignore"):
        plan.notes.append("This is a whole-server dump (pg_dumpall). All its databases are "
                          "restored into one; tables with the same name in different databases "
                          "will clash. For separate databases, dump each one on its own.")
    return plan


def plan_folder(folder: str) -> Plan:
    """Plan for the contents of an unpacked archive."""
    files = streams.walk_files(folder)
    if not files:
        raise UnsupportedDump("The archive is empty.")
    # A pg_dump directory-format dump: a folder holding toc.dat.
    for f in files:
        if os.path.basename(f) == "toc.dat":
            with open(f, "rb") as fh:
                fmt = pg_archive_format(fh.read(16))
            if fmt:
                d = os.path.dirname(f)
                return Plan(engine="postgres",
                            steps=[Step("postgres_directory", d, [], LABELS["postgres_directory"])])
    # A mongodump folder: <db>/<collection>.bson(.gz) files.
    if any(f.endswith((".bson", ".bson.gz")) for f in files):
        return Plan(engine="mongodb", steps=[Step("mongo_directory", folder, [], LABELS["mongo_directory"])])
    # Otherwise: each file is a dump of its own (e.g. a zip holding one .sql).
    steps, skipped = [], []
    for f in files:
        try:
            layers, head = streams.peel(f)
            if not head:
                continue
            kind = _classify_head(head, f)
        except UnsupportedDump:
            skipped.append(os.path.relpath(f, folder))
            continue
        steps.append(Step(kind, f, layers, LABELS[kind]))
    if not steps:
        raise UnsupportedDump("None of the files in the archive is a database dump this app can "
                              f"restore (found: {', '.join(skipped[:8])}).")
    engines = {ENGINE_OF[s.kind] for s in steps}
    if len(engines) > 1:
        raise UnsupportedDump("The archive holds dumps from different kinds of database "
                              f"({', '.join(sorted(engines))}). Upload each one separately.")
    plan = Plan(engine=engines.pop(), steps=steps)
    if skipped:
        plan.notes.append(f"Skipped files that aren't dumps: {', '.join(skipped[:8])}")
    if len(steps) > 1:
        plan.notes.append(f"{len(steps)} dump files were restored one after another, in name order.")
    return plan

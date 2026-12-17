"""The isolated database each dump is restored into, and its restricted user.

Every restore gets its own database and its own login, created here with
an admin connection. The restore itself, and the agent's later queries,
use only that restricted login, so a dump cannot reach the server, other
databases, roles or files:

  PostgreSQL  role: LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE; owns only
              its database; CONNECT on it is revoked from everyone else.
              Without superuser it cannot run COPY ... PROGRAM, read or write
              server files, ALTER SYSTEM, or create roles.
  MariaDB     user with privileges on its own database only (no FILE, no
              SUPER, no GRANT OPTION).
  MongoDB     user with readWrite on its own database only.
  SQLite      a file of its own under the dump storage folder.
"""
from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass

from django.conf import settings

_SAFE = re.compile(r"^[a-z][a-z0-9_]{2,62}$")


@dataclass
class Target:
    engine: str
    host: str
    port: int
    database: str        # database name, or file path for SQLite
    username: str = ""
    password: str = ""


def name_for(import_id) -> str:
    return "dump_" + str(import_id).replace("-", "")[:16]


def _check(name: str) -> str:
    # Names are generated here, never taken from a user or a dump; the check
    # makes that guarantee explicit before they are put into SQL.
    if not _SAFE.match(name):
        raise ValueError(f"unsafe database name {name!r}")
    return name


# ---------------------------------------------------------------- PostgreSQL
def _pg_admin():
    import psycopg2
    conn = psycopg2.connect(host=settings.DUMP_PG_HOST, port=settings.DUMP_PG_PORT,
                            user=settings.DUMP_PG_ADMIN_USER, password=settings.DUMP_PG_ADMIN_PASSWORD,
                            dbname=settings.DUMP_PG_ADMIN_DB, connect_timeout=15)
    conn.autocommit = True
    return conn


def create_postgres(name: str) -> Target:
    name = _check(name)
    pwd = secrets.token_urlsafe(24)
    conn = _pg_admin()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            cur.execute(f"DROP ROLE IF EXISTS {name}")
            cur.execute(f"CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        f"NOREPLICATION NOBYPASSRLS PASSWORD %s", [pwd])
            cur.execute(f"CREATE DATABASE {name} OWNER {name} ENCODING 'UTF8' TEMPLATE template0")
            cur.execute(f"REVOKE ALL ON DATABASE {name} FROM PUBLIC")
            cur.execute(f"GRANT CONNECT, CREATE, TEMPORARY ON DATABASE {name} TO {name}")
    finally:
        conn.close()
    # Inside the new database: the role owns the public schema (PostgreSQL
    # 15+ no longer lets ordinary users create objects there by default).
    import psycopg2
    c2 = psycopg2.connect(host=settings.DUMP_PG_HOST, port=settings.DUMP_PG_PORT,
                          user=settings.DUMP_PG_ADMIN_USER, password=settings.DUMP_PG_ADMIN_PASSWORD,
                          dbname=name, connect_timeout=15)
    c2.autocommit = True
    try:
        with c2.cursor() as cur:
            cur.execute(f"ALTER SCHEMA public OWNER TO {name}")
    finally:
        c2.close()
    return Target("postgres", settings.DUMP_PG_HOST, settings.DUMP_PG_PORT, name, name, pwd)


# Extensions a dump may ask for that are safe to install for it as admin:
# data types, indexes and functions that work only inside the database.
# Not on the list (never installed for a dump): extensions that read or
# write server files, reach other servers or run untrusted languages
# (adminpack, file_fdw, postgres_fdw, dblink, plpython3u, ...).
SAFE_PG_EXTENSIONS = {
    "postgis", "postgis_raster", "postgis_topology", "postgis_sfcgal",
    "postgis_tiger_geocoder", "address_standardizer", "address_standardizer_data_us",
    "fuzzystrmatch", "pgrouting", "h3", "h3_postgis", "vector", "pg_trgm",
    "uuid-ossp", "pgcrypto", "citext", "hstore", "unaccent", "btree_gin",
    "btree_gist", "cube", "earthdistance", "tablefunc", "intarray", "ltree",
    "isn", "seg", "bloom", "dict_int", "dict_xsyn",
}
_EXT_NAME = re.compile(r"^[a-z0-9_\-]{1,63}$")


def install_pg_extensions(name: str, wanted) -> dict:
    """Install, as admin, the extensions a dump needs (in the schemas it
    names) before the restricted role restores it. Returns what was
    installed, what isn't available on this server, and what isn't allowed."""
    name = _check(name)
    result = {"installed": [], "unavailable": [], "not_allowed": []}
    if not wanted:
        return result
    import psycopg2
    conn = psycopg2.connect(host=settings.DUMP_PG_HOST, port=settings.DUMP_PG_PORT,
                            user=settings.DUMP_PG_ADMIN_USER, password=settings.DUMP_PG_ADMIN_PASSWORD,
                            dbname=name, connect_timeout=15)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM pg_available_extensions")
            available = {r[0] for r in cur.fetchall()}
            for ext, schema in wanted:
                if ext == "plpgsql":
                    continue
                if ext not in SAFE_PG_EXTENSIONS or not _EXT_NAME.match(ext):
                    result["not_allowed"].append(ext)
                    continue
                if ext not in available:
                    result["unavailable"].append(ext)
                    continue
                schema = schema if schema and re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$", schema) else "public"
                cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}" AUTHORIZATION {name}')
                cur.execute(f'CREATE EXTENSION IF NOT EXISTS "{ext}" WITH SCHEMA "{schema}" CASCADE')
                result["installed"].append(ext)
            # Extensions keep settings in their own tables (PostGIS: its list
            # of coordinate systems), and a dump includes any rows added to
            # them. Let this database's restore login write those rows.
            if result["installed"]:
                cur.execute("SELECT unnest(extconfig)::regclass::text FROM pg_extension "
                            "WHERE extname = ANY(%s) AND extconfig IS NOT NULL",
                            [result["installed"]])
                for (table,) in cur.fetchall():
                    cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {name}")
    finally:
        conn.close()
    return result


def drop_postgres(name: str) -> None:
    name = _check(name)
    conn = _pg_admin()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            cur.execute(f"DROP ROLE IF EXISTS {name}")
    finally:
        conn.close()


# ---------------------------------------------------------------- MariaDB
def _mysql_admin():
    import pymysql
    return pymysql.connect(host=settings.DUMP_MYSQL_HOST, port=settings.DUMP_MYSQL_PORT,
                           user="root", password=settings.DUMP_MYSQL_ROOT_PASSWORD,
                           connect_timeout=15, autocommit=True)


def create_mysql(name: str) -> Target:
    name = _check(name)
    pwd = secrets.token_urlsafe(24)
    conn = _mysql_admin()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{name}`")
            cur.execute(f"DROP USER IF EXISTS '{name}'@'%'")
            cur.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
            cur.execute(f"CREATE USER '{name}'@'%%' IDENTIFIED BY %s", [pwd])   # %% = a literal % with parameters
            # Everything inside its own database; nothing server-wide.
            cur.execute(f"GRANT ALL PRIVILEGES ON `{name}`.* TO '{name}'@'%'")
    finally:
        conn.close()
    return Target("mysql", settings.DUMP_MYSQL_HOST, settings.DUMP_MYSQL_PORT, name, name, pwd)


def drop_mysql(name: str) -> None:
    name = _check(name)
    conn = _mysql_admin()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{name}`")
            cur.execute(f"DROP USER IF EXISTS '{name}'@'%'")
    finally:
        conn.close()


# ---------------------------------------------------------------- MongoDB
def _mongo_admin():
    from pymongo import MongoClient
    return MongoClient(host=settings.DUMP_MONGO_HOST, port=settings.DUMP_MONGO_PORT,
                       username=settings.DUMP_MONGO_ROOT_USER,
                       password=settings.DUMP_MONGO_ROOT_PASSWORD,
                       serverSelectionTimeoutMS=15000)


def create_mongo(name: str) -> Target:
    name = _check(name)
    pwd = secrets.token_urlsafe(24)
    client = _mongo_admin()
    try:
        client.drop_database(name)
        admin = client["admin"]
        try:
            admin.command("dropUser", name)
        except Exception:
            pass
        # Created in "admin" (the default sign-in database) with rights on
        # its own database only, so the normal connection settings work.
        admin.command("createUser", name, pwd=pwd, roles=[{"role": "readWrite", "db": name}])
    finally:
        client.close()
    return Target("mongodb", settings.DUMP_MONGO_HOST, settings.DUMP_MONGO_PORT, name, name, pwd)


def drop_mongo(name: str) -> None:
    name = _check(name)
    client = _mongo_admin()
    try:
        client.drop_database(name)
        try:
            client["admin"].command("dropUser", name)
        except Exception:
            pass
    finally:
        client.close()


# ---------------------------------------------------------------- SQLite
def sqlite_path(name: str) -> str:
    folder = os.path.join(settings.DUMP_STORAGE_DIR, "sqlite")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, _check(name) + ".sqlite")


def create_sqlite(name: str) -> Target:
    path = sqlite_path(name)
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    return Target("sqlite", "", 0, path)


def drop_sqlite(name: str) -> None:
    path = sqlite_path(name)
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)


CREATE = {"postgres": create_postgres, "mysql": create_mysql,
          "mongodb": create_mongo, "sqlite": create_sqlite}
DROP = {"postgres": drop_postgres, "mysql": drop_mysql,
        "mongodb": drop_mongo, "sqlite": drop_sqlite}

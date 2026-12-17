"""The whole restore job for one uploaded dump.

    detect -> (unpack an archive) -> create the isolated database ->
    restore -> register it as a data source -> start the schema sync

Progress, the current stage and warnings are written to the
DatabaseImport row as the job goes, so the page can show them. If the job
fails or is cancelled, whatever was half-restored is removed.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
from typing import Optional

from django.conf import settings
from django.utils import timezone

from . import detect, streams, targets
from .base import Cancelled, Ctx, RestoreFailed

logger = logging.getLogger(__name__)


def _restorer(engine: str):
    from . import restore_mongo, restore_mysql, restore_postgres, restore_sqlite
    return {"postgres": restore_postgres, "mysql": restore_mysql,
            "sqlite": restore_sqlite, "mongodb": restore_mongo}[engine]


def workdir_for(import_id) -> str:
    return os.path.join(settings.DUMP_STORAGE_DIR, "work", str(import_id))


def _size_of(path: str) -> int:
    if os.path.isdir(path):
        return sum(os.path.getsize(f) for f in streams.walk_files(path)) or 1
    return os.path.getsize(path) or 1


class _Reporter:
    """Writes progress to the database at most about once a second, and
    checks for a cancel request about every two seconds."""

    def __init__(self, imp):
        self.imp = imp
        self._last_write = 0.0
        self._last_check = 0.0
        self._cancelled = False
        self.stage = ""

    def set(self, status: Optional[str] = None, stage: Optional[str] = None,
            progress: Optional[float] = None, force: bool = False, **extra) -> None:
        from datasources.models import DatabaseImport
        if stage:
            self.stage = stage
        now = time.monotonic()
        if not force and status is None and now - self._last_write < 1.0:
            return
        self._last_write = now
        fields = dict(extra)
        if status:
            fields["status"] = status
        if stage is not None:
            fields["stage"] = stage
        if progress is not None:
            fields["progress"] = round(progress, 4)
        fields["updated_at"] = timezone.now()
        DatabaseImport.objects.filter(pk=self.imp.pk).update(**fields)

    def progress(self, fraction: float, stage: str = "") -> None:
        self.set(stage=stage or None, progress=fraction)

    def should_stop(self) -> bool:
        from datasources.models import DatabaseImport
        now = time.monotonic()
        if not self._cancelled and now - self._last_check > 2.0:
            self._last_check = now
            self._cancelled = DatabaseImport.objects.filter(
                pk=self.imp.pk, cancel_requested=True).exists()
        return self._cancelled


def _unique_name(base: str) -> str:
    from datasources.models import DataSource
    base = (base or "Restored database").strip()[:110]
    name, n = base, 2
    while DataSource.objects.filter(name=name).exists():
        name = f"{base} ({n})"
        n += 1
    return name


def _name_from_file(filename: str) -> str:
    stem = os.path.basename(filename)
    # Drop every extension: "shop_2026.sql.gz" -> "shop_2026"
    while True:
        root, ext = os.path.splitext(stem)
        if not ext or len(ext) > 9:
            break
        stem = root
    return re.sub(r"[_\-.]+", " ", stem).strip() or "Restored database"


def _create_datasource(imp, plan: detect.Plan, t: targets.Target):
    from datasources.models import AccessLevel, DataSource, DataSourceType
    kind = {"postgres": DataSourceType.POSTGRES, "mysql": DataSourceType.MYSQL,
            "sqlite": DataSourceType.SQLITE, "mongodb": DataSourceType.MONGODB}[plan.engine]
    desc = imp.description.strip() or (
        f"Restored from the uploaded dump file \"{imp.original_filename}\" "
        f"({plan.label}) on {timezone.now():%Y-%m-%d}.")
    ds = DataSource(
        name=_unique_name(imp.name or _name_from_file(imp.original_filename)),
        description=desc,
        type=kind,
        access_level=AccessLevel.READ_ONLY,
        host=t.host if plan.engine != "sqlite" else "",
        port=t.port or None,
        database_name=t.database if plan.engine != "sqlite" else "",
        username=t.username,
        password=t.password,
        connection_string=f"sqlite:///{t.database}" if plan.engine == "sqlite" else "",
        extra_options={"restored_from_import": str(imp.pk), "restored_engine": plan.engine,
                       "restored_name": targets.name_for(imp.pk)},
        is_active=True,
        last_connection_status="ok",
    )
    ds.save()
    # A dump is the uploader's own data: only they can query it until an
    # admin opens it to others (Data sources -> allowed users).
    ds.allowed_users.add(imp.created_by)
    return ds


def run_import(import_id) -> None:
    from datasources.models import DatabaseImport, ImportStatus
    try:
        imp = DatabaseImport.objects.get(pk=import_id)
    except DatabaseImport.DoesNotExist:
        return
    if imp.status != ImportStatus.QUEUED:
        return
    rep = _Reporter(imp)
    work = workdir_for(imp.pk)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    created: Optional[targets.Target] = None
    engine = ""
    rep.set(status=ImportStatus.DETECTING, stage="Checking what kind of dump this is",
            progress=0, started_at=timezone.now(), error="", warnings=[], warning_count=0)
    try:
        if not imp.file_path or not os.path.exists(imp.file_path):
            raise RestoreFailed("The uploaded file is missing on the server. Upload it again.")
        plan = detect.detect(imp.file_path, imp.original_filename)
        if plan.needs_unpacking:
            rep.set(status=ImportStatus.PREPARING, stage="Unpacking the archive", progress=0, force=True)
            folder = os.path.join(work, "unpacked")
            streams.extract_archive(imp.file_path, plan.archive_layers, plan.archive_head, folder,
                                    on_progress=lambda n: rep.progress(n / max(imp.size_bytes, 1)),
                                    should_stop=rep.should_stop)
            plan = detect.plan_folder(folder)
        engine = plan.engine
        rep.set(stage=f"Found: {plan.label}", detected_format=plan.label[:64], engine=engine, force=True)

        created = targets.CREATE[engine](targets.name_for(imp.pk))
        rep.set(status=ImportStatus.RESTORING, stage="Restoring", progress=0,
                target_database=created.database[:128], force=True)
        ctx = Ctx(rep.progress, rep.should_stop, work)
        restorer = _restorer(engine)
        for i, step in enumerate(plan.steps, 1):
            if len(plan.steps) > 1:
                rep.set(stage=f"Restoring file {i} of {len(plan.steps)}", force=True)
            restorer.restore(step, created, ctx, _size_of(step.path))
            ctx.check()

        rep.set(status=ImportStatus.FINISHING, stage="Setting up the data source", progress=1, force=True)
        ds = _create_datasource(imp, plan, created)
        warnings = [f"{msg} (×{n})" if n > 1 else msg for msg, n in ctx.warnings.items()]
        notes = plan.notes + ctx.info
        rep.set(status=ImportStatus.READY, force=True, finished_at=timezone.now(),
                stage=("Ready. " + " ".join(notes))[:300] if notes else "Ready",
                datasource=ds, warnings=warnings[:40], warning_count=ctx.warning_count)
        from datasources.tasks import sync_schema
        sync_schema.delay(str(ds.id))
        if not settings.DUMP_KEEP_FILE_AFTER_RESTORE:
            _remove_file(imp.file_path)
    except Cancelled:
        _drop_quietly(engine, imp.pk)
        _remove_file(imp.file_path)
        rep.set(status=ImportStatus.CANCELLED, stage="Cancelled", force=True,
                finished_at=timezone.now())
    except (detect.UnsupportedDump, RestoreFailed) as exc:
        _drop_quietly(engine, imp.pk)
        rep.set(status=ImportStatus.FAILED, stage="Failed", error=str(exc)[:2000], force=True,
                finished_at=timezone.now())
    except OSError as exc:
        _drop_quietly(engine, imp.pk)
        msg = ("The server ran out of disk space while restoring. Free some space and try again."
               if getattr(exc, "errno", None) == 28 else f"A file problem stopped the restore: {exc}")
        rep.set(status=ImportStatus.FAILED, stage="Failed", error=msg, force=True,
                finished_at=timezone.now())
    except Exception as exc:
        logger.exception("Dump restore %s failed", imp.pk)
        _drop_quietly(engine, imp.pk)
        rep.set(status=ImportStatus.FAILED, stage="Failed", force=True, finished_at=timezone.now(),
                error=_plain_error(exc))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _plain_error(exc: Exception) -> str:
    text = str(exc)
    if any(k in text for k in ("Connection refused", "could not connect", "Can't connect",
                               "ServerSelectionTimeout", "Name or service not known",
                               "nodename nor servname")):
        return ("The database server for this kind of dump isn't reachable. Check that its "
                "service is running (see README: database dumps), then retry.")
    return f"The restore stopped unexpectedly ({type(exc).__name__}: {text[:300]}). Details are in the server log."


def _drop_quietly(engine: str, import_id) -> None:
    if not engine:
        return
    try:
        targets.DROP[engine](targets.name_for(import_id))
    except Exception:
        logger.warning("Could not remove the half-restored database for %s", import_id, exc_info=True)


def _remove_file(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        logger.warning("Could not remove %s", path, exc_info=True)

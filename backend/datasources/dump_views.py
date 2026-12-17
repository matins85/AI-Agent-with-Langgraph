"""Uploading a database dump (in resumable pieces) and following its restore.

    POST   /datasources/imports/                 start, or resume an unfinished upload
    GET    /datasources/imports/                 your recent imports
    GET    /datasources/imports/<id>             one import (status, progress, warnings)
    PUT    /datasources/imports/<id>/chunk?offset=N   one piece of the file (raw bytes),
           with header X-Chunk-SHA256 (hex) so a damaged piece is detected and re-sent
    POST   /datasources/imports/<id>/complete    all pieces sent: start the restore
    POST   /datasources/imports/<id>/cancel      stop uploading or restoring
    POST   /datasources/imports/<id>/retry       restore again after a failure
    DELETE /datasources/imports/<id>             remove a finished / failed import

The file is written straight to disk piece by piece; nothing is held in
memory. Pieces must arrive in order: a piece that was already received
(e.g. resent after a lost reply) is accepted without writing it twice.
"""
from __future__ import annotations

import hashlib
import os
import shutil

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import DatabaseImport, ImportStatus


class DatabaseImportSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    datasource_name = serializers.SerializerMethodField()
    chunk_size = serializers.SerializerMethodField()

    class Meta:
        model = DatabaseImport
        fields = ["id", "name", "description", "original_filename", "size_bytes", "received_bytes",
                  "status", "status_label", "stage", "progress", "detected_format", "engine",
                  "warnings", "warning_count", "error", "datasource", "datasource_name",
                  "chunk_size", "created_at", "started_at", "finished_at", "updated_at"]
        read_only_fields = fields

    def get_datasource_name(self, obj):
        return obj.datasource.name if obj.datasource_id else None

    def get_chunk_size(self, obj):
        return settings.DUMP_CHUNK_BYTES


def _upload_dir() -> str:
    d = os.path.join(settings.DUMP_STORAGE_DIR, "uploads")
    os.makedirs(d, exist_ok=True)
    return d


def _mine(request):
    return DatabaseImport.objects.filter(created_by=request.user)


def _size_text(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024


class ImportListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        qs = _mine(request).select_related("datasource")[:30]
        return Response(DatabaseImportSerializer(qs, many=True).data)

    def post(self, request):
        data = request.data
        filename = str(data.get("filename") or "").strip()[:512]
        try:
            size = int(data.get("size"))
        except (TypeError, ValueError):
            return Response({"detail": "The file size is missing."}, status=400)
        if not filename or size <= 0:
            return Response({"detail": "Choose a file that isn't empty."}, status=400)
        if size > settings.DUMP_MAX_BYTES:
            return Response({"detail": f"The file is {_size_text(size)}; the limit is "
                                       f"{_size_text(settings.DUMP_MAX_BYTES)} (DUMP_MAX_GB)."}, status=400)
        fingerprint = str(data.get("fingerprint") or "")[:600]

        # Resume: the same file (name, size, date) whose upload stopped part-way.
        if fingerprint:
            existing = _mine(request).filter(fingerprint=fingerprint, size_bytes=size,
                                             status=ImportStatus.UPLOADING).first()
            if existing and existing.file_path and os.path.exists(existing.file_path):
                on_disk = os.path.getsize(existing.file_path)
                if on_disk != existing.received_bytes:
                    existing.received_bytes = min(on_disk, existing.received_bytes)
                    existing.save(update_fields=["received_bytes", "updated_at"])
                return Response(DatabaseImportSerializer(existing).data, status=200)

        folder = _upload_dir()
        free = shutil.disk_usage(folder).free
        if free < size + settings.DUMP_MIN_FREE_BYTES:
            return Response({"detail": f"Not enough disk space on the server: the file needs "
                                       f"{_size_text(size)}, {_size_text(free)} is free (and some "
                                       "must stay free for the restore)."}, status=507)
        imp = DatabaseImport.objects.create(
            created_by=request.user, original_filename=filename, size_bytes=size,
            fingerprint=fingerprint, name=str(data.get("name") or "").strip()[:128],
            description=str(data.get("description") or "").strip(),
            stage="Uploading")
        imp.file_path = os.path.join(folder, f"{imp.pk}.upload")
        open(imp.file_path, "wb").close()
        imp.save(update_fields=["file_path"])
        return Response(DatabaseImportSerializer(imp).data, status=201)


class ImportDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        imp = get_object_or_404(_mine(request).select_related("datasource"), pk=pk)
        return Response(DatabaseImportSerializer(imp).data)

    def delete(self, request, pk):
        imp = get_object_or_404(_mine(request), pk=pk)
        if imp.status in DatabaseImport.ACTIVE:
            return Response({"detail": "Cancel the restore first."}, status=409)
        if imp.file_path and os.path.exists(imp.file_path):
            os.remove(imp.file_path)
        # A restore that never became a data source may have left a database.
        if not imp.datasource_id and imp.engine:
            from .tasks import drop_restored_database
            from .dumps.targets import name_for
            drop_restored_database.delay(imp.engine, name_for(imp.pk))
        imp.delete()
        return Response(status=204)


class ImportChunkView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def put(self, request, pk):
        try:
            offset = int(request.query_params.get("offset", ""))
        except ValueError:
            return Response({"detail": "Missing offset."}, status=400)
        length = int(request.META.get("CONTENT_LENGTH") or 0)
        if length <= 0 or length > 4 * settings.DUMP_CHUNK_BYTES:
            return Response({"detail": "Each piece must be between 1 byte and "
                                       f"{_size_text(4 * settings.DUMP_CHUNK_BYTES)}."}, status=400)
        expected = request.headers.get("X-Chunk-SHA256", "").strip().lower()
        raw = request._request            # read the body as a stream, in pieces
        with transaction.atomic():
            imp = get_object_or_404(_mine(request).select_for_update(), pk=pk)
            if imp.status != ImportStatus.UPLOADING:
                return Response({"detail": "This upload is no longer open."}, status=409)
            if offset + length > imp.size_bytes:
                return Response({"detail": "The piece goes past the end of the file."}, status=400)
            if offset + length <= imp.received_bytes:
                # Already have it (sent again after a lost reply): nothing to write.
                while raw.read(1024 * 1024):
                    pass
                return Response({"received_bytes": imp.received_bytes})
            if offset != imp.received_bytes:
                return Response({"detail": "Out of order.", "received_bytes": imp.received_bytes},
                                status=409)
            digest, written = hashlib.sha256(), 0
            with open(imp.file_path, "r+b") as f:
                f.seek(offset)
                while True:
                    block = raw.read(1024 * 1024)
                    if not block:
                        break
                    digest.update(block)
                    f.write(block)
                    written += len(block)
                if written != length or (expected and digest.hexdigest() != expected):
                    f.truncate(offset)
                    return Response({"detail": "This piece arrived damaged; send it again.",
                                     "received_bytes": imp.received_bytes}, status=422)
            imp.received_bytes = offset + written
            imp.progress = imp.received_bytes / imp.size_bytes
            imp.save(update_fields=["received_bytes", "progress", "updated_at"])
        return Response({"received_bytes": imp.received_bytes})


class ImportCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        with transaction.atomic():
            imp = get_object_or_404(_mine(request).select_for_update(), pk=pk)
            if imp.status != ImportStatus.UPLOADING:
                return Response(DatabaseImportSerializer(imp).data)
            if imp.received_bytes != imp.size_bytes or os.path.getsize(imp.file_path) != imp.size_bytes:
                return Response({"detail": "The upload isn't complete yet.",
                                 "received_bytes": imp.received_bytes}, status=409)
            imp.status = ImportStatus.QUEUED
            imp.stage = "Waiting for the restore worker"
            imp.progress = 0
            imp.save(update_fields=["status", "stage", "progress", "updated_at"])
        from .tasks import restore_database_dump
        task = restore_database_dump.delay(str(imp.pk))
        DatabaseImport.objects.filter(pk=imp.pk).update(task_id=task.id or "")
        imp.refresh_from_db()
        return Response(DatabaseImportSerializer(imp).data, status=202)


class ImportCancelView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        with transaction.atomic():
            imp = get_object_or_404(_mine(request).select_for_update(), pk=pk)
            if imp.status in (ImportStatus.UPLOADING, ImportStatus.QUEUED):
                # Not started restoring: stop right here.
                if imp.file_path and os.path.exists(imp.file_path):
                    os.remove(imp.file_path)
                imp.status = ImportStatus.CANCELLED
                imp.stage = "Cancelled"
                imp.finished_at = timezone.now()
                imp.save(update_fields=["status", "stage", "finished_at", "updated_at"])
            elif imp.status in DatabaseImport.ACTIVE:
                # Restoring: the worker sees this within a few seconds, stops
                # the restore and removes what was half-restored.
                imp.cancel_requested = True
                imp.stage = "Cancelling…"
                imp.save(update_fields=["cancel_requested", "stage", "updated_at"])
        return Response(DatabaseImportSerializer(imp).data)


class ImportRetryView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        with transaction.atomic():
            imp = get_object_or_404(_mine(request).select_for_update(), pk=pk)
            if imp.status not in (ImportStatus.FAILED, ImportStatus.CANCELLED):
                return Response({"detail": "Only a failed or cancelled restore can be retried."}, status=409)
            if not imp.file_path or not os.path.exists(imp.file_path) \
                    or os.path.getsize(imp.file_path) != imp.size_bytes:
                return Response({"detail": "The uploaded file is no longer on the server. "
                                           "Upload it again."}, status=409)
            imp.status = ImportStatus.QUEUED
            imp.stage = "Waiting for the restore worker"
            imp.progress = 0
            imp.error = ""
            imp.cancel_requested = False
            imp.save(update_fields=["status", "stage", "progress", "error", "cancel_requested", "updated_at"])
        from .tasks import restore_database_dump
        restore_database_dump.delay(str(imp.pk))
        return Response(DatabaseImportSerializer(imp).data, status=202)

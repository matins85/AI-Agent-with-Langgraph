# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /code

# System dependencies — build tools, misc runtime libs, and the tools that
# restore uploaded database dumps:
#   * PostgreSQL client (psql, pg_restore) from the PostgreSQL project's own
#     repository, newest version available: pg_restore can only read dumps
#     made by the same or an older PostgreSQL, so the newest one reads them all.
#   * MariaDB client (restores MySQL / MariaDB dumps; --sandbox mode needed).
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
         https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
         > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && PG_CLIENT=$(apt-cache search --names-only '^postgresql-client-[0-9]+$' | awk '{print $1}' | sort -V | tail -1) \
    && echo "Installing $PG_CLIENT" \
    && apt-get install -y --no-install-recommends \
         gcc \
         g++ \
         "$PG_CLIENT" \
         mariadb-client \
         libpq-dev \
         netcat-openbsd \
         git \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# Non-root user
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /code

# Python deps — copy requirements first for layer caching
COPY requirements.txt .

# ------------------------------------------------------------------
# CPU-only torch BEFORE the main requirements.
#
# sentence-transformers depends on torch. Default pypi torch on Linux
# pulls the full NVIDIA CUDA 13 stack (nvidia-cublas ~513 MB, cudnn,
# cusparselt, nvshmem, nvjitlink, ...) — ~3 GB of wheels we don't use
# because we run on CPU inside Docker. The massive downloads also
# fail frequently on slow / flaky networks with BrokenPipeError.
#
# Pinning the PyTorch CPU index gives us a ~200 MB CPU wheel and
# zero CUDA packages. sentence-transformers then sees torch is
# already satisfied and does not re-resolve it.
# ------------------------------------------------------------------
RUN pip install --no-cache-dir \
    --index-url https://download.pytorch.org/whl/cpu \
    "torch>=2.2,<3"

RUN pip install --no-cache-dir -r requirements.txt

# Entrypoint
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && chown appuser:appuser /entrypoint.sh

# Project files
COPY --chown=appuser:appuser . .

USER appuser

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]

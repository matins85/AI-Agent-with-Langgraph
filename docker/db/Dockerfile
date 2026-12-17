# The app's PostgreSQL: pgvector (for embeddings) plus PostGIS, so database
# dumps that use map data (geometry / geography columns) restore completely.
# The base image already has the PostgreSQL project's package repository,
# so PostGIS for this exact PostgreSQL version installs from there.
FROM pgvector/pgvector:pg16

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
         "postgresql-${PG_MAJOR}-postgis-3" \
         "postgresql-${PG_MAJOR}-postgis-3-scripts" \
    && rm -rf /var/lib/apt/lists/*

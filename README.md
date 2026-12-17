# AI Data Agent

Ask questions about your data in plain language and get plain-language answers,
tables, charts and maps. The agent works over connected databases (PostgreSQL,
Neon, MySQL, SQL Server, SQLite, MongoDB), uploaded spreadsheets and uploaded
documents. It can also make changes to data, but only after you approve them.

Built with Django + LangGraph on the backend and React on the frontend. It runs
on local models through Ollama, hosted models (Groq or any OpenAI-compatible
API, OpenAI, Anthropic, Google), or a mix of both, one model per job.

---

## What it can do

**Answer questions about your data**
- Understands questions by meaning, without keyword lists. It works out what you
  are asking about, which conditions apply, what to calculate and how to group it.
- Finds the right tables, and the right data source when you have several. When
  two sources are too close to call it tries both; if both have different data,
  it asks you which one you mean.
- Joins tables through links it discovers in your data (see
  [How the agent understands your data](#how-the-agent-understands-your-data)),
  so it can, for example, find records by a person's name when a table only
  stores that person's id.
- Splits big questions. When a question asks for several different results
  (say, details per record *and* overall totals), it writes several labelled
  queries in one request, runs each, and answers every part under its own heading.
- Explains how it read your question in one plain sentence, so you can correct it.
- Answers in plain language: no SQL, table names, column names or internal ids.

**Charts and maps**
- Any chart type you ask for (bar, line, pie, area, scatter and more), designed
  from the real result columns.
- Maps of every kind: points, clusters, heat maps, areas (polygons) and filled
  region maps. Coordinates are detected from the values, and shapes can be read
  from GeoJSON, WKT or WKB. Region names can be matched to imported boundaries.

**Ask you instead of guessing**
- When a word in your question matches nothing in the data, it asks what you
  meant and shows the closest real values as options.
- Your reply is read by meaning. A pick from the options, your own explanation,
  a question about its question, or a brand-new request are each handled
  correctly.

**Make changes, with approval** (human in the loop)
- Add, edit or delete records, documents, data sources or conversations by
  asking in plain language.
- Nothing changes until you approve. The card shows exactly what will change
  and how many records are affected, and lets you edit the change first.

**Conversations**
- A ChatGPT-style sidebar: start a **New chat**, reopen past conversations
  (grouped by Today, Yesterday, Previous 7 days and so on), rename, pin or delete them.
- The agent remembers everything within a conversation, including the
  questions it asked you. A new conversation starts fresh and never uses what
  was said in another one.

**Restore a database from a dump file**
- On the Data sources page, upload a dump (any size) and it becomes a data
  source: PostgreSQL, MySQL / MariaDB, SQLite or MongoDB, compressed or not
  (see [Restoring a database dump](#restoring-a-database-dump)).

**Uploads**
- Excel (.xlsx, .xls), CSV, TSV, JSON and Parquet files become real tables
  that you can query like a database (see [Uploading files](#uploading-files)).
- PDFs and other documents are split into passages and searched by meaning.

**Activity log for every answer**
- Each answer saves a short trace: how the question was understood, which
  tables and links were used, the queries written, what came back, and any
  step that failed or was retried. See `show_traces` below.

---

## Stack

**Backend** (`backend/`)
- Django 5, Django REST Framework, JWT authentication
- PostgreSQL 16 with **pgvector** (embeddings for tables, columns and documents)
- Redis (Celery broker and cache)
- Celery workers: `priority`, `default`, `analytics`, `ingest`, `maintenance`, plus beat
- LangGraph (agent flow) and LangChain (model access)
- Server-Sent Events: the answer and the agent's steps stream as they happen
- Served by uvicorn (ASGI)

**Frontend** (`frontend/`)
- Vite, React 18, TypeScript
- Ant Design components
- Zustand (chat and auth state), TanStack Query (server data), React Router 7
- `react-markdown` + `remark-gfm` for answers
- Recharts for charts; Leaflet + `react-leaflet` (with marker clustering and heat maps) for maps
- A fetch-based SSE client (sends the Authorization header)

---

## Project layout

```
ChatBot/
├── backend/
│   ├── chatbot_server/     # Django project: settings, celery, urls, asgi
│   ├── accounts/           # User model
│   ├── authentication/     # JWT login / register / refresh
│   ├── agents/             # LangGraph agent, streaming, model factory
│   │   ├── nodes/          # Agent steps (understanding, retrieval, charts, changes…)
│   │   ├── rag/            # Table search, query writing, document search
│   │   └── management/commands/   # Diagnostics (see below)
│   ├── datasources/        # Data sources, schema intelligence, links, maps
│   │   └── connectors/     # SQL (Postgres/MySQL/SQL Server/SQLite), MongoDB, REST
│   ├── conversations/      # Conversations, messages, steps, approval requests
│   ├── documents/          # Uploads: sheet_reader (spreadsheets), text pipeline
│   ├── llm_models/         # Model registry and health checks
│   ├── audit/              # Audit log
│   ├── common/             # Shared helpers (e.g. jsonsafe)
│   ├── Dockerfile, entrypoint.sh, requirements.txt, .env.sample
├── frontend/
│   └── src/
│       ├── components/     # chat/, layout/ (sidebar, conversation list),
│       │                   # analytics/ (charts, maps, tables), approval/, …
│       ├── hooks/          # useChatStream
│       ├── lib/            # api, sse, theme
│       ├── pages/          # Chat, DataSources, Models, Documents, Settings, Login
│       ├── stores/         # authStore, chatStore
│       └── types/
├── docker-compose.dev.yml
├── Makefile                # Shortcuts (make help)
└── rebuild.sh              # Full rebuild that keeps your database
```

---

## Quick start

### 1. Prerequisites

- Docker and Docker Compose
- Ollama on the host (http://localhost:11434), if you use local models:
  ```bash
  ollama pull nomic-embed-text    # embeddings (required for meaning search)
  ollama pull qwen2.5:7b-instruct # or another chat model
  ```
- Optional: an API key for Groq or another hosted provider. It is much faster
  than local models for the steps that run on every message (see
  [Choosing models](#choosing-models)).

### 2. Configure

```bash
cp backend/.env.sample backend/.env
# Generate a key for FIELD_ENCRYPTION_KEY (used to encrypt data-source passwords):
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Edit backend/.env: set SECRET_KEY and FIELD_ENCRYPTION_KEY
```

### 3. Start everything

```bash
docker compose -f docker-compose.dev.yml up --build
# or: make up
```

| Container | What it is | Port |
|---|---|---|
| `chatbot_db` | PostgreSQL 16 + pgvector | **5433** on your machine (`DB_HOST_PORT`) → 5432 inside |
| `chatbot_redis` | Redis 7 | 6379 |
| `chatbot_web` | Django API (uvicorn) | **8000** |
| `chatbot_celery_worker` | Background jobs (sync, enrichment, health checks) | – |
| `chatbot_celery_ingest` | Upload processing | – |
| `chatbot_celery_beat` | Scheduled jobs | – |
| `chatbot_celery_restore` | Restores uploaded database dumps (one at a time, no time limit) | – |
| `chatbot_dump_mysql` | MariaDB 11.4: MySQL / MariaDB dumps are restored here | internal only |
| `chatbot_dump_mongo` | MongoDB 7: MongoDB dumps are restored here | internal only |
| `chatbot_flower` | Celery monitor | 5555 |
| `chatbot_frontend` | Vite dev server | 5173 |

### 4. Set up the database and an admin user

```bash
docker compose -f docker-compose.dev.yml exec web python manage.py migrate
docker compose -f docker-compose.dev.yml exec web python manage.py createsuperuser
# or: make migrate && make superuser
```

### 5. Open the app

- App: http://localhost:5173
- Admin: http://localhost:8000/admin/
- API docs: http://localhost:8000/swagger/ (also `/redoc/`)
- Flower: http://localhost:5555

> Running the frontend **outside** Docker? `frontend/.env` must point at the
> API: `VITE_API_BASE_URL=http://localhost:8000` (the sample file says 8002).

### 6. Add models, then data

1. **Models** page (or admin): add a model for each role (see below).
2. **Data sources** page: connect a database and press **Sync**.
3. **Documents** page: upload spreadsheets or documents.
4. Ask a question in **Chat**.

---

## Choosing models

Each job in the agent has a **role**, and each role uses the healthiest model
you assigned to it:

| Role | Used for | What it needs |
|---|---|---|
| `routing` | Understanding every message; chart design; classifying change requests; checking answers; auto-describing tables | **Fast.** It runs on every message before anything else |
| `sql` | Writing database queries | **Accurate**, with enough per-minute allowance for ~5,000-token requests |
| `reasoning` | Writing the answer | Good writing; reads the results |
| `embedding` | Meaning search over tables, columns and documents | An embedding model (e.g. `nomic-embed-text`, 768 dimensions) |
| `vision` | Schema enrichment (describing tables and columns) | Any capable chat model; runs in the background |
| `validation` | Optional answer checking | Fast |

Practical advice:
- **Put `routing` on a fast hosted model** (for example a small Groq model).
  Local models on a laptop take about 10 seconds per message for this step.
  Check with `python manage.py time_routing "your question"`.
- **Hosted per-minute limits are counted per model.** Giving `routing` and
  `sql` different models stops them using up each other's allowance.
- **Free hosted plans are tight.** Groq's free gpt-oss-120b allows 8,000 tokens
  per minute, which is why the query-writing request is capped at 5,000
  (`AGENT_SQL_PROMPT_MAX_TOKENS`). On a bigger plan, raise it to 10,000–12,000
  so more tables fit in each request.
- Local Ollama models can be added as **OpenAI-compatible**
  (`http://host.docker.internal:11434/v1`, API key `ollama`) when you need
  settings only that format supports, such as `AGENT_REASONING_EFFORT=routing:low` for gpt-oss.

---

## How the agent understands your data

When you **sync** a data source, the agent builds "schema intelligence":

1. **Introspection.** Tables, columns, types, keys, row counts and column
   statistics (empty rate, distinct values, common values, ranges).
2. **Enrichment.** A model writes a plain description of every table and
   column (`vision` role, in the background). Uploads are enriched automatically.
3. **Fingerprints.** Embeddings of tables and columns, built from names,
   meanings and real values, so "creator category" can be matched to the
   right column even when it has a different name (`index_columns`).
4. **Links.** How tables connect, found from the data even when the database
   declares nothing (MongoDB never does). A column is checked as a possible
   link when:
   - its name resembles another table's name, **or**
   - its written meaning names another table, **or**
   - its values have the same shape as another table's long unique ids.

   A link is only kept when at least 80% of real values actually match
   (`discover_links`).

None of this uses fixed word lists: it comes from names, descriptions and real values.

---

## How a question is answered

1. **Load context.** The conversation so far (this conversation only).
2. **Guardrails.** Input checks.
3. **Understand** (`routing` model). Intent (question, analytics, change,
   chit-chat, or needs clarifying), a standalone version of the question, the
   subjects, filters, measures and grouping, whether a chart was asked for,
   and, if the agent had asked you something, whether your message answers it.
4. **Find data.** Meaning search for tables and concepts, extra tables that
   link the chosen ones, then a choice of data source.
5. **Write queries** (`sql` model). One request with the relevant tables,
   their meanings, example values and links. When not everything fits, tables
   linked to the best matches are kept before unrelated ones. The reply may be
   one query or several labelled parts.
6. **Run and recover.** Each query runs read-only with a time limit. If one
   fails, the retry is told exactly what went wrong using the saved schema:
   the real table and column names, column types, which table holds a column,
   links to join through, and the rule broken. If a query returns nothing, it
   is retried once with that fact.
7. **Charts and maps** if asked for or useful. They have their own time limit,
   so a slow chart never holds up the answer.
8. **Answer** (`reasoning` model), streamed word by word, with the results of
   every part. If the data couldn't be looked up, it says so and why; it never
   claims that data doesn't exist.
9. **Save** the message, its tables and charts, and its activity log.

Changes take a separate path: understand → plan the change and preview the
affected records → **your approval** → run → confirm what changed.

---

## Uploading files

Spreadsheets become real tables in the app's own database (schema `uploads`).
The reader handles messy, real-world files:

- **Title rows and notes above the table.** The header row is found from how
  wide the rows are. A sheet with no header gets position names.
- **Every sheet** that holds a table is imported as its own table; notes-only
  sheets are skipped.
- **Column types are only set when every value fits.** Codes with leading zeros
  (00123), mixed columns, and ambiguous dates such as 02/11/2026 stay exactly as
  typed. Whole numbers stay whole even with blank cells. Very large numbers use a type that fits them.
- **CSV/TSV:** the text encoding and separator (`,` `;` tab `|`) are detected,
  and uneven rows are padded.
- **JSON:** nested objects are flattened into columns and lists kept as JSON.
- **Very wide sheets:** the first 300 columns become columns and the rest are
  kept together in one JSON column, so nothing is lost (Postgres limits a row to about 8 KB).
- Empty cells, empty dates, hidden null characters, non-English and duplicate
  headers are all handled.
- Re-uploading the same file replaces its old tables instead of duplicating them.

Good to know: a TOTAL row at the bottom of a sheet is imported as an ordinary
row. Amounts written with symbols or local formats (₦3,400.50, 1.234,50) stay
as text; the agent can still work with them.

---

## Restoring a database dump

**Data sources → Restore from a dump.** Choose the file, optionally give it a
name and a short description, and it uploads and restores in the background.
The result is a normal data source the agent can query (visible only to the
person who uploaded it until an admin opens it up).

**What can be restored** (recognised from the file's contents, not its name):

| Database | Dump formats |
|---|---|
| PostgreSQL | `pg_dump` plain SQL, custom (`-Fc`), tar (`-Ft`), directory (`-Fd`, packed as zip/tar); `pg_dumpall` |
| MySQL / MariaDB | `mysqldump` / `mariadb-dump` SQL (MySQL 8 specifics are adapted for MariaDB) |
| SQLite | the database file itself, or a `.dump` / plain SQL script |
| MongoDB | `mongodump --archive` (with or without `--gzip`), or a dump folder packed as zip/tar |

Any of them may be compressed (gzip, bzip2, xz, zstd) or packed in zip / tar.
Not supported: SQL Server `.bak` and Oracle `.dmp` (they need their own
servers); the app says so and suggests exporting as SQL instead.

**Large files.** The browser sends the file in 8 MB pieces with a checksum
each. A damaged piece is sent again; if the connection drops or the page is
reloaded, choosing the same file again continues where it stopped. Nothing is
held in memory on the server. Keep the tab open while the file uploads; the
restore itself runs on the server and needs no open tab.

**How it is restored.** Each dump gets its own database and its own
restricted login (PostgreSQL dumps go into the app's Postgres; MySQL and
MongoDB dumps into the `dumpmysql` / `dumpmongo` services). The restore and
all later queries use only that login, so a dump cannot reach the server,
other databases, roles or files. Client commands written into SQL dumps
(`\!` shell, file reads/writes, `\copy`, `system`, `source`) are left out,
and the MariaDB client runs in `--sandbox` mode. Statements the database
refuses are skipped and listed ("N statements were skipped").

**Progress, cancel, retry.** Each restore shows its stage and progress. Cancel
stops it and removes what was half-restored. A failed restore can be retried
when the file was recognised. Deleting the data source deletes its restored
database too.

**Disk space.** Uploads and restored data live in Docker volumes. On macOS
these sit inside Docker Desktop's disk image (Settings → Resources → Disk
usage limit); give it room for the dump plus the restored database. The
uploaded file is deleted after a successful restore unless
`DUMP_KEEP_FILE_AFTER_RESTORE=1`.

---

## Safety

- **Reads can't change data.** Every read runs in a read-only transaction, and
  a "read" made of several statements is refused.
- **Time limits.** Each query stops after `AGENT_QUERY_TIMEOUT_S` seconds (SQL
  and MongoDB alike).
- **Changes need approval** (`AGENT_REQUIRE_APPROVAL_FOR_MUTATIONS`), and a
  change to data must target specific records unless you ask for all of them.
- **Permissions.** Each data source can be limited to chosen users, and each person sees only the documents they uploaded.
- **Encrypted credentials.** Data-source passwords are stored encrypted (`FIELD_ENCRYPTION_KEY`).
- **Nothing is remembered across conversations.** The answer cache, saved
  example queries and saved word meanings are all off by default (see settings).

---

## Diagnostics and maintenance

Run these inside the web container
(`docker compose -f docker-compose.dev.yml exec web python manage.py <command>`):

| Command | What it does |
|---|---|
| `show_traces -n 5` | The activity log of recent answers: understanding, tables, links, queries, results, retries, failures. Add `--question "<words>"` to filter. **Start here when an answer is wrong.** |
| `diagnose_question "<question>" --user <you>` | Walks one question through table matching, source choice, query writing and running |
| `time_routing "<question>"` | Times the `routing` model and reports rate limits or slow replies |
| `discover_links` | Finds and lists verified links between tables. Run after a sync or schema change |
| `index_columns` | Rebuilds table and column fingerprints for meaning search |
| `enrich_schema` | Describes tables and columns with the model and shows the result |
| `import_boundaries` | Imports map boundaries (geoBoundaries or a GeoJSON file) for region maps |
| `cleanup_upload_duplicates` | Finds and removes duplicate upload tables |
| `fix_upload_tables` | Adds the row-id column to upload tables created by older versions (safe to run repeatedly) |
| `clear_learned_queries` | Shows or deletes saved example queries |
| `eval_rag` | Evaluates the pipeline against a set of known questions and answers |

---

## Settings

Set these in `backend/.env` (or the container environment), then restart the
backend. The most useful ones:

| Setting | Default | Meaning |
|---|---|---|
| `AGENT_SQL_PROMPT_MAX_TOKENS` | 5000 | Size limit of the query-writing request; decides how many tables fit. Raise with a bigger model allowance |
| `AGENT_ANSWER_PROMPT_MAX_TOKENS` | 5000 | Size limit of the answer request |
| `AGENT_MAX_QUERY_PARTS` | 10 | Most separate queries for one question (the agent decides how many; this is only a ceiling) |
| `AGENT_QUERY_TIMEOUT_S` | 60 | Longest a single data query may run |
| `AGENT_ROUTING_TIMEOUT_S` | 60 | Longest to wait for the understanding step before using the question as typed |
| `AGENT_ROUTING_MAX_TOKENS` | 700 | Reply cap for the understanding step |
| `AGENT_CHART_TIMEOUT_S` | 30 | Longest to wait for chart design before using a simple chart |
| `AGENT_LLM_TIMEOUT_S` | 60 | Time limit for hosted model requests |
| `AGENT_LLM_MAX_RETRIES` | 1 | Automatic retries of hosted model requests |
| `AGENT_RATE_LIMIT_RETRIES` / `AGENT_RATE_LIMIT_MAX_WAIT_S` | 2 / 15 | Waits when a provider says "limit reached" |
| `AGENT_REASONING_EFFORT` | (off) | Thinking level per role for reasoning models, e.g. `routing:low,sql:medium` |
| `AGENT_TEMPERATURE_BY_ROLE` | `sql:0,routing:0,validation:0` | Fixed temperatures so the same question gives the same query |
| `AGENT_MAX_ROWS_TO_LLM` | 200 | Rows of each result shown to the answer model (the full count is always stated) |
| `AGENT_HISTORY_TURNS`, `AGENT_ANSWER_HISTORY_TURNS`, `AGENT_PLAN_HISTORY_TURNS` | 6, 6, 4 | How much of the conversation each step sees |
| `AGENT_SOURCE_MARGIN` | 0.04 | How close two data sources must score before both are tried |
| `AGENT_REQUIRE_APPROVAL_FOR_MUTATIONS` | on | Require approval before any change |
| `AGENT_SEMANTIC_CACHE_ENABLED` | off | Reuse answers to identical questions |
| `AGENT_USE_LEARNED_QUERIES` | off | Use past successful queries as examples |
| `AGENT_REMEMBER_MEANINGS` | off | Remember what a word meant (from your answers) across conversations |
| `AGENT_VALIDATE_RESPONSES` | off | Score answers with the validation model |
| `DUMP_MAX_GB` / `DUMP_MIN_FREE_GB` | 500 / 2 | Largest dump accepted; disk space that must stay free |
| `DUMP_RESTORE_JOBS` | 4 | Parallel workers for PostgreSQL custom/directory dumps |
| `DUMP_KEEP_FILE_AFTER_RESTORE` | off | Keep the uploaded file after a successful restore |
| `DUMP_MYSQL_ROOT_PASSWORD`, `DUMP_MONGO_ROOT_USER`, `DUMP_MONGO_ROOT_PASSWORD` | dumproot / root / dumproot | Admin logins of the dump servers (must match docker-compose) |
| `AGENT_STATS_SAMPLE_ROWS` | 200000 | Big tables: value statistics during sync come from this many rows |
| `OLLAMA_BASE_URL` | `http://host.docker.internal:11434` | Where Ollama runs |

---

## Development

```bash
make help            # all shortcuts
make logs            # follow logs
make makemigrations && make migrate
./rebuild.sh         # full rebuild after requirements/Dockerfile changes (keeps your data)
```

Frontend outside Docker:
```bash
cd frontend && npm install && npm run dev
```

Backend outside Docker:
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.sample .env   # set DB_HOST=localhost, DB_PORT=5433, REDIS_URL=redis://localhost:6379/0
python manage.py migrate
python manage.py runserver 8000
```

---

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| "Routing timed out" | The `routing` model is too slow. Move it to a fast hosted model; check with `time_routing` |
| "Usage limit reached" / answers missing data | Hosted per-minute limit. Use separate models per role, or a bigger plan. `show_traces` shows `provider rate limit` |
| Answer only covers part of a big question | Check `show_traces` for `tables kept: 3/6` (raise `AGENT_SQL_PROMPT_MAX_TOKENS` if your model allows) and for failed parts |
| Agent can't connect two kinds of records | Run `discover_links` and check that the link is listed; run `enrich_schema` so columns have meanings |
| Map shows a grey background | The tile server is unreachable; set `VITE_MAP_TILE_URL` or check network access |
| `relation "…" does not exist` after an update | Run `migrate` |
| Frontend can't find a package (e.g. `react-leaflet`) | `docker compose -f docker-compose.dev.yml exec frontend npm install`, then restart |
| A dump restore fails with "server isn't reachable" | Start the dump services: `docker compose -f docker-compose.dev.yml up -d dumpmysql dumpmongo celery_restore`, then Retry |
| "This dump was made by a newer PostgreSQL" | Rebuild the backend image (`./rebuild.sh`) so it gets the newest PostgreSQL client |
| Upload failed | The document shows the reason. Re-upload after restarting `chatbot_celery_ingest` if the code changed |

## Tips

- On macOS, Ollama on the host is reachable from containers at
  `host.docker.internal:11434` (already set in `.env.sample`).
- pgvector is enabled automatically on first start by `entrypoint.sh`.
- Flower (port 5555) shows Celery queues and task timings.

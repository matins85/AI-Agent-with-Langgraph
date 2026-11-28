# AI Agent Chatbot

A LangGraph + LangChain-powered agent chatbot with multi-datasource access,
Ollama-first LLM routing, streaming agent reasoning, and human-in-the-loop
mutation approval.

## Stack

**Backend** (`/backend`):
- Django 5 + DRF + JWT
- PostgreSQL 16 with **pgvector** for embeddings
- Redis for caching + Celery broker
- Celery workers (priority, ingest, analytics, maintenance, beat)
- LangGraph for the agent state machine
- LangChain for tool/LLM abstractions
- Server-Sent Events (SSE) for streaming agent reasoning
- Ollama (local) with cloud fallback (OpenAI / Anthropic / Google)

**Frontend** (`/frontend`):
- Vite + React 18 + TypeScript
- Tailwind CSS + shadcn/ui primitives
- Zustand for state (auth, chat, streaming)
- TanStack Query for server state
- React Router 7 for routing
- Custom SSE client (fetch-based, supports Authorization headers)
- `react-markdown` + `remark-gfm` for message rendering
- `recharts` for data visualizations

## Project layout

```
ChatBot/
├── backend/
│   ├── chatbot_server/        # Django project (settings, celery, urls, asgi)
│   ├── accounts/              # Custom User model
│   ├── authentication/        # JWT login/register/refresh
│   ├── agents/                # LangGraph agent, SSE streaming view, llm_factory
│   ├── datasources/           # Data source registry + schema intelligence
│   ├── conversations/         # Threads, messages, steps, approval requests
│   ├── documents/             # Upload + chunk + embed pipeline
│   ├── llm_models/            # Ollama + cloud model registry
│   ├── audit/                 # Audit log
│   ├── common/                # Shared utilities
│   ├── Dockerfile
│   ├── entrypoint.sh
│   ├── requirements.txt
│   └── .env.sample
├── frontend/
│   ├── src/
│   │   ├── components/        # ui/, chat/, layout/
│   │   ├── hooks/             # useChatStream
│   │   ├── lib/               # api, sse, utils
│   │   ├── pages/             # Chat, DataSources, Models, Documents, Settings, Login
│   │   ├── stores/            # authStore, chatStore (Zustand)
│   │   └── types/
│   ├── package.json
│   ├── vite.config.ts
│   ├── tailwind.config.js
│   └── tsconfig.json
└── docker-compose.dev.yml
```

## Quick start

### 1. Prerequisites

- Docker + Docker Compose
- Ollama installed on the host and running (http://localhost:11434)
  - `ollama pull llama3.1:8b`
  - `ollama pull nomic-embed-text`

### 2. Configure environment

```bash
cp backend/.env.sample backend/.env
# Generate a Fernet key for FIELD_ENCRYPTION_KEY:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Edit backend/.env — set SECRET_KEY, FIELD_ENCRYPTION_KEY
```

### 3. Boot everything

```bash
docker compose -f docker-compose.dev.yml up --build
```

This starts:
- `chatbot_db`      — PostgreSQL 16 + pgvector (port 5432)
- `chatbot_redis`   — Redis 7 (port 6379)
- `chatbot_web`     — Django API (port 8002)
- `chatbot_celery_worker`, `chatbot_celery_ingest`, `chatbot_celery_beat`
- `chatbot_flower`  — Celery monitoring UI (port 5555)
- `chatbot_frontend` — Vite dev server (port 5173)

### 4. Open the app

- Frontend: http://localhost:5173
- API docs: http://localhost:8002/swagger/
- Flower:   http://localhost:5555
- Admin:    http://localhost:8002/admin/

### 5. Create a superuser

```bash
docker compose -f docker-compose.dev.yml exec web python manage.py createsuperuser
```

## Development

### Run migrations after model changes

```bash
docker compose -f docker-compose.dev.yml exec web python manage.py makemigrations
docker compose -f docker-compose.dev.yml exec web python manage.py migrate
```

### Frontend dev (outside docker)

```bash
cd frontend
npm install
npm run dev
```

### Backend dev (outside docker)

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.sample .env
# Edit .env (set DB_HOST=localhost, REDIS_URL=redis://localhost:6379/0)
python manage.py migrate
python manage.py runserver
```

## The LangGraph Agent

The graph implements the full pipeline discussed in the planning:

1. **context_loader** — load conversation history, entity memory, referenced threads
2. **input_guardrails** — PII, prompt injection detection, rate limit, intent
3. **query_reformulation** — fix gibberish, resolve references, sharpen intent
4. **model_selector** — Ollama first, cloud fallback by role
5. **router** — classify read / analytics / mutation / chitchat / clarify
6. **rag_selector** — vector / SQL / graph / hybrid retrieval strategy
7. **retrieve** — execute chosen strategy
8. **analytics_planner / execute_analytics** — aggregation + charting branch
9. **mutation_planner → human_approval → execute_mutation** — write path with HITL
10. **response_generator** — streaming tokens
11. **response_validator** — faithfulness, relevance, hallucination, numerical accuracy
12. **output_guardrails** — PII leakage, citation verification
13. **memory_update** — save conversation, log actions, update entity memory

Each node transition is streamed to the frontend via SSE so the user sees
the "thinking" panel unfold in real time.

## Build order

The scaffold is deliberate about what's wired vs stubbed:

- ✅ Project structure, Django apps, models, admin, URL routing, API serializers
- ✅ Celery broker + workers + beat with named queues
- ✅ pgvector enabled at startup
- ✅ SSE streaming endpoint + React SSE client + thinking panel UI
- ✅ LLM registry + factory + health checks
- ✅ Data source registry models (incl. Schema Intelligence payload shape)
- ✅ Conversation / Message / AgentStep / ApprovalRequest models
- ✅ Document upload model + processing task shell
- ✅ Schema Intelligence introspection job (per-provider)
- ✅ Real LangGraph node implementations (currently a scaffold that emits proper event shapes)
- ✅ RAG pipelines (vector, SQL text-to-SQL, graph)
- ✅ Human-in-the-loop approval UI
- ✅ Analytics renderer with Recharts
- ✅ Data source CRUD UI
- ✅ Document upload UI

## Tips

- On macOS, Ollama running on the host is reachable from inside containers at
  `host.docker.internal:11434` (already configured in `.env.sample`).
- The pgvector extension is enabled automatically on first boot by `entrypoint.sh`.
- Flower lets you watch Celery queue depth and task throughput in the browser.
- Swagger at `/swagger/` reflects live DRF endpoints.

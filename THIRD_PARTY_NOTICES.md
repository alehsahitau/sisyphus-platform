# Third-Party Notices — Sisyphus Platform

Sisyphus Platform is proprietary (see LICENSE). It depends on the following
third-party components, each governed by its own license. Full license texts
are distributed with each installed package (for Python, in
`site-packages/*/LICENSE*`; for frontend packages, in
`node_modules/*/LICENSE*`). This file is an inventory, not a legal opinion;
license compliance review (including transitive dependencies and the frontend
bundle) is a separate owner decision.

## Runtime dependencies
| Component | License |
|---|---|
| reflex (incl. bundled Lucide icons — ISC; Radix UI — MIT) | Apache-2.0 |
| langchain, langchain-core, langchain-openai, langchain-anthropic, langchain-mistralai, langchain-ollama, langchain-deepseek, langchain-google-genai, langchain-typesafe, langgraph-checkpoint-postgres | MIT |
| deepagents | MIT |
| pydantic, pydantic-core, pydantic-settings | MIT |
| httpx, httpx2 | BSD-3-Clause |
| httpx-retries | MIT |
| boto3, botocore | Apache-2.0 |
| uvicorn, starlette | BSD-3-Clause |
| cryptography | Apache-2.0 OR BSD-3-Clause |
| gunicorn (Linux only) | MIT |
| mcp | MIT |
| arize-phoenix-otel | Apache-2.0 |
| openinference-instrumentation, openinference-instrumentation-langchain | Apache-2.0 |
| opentelemetry-instrumentation, opentelemetry-exporter-otlp-proto-grpc, opentelemetry-exporter-otlp-proto-http | Apache-2.0 |
| psycopg[binary] (bundles libpq — PostgreSQL License, OpenSSL — Apache-2.0) | LGPL-3.0-only |
| pyasn1 | BSD-2-Clause |
| python-dotenv | BSD-3-Clause |
| ddgs | MIT |
| faster-whisper | MIT |
| av (PyAV) | BSD-3-Clause |
| playwright | Apache-2.0 |

## Frontend dependencies

Frontend packages are pinned in `reflex.lock/package.json` and
`reflex.lock/bun.lock` (React, React Router, Radix UI, Vite and others) and
installed from that lock at build time. Their licenses ship with the installed
packages; no separate legal conclusion about the compiled frontend bundle is
made here — that review is an owner decision.

## Optional / infrastructure
| Component | License | Note |
|---|---|---|
| arize-phoenix (optional local debug server, installed separately), Docker image `arizephoenix/phoenix` | Elastic License 2.0 | Internal observability only; must not be offered to third parties as a hosted/managed service |
| Docker image `chrislusf/seaweedfs` | Apache-2.0 | S3-compatible store for original uploaded file bytes |
| Docker image `postgres:16` | PostgreSQL License | |

## Development-only (not distributed)
pytest, pytest-asyncio, pytest-cov, pytest-timeout, ruff, ty — MIT; pytest-playwright, asyncpg — Apache-2.0.

## LGPL notice
psycopg is used as an unmodified, dynamically imported library. You may
replace it with a modified version; its source is available at
https://github.com/psycopg/psycopg.

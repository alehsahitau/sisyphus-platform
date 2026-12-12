# Third-Party Notices — Sisyphus Platform

Sisyphus Platform is proprietary (see LICENSE). It depends on the following
third-party components, each governed by its own license. Full license texts
are distributed with each package (see site-packages/*/LICENSE*) and in the
`licenses/` directory of this repository.

## Runtime dependencies
| Component | License |
|---|---|
| reflex (incl. bundled Lucide icons — ISC; Radix UI — MIT) | Apache-2.0 |
| langchain, langchain-core, langchain-openai, langchain-mistralai, langchain-ollama, langchain-deepseek, langgraph-checkpoint-postgres | MIT |
| deepagents | MIT |
| pydantic, pydantic-core, pydantic-settings | MIT |
| httpx | BSD-3-Clause |
| httpx-retries | MIT |
| boto3, botocore | Apache-2.0 |
| uvicorn | BSD-3-Clause |
| arize-phoenix-otel | Apache-2.0 |
| openinference-instrumentation, openinference-instrumentation-langchain | Apache-2.0 |
| opentelemetry-instrumentation | Apache-2.0 |
| psycopg[binary] (bundles libpq — PostgreSQL License, OpenSSL — Apache-2.0) | LGPL-3.0-only |

## Optional / infrastructure
| Component | License | Note |
|---|---|---|
| arize-phoenix (optional local debug server, installed separately), Docker image `arizephoenix/phoenix` | Elastic License 2.0 | Internal observability only; must not be offered to third parties as a hosted/managed service |
| Docker image `chrislusf/seaweedfs` | Apache-2.0 | S3-compatible store for original uploaded file bytes |
| Docker image `postgres:16` | PostgreSQL License | |

## Development-only (not distributed)
pytest, pytest-asyncio, mypy, ruff — MIT; playwright, pytest-playwright, asyncpg — Apache-2.0.

## LGPL notice
psycopg is used as an unmodified, dynamically imported library. You may
replace it with a modified version; its source is available at
https://github.com/psycopg/psycopg.
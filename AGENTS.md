# Kryten-API-Gate — Project Guidelines

Kryten-API-Gate is the **HTTP REST gateway** for the Kryten ecosystem — a FastAPI service that exposes `KrytenClient` over HTTP. It is the **only HTTP surface** in the ecosystem; every other service is NATS-only. It translates authenticated REST calls into NATS commands to other services and subscribes to select events (e.g. media/playback) for caching.

## Architecture
- **HTTP → NATS bridge only.** Accept REST requests, authenticate, then issue commands to services via `KrytenClient` (`kryten.{service}.command`) or read shared KV state. Never reach into another service's internals.
- Use the shared **`kryten-py`** library (`KrytenClient`) for all NATS/KV access — do not use raw `nats-py`.
- Subscribe read-only to events on `kryten.events.{domain}.{channel}.{event_type}` where a cache/read-model is needed; bind KV buckets read-only via `get_kv_store`.
- Auth is via `api_keys` in config — validate every route. Guard against the OWASP Top 10 (authN/Z, input validation, injection). This is the ecosystem's attack surface.
- Ecosystem contracts: [../KRYTEN_ARCHITECTURE.md](../KRYTEN_ARCHITECTURE.md), [../kryten-py/COMMAND_PROTOCOL.md](../kryten-py/COMMAND_PROTOCOL.md), [../kryten-py/STATE_MANAGEMENT.md](../kryten-py/STATE_MANAGEMENT.md).

## Build and Test
Run from the repo root (uv-managed):
- Install deps: `uv sync`
- Format: `uv run black .`
- Lint (autofix): `uv run ruff check --fix .`
- Types: `uv run mypy src/kryten_api_gate` (mypy runs in **strict** mode here — keep annotations complete)
- Tests: `uv run pytest`

Run all four before committing. Do not bypass checks (`--no-verify`).

## Conventions
- Python 3.11+, `src/` layout (`src/kryten_api_gate/`), 100% `async`/`await`, Pydantic v2, FastAPI + uvicorn. black/ruff `line-length = 100` (E501 ignored). pytest `asyncio_mode = "auto"`.
- Config is JSON with auto-discovery: `--config` flag → `/etc/kryten/api-gate/config.json` → `./config.json`. Keep `config.example.json` in sync; never hardcode api keys, values, or NATS subjects.
- Route additions must document their contract and preserve backward compatibility. Adding/changing a route or its request/response shape is a public API change — version and document it.
- Version lives only in `pyproject.toml [project] version`. Update `CHANGELOG.md` (Keep-a-Changelog + SemVer, ISO dates) for versioned changes.
- Commit prefixes: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`, `ci:`. Branches: `feature/…`, `fix/…`.

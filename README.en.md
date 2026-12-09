# Personal API Hub — a read-only common API calling core

A small Python module that calls many APIs **the same way** and returns **the same response shape**.

- Python 3.12, **standard library only**. Nothing to install.
- Every registered tool is **OFF by default**.
- Key values are never stored. Only the **environment variable name** is registered.

## What it solves

- Daily quota overruns (guarded per tool, per KST day)
- Duplicate concurrent calls (single in-flight call per request)
- API keys leaking into logs or error messages (masked)
- Inconsistent error shapes across providers (normalized status codes)
- Not knowing when data was fetched (source and timestamps in every response)

## Quick start

```powershell
python api_hub.py list
python api_hub.py report
python api_hub.py call local.example.status
```

```python
import api_hub as hub

h = hub.Hub(hub.Registry.from_json("tools.json"))
print(h.call("local.example.status")["status"])
```

## Safety

- Registry rejects write methods, non-HTTPS external hosts, and URLs containing keys.
- Auth is read from an environment variable at call time and never persisted.
- Local state lives in `%LOCALAPPDATA%\PersonalApiHub\hub.sqlite3`; key values are not stored (verified by tests).
- Read-only by design: there is no code path that sends a write request to a remote service.

## Tests

```powershell
python -m unittest discover -s tests -v
```

**36 tests pass** (2026-12-09, ~3 s, no external network). Only mock transports and a `127.0.0.1` mock server are used.

## Known limits

- Google Sheets support reads CSVs or values JSON that you exported yourself. No OAuth token issuance.
- The `collector_*` MCP tools need an external cache; without it they return `EMPTY_CACHE`.
- Tuned for a single-user PC, not high concurrency.

## License

MIT — see [LICENSE](LICENSE).

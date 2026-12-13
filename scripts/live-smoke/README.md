# Live smoke tests

Black-box checks against a running Maestro stack, through nginx, the way a browser
reaches it. They were written to verify the 2026-12 audit fixes, and they double as a
regression check before a release.

| Script | Checks | Typical runtime |
|---|---|---|
| `01_security.py` | Admin login with the generated password (the old default is refused); cookie auth plus CSRF (403 without the header, 200 with it, Bearer exempt); CORS does not reflect a hostile origin; API keys come back masked; the SSRF guard (LAN LLM reachable; metadata IP, `postgres` and `maestro-backend` blocked); internal routes 404 via nginx; password minimum length; registration | ~10 s |
| `02_mission_idor.py` | Saves model settings with a masked key; uploads a file with a hostile name; document processing; a second user gets 404 on another user's mission routes and document group, and their WebSocket subscribe is refused; duplicate start gets 409; runs a mission to completion (or stops it) | 5–25 min |
| `03_rag_mission.py` | Re-uploading a file whose processing failed processes it again; a new document; a mission over the document group must cite a fact found only in that document | 10–40 min |

## Requirements

- A running stack, e.g. `docker compose -f docker-compose.cpu.yml up -d`, reachable at `MAESTRO_URL`.
- The `.env` that stack was started with (the scripts read `ADMIN_PASSWORD` from it).
- An OpenAI-compatible LLM endpoint the backend can reach, given as `LLM_URL`. 02 and 03 need a real model.
- Python 3.10+ with `httpx` and `websockets` (`pip install httpx websockets`).

## Usage

```bash
export MAESTRO_URL=http://localhost:8080          # default http://localhost:18080
export LLM_URL=http://<lan-host>:11434/v1/        # required
export LLM_MODEL=qwen4:35b-a3b                    # 02 only; default qwen4:35b-a3b
python scripts/live-smoke/01_security.py .env
python scripts/live-smoke/02_mission_idor.py .env
python scripts/live-smoke/03_rag_mission.py .env
```

Each script prints `PASS`/`FAIL` per check and a final `n/m passed` line.

Notes:
- The scripts change the admin user's model settings and create users, chats, groups and missions. Run them against a throwaway stack, not one with real data.
- 03 expects the models were already set (by 02 or by hand).
- Thinking models are slow at the default mission depth; a mission that is still `running` when a script's time limit hits is not necessarily stuck. Check the backend log for `API_ATTEMPT_END`.

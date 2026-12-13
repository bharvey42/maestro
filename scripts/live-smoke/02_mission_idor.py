"""Phase 2 live test: models via LAN Ollama, document pipeline, mission run, IDOR over HTTP + WS, stop."""
import os
import asyncio
import json
import sys
import time
import uuid

import httpx
import websockets

BASE = os.getenv("MAESTRO_URL", "http://localhost:18080")
WSBASE = BASE.replace("http", "ws", 1)
env = dict(l.split("=", 1) for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
ADMIN_PW = env["ADMIN_PASSWORD"].strip().strip('"')
MODEL = os.getenv("LLM_MODEL", "qwen4:35b-a3b")
LLM_URL = os.environ["LLM_URL"]  # OpenAI-compatible endpoint, e.g. http://host:11434/v1/
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


def login(u, p):
    c = httpx.Client(base_url=BASE, timeout=60)
    r = c.post("/api/auth/login", data={"username": u, "password": p})
    r.raise_for_status()
    return c, c.cookies.get("csrf_token"), r.json().get("access_token")


admin, csrf, admin_token = login("admin", ADMIN_PW)
H = {"X-CSRF-Token": csrf}

# 1) models -> LAN Ollama; keep the masked key as-is (round trip must not wipe it)
s = admin.get("/api/me/settings").json()
ai = s["ai_endpoints"]
ai["providers"]["custom"].update({"enabled": True, "base_url": LLM_URL})
for role in ["fast", "mid", "intelligent", "verifier"]:
    ai.setdefault("advanced_models", {})[role] = {"provider": "custom", "base_url": LLM_URL, "model_name": MODEL, "api_key": ai["providers"]["custom"]["api_key"]}
r = admin.put("/api/me/settings", json={"settings": s}, headers=H)
check("save model settings with masked key", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
r = admin.post("/api/me/settings/test-connection", json={"provider": "custom", "api_key": ai["providers"]["custom"]["api_key"], "base_url": LLM_URL}, headers=H)
check("masked key resolves to stored key for test-connection", r.status_code == 200 and r.json().get("success"), r.text[:120])

# 2) document group + upload with hostile filename
r = admin.post("/api/document-groups/", json={"name": "smoke group " + uuid.uuid4().hex[:4]}, headers=H)
check("create document group", r.status_code == 201, f"{r.status_code} {r.text[:120]}")
gid = r.json()["id"]
doc = ("# Solar Sails\n\nSolar sails use radiation pressure from sunlight for propulsion. "
       "JAXA's IKAROS (2010) was the first spacecraft to demonstrate solar sailing in interplanetary space. "
       "The Planetary Society's LightSail 2 (2019) raised its orbit using sunlight alone.\n\n"
       "## Limits\n\nThrust is tiny (micronewtons per square metre) but continuous, so velocity accumulates over months.\n") * 3
r = admin.post(f"/api/document-groups/{gid}/upload/", files={"file": ("../../etc/evil name.md", doc.encode(), "text/markdown")}, headers=H)
check("upload markdown (hostile filename)", r.status_code in (200, 201, 202), f"{r.status_code} {r.text[:200]}")
up = r.json()
doc_id = up.get("document_id") or up.get("id") or (up.get("document") or {}).get("id")
check("filename sanitized", "/" not in json.dumps(up.get("filename", "")) and ".." not in str(up.get("filename", "")), str(up.get("filename")))

# 3) wait for doc-processor (CPU embedding; first run downloads BGE-M3)
status = None
t0 = time.time()
while time.time() - t0 < 1500:
    d = admin.get(f"/api/documents/{doc_id}").json()
    status = d.get("processing_status")
    if status in ("completed", "failed", "error"):
        break
    time.sleep(10)
check("document processed", status == "completed", f"{status} after {int(time.time() - t0)}s")

# 4) mission on the document group
chat = admin.post("/api/chats", json={"title": "smoke mission chat"}, headers=H).json()["id"]
r = admin.post("/api/missions", json={"request": "Briefly explain how solar sails work, citing the provided document.",
                                      "chat_id": chat, "use_web_search": False, "document_group_id": gid}, headers=H)
check("create mission", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
mid = r.json().get("mission_id")

# 5) IDOR checks with a second user
bob_name = "bob" + uuid.uuid4().hex[:6]
httpx.post(BASE + "/api/auth/register", json={"username": bob_name, "password": "bob-password-123"}).raise_for_status()
bob, bob_csrf, bob_token = login(bob_name, "bob-password-123")
for path in ["status", "plan", "notes", "report", "context", "logs", "settings", "draft", "stats"]:
    r = bob.get(f"/api/missions/{mid}/{path}")
    check(f"bob blocked from /{path}", r.status_code in (403, 404), str(r.status_code))
r = bob.post(f"/api/missions/{mid}/start", headers={"X-CSRF-Token": bob_csrf})
check("bob cannot start admin mission", r.status_code in (403, 404), str(r.status_code))
r = bob.get(f"/api/document-groups/{gid}")
check("bob cannot read admin document group", r.status_code in (403, 404), str(r.status_code))


async def ws_subscribe(token, mission):
    async with websockets.connect(f"{WSBASE}/api/ws/research?token={token}", open_timeout=10) as ws:
        await ws.send(json.dumps({"type": "subscribe", "mission_id": mission}))
        seen = []
        try:
            for _ in range(6):
                seen.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=4)))
        except asyncio.TimeoutError:
            pass
        return seen

msgs = asyncio.run(ws_subscribe(bob_token, mid))
types = [m.get("type") for m in msgs]
check("bob WS subscribe refused", "error" in types and "logs_update" not in types and "test_direct_message" not in types, str(types))
msgs = asyncio.run(ws_subscribe(admin_token, mid))
check("admin WS subscribe accepted", "error" not in [m.get("type") for m in msgs], str([m.get("type") for m in msgs]))

# 6) start the mission, then double-start must be rejected
r = admin.post(f"/api/missions/{mid}/start", headers=H)
check("start mission", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
r2 = admin.post(f"/api/missions/{mid}/start", headers=H)
check("duplicate start rejected (409)", r2.status_code == 409, f"{r2.status_code} {r2.text[:120]}")

# 7) let it run, watching status + logs
t0 = time.time()
last = None
while time.time() - t0 < 900:
    st = admin.get(f"/api/missions/{mid}/status").json().get("status")
    if st != last:
        print(f"  status -> {st} at {int(time.time() - t0)}s", flush=True)
        last = st
    if st in ("completed", "failed", "stopped"):
        break
    time.sleep(10)
logs = admin.get(f"/api/missions/{mid}/logs").json()
entries = logs if isinstance(logs, list) else logs.get("logs", [])
fails = [e for e in entries if str(e.get("status")).lower() in ("failure", "failed", "error")]
print(f"  logs: {len(entries)} entries, {len(fails)} failures", flush=True)
for e in fails[:5]:
    print("   -", e.get("agent_name"), e.get("action"), str(e.get("error_message") or e.get("output_summary"))[:200], flush=True)
check("mission made progress", len(entries) > 3, f"{len(entries)} log entries, final status {last}")

if last not in ("completed", "failed", "stopped"):
    r = admin.post(f"/api/missions/{mid}/stop", headers=H)
    check("stop running mission", r.status_code == 200, str(r.status_code))
    time.sleep(15)
    st = admin.get(f"/api/missions/{mid}/status").json().get("status")
    check("mission stopped", st in ("stopped", "paused"), st)
else:
    rep = admin.get(f"/api/missions/{mid}/report")
    check("report available", rep.status_code == 200 and len(rep.text) > 200, f"{rep.status_code} len={len(rep.text)}")

print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed  mission={mid}")

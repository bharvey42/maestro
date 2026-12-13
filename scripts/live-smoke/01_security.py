"""Live smoke test of the integrated Maestro stack through nginx (http://localhost:18080)."""
import os
import json
import sys
import uuid

import httpx

BASE = os.getenv("MAESTRO_URL", "http://localhost:18080")
ENV = sys.argv[1]
env = dict(l.split("=", 1) for l in open(ENV, encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
ADMIN_PW = env["ADMIN_PASSWORD"].strip().strip('"')

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def login(username, password):
    c = httpx.Client(base_url=BASE, timeout=30)
    r = c.post("/api/auth/login", data={"username": username, "password": password})
    return c, r


# --- health + headers ---
r = httpx.get(BASE + "/api/system/status" if False else BASE + "/health", timeout=10)
check("nginx /health", r.status_code == 200, str(r.status_code))
r = httpx.get(BASE + "/", timeout=10)
check("security headers", r.headers.get("x-content-type-options") == "nosniff" and r.headers.get("x-frame-options") == "SAMEORIGIN",
      f"{r.headers.get('x-content-type-options')}/{r.headers.get('x-frame-options')}/{r.headers.get('referrer-policy')}")

# --- auth ---
admin, r = login("admin", ADMIN_PW)
check("admin login with generated password", r.status_code == 200, str(r.status_code))
csrf = admin.cookies.get("csrf_token") or r.json().get("csrf_token")
check("csrf cookie issued", bool(csrf))
_, r = login("admin", "admin123")
check("admin123 rejected", r.status_code == 401, str(r.status_code))
r = admin.get("/api/auth/me")
check("cookie auth GET /me", r.status_code == 200 and r.json().get("username") == "admin", str(r.status_code))

# CSRF: cookie-auth write without header -> 403, with header -> ok
r = admin.post("/api/chats", json={"title": "smoke chat"})
check("cookie POST without CSRF rejected", r.status_code == 403, str(r.status_code))
r = admin.post("/api/chats", json={"title": "smoke chat"}, headers={"X-CSRF-Token": csrf})
check("cookie POST with CSRF accepted", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
admin_chat = r.json().get("id") if r.status_code == 200 else None

# Bearer auth write is CSRF-exempt
_tmp, _r = login("admin", ADMIN_PW)
token = _r.json().get("access_token")
bearer = httpx.Client(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"})
r = bearer.post("/api/chats", json={"title": "bearer chat"})
check("bearer POST without CSRF accepted", r.status_code == 200, str(r.status_code))

# CORS: arbitrary origin must not be reflected with credentials
r = httpx.options(BASE + "/api/auth/me", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"}, timeout=10)
check("CORS does not allow evil origin", r.headers.get("access-control-allow-origin") not in ("https://evil.example", "*"),
      str(r.headers.get("access-control-allow-origin")))

# --- settings: masking + SSRF ---
H = {"X-CSRF-Token": csrf}
r = admin.get("/api/me/settings")
settings = r.json()
check("GET settings", r.status_code == 200, str(r.status_code))
ai = settings.setdefault("ai_endpoints", {})
ai.setdefault("advanced_mode", False)
providers = ai.setdefault("providers", {})
providers["custom"] = {"enabled": True, "api_key": "sk-smoke-test-secret-1234", "base_url": os.environ["LLM_URL"]}
r = admin.put("/api/me/settings", json={"settings": settings}, headers=H)
if r.status_code == 422:
    r = admin.put("/api/me/settings", json=settings, headers=H)
check("PUT settings", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
r = admin.get("/api/me/settings")
blob = json.dumps(r.json())
check("API key masked in GET", "sk-smoke-test-secret-1234" not in blob and "1234" in blob)

r = admin.post("/api/me/settings/test-connection", json={"provider": "custom", "api_key": "x", "base_url": os.environ["LLM_URL"]}, headers=H)
check("test-connection to LAN LLM allowed", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
for target in ["http://169.254.169.254/latest/", "http://postgres:5432/", "http://maestro-backend:8000/api/"]:
    r = admin.post("/api/me/settings/test-connection", json={"provider": "custom", "api_key": "x", "base_url": target}, headers=H)
    ok = r.status_code >= 400 or (r.status_code == 200 and r.json().get("success") is False)
    check(f"test-connection blocks {target}", ok, f"{r.status_code} {r.text[:150]}")

# --- internal endpoint ---
r = httpx.post(BASE + "/api/internal/document-progress", json={"user_id": 1, "document_id": "x", "status": "fake"}, timeout=10)
check("internal endpoint hidden by nginx", r.status_code == 404, str(r.status_code))

# --- ownership (IDOR) ---
bob_name = "bob" + uuid.uuid4().hex[:6]
r = httpx.post(BASE + "/api/auth/register", json={"username": bob_name, "password": "short"}, timeout=10)
check("short password rejected", r.status_code in (400, 422), str(r.status_code))
r = httpx.post(BASE + "/api/auth/register", json={"username": bob_name, "password": "bob-password-123"}, timeout=10)
check("register second user", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
bob, r = login(bob_name, "bob-password-123")
bob_csrf = bob.cookies.get("csrf_token")

mission_id = None
if admin_chat:
    r = admin.post("/api/missions", json={"request": "Smoke test mission: summarize nothing", "chat_id": admin_chat, "use_web_search": False}, headers=H)
    check("admin creates mission", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
    mission_id = r.json().get("mission_id") if r.status_code == 200 else None
if mission_id:
    for path in ["status", "plan", "notes", "report", "context", "logs", "settings"]:
        r = bob.get(f"/api/missions/{mission_id}/{path}")
        check(f"bob cannot read admin mission /{path}", r.status_code in (403, 404), str(r.status_code))
    r = bob.post(f"/api/missions/{mission_id}/stop", headers={"X-CSRF-Token": bob_csrf})
    check("bob cannot stop admin mission", r.status_code in (403, 404), str(r.status_code))
    r = admin.get(f"/api/missions/{mission_id}/status")
    check("admin can read own mission", r.status_code == 200, str(r.status_code))
    r = bob.post("/api/missions", json={"request": "hijack", "chat_id": admin_chat}, headers={"X-CSRF-Token": bob_csrf})
    check("bob cannot create mission in admin chat", r.status_code in (403, 404), str(r.status_code))

print(json.dumps({"mission_id": mission_id, "admin_chat": admin_chat, "bob": bob_name}))
failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
if failed:
    print("FAILED:", failed)

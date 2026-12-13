"""Phase 3: document pipeline (retry of a failed upload + new doc) and a RAG-grounded mission."""
import os
import sys
import time
import uuid

import httpx

BASE = os.getenv("MAESTRO_URL", "http://localhost:18080")
env = dict(l.split("=", 1) for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
c = httpx.Client(base_url=BASE, timeout=60)
c.post("/api/auth/login", data={"username": "admin", "password": env["ADMIN_PASSWORD"].strip().strip('"')}).raise_for_status()
H = {"X-CSRF-Token": c.cookies.get("csrf_token")}
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


gid = c.post("/api/document-groups/", json={"name": "rag group " + uuid.uuid4().hex[:4]}, headers=H).json()["id"]

old = ("# Solar Sails\n\nSolar sails use radiation pressure from sunlight for propulsion. "
       "JAXA's IKAROS (2010) was the first spacecraft to demonstrate solar sailing in interplanetary space. "
       "The Planetary Society's LightSail 2 (2019) raised its orbit using sunlight alone.\n\n"
       "## Limits\n\nThrust is tiny (micronewtons per square metre) but continuous, so velocity accumulates over months.\n") * 3
r = c.post(f"/api/document-groups/{gid}/upload/", files={"file": ("../../etc/evil name.md", old.encode(), "text/markdown")}, headers=H)
j = r.json()
check("re-upload of previously failed file is processed as new", r.status_code == 200 and j.get("status") != "existing", f"{r.status_code} {j.get('status')} {j.get('processing_status')}")
d1 = j.get("id")

secret = "Halvorsen-Okafor coefficient"
new = (f"# Field Report: the Kestrel-9 sail\n\nThe Kestrel-9 test sail measured a {secret} of 0.731 during its 2031 deployment, "
       "the highest value recorded for a polyimide sail. Engineers attribute it to a silver-backed membrane folded in a "
       "Miura pattern, which kept wrinkle density below 3 per square metre.\n\n"
       "## Why it matters\n\nA higher Halvorsen-Okafor coefficient means more of the incident photon momentum becomes useful thrust.\n")
r = c.post(f"/api/document-groups/{gid}/upload/", files={"file": ("kestrel9.md", new.encode(), "text/markdown")}, headers=H)
check("upload new document", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
d2 = r.json().get("id")

t0 = time.time()
states = {}
while time.time() - t0 < 1800:
    states = {d: c.get(f"/api/documents/{d}").json().get("processing_status") for d in (d1, d2)}
    if all(s in ("completed", "failed", "error") for s in states.values()):
        break
    time.sleep(10)
check("both documents processed", all(s == "completed" for s in states.values()), f"{states} after {int(time.time() - t0)}s")

chat = c.post("/api/chats", json={"title": "rag mission"}, headers=H).json()["id"]
r = c.post("/api/missions", json={"request": "What Halvorsen-Okafor coefficient did the Kestrel-9 sail measure, and what explains it? Use only the provided documents.",
                                  "chat_id": chat, "use_web_search": False, "document_group_id": gid}, headers=H)
check("create RAG mission", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
mid = r.json()["mission_id"]
check("start", c.post(f"/api/missions/{mid}/start", headers=H).status_code == 200)
t0 = time.time()
st = None
while time.time() - t0 < 1200:
    st = c.get(f"/api/missions/{mid}/status").json().get("status")
    if st in ("completed", "failed", "stopped"):
        break
    time.sleep(10)
check("RAG mission completed", st == "completed", f"{st} after {int(time.time() - t0)}s")
rep = c.get(f"/api/missions/{mid}/report").text
check("report grounded in uploaded doc (cites 0.731)", "0.731" in rep, f"len={len(rep)}")
notes = c.get(f"/api/missions/{mid}/notes").json()
nl = notes if isinstance(notes, list) else notes.get("notes", [])
check("notes created from documents", len(nl) > 0, f"{len(nl)} notes")
print(f"\n{sum(results)}/{len(results)} passed  mission={mid}")

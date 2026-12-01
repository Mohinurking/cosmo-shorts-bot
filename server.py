#!/usr/bin/env python3
"""StoryPlay backend — stdlib-only proxy server.

The app talks to THIS server; this server holds the OpenRouter key and talks
to OpenRouter. Users never see or enter any key.

Endpoints:
  GET  /health  -> {"ok": true}
  POST /chat    -> header X-App-Token: <APP_TOKEN>
                   body {"device_id": "...", "messages": [{role, content}, ...]}
                   returns {"reply": "..."} or {"error": "..."}

Env vars:
  OPENROUTER_API_KEY  (required) the key, server-side only
  APP_TOKEN           (required) shared token baked into the app build
  PORT                (default 8765)
  USER_DAILY_LIMIT    (default 30) max successful turns per device per day
  GLOBAL_DAILY_CAP    (default 45) max successful turns across all users per day
                      (free OpenRouter tier = 50/day; keep headroom)
  DATA_FILE           (default ./usage.json) daily counters, resets by date
"""
import json, os, re, threading, urllib.request, urllib.error
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
APP_TOKEN = os.environ.get("APP_TOKEN", "")
PORT = int(os.environ.get("PORT", "8765"))
USER_LIMIT = int(os.environ.get("USER_DAILY_LIMIT", "30"))
GLOBAL_CAP = int(os.environ.get("GLOBAL_DAILY_CAP", "45"))
DATA_FILE = os.environ.get("DATA_FILE", os.path.join(os.path.dirname(__file__), "usage.json"))
MODEL = "nvidia/nemotron-3.5-super-vl:free"
API_URL = "https://openrouter.ai/api/v1/chat/completions"

_lock = threading.Lock()

def _load_usage():
    today = date.today().isoformat()
    try:
        with open(DATA_FILE) as f:
            data = json.load(f)
        if data.get("date") == today:
            return data
    except Exception:
        pass
    return {"date": today, "global": 0, "users": {}}

def _save_usage(data):
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, DATA_FILE)

def quota_ok(device_id):
    with _lock:
        u = _load_usage()
        return u["global"] < GLOBAL_CAP and u["users"].get(device_id, 0) < USER_LIMIT

def quota_use(device_id):
    with _lock:
        u = _load_usage()
        u["global"] += 1
        u["users"][device_id] = u["users"].get(device_id, 0) + 1
        _save_usage(u)

def clean_text(text):
    text = re.sub(r"[\u0900-\u097F\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]", "", text)
    return re.sub(r"[ \t]{2,}", " ", text)

def call_openrouter(messages):
    payload = json.dumps({
        "model": MODEL,
        "messages": messages,
        "max_tokens": 1200,
        "temperature": 0.8,
        "reasoning": {"enabled": False},
    }).encode()
    req = urllib.request.Request(API_URL, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + API_KEY,
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"upstream {e.code}: {detail}")
    return clean_text(body["choices"][0]["message"]["content"])

class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/chat":
            return self._json(404, {"error": "not found"})
        if not APP_TOKEN or self.headers.get("X-App-Token") != APP_TOKEN:
            return self._json(401, {"error": "unauthorized"})
        if not API_KEY:
            return self._json(500, {"error": "server key not configured"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode())
            device_id = str(body["device_id"])[:64]
            messages = body["messages"]
            if not isinstance(messages, list) or not (2 <= len(messages) <= 200):
                raise ValueError("bad messages")
        except Exception:
            return self._json(400, {"error": "bad request"})
        if not quota_ok(device_id):
            return self._json(429, {"error": "daily limit reached, try tomorrow"})
        try:
            reply = call_openrouter(messages)
        except Exception as e:
            return self._json(502, {"error": str(e)[:200]})
        quota_use(device_id)
        self._json(200, {"reply": reply})

    def log_message(self, fmt, *args):
        pass

if __name__ == "__main__":
    print(f"StoryPlay backend on :{PORT} (user limit {USER_LIMIT}/day, global cap {GLOBAL_CAP}/day)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

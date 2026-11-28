"""Careers: job applications for Axon.

POST   /api/careers            public: submit an application
GET    /api/careers            admin:  list every application
PATCH  /api/careers?id=...     admin:  set status / notes
DELETE /api/careers?id=...     admin:  delete an application

Storage is Upstash Redis over its REST API (the env vars Vercel adds when the
database is connected). If CAREERS_ADMIN_KEY is set, admin calls need
`Authorization: Bearer $CAREERS_ADMIN_KEY`; if it is not set, admin is open.
"""

import hmac
import json
import os
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import httpx

APPS = "careers:apps"
RATE_LIMIT = 5  # submissions per IP per hour
MAX_BODY = 32_000
STATUSES = {"new", "shortlist", "contacted", "rejected", "hired"}

# field -> (required, max length)
FIELDS = {
    "name": (True, 120),
    "email": (True, 200),
    "location": (True, 120),
    "role": (True, 80),
    "other_roles": (False, 300),
    "skills": (True, 600),
    "experience": (True, 20),
    "link_main": (True, 300),
    "link_github": (False, 300),
    "link_social": (False, 300),
    "availability": (True, 40),
    "start": (False, 40),
    "pay_expectation": (True, 200),
    "pay_type": (True, 40),
    "why": (True, 3000),
    "proud": (False, 3000),
    "heard_from": (False, 200),
}
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
URL = re.compile(r"^https?://\S+$", re.I)


def _redis_cfg():
    url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
    token = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    if not url or not token:
        raise RuntimeError("storage not configured")
    return url.rstrip("/"), token


def _pipeline(*cmds):
    url, token = _redis_cfg()
    r = httpx.post(f"{url}/pipeline", json=list(cmds), headers={"Authorization": f"Bearer {token}"}, timeout=10)
    r.raise_for_status()
    out = []
    for item in r.json():
        if "error" in item:
            raise RuntimeError(item["error"])
        out.append(item.get("result"))
    return out


def _clean(data: dict) -> tuple[dict, list[str]]:
    app, errors = {}, []
    for field, (required, limit) in FIELDS.items():
        value = data.get(field, "")
        if not isinstance(value, str):
            value = ""
        value = value.strip()[:limit]
        if required and not value:
            errors.append(field)
        app[field] = value
    if app["email"] and not EMAIL.match(app["email"]):
        errors.append("email")
    for f in ("link_main", "link_github", "link_social"):
        if app[f] and not URL.match(app[f]):
            if "." in app[f] and " " not in app[f]:
                app[f] = "https://" + app[f]
            else:
                errors.append(f)
    if data.get("consent") is not True:
        errors.append("consent")
    return app, sorted(set(errors))


class handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    # -- helpers -----------------------------------------------------------
    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(n))
        except ValueError:
            return None

    def _is_admin(self) -> bool:
        key = os.environ.get("CAREERS_ADMIN_KEY", "")
        if not key:  # no password set: admin is open (owner's choice)
            return True
        auth = self.headers.get("Authorization", "")
        given = auth[7:] if auth.startswith("Bearer ") else ""
        return hmac.compare_digest(given.encode(), key.encode())

    def _ip(self) -> str:
        fwd = self.headers.get("x-forwarded-for", "")
        return (fwd.split(",")[0].strip() or self.headers.get("x-real-ip", "") or "unknown")[:64]

    def _id(self) -> str:
        return (parse_qs(urlparse(self.path).query).get("id") or [""])[0][:40]

    # -- public --------------------------------------------------------------
    def do_POST(self) -> None:
        data = self._body()
        if not isinstance(data, dict):
            return self._send(400, {"error": "bad request"})
        if data.get("website"):  # honeypot: hidden field only bots fill in
            return self._send(200, {"ok": True})
        app, errors = _clean(data)
        if errors:
            return self._send(422, {"error": "check these fields", "fields": errors})
        try:
            rl = f"careers:rl:{self._ip()}"
            count, _ = _pipeline(["INCR", rl], ["EXPIRE", rl, 3600, "NX"])
            if int(count) > RATE_LIMIT:
                return self._send(429, {"error": "too many submissions, try again in an hour"})
            app.update(id=secrets.token_hex(6), ts=int(time.time()), status="new", notes="")
            _pipeline(["HSET", APPS, app["id"], json.dumps(app)])
        except Exception:
            return self._send(503, {"error": "applications are temporarily unavailable, please try again later"})
        return self._send(200, {"ok": True})

    # -- admin ---------------------------------------------------------------
    def do_GET(self) -> None:
        if not self._is_admin():
            return self._send(401, {"error": "unauthorised"})
        try:
            (flat,) = _pipeline(["HGETALL", APPS])
        except Exception as e:
            return self._send(503, {"error": str(e)})
        apps = [json.loads(v) for v in (flat or [])[1::2]]
        apps.sort(key=lambda a: a.get("ts", 0), reverse=True)
        return self._send(200, {"apps": apps})

    def do_PATCH(self) -> None:
        if not self._is_admin():
            return self._send(401, {"error": "unauthorised"})
        data, app_id = self._body(), self._id()
        if not isinstance(data, dict) or not app_id:
            return self._send(400, {"error": "bad request"})
        try:
            (raw,) = _pipeline(["HGET", APPS, app_id])
            if not raw:
                return self._send(404, {"error": "not found"})
            app = json.loads(raw)
            if data.get("status") in STATUSES:
                app["status"] = data["status"]
            if isinstance(data.get("notes"), str):
                app["notes"] = data["notes"][:3000]
            _pipeline(["HSET", APPS, app_id, json.dumps(app)])
        except Exception as e:
            return self._send(503, {"error": str(e)})
        return self._send(200, {"ok": True, "app": app})

    def do_DELETE(self) -> None:
        if not self._is_admin():
            return self._send(401, {"error": "unauthorised"})
        app_id = self._id()
        if not app_id:
            return self._send(400, {"error": "bad request"})
        try:
            (n,) = _pipeline(["HDEL", APPS, app_id])
        except Exception as e:
            return self._send(503, {"error": str(e)})
        return self._send(200, {"ok": True, "deleted": n})

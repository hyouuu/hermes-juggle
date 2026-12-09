#!/usr/bin/env python3
"""Juggle relay.

Listens on 127.0.0.1:9340 and serves a small whitelist of dashboard calls
from the local Hermes dashboard (127.0.0.1:9119), plus Juggle's own routes
(pairing, sealed requests, replies, new chats, images). Devices reach it
through the hub connection the plugin keeps open, end to end encrypted.

The dashboard session token never leaves this machine.
"""
import hmac
import importlib.util
import json
import uuid
import os
import sys
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DASH = "http://127.0.0.1:9119"


def _e2e():
    """Pairing and end-to-end sealed requests (juggle-bridge plugin's e2e.py)."""
    import importlib.util
    import sys
    mod = sys.modules.get("juggle_e2e")
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            "juggle_e2e", Path(__file__).resolve().parent / "e2e.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["juggle_e2e"] = mod
        spec.loader.exec_module(mod)
    return mod
PORT = 9340
HERMES = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def _phone_token():
    """Legacy bearer token for unpaired clients. A fresh install gets a random
    one it never hands out, so only paired (end-to-end) devices get in."""
    f = HERMES / "juggle-relay.token"
    if not f.exists():
        import secrets
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(secrets.token_urlsafe(32))
    return f.read_text().strip()


PHONE_TOKEN = _phone_token()
ID = r"[A-Za-z0-9_.:-]+"
GET_OK = [re.compile(r"^/api/sessions$"), re.compile(rf"^/api/sessions/{ID}/messages$")]
PATCH_OK = re.compile(rf"^/api/sessions/{ID}$")
PATCH_FIELDS = {"unread"}
REPLY_OK = re.compile(rf"^/api/sessions/({ID})/reply$")
UPLOAD_OK = re.compile(r"^/api/uploads$")
EVENTS_OK = re.compile(rf"^/api/sessions/({ID})/skill-events$")
DISPATCH = HERMES / "dispatch"
EVENTS = HERMES / "juggle" / "skill-events.jsonl"
UPLOADS = HERMES / "juggle" / "uploads"
# Images Juggle may fetch: Discord attachments, agent output, Juggle uploads.
MEDIA_ROOTS = [(HERMES / "cache").resolve(), UPLOADS.resolve()]
# Hermes deletes chat images after 24 hours. Juggle keeps its own copy here (same
# relative path as under cache/) so older threads still show their pictures.
ARCHIVE = HERMES / "juggle" / "media"
ARCHIVE_DAYS = 180
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic"}
UPLOAD_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/heic": ".heic",
              "image/gif": ".gif", "image/webp": ".webp"}
MAX_UPLOAD = 15 * 1024 * 1024
DISCORD_API = "https://discord.com/api/v10"


def env(key):
    if os.environ.get(key):
        return os.environ[key]
    try:
        lines = (HERMES / ".env").read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"')
    return ""


def discord(method, path, body=None):
    """Bot-token Discord REST call; the token stays on this Mac."""
    req = urllib.request.Request(DISCORD_API + path, method=method,
                                 data=None if body is None else json.dumps(body).encode())
    req.add_header("Authorization", "Bot " + env("DISCORD_BOT_TOKEN"))
    req.add_header("User-Agent", "JuggleRelay (https://github.com/hyouuu/hermes-juggle, 1)")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15) as r:
        data = r.read()
        return json.loads(data) if data else {}


# What a Juggle transcript shows. Reasoning details, tool calls/output and the
# provider replay fields are most of a page's bytes and never displayed.
MESSAGE_FIELDS = ("id", "role", "content", "display_kind", "tool_name", "timestamp",
                  "reasoning", "reasoning_content")


def _live_running_keys():
    """Session keys currently executing an agent turn in the live gateway.
    Returns None if the relay is not running inside a live gateway process."""
    try:
        from gateway.run import _gateway_runner_ref
        runner = _gateway_runner_ref()
        if runner is None:
            return None
        keys = set(getattr(runner, "_running_agents", None) or ())
        try:
            from gateway.session_authorities import all_authorities
            from gateway.session_runtime_workers import executing_sessions
            for authority in all_authorities(runner):
                for _, live, _ in executing_sessions(authority):
                    keys.add(live.route)
        except Exception:
            pass
        for adapter in (getattr(runner, "adapters", None) or {}).values():
            for attr in ("_active_sessions", "_pending_messages"):
                keys.update(getattr(adapter, attr, None) or ())
        return keys
    except Exception:
        return None


def patch_sessions_active(body):
    """Replace the dashboard's 5-minute last_active window with live gateway
    turn state so finished threads stop showing as running right away."""
    running = _live_running_keys()
    if running is None:
        return body
    try:
        data = json.loads(body)
        sessions = data.get("sessions")
        if not isinstance(sessions, list):
            return body
        changed = False
        for s in sessions:
            key = s.get("session_key")
            src = s.get("source")
            if not key or src in ("cron", "cli"):
                continue
            live = key in running
            if s.get("is_active") != live:
                s["is_active"] = live
                changed = True
        return json.dumps(data).encode() if changed else body
    except Exception:
        return body


def _flatten_content(content):
    """Flatten OpenAI/multimodal content block arrays into plain text, dropping
    inline base64 image payloads so /messages stays small and string-typed."""
    if not isinstance(content, list):
        return content
    parts = []
    for item in content:
        if isinstance(item, str):
            if item.strip():
                parts.append(item)
        elif isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text)
    return "\n\n".join(parts) if parts else None


def slim_messages(body):
    try:
        data = json.loads(body)
        rows = []
        for m in data.get("messages") or []:
            r = {k: m.get(k) for k in MESSAGE_FIELDS if m.get(k) is not None}
            if r.get("role") == "tool":
                r.pop("content", None)
            elif isinstance(r.get("content"), list):
                flat = _flatten_content(r["content"])
                if flat is None:
                    r.pop("content", None)
                else:
                    r["content"] = flat
            rows.append(r)
        data["messages"] = rows
        return json.dumps(data).encode()
    except Exception:
        return body


_channels = (0.0, None)


def channels():
    """Every text channel in the bot's servers, in Discord sidebar order."""
    global _channels
    if _channels[1] is not None and time.time() - _channels[0] < 60:
        return _channels[1]
    out = []
    for g in discord("GET", "/users/@me/guilds"):
        chans = discord("GET", f"/guilds/{g['id']}/channels")
        cats = {c["id"]: c for c in chans if c["type"] == 4}
        def order(c):
            cat = cats.get(c.get("parent_id"))
            return (cat["position"] if cat else -1, c["position"])
        for c in sorted((c for c in chans if c["type"] in (0, 5)), key=order):
            out.append({"guild_id": g["id"], "guild": g["name"], "id": c["id"], "name": c["name"],
                        "category": (cats.get(c.get("parent_id")) or {}).get("name")})
    _channels = (time.time(), out)
    return out


def dispatch(job):
    """Inject a user turn into Hermes. In the gateway this calls the plugin's
    inject_message directly; otherwise it falls back to the session-dispatch
    plugin's inbox. True/False when it ran, None if still queued."""
    inject = getattr(sys.modules.get("juggle_runtime"), "inject", None)
    if inject is not None:
        try:
            if "origin" in job:
                return bool(inject(job["content"], origin=job["origin"]))
            return bool(inject(job["content"], session_key=job["session_key"]))
        except Exception:
            return False
    for sub in ("new", "inbox", "done"):
        (DISPATCH / sub).mkdir(parents=True, exist_ok=True)
    stem = f"juggle-{int(time.time() * 1000)}"
    tmp = DISPATCH / ("new" if "origin" in job else "inbox") / (stem + ".tmp")
    tmp.write_text(json.dumps(job))
    tmp.rename(tmp.with_suffix(".json"))
    result = DISPATCH / "done" / (stem + ".result.json")
    for _ in range(40):
        if result.exists():
            return bool(json.loads(result.read_text()).get("ok"))
        time.sleep(0.25)
    return None


def _owner_name(uid):
    """Display name of the Discord user the thread is started for."""
    try:
        return discord("GET", f"/users/{uid}").get("username") or "owner" if uid else "owner"
    except Exception:
        return "owner"


def media_file(raw):
    """Resolve a requested path; only image files under MEDIA_ROOTS pass."""
    try:
        p = Path(raw).expanduser().resolve(strict=True)
    except Exception:
        return None
    if p.suffix.lower() not in IMAGE_TYPES or not p.is_file():
        return None
    if not any(p.is_relative_to(root) for root in MEDIA_ROOTS):
        return None
    return p


def _archived(raw):
    """The archive copy of a cache path, whether or not it exists yet; None if not a cache path."""
    try:
        rel = Path(raw).expanduser().resolve().relative_to(MEDIA_ROOTS[0])
    except Exception:
        return None
    if ".." in rel.parts or rel.suffix.lower() not in IMAGE_TYPES:
        return None
    return ARCHIVE / rel


def archive_media():
    """Copy every chat image Hermes still holds into ARCHIVE; drop copies past ARCHIVE_DAYS."""
    import shutil
    src = HERMES / "cache" / "documents" / "native-inputs"
    for f in (src.glob("*/*") if src.is_dir() else ()):
        dest = _archived(f)
        if dest and f.is_file() and not f.is_symlink() and not dest.exists():
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(dest.suffix + ".part")
                shutil.copyfile(f, tmp)
                os.replace(tmp, dest)
            except OSError:
                pass
    cutoff = time.time() - ARCHIVE_DAYS * 86400
    for f in (ARCHIVE.rglob("*") if ARCHIVE.is_dir() else ()):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def _archive_loop():
    while True:
        try:
            archive_media()
        except Exception as e:
            print("archive:", e, flush=True)
        time.sleep(900)


def start_archiver():
    """One archiver per process, even across plugin reloads that re-import this file."""
    if not any(t.name == "juggle-media-archive" and t.is_alive() for t in threading.enumerate()):
        threading.Thread(target=_archive_loop, name="juggle-media-archive", daemon=True).start()


def media_from_discord(raw):
    """Last resort for an image Hermes already deleted: find the Discord message that
    carried it (from the transcript) and fetch the same attachment. Saved to ARCHIVE."""
    import sqlite3
    dest = _archived(raw)
    if not dest or not re.fullmatch(r"[A-Za-z0-9_./-]+", raw):
        return None
    try:
        db = sqlite3.connect(f"file:{HERMES / 'state.db'}?mode=ro", uri=True, timeout=5)
        row = db.execute("""SELECT m.content, s.session_key, m.platform_message_id, m.timestamp
            FROM messages m JOIN sessions s ON s.id = m.session_id
            WHERE m.role = 'user' AND instr(m.content, ?) > 0 ORDER BY m.id LIMIT 1""", (raw,)).fetchone()
        db.close()
    except Exception:
        return None
    if not row:
        return None
    content, key, pmid, ts = row
    mid = re.search(r"Triggering message id: `(\d+)`", content or "")
    mid = mid.group(1) if mid else (str(pmid) if pmid and str(pmid).isdigit() else None)
    channel = discord_channel_id(key)
    if not channel:
        return None
    paths = [p.strip() for p in re.findall(r"image_url: ([^\n\]]+?) ~\]", content)]
    try:
        index = paths.index(raw)
        if mid:
            msg = discord("GET", f"/channels/{channel}/messages/{mid}")
        else:
            # No stored id: take the latest image post at or before the time Hermes saw it.
            snow = (int((ts + 2) * 1000) - 1420070400000) << 22
            near = discord("GET", f"/channels/{channel}/messages?before={snow}&limit=20") or []
            near = [x for x in near if not (x.get("author") or {}).get("bot")
                    and sum((a.get("content_type") or "").startswith("image/") for a in x.get("attachments") or []) == len(paths)]
            if not near:
                return None
            msg = near[0]
        pics = [a for a in msg.get("attachments") or []
                if (a.get("content_type") or "").startswith("image/")]
        url = pics[index]["url"] if index < len(pics) else None
        if not url or not url.startswith("https://cdn.discordapp.com/"):
            return None
        req = urllib.request.Request(url, headers={"User-Agent": "DiscordBot (juggle, 1)"})  # CDN 403s urllib's default
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read(MAX_UPLOAD + 1)
        if not data or len(data) > MAX_UPLOAD:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return dest
    except Exception:
        return None


def compose(text, images):
    """Same shape the Discord gateway uses, so Hermes and Juggle read it alike."""
    head = "".join(
        "[The user sent an image~ attached from Juggle]\n"
        f"[If you need a closer look, use vision_analyze with image_url: {p} ~]\n"
        for p in images)
    return (head + "\n" + text).strip() if head else text

_dash_token = None


def dash_token(refresh=False):
    global _dash_token
    if _dash_token is None or refresh:
        html = urllib.request.urlopen(DASH + "/", timeout=5).read().decode()
        m = re.search(r'__HERMES_SESSION_TOKEN__\s*=\s*"([^"]+)"', html)
        _dash_token = m.group(1) if m else None
    return _dash_token


def forward(method, path_qs, body=None):
    for attempt in (0, 1):
        req = urllib.request.Request(DASH + path_qs, data=body, method=method)
        req.add_header("X-Hermes-Session-Token", dash_token(refresh=attempt == 1) or "")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and attempt == 0:
                continue
            return e.code, e.read()
    return 502, b"{}"


def delete_session(sid):
    """The dashboard's fenced delete: read the session's mutation snapshot, then
    DELETE with that revision so a session that changed meanwhile isn't removed."""
    code, body = forward("GET", f"/api/sessions/{sid}/mutation-snapshot")
    if code != 200:
        return code
    snap = json.loads(body)
    if not snap.get("exists"):
        return 200  # already gone
    q = {"request_id": str(uuid.uuid4()), "expected_revision": int(snap["runtime_revision"])}
    if snap.get("runtime_generation") is not None:
        q["expected_generation"] = int(snap["runtime_generation"])
    code, _ = forward("DELETE", f"/api/sessions/{sid}?" + urllib.parse.urlencode(q))
    return code


JUGGLE_KEY_PREFIX = "agent:main:juggle:dm:"


def today_jobs():
    """Read-only summary of scheduled jobs in every profile, for Juggle's Today page.
    Names, schedules and status only: never prompts, scripts or outputs."""
    files = [("default", HERMES / "cron" / "jobs.json")]
    files += [(p.name, p / "cron" / "jobs.json") for p in sorted((HERMES / "profiles").glob("*")) if p.is_dir()]
    out = []
    for profile, f in files:
        try:
            raw = json.loads(f.read_text())
        except Exception:
            continue
        jobs = raw.get("jobs", []) if isinstance(raw, dict) else raw
        for j in jobs if isinstance(jobs, list) else []:
            if not isinstance(j, dict):
                continue
            err = j.get("last_error") or j.get("last_delivery_error") or ""
            out.append({
                "id": f"{profile}:{j.get('id')}",
                "profile": profile,
                "name": str(j.get("name") or j.get("id") or "Job")[:120],
                "schedule": str(j.get("schedule_display") or "")[:60],
                "enabled": bool(j.get("enabled")),
                "state": j.get("state"),
                "last_status": j.get("last_status"),
                "last_error": str(err).splitlines()[0][:160] if err else None,
                "last_run_at": j.get("last_run_at"),
                "next_run_at": j.get("next_run_at"),
                "failure_streak": int(j.get("failure_streak") or 0),
            })
    return out


def _approval_mod():
    """The gateway's own approval module. The relay runs inside the gateway, so this
    is the live queue Discord's buttons and /approve resolve too."""
    return sys.modules.get("tools.approval")


def pending_approvals():
    """Every unanswered permission request, across all chats."""
    mod = _approval_mod()
    if mod is None:
        return []
    out = []
    with mod._lock:
        queues = {k: list(v) for k, v in mod._gateway_queues.items()}
    for key, entries in queues.items():
        for e in entries:
            d = e.data
            out.append({"session_key": key, "request_id": d.get("request_id"),
                        "command": str(d.get("command") or ""),
                        "description": str(d.get("description") or ""),
                        "pattern_keys": [str(p) for p in d.get("pattern_keys") or []],
                        "allow_session": bool(d.get("allow_session", True)),
                        "allow_permanent": bool(d.get("allow_permanent", True)),
                        "smart_denied": bool(d.get("smart_denied", False))})
    return out


def answer_approval(key, request_id, choice):
    mod = _approval_mod()
    if mod is None or choice not in ("once", "session", "always", "deny") or not request_id:
        return 0
    # Same rule the cards use: a scope Hermes did not offer for this request is never granted.
    with mod._lock:
        entry = mod._entry_for_request(key, request_id)
        if entry is None:
            return 0
        if choice == "always" and not entry.data.get("allow_permanent", True):
            return 0
        if choice == "session" and not entry.data.get("allow_session", True):
            return 0
    return mod.resolve_gateway_approval(key, choice, request_id=request_id)


def juggle_chat_id(key):
    return key[len(JUGGLE_KEY_PREFIX):] if (key or "").startswith(JUGGLE_KEY_PREFIX) else None


def discord_channel_id(key):
    """The Discord channel/thread a session key replies into, or None.
    Keys look like agent:main:discord:<kind>:<chat_id>[:<thread_id>]."""
    parts = (key or "").split(":")
    if len(parts) < 5 or parts[2] != "discord":
        return None
    ids = [p for p in parts[4:] if p.isdigit()]
    return ids[-1] if ids else None


def post_from_juggle(channel_id, text, images):
    """Show a Juggle-sent message in Discord, images attached, as the bot.
    Bot messages are ignored by the gateway, so Hermes still gets one turn."""
    content = ("**From Juggle:** " + text)[:1990] if text else "**From Juggle:**"
    files = [Path(p) for p in images][:6]
    if not files:
        return discord("POST", f"/channels/{channel_id}/messages",
                       {"content": content, "allowed_mentions": {"parse": []}})
    boundary = uuid.uuid4().hex
    payload = {"content": content, "allowed_mentions": {"parse": []},
               "attachments": [{"id": i, "filename": f.name} for i, f in enumerate(files)]}
    chunks = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
              f"Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n".encode()]
    for i, f in enumerate(files):
        ctype = IMAGE_TYPES.get(f.suffix.lower(), "application/octet-stream")
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[{i}]\"; "
                      f"filename=\"{f.name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode()
                      + f.read_bytes() + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(DISCORD_API + f"/channels/{channel_id}/messages", method="POST",
                                 data=b"".join(chunks))
    req.add_header("Authorization", "Bot " + env("DISCORD_BOT_TOKEN"))
    req.add_header("User-Agent", "JuggleRelay (https://github.com/hyouuu/hermes-juggle, 1)")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
        return json.loads(data) if data else {}


class Handler(BaseHTTPRequestHandler):
    server_version = "JuggleRelay"

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, data=b"{}"):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        got = self.headers.get("Authorization", "")
        ok = hmac.compare_digest(got.encode(), f"Bearer {PHONE_TOKEN}".encode())
        if not ok:
            time.sleep(1)
            self.reply(401, b'{"error":"unauthorized"}')
        return ok

    def path_parts(self):
        path, _, qs = self.path.partition("?")
        if path.startswith("/juggle"):
            path = path[len("/juggle"):]
        return path, ("?" + qs if qs else "")

    def do_GET(self):
        path, qs = self.path_parts()
        start_archiver()  # plugin reloads swap this class in without re-running __init__
        if path == "/health":
            return self.reply(200, b'{"ok":true}')
        if not self.authed():
            return
        if path == "/api/media":
            from urllib.parse import parse_qs
            raw = (parse_qs(qs.lstrip("?")).get("path") or [""])[0]
            f = media_file(raw)
            if not f:
                a = _archived(raw)
                f = a if a and a.is_file() else media_from_discord(raw)
            if not f:
                return self.reply(404, b'{"error":"not allowed"}')
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", IMAGE_TYPES[f.suffix.lower()])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            return self.wfile.write(data)
        if path == "/api/juggle/direct":
            # Addresses a paired phone can try before the hub (same network or tailnet).
            try:
                spec = importlib.util.spec_from_file_location(
                    "juggle_direct", Path(__file__).resolve().parent / "direct.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                found = mod.addresses()
            except Exception:
                found = []
            return self.reply(200, json.dumps({"direct": found}).encode())
        if path == "/api/juggle/today":
            return self.reply(200, json.dumps({"jobs": today_jobs(), "at": time.time()}).encode())
        if path == "/api/juggle/approvals":
            return self.reply(200, json.dumps({"live": _approval_mod() is not None, "approvals": pending_approvals()}).encode())
        if path == "/api/channels":
            try:
                return self.reply(200, json.dumps({"channels": channels()}).encode())
            except Exception:
                return self.reply(502, b'{"error":"discord unreachable"}')
        if path == "/api/skill-events":
            out = []
            if EVENTS.exists():
                for line in EVENTS.read_text().splitlines()[-500:]:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
            return self.reply(200, json.dumps({"events": out}).encode())
        if path == "/api/juggle/messages":
            # Newest page of many threads in one round trip, so a phone far from the
            # Mac warms its whole chat list without paying the hub latency per thread.
            q = urllib.parse.parse_qs(qs.lstrip("?"))
            ids = [i for i in (q.get("ids") or [""])[0].split(",") if re.fullmatch(ID, i)][:40]
            limits = (q.get("limits") or [""])[0].split(",")
            def one(pair):
                i, sid = pair
                try:
                    lim = max(1, min(int(limits[i]), 200))
                except Exception:
                    lim = 40
                try:
                    status, out = forward("GET", f"/api/sessions/{sid}/messages?limit={lim}&order=latest&offset=0&include_compacted=true")
                    return sid, json.loads(slim_messages(out)) if status == 200 else None
                except Exception:
                    return sid, None
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(8) as ex:
                got = dict(ex.map(one, enumerate(ids)))
            return self.reply(200, json.dumps({"threads": {k: v for k, v in got.items() if v is not None}}).encode())
        if (m := EVENTS_OK.match(path)):
            out = []
            if EVENTS.exists():
                for line in EVENTS.read_text().splitlines():
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get("session_id") == m.group(1):
                        out.append(e)
            return self.reply(200, json.dumps({"events": out}).encode())
        if not any(p.match(path) for p in GET_OK):
            return self.reply(404, b'{"error":"not allowed"}')
        try:
            status, out = forward("GET", path + qs)
            if status == 200 and path.endswith("/messages"):
                out = slim_messages(out)
            elif status == 200 and path == "/api/sessions":
                out = patch_sessions_active(out)
            self.reply(status, out)
        except Exception:
            self.reply(502, b'{"error":"dashboard unreachable"}')

    def do_PATCH(self):
        path, _ = self.path_parts()
        if not self.authed():
            return
        if not PATCH_OK.match(path):
            return self.reply(404, b'{"error":"not allowed"}')
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 4096)
            fields = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.reply(400, b'{"error":"bad json"}')
        if not isinstance(fields, dict) or not fields or set(fields) - PATCH_FIELDS:
            return self.reply(400, b'{"error":"only unread can be changed"}')
        try:
            self.reply(*forward("PATCH", path, json.dumps(fields).encode()))
        except Exception:
            self.reply(502, b'{"error":"dashboard unreachable"}')

    def reply_juggle(self, chat_id, text, extra=None):
        live = sys.modules.get("juggle_live")
        if not live or not live.running():
            return self.reply(503, b'{"error":"the Juggle platform is starting, try again in a moment"}')
        try:
            live.deliver(chat_id, text)
        except Exception as e:
            return self.reply(503, json.dumps({"error": str(e)[:200]}).encode())
        self.reply(200, json.dumps({"ok": True, "chat_id": chat_id, **(extra or {})}).encode())

    def new_juggle_chat(self):
        """Start a brand-new Juggle chat with its first message."""
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 16384)
            body = json.loads(self.rfile.read(n) or b"{}")
            text = (body.get("text") or "").strip()
            images = [str(f) for f in (media_file(p) for p in body.get("images") or [])
                      if f and f.is_relative_to(UPLOADS.resolve())][:6]
        except Exception:
            return self.reply(400, b'{"error":"bad json"}')
        if not text and not images:
            return self.reply(400, b'{"error":"empty"}')
        live = sys.modules.get("juggle_live")
        if not live:
            return self.reply(503, b'{"error":"the Juggle platform is not loaded"}')
        cid = live.new_chat_id()
        self.reply_juggle(cid, compose(text, images), {"session_key": JUGGLE_KEY_PREFIX + cid})

    def delete_sessions(self):
        """Delete Hermes sessions (history, files) the user picked in Juggle.
        Uses the dashboard's per-session DELETE, which also scrubs on-disk
        snapshots. Discord/Telegram messages themselves are left alone."""
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 65536)
            ids = json.loads(self.rfile.read(n) or b"{}").get("ids")
        except Exception:
            return self.reply(400, b'{"error":"bad json"}')
        if not isinstance(ids, list) or not 0 < len(ids) <= 500 or \
                not all(isinstance(i, str) and re.fullmatch(ID, i) for i in ids):
            return self.reply(400, b'{"error":"ids must be 1-500 session ids"}')
        deleted, failed = [], []
        for sid in dict.fromkeys(ids):
            try:
                code = delete_session(sid)
            except Exception:
                code = 502
            (deleted if 200 <= code < 300 else failed).append(sid)
        self.reply(200 if deleted or not failed else 502,
                   json.dumps({"deleted": deleted, "failed": failed}).encode())

    def rename_discord(self):
        """Rename a Discord thread or channel the user renamed in Juggle.

        Body: {"id", "name"}. Only channels and threads in servers the bot is
        already in are accepted. Text channel names get Discord's own form
        (lowercase, hyphens); threads keep the name as typed."""
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 4096)
            body = json.loads(self.rfile.read(n) or b"{}")
            cid = str(body.get("id") or "")
            name = " ".join(str(body.get("name") or "").split())[:100]
        except Exception:
            return self.reply(400, b'{"error":"bad json"}')
        if not re.fullmatch(r"\d{15,22}", cid) or not name:
            return self.reply(400, b'{"error":"id and name required"}')
        try:
            ch = discord("GET", f"/channels/{cid}")
            if not any(c["guild_id"] == str(ch.get("guild_id")) for c in channels()):
                return self.reply(404, b'{"error":"unknown server"}')
            if ch.get("type") in (0, 5):
                name = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:100]
                if not name:
                    return self.reply(400, b'{"error":"name has no usable characters"}')
            elif ch.get("type") not in (10, 11, 12):
                return self.reply(400, b'{"error":"not a thread or text channel"}')
            done = discord("PATCH", f"/channels/{cid}", {"name": name})
            if ch.get("type") in (0, 5):
                global _channels
                _channels = (0.0, None)
            self.reply(200, json.dumps({"ok": True, "name": done.get("name", name)}).encode())
        except urllib.error.HTTPError as e:
            msg = "Discord limits renames to 2 per 10 minutes; try again later" if e.code == 429 else f"Discord said {e.code}"
            self.reply(502, json.dumps({"error": msg}).encode())
        except Exception:
            self.reply(502, b'{"error":"discord unreachable"}')

    def do_POST(self):
        """Reply from Juggle: queue the text as a user turn in the session's
        gateway conversation via the session-dispatch plugin's inbox."""
        path, _ = self.path_parts()
        if path == "/pair" or path.startswith("/e2e/"):
            return _e2e().handle(self, path, f"http://127.0.0.1:{PORT}", PHONE_TOKEN)
        if not self.authed():
            return
        if UPLOAD_OK.match(path):
            return self.upload()
        if path == "/api/threads":
            return self.new_thread()
        if path == "/api/juggle/chats":
            return self.new_juggle_chat()
        if path == "/api/sessions/delete":
            return self.delete_sessions()
        if path == "/api/discord/rename":
            return self.rename_discord()
        if path == "/api/juggle/approve":
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 4096)
                b = json.loads(self.rfile.read(n) or b"{}")
                got = answer_approval(str(b.get("session_key") or ""), str(b.get("request_id") or ""),
                                      str(b.get("choice") or ""))
            except Exception:
                return self.reply(400, b'{"error":"bad json"}')
            return self.reply(200 if got else 409, json.dumps({"resolved": got}).encode())
        m = REPLY_OK.match(path)
        if not m:
            return self.reply(404, b'{"error":"not allowed"}')
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 16384)
            body = json.loads(self.rfile.read(n) or b"{}")
            text = (body.get("text") or "").strip()
            images = [str(f) for f in (media_file(p) for p in body.get("images") or [])
                      if f and f.is_relative_to(UPLOADS.resolve())][:6]
        except Exception:
            return self.reply(400, b'{"error":"bad json"}')
        if not text and not images:
            return self.reply(400, b'{"error":"empty"}')
        typed = text
        text = compose(text, images)
        try:
            code, body = forward("GET", f"/api/sessions/{m.group(1)}")
            s = json.loads(body) if code == 200 else {}
            s = s.get("session", s)
        except Exception:
            return self.reply(502, b'{"error":"dashboard unreachable"}')
        key = s.get("session_key")
        jid = juggle_chat_id(key)
        if jid:
            return self.reply_juggle(jid, text)
        if not key or s.get("source") == "cron":
            return self.reply(409, b'{"error":"this session has no live chat to reply into"}')
        ok = dispatch({"session_key": key, "content": text})
        cid = discord_channel_id(key)
        if cid and ok is not False:
            def mirror():  # so the Discord thread shows what was sent from Juggle, images included
                try:
                    post_from_juggle(cid, typed, images)
                except Exception:
                    pass
            # Off the request path: an image upload to Discord can outlast the app's timeout,
            # and the app would then put an already-sent message back in the input bar.
            threading.Thread(target=mirror, daemon=True).start()
        if ok is None:
            return self.reply(202, b'{"ok":true,"queued":true}')
        self.reply(200 if ok else 503, json.dumps({"ok": ok}).encode())

    def new_thread(self):
        """Start a new conversation from Juggle.

        Body: {"guild_id", "channel_id" | "new_channel", "title", "text", "images"?}.
        Optionally creates the channel, then a thread in it named *title*, adds
        Xun, posts the prompt so Discord shows it, and starts a Hermes session
        there. Only servers the bot is already in are accepted."""
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 16384)
            body = json.loads(self.rfile.read(n) or b"{}")
            guild = str(body.get("guild_id") or "")
            text = (body.get("text") or "").strip()
            title = (body.get("title") or "").strip()[:95] or text[:60] or "New thread"
            new_channel = re.sub(r"[^a-z0-9_-]+", "-", (body.get("new_channel") or "").strip().lower()).strip("-")[:90]
            images = [str(f) for f in (media_file(p) for p in body.get("images") or [])
                      if f and f.is_relative_to(UPLOADS.resolve())][:6]
        except Exception:
            return self.reply(400, b'{"error":"bad json"}')
        if not text and not images:
            return self.reply(400, b'{"error":"empty"}')
        try:
            known = channels()
            if not any(c["guild_id"] == guild for c in known):
                return self.reply(404, b'{"error":"unknown server"}')
            if new_channel:
                ch = discord("POST", f"/guilds/{guild}/channels", {"name": new_channel, "type": 0})
                channel_id, channel_name = ch["id"], ch["name"]
                global _channels
                _channels = (0.0, None)
            else:
                c = next((c for c in known if c["guild_id"] == guild and c["id"] == str(body.get("channel_id"))), None)
                if not c:
                    return self.reply(404, b'{"error":"unknown channel"}')
                channel_id, channel_name = c["id"], c["name"]
            gname = next(c["guild"] for c in known if c["guild_id"] == guild)
            th = discord("POST", f"/channels/{channel_id}/threads",
                         {"name": title, "type": 11, "auto_archive_duration": 10080})
            uid = env("DISCORD_ALLOWED_USERS").split(",")[0].strip()
            if uid:
                discord("PUT", f"/channels/{th['id']}/thread-members/{uid}")
            msg = post_from_juggle(th["id"], text, images)
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode(errors="replace")
            return self.reply(502, json.dumps({"error": f"discord {e.code}", "detail": detail}).encode())
        except Exception as e:
            return self.reply(502, json.dumps({"error": f"discord unreachable: {type(e).__name__}"}).encode())
        origin = {"platform": "discord", "chat_id": th["id"], "chat_type": "thread",
                  "chat_name": f"{gname} / #{channel_name} / {title}", "thread_id": th["id"],
                  "parent_chat_id": channel_id, "guild_id": guild, "scope_id": guild,
                  "user_id": uid, "user_name": _owner_name(uid), "message_id": msg.get("id")}
        live = sys.modules.get("juggle_live")
        ok = False
        if live and getattr(live, "deliver_on", None):
            try:  # as the owner's own Discord message, so Hermes admits it
                ok = live.deliver_on("discord", origin, compose(text, images))
            except Exception:
                ok = False
        if ok is False:
            ok = dispatch({"origin": origin, "content": compose(text, images)})
        self.reply(200 if ok is not False else 503, json.dumps({
            "ok": ok is not False, "queued": ok is None, "thread_id": th["id"], "channel_id": channel_id,
            "session_key": f"agent:main:discord:thread:{th['id']}:{th['id']}"}).encode())

    def upload(self):
        """Raw image body -> ~/.hermes/juggle/uploads/<random>.<ext>; returns its path."""
        import secrets
        ext = UPLOAD_EXT.get(self.headers.get("Content-Type", "").split(";")[0].strip())
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not ext:
            return self.reply(415, b'{"error":"images only"}')
        if not 0 < n <= MAX_UPLOAD:
            return self.reply(413, b'{"error":"too large"}')
        data = self.rfile.read(n)
        UPLOADS.mkdir(parents=True, exist_ok=True)
        dest = UPLOADS / (time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4) + ext)
        dest.write_bytes(data)
        self.reply(200, json.dumps({"path": str(dest)}).encode())


if __name__ == "__main__":
    start_archiver()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

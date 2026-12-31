"""
instances_api.py  –  HTTP API, logins and schedule for instances.py

Two kinds of caller:
  admin  header X-API-Token: <API_TOKEN>    every instance, users, create / delete
  user   header X-Session: <from /login>    only the instances assigned to them
"""
import hmac
import logging
import re
import secrets
import threading
import time
from functools import wraps

from flask import Blueprint, g, jsonify, request, send_file
from werkzeug.security import check_password_hash, generate_password_hash

import instances as core
import masters
from instances import InstanceError

bp  = Blueprint("instances", __name__)
log = logging.getLogger("erp_api")

USERS       = core.STATE_DIR / "users.json"
USER_RE     = re.compile(r"[a-z0-9][a-z0-9._-]{0,30}")
SESSION_TTL = 12 * 3600
MAX_FAILS, FAIL_WINDOW = 5, 300

_sessions, _fails, _auth_lock = {}, {}, threading.Lock()
_dummy_hash = generate_password_hash(secrets.token_hex(8))


@bp.errorhandler(InstanceError)
def _instance_error(e):
    return jsonify({"error": str(e)}), e.code


# ── Login ─────────────────────────────────────────────────────────────────────
def _identify():
    token, expected = request.headers.get("X-API-Token", ""), core.env_value("API_TOKEN")
    if token and core.token_problem():
        raise InstanceError(core.token_problem(), 503)
    if token and expected and hmac.compare_digest(token.encode(), expected.encode()):
        return {"name": "admin", "admin": True}
    with _auth_lock:
        s = _sessions.get(request.headers.get("X-Session", ""))
        if s and s["expires"] < time.time():
            s = None
    # Read the account every time, so changes by the admin apply at once
    user = core.read_json(USERS, {}).get(s["user"]) if s else None
    if user:
        return {"name": s["user"], "admin": False, "instances": user["instances"]}
    return None


def signed_in(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        g.who = _identify()
        if not g.who:
            return jsonify({"error": "Sign in first"}), 401
        name = kwargs.get("name")
        # 404 and not 403: a user cannot find out which other instances exist
        if name and not g.who["admin"] and name not in g.who["instances"]:
            return jsonify({"error": "No such instance"}), 404
        return f(*args, **kwargs)
    return wrapper


def admin_only(f):
    @wraps(f)
    @signed_in
    def wrapper(*args, **kwargs):
        if not g.who["admin"]:
            return jsonify({"error": "Administrators only"}), 403
        return f(*args, **kwargs)
    return wrapper


def body():
    data = request.get_json(silent=True)
    if data is None and not request.data:
        return {}
    if not isinstance(data, dict):
        raise InstanceError("Send a JSON object")
    return data


@bp.post("/api/login")
def login():
    d, now = body(), time.time()
    name, password = str(d.get("username", "")).strip().lower(), str(d.get("password", ""))
    key = (request.remote_addr, name)
    with _auth_lock:
        for k in [k for k, v in _fails.items() if v[-1] < now - FAIL_WINDOW]:
            del _fails[k]
        for k in [k for k, v in _sessions.items() if v["expires"] < now]:
            del _sessions[k]
        if len([t for t in _fails.get(key, []) if t > now - FAIL_WINDOW]) >= MAX_FAILS:
            return jsonify({"error": "Too many attempts. Try again in 5 minutes."}), 429
    user = core.read_json(USERS, {}).get(name)
    # Same work for unknown names, so timing does not reveal which users exist
    ok = check_password_hash(user["password"] if user else _dummy_hash, password)
    with _auth_lock:
        if not (user and ok):
            _fails.setdefault(key, []).append(now)
            return jsonify({"error": "Wrong username or password"}), 401
        _fails.pop(key, None)
        sid = secrets.token_urlsafe(32)
        _sessions[sid] = {"user": name, "expires": now + SESSION_TTL}
    return jsonify({"session": sid, "username": name})


@bp.post("/api/logout")
def logout():
    with _auth_lock:
        _sessions.pop(request.headers.get("X-Session", ""), None)
    return jsonify({"status": "signed_out"})


def _end_sessions(user):
    with _auth_lock:
        for k in [k for k, v in _sessions.items() if v["user"] == user]:
            del _sessions[k]


# ── Instances ─────────────────────────────────────────────────────────────────
@bp.get("/instances")
def page():
    return send_file(core.SCRIPT_DIR / "web" / "instances.html", max_age=0)


@bp.get("/api/instances")
@signed_in
def list_instances():
    who, docker_error = g.who, None
    try:
        states = core.states()
    except InstanceError as e:
        states, docker_error = {}, str(e)
    out = []
    engines = {n: m["engine"] for n, m in masters.load().items()}
    for name, i in sorted(core.load().items(), key=lambda kv: kv[1]["port"]):
        if who["admin"] or name in who["instances"]:
            out.append({"name": name, "label": i["label"], "port": i["port"], "db_user": i["db_user"],
                        "master": core.master_of(i), "engine": engines.get(core.master_of(i), "mysql"),
                        "memory": i["memory"], "schedule": i["schedule"], "disabled_by": i["disabled_by"],
                        "last_refresh": i["last_refresh"], "ready": core.ready(i), "job": core.job(name),
                        "state": "unknown" if docker_error else states.get(name, "missing")})
    res = {"user": who["name"], "admin": who["admin"], "instances": out, "docker_error": docker_error}
    if who["admin"]:
        res["masters"] = masters.overview()
        res["master_options"] = {"images": masters.IMAGES, "ssl_modes": masters.SSL_MODES,
                                 "schedules": masters.SCHEDULES}
        res["users"] = [{"name": n, "instances": u["instances"]}
                        for n, u in sorted(core.read_json(USERS, {}).items())]
    return jsonify(res)


@bp.get("/api/instances/suggest-port")
@admin_only
def suggest_port():
    return jsonify({"port": core.suggest_port()})


@bp.post("/api/instances")
@admin_only
def create_instance():
    d = body()
    password = core.create(d.get("name"), d.get("port"), d.get("label") or "", d.get("db_user") or "",
                           d.get("db_password") or "", d.get("memory") or "512M", d.get("schedule"),
                           d.get("master") or core.DEFAULT)
    log.info("instance %s created", d["name"])
    return jsonify({"status": "creating", "db_password": password,
                    "db_user": core.get(d["name"])["db_user"]}), 201


@bp.patch("/api/instances/<name>")
@signed_in
def edit_instance(name):
    d = body()
    if not g.who["admin"] and set(d) - {"schedule"}:
        return jsonify({"error": "Only an administrator can change that"}), 403
    if "schedule" in d:
        core.set_schedule(name, d["schedule"])
    if set(d) & {"label", "port", "memory"}:
        core.edit(name, d.get("label"), d.get("port"), d.get("memory"))
    return jsonify({"status": "saved"})


@bp.delete("/api/instances/<name>")
@admin_only
def delete_instance(name):
    if body().get("confirm") != name:
        raise InstanceError("Type the instance name to confirm")
    core.delete(name)
    with core.edit_json(USERS, {}) as users:
        for u in users.values():
            u["instances"] = [i for i in u["instances"] if i != name]
    log.info("instance %s deleted", name)
    return jsonify({"status": "deleted"})


@bp.post("/api/instances/<name>/<any(enable, disable, refresh, cancel, password):action>")
@signed_in
def instance_action(name, action):
    log.info("instance %s: %s by %s", name, action, g.who["name"])
    if action == "refresh":
        core.start_refresh(name, g.who["name"])
        return jsonify({"status": "refreshing"})
    if action == "cancel":
        core.cancel_refresh(name)
        return jsonify({"status": "cancelling"})
    if action == "password":
        password = core.set_password(name, body().get("password") or "")
        return jsonify({"status": "changed", "db_password": password})
    core.set_enabled(name, action == "enable", g.who["admin"])
    return jsonify({"status": action + "d"})


# ── Masters (admin) ───────────────────────────────────────────────────────────
@bp.post("/api/masters")
@admin_only
def create_master():
    d = body()
    missing = masters.create(d.get("name"), d)
    log.info("master %s created", d["name"])
    return jsonify({"status": "created", "problem": missing}), 201


@bp.patch("/api/masters/<master>")
@admin_only
def edit_master(master):
    return jsonify({"status": "saved", "problem": masters.edit(master, body())})


@bp.delete("/api/masters/<master>")
@admin_only
def delete_master(master):
    if body().get("confirm") != master:
        raise InstanceError("Type the master's name to confirm")
    masters.delete(master)
    log.info("master %s deleted", master)
    return jsonify({"status": "deleted"})


@bp.post("/api/masters/<master>/<any(sync, stop, test):action>")
@admin_only
def master_action(master, action):
    log.info("master %s: %s", master, action)
    if action == "test":
        return jsonify(masters.test(master))
    if action == "stop":
        masters.stop_sync(master)
        return jsonify({"status": "stopping"})
    masters.start_sync(master, body().get("mode") or "")
    return jsonify({"status": "running"}), 202


# ── Users (admin) ─────────────────────────────────────────────────────────────
@bp.put("/api/users/<username>")
@admin_only
def save_user(username):
    d = body()
    if not USER_RE.fullmatch(username) or username == "admin":
        raise InstanceError("Username must be 1-31 lowercase letters, digits, dots or dashes, and not admin")
    assigned = d.get("instances")
    if assigned is not None:
        known = core.load()
        if not isinstance(assigned, list) or any(not isinstance(i, str) or i not in known for i in assigned):
            raise InstanceError("Unknown instance in the list")
    password = d.get("password") or ""
    if password:
        core.check_password(password)
    with core.edit_json(USERS, {}) as users:
        if username not in users and not password:
            raise InstanceError("A new user needs a password")
        user = users.setdefault(username, {"instances": []})
        if password:
            user["password"] = generate_password_hash(password)
        if assigned is not None:
            user["instances"] = sorted(set(assigned))
    if password:
        _end_sessions(username)
    return jsonify({"status": "saved"})


@bp.delete("/api/users/<username>")
@admin_only
def delete_user(username):
    with core.edit_json(USERS, {}) as users:
        if users.pop(username, None) is None:
            raise InstanceError("No such user", 404)
    _end_sessions(username)
    return jsonify({"status": "deleted"})


# ── Scheduled syncs and refreshes ───────────────────────────────────────────────────────
def start_scheduler():
    def loop():
        while True:
            for check in (masters.run_due, core.run_due):
                try:
                    check()
                except Exception:
                    log.exception("Schedule check failed")
            time.sleep(30)
    threading.Thread(target=loop, daemon=True, name="instance-scheduler").start()

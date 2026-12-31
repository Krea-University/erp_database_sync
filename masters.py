#!/usr/bin/env python3
"""
masters.py  –  The production servers (MySQL or MariaDB) that are mirrored here

Everything about a master is set in the UI, except its password: that is read from
.env only (MASTER_<NAME>_PASSWORD) and is never accepted, stored or shown here.

Each master is synced by sync.sh into its own mirror container. The "default"
master is PROD_DB_* from .env, mirrored in mysql_local and scheduled by cron; the
others are created and scheduled from here.

Usage:
  python3 masters.py list
  python3 masters.py sync <name> [incremental|full]
"""
import contextlib
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

import instances as core
from instances import DEFAULT, InstanceError

LABEL     = "erp.master"
MEMORY    = "erp.memory"            # label: the setting the container was built with
NAME_RE   = re.compile(r"[a-z][a-z0-9-]{0,30}")
HOST_RE   = re.compile(r"[A-Za-z0-9:][A-Za-z0-9._:-]{0,252}")
# Mirrors and instances run the engine of the master. MySQL 8.4 is missing because it
# no longer supports the mysql_native_password logins used here.
IMAGES    = {"mysql": ("8.0",), "mariadb": ("11.8", "11.4", "10.11", "10.6")}
SSL_MODES = {"mysql": ("", "DISABLED", "REQUIRED", "VERIFY_CA", "VERIFY_IDENTITY"),
             "mariadb": ("", "DISABLED", "REQUIRED", "VERIFY_IDENTITY")}
SCHEDULES = (0, 15, 30, 60, 120, 180, 360, 720, 1440)      # minutes; 0 = manual

# setting → (variable in sync.env / .env, value when not set)
SETTINGS = {
    "host": ("PROD_DB_HOST", ""), "port": ("PROD_DB_PORT", 3306), "user": ("PROD_DB_USER", ""),
    "ssl_mode": ("PROD_DB_SSL_MODE", ""), "exclude_dbs": ("SYNC_EXCLUDE_DBS", ""),
    "exclude_tables": ("SYNC_EXCLUDE_TABLES", ""), "schema_only": ("SYNC_SCHEMA_ONLY_TABLES", ""),
    "parallel": ("SYNC_PARALLEL", 4), "detect": ("SYNC_CHANGE_DETECT", "stats"),
    "full_hour": ("FULL_SYNC_HOUR", ""),
}


# ── Registry ──────────────────────────────────────────────────────────────────
def _registry():
    return core.STATE_DIR / "masters.json"


def _dir(name):
    return core.STATE_DIR / "masters" / name


def load():
    """Every master by name, the one from .env first."""
    saved = core.load_masters()
    default = {"label": "", "engine": "mysql", "version": "8.0", **_env_settings(), **saved.get(DEFAULT, {}),
               "from_env": DEFAULT not in saved}
    return {DEFAULT: default, **{n: m for n, m in sorted(saved.items()) if n != DEFAULT}}


def get(name):
    m = load().get(name)
    if m is None:
        raise InstanceError("No such master", 404)
    return m


def _env_settings():
    out = {}
    for key, (var, fallback) in SETTINGS.items():
        val = core.env_value(var, "") or fallback
        if isinstance(fallback, int):
            val = int(val) if str(val).isdigit() else fallback
        out[key] = val
    if str(out["full_hour"]).isdigit():
        out["full_hour"] = int(out["full_hour"])
    return out


def default_overrides():
    """What was changed in the UI for the default master, as .env variables."""
    saved = core.load_masters().get(DEFAULT)
    return {var: str(saved[key]) for key, (var, _) in SETTINGS.items()} if saved else {}


def password_var(name):
    return "PROD_DB_PASS" if name == DEFAULT else f"MASTER_{name.upper().replace('-', '_')}_PASSWORD"


def _ssl_var(name, part):
    return f"PROD_DB_SSL_{part}" if name == DEFAULT else f"MASTER_{name.upper().replace('-', '_')}_SSL_{part}"


def problem(name, m):
    """What is still missing before this master can be synced, or None."""
    if not m["host"] or not m["user"]:
        return "Set the host and the user"
    if not core.env_value(password_var(name)):
        return f"Add {password_var(name)} to .env on the server"
    if m["ssl_mode"].startswith("VERIFY") and not core.env_value(_ssl_var(name, "CA")):
        return f"Add {_ssl_var(name, 'CA')} to .env on the server, or choose another SSL mode"
    return None


def _number(d, key, low, high, what):
    v = d[key]
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise InstanceError(f"{what} must be a number from {low} to {high}")
    return v


def _text(d, key, what, limit):
    v = d[key]
    # Written to sync.env in single quotes
    if not isinstance(v, str) or len(v) > limit or "'" in v or not (v.isprintable() or v == ""):
        raise InstanceError(f"{what} must be text without quotes, at most {limit} characters")
    return v.strip()


def _check(m):
    out = dict(m)
    if m["version"] not in IMAGES[m["engine"]]:
        raise InstanceError(f"Version must be one of {', '.join(IMAGES[m['engine']])}")
    if not isinstance(m["host"], str) or not HOST_RE.fullmatch(m["host"]):
        raise InstanceError("Host must be a host name or an IP address")
    out["port"] = _number(m, "port", 1, 65535, "Port")
    out["user"] = _text(m, "user", "User", 80)
    if not out["user"]:
        raise InstanceError("User is missing")
    out["label"] = _text(m, "label", "Label", 80)
    if m["ssl_mode"] not in SSL_MODES[m["engine"]]:
        raise InstanceError(f"SSL mode is not supported for {m['engine']}")
    for key, what in (("exclude_dbs", "Databases to skip"), ("exclude_tables", "Tables to skip"),
                      ("schema_only", "Tables without rows")):
        out[key] = _text(m, key, what, 1000)
        try:
            re.compile(out[key])
        except re.error as e:
            raise InstanceError(f"{what} is not a valid regular expression: {e}")
    out["parallel"] = _number(m, "parallel", 1, 32, "Tables at once")
    if m["detect"] not in ("stats", "checksum"):
        raise InstanceError("Change detection must be stats or checksum")
    if m["full_hour"] != "":
        out["full_hour"] = _number(m, "full_hour", 0, 23, "Hour of the full sync")
    return out


def _write_sync_env(name, m):
    values = {var: m[key] for key, (var, _) in SETTINGS.items()}
    if name != DEFAULT:
        values["DB_ENGINE"] = m["engine"]
    path = _dir(name) / "sync.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("# Written by masters.py - change it in the UI\n"
                   + "".join(f"{k}='{v}'\n" for k, v in values.items()), encoding="utf-8")
    os.replace(tmp, path)


def _refuse_password(d):
    if any("pass" in k.lower() for k in d):
        raise InstanceError("A master's password is read from .env only; it cannot be set here")


def create(name, d):
    _refuse_password(d)
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name == DEFAULT:
        raise InstanceError("Name must be 1-31 lowercase letters, digits or dashes, start with a letter, and not be default")
    engine = d.get("engine", "mysql")
    if not isinstance(engine, str) or engine not in IMAGES:
        raise InstanceError("Type must be mysql or mariadb")
    m = {"label": "", "engine": engine, "version": IMAGES[engine][0], "memory": "1G", "schedule": 0,
         **{k: v[1] for k, v in SETTINGS.items()},
         **{k: v for k, v in d.items() if k in SETTINGS or k in ("label", "engine", "version", "memory", "schedule")}}
    m = _check(m)
    core.check_memory(m["memory"])
    _check_schedule(m["schedule"])
    with core.edit_json(_registry(), {}) as reg:
        if name in reg:
            raise InstanceError(f"Master '{name}' already exists", 409)
        if core.docker("volume", "inspect", volume(name), check=False)[0] == 0:
            raise InstanceError(f"Docker volume {volume(name)} already exists. Remove it or pick another name.", 409)
        _write_sync_env(name, m)
        reg[name] = {**m, "created": time.time(), "schedule_set": time.time(), "last_auto": 0}
    return problem(name, m)


def _check_schedule(v):
    if isinstance(v, bool) or v not in SCHEDULES:
        raise InstanceError("Unknown sync schedule")


def edit(name, d):
    _refuse_password(d)
    old = get(name)
    if any(k in d and d[k] != old[k] for k in ("engine", "version")):
        raise InstanceError("Type and version cannot change, because the mirror already uses them. Create a new master.")
    with _idle(name):
        new = _check({**old, **{k: v for k, v in d.items() if k in SETTINGS or k == "label"}})
        new.pop("from_env", None)
        if name != DEFAULT:
            if "memory" in d:
                new["memory"] = core.check_memory(d["memory"])
            if "schedule" in d and d["schedule"] != old["schedule"]:
                _check_schedule(d["schedule"])
                new.update(schedule=d["schedule"], schedule_set=time.time())
        with core.edit_json(_registry(), {}) as reg:
            _write_sync_env(name, new)
            reg[name] = new
        if (new["host"], new["port"]) != (old["host"], old["port"]):
            # Maybe another server: compare nothing with the old one, copy every table
            with contextlib.suppress(FileNotFoundError):
                os.remove(core.master_state(name) / "fingerprints.tsv")
    return problem(name, new)


def delete(name):
    """Delete a master with its mirror; for the default one, go back to the values in .env."""
    get(name)
    with core.edit_json(core.REGISTRY, {}) as instances:       # nobody can create one meanwhile
        users = sorted(n for n, i in instances.items() if core.master_of(i) == name)
        if name != DEFAULT and users:
            raise InstanceError(f"Used by instance(s) {', '.join(users)}. Delete them first.", 409)
        with _idle(name):
            if name != DEFAULT:
                _remove_mirror(name)
                if core.docker("volume", "inspect", volume(name), check=False)[0] == 0:
                    core.docker("volume", "rm", volume(name))
                backups = core.env_value("BACKUP_DIR")
                if backups:
                    shutil.rmtree(pathlib.Path(backups) / f"master_{name}", ignore_errors=True)
            with core.edit_json(_registry(), {}) as reg:
                reg.pop(name, None)
            if name == DEFAULT:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(_dir(name) / "sync.env")
            else:
                shutil.rmtree(_dir(name), ignore_errors=True)


# ── Mirror containers ─────────────────────────────────────────────────────────
def volume(name):
    return f"{core.mirror(name)}_data"


def _remove_mirror(name):
    for cont in (core.mirror(name), f"{core.mirror(name)}_build"):
        code, label = core.docker("inspect", "-f", '{{index .Config.Labels "%s"}}' % LABEL, cont, check=False)
        if code != 0:
            continue
        if label != name:
            raise InstanceError(f"Container {cont} exists but does not belong to this app", 409)
        core.docker("stop", "-t", "60", cont, timeout=90)
        core.docker("rm", cont)


def ensure_mirror(name, m, say=lambda text: None):
    """Have the mirror container running with the current settings. Call with the sync lock held."""
    cont = core.mirror(name)
    code, out = core.docker("inspect", "-f", '{{.State.Running}}|{{index .Config.Labels "%s"}}' % MEMORY, cont, check=False)
    if name == DEFAULT:
        if not out.startswith("true|"):
            raise InstanceError(f"The mirror ({cont}) is not running. Run: docker compose up -d", 409)
        return
    if code == 0 and out == f"true|{m['memory']}":
        return
    image = f"{m['engine']}:{m['version']}"
    if core.docker("image", "inspect", image, check=False)[0] != 0:
        say(f"downloading {image}")
        core.docker("pull", image, timeout=3600)
    say("starting the mirror")
    _remove_mirror(name)
    # No port is published: instances reach it over the docker network, sync.sh with docker exec
    core.create_container(cont, f"{cont}_build",
                          ["--label", f"{LABEL}={name}", "--label", f"{MEMORY}={m['memory']}",
                           "--restart", "unless-stopped", "-v", f"{volume(name)}:/var/lib/mysql"],
                          image, m["engine"], [f"--innodb-buffer-pool-size={m['memory']}"])
    core.docker("start", cont)
    core.wait_ready(cont)


# ── Sync jobs: their own process, like instance refreshes ─────────────────────
def _job_lock(name):
    return _dir(name) / "job.lock"


@contextlib.contextmanager
def _idle(name):
    """Hold off syncs and refreshes from this mirror while its settings change."""
    with core.file_lock(_job_lock(name), wait=False) as job, \
            core.file_lock(core.sync_lock_path(name), wait=False) as sync:
        if not (job and sync):
            raise InstanceError("A sync or a refresh from this master is running. Try again when it is done.", 409)
        yield


def job(name):
    j = core.read_json(_dir(name) / "job.json", None)
    if j and j["status"] == "running" and time.time() - j["updated"] > 20:
        with core.file_lock(_job_lock(name), wait=False) as got:
            if got:
                j.update(status="stopped", error=None)
    return j


def _set_job(name, status, **extra):
    core.write_json(_dir(name) / "job.json", {"status": status, "updated": time.time(), "error": None, **extra})


def _log_path(name):
    return core.LOG_DIR / f"master_{name}.log"


def start_sync(name, mode="", trigger="dashboard"):
    m = get(name)
    if mode not in ("", "incremental", "full"):
        raise InstanceError("Mode must be incremental or full")
    if problem(name, m):
        raise InstanceError(problem(name, m), 409)
    with _idle(name):
        j = job(name)
        if j and j["status"] == "running":
            raise InstanceError("A sync is already starting", 409)
        _set_job(name, "running", phase="starting")
    core.LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(_log_path(name), "w") as lf:          # only the last run; sync.sh keeps a log of each
        proc = subprocess.Popen([sys.executable, str(core.SCRIPT_DIR / "masters.py"), "sync", name, mode, trigger],
                                stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                cwd=str(core.SCRIPT_DIR), start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()


def sync(name, mode="", trigger="manual"):
    """Worker: prepare the mirror and run sync.sh."""
    def say(text):
        print(f"{name}: {text}", flush=True)
        _set_job(name, "running", phase=text)

    m = get(name)
    with core.file_lock(_job_lock(name)):
        try:
            if problem(name, m):
                raise InstanceError(problem(name, m))
            say("checking the mirror")
            with core.file_lock(core.sync_lock_path(name), wait=False) as got:
                if not got:
                    raise InstanceError("The mirror is busy. Try again later.")
                ensure_mirror(name, m, say)
            say("syncing")
            cmd = ["bash", str(core.SCRIPT_DIR / "sync.sh"), "--master", name] + ([f"--{mode}"] if mode else [])
            code = subprocess.run(cmd, cwd=str(core.SCRIPT_DIR), stdin=subprocess.DEVNULL,
                                  env={**os.environ, "SYNC_TRIGGER": trigger}).returncode
            if code != 0:
                raise InstanceError("The sync failed. See its log.")
            _set_job(name, "done")
            return True
        except Exception as e:
            print(f"[ERROR] {name}: {e}", flush=True)
            _set_job(name, "failed", error=str(e))
            return False


def stop_sync(name):
    get(name)
    cur = core.current_run(core.master_state(name))
    # The lock proves that the process id is still that sync and not a newer program
    if not cur or not core.mirror_busy(name):
        raise InstanceError("No sync is running", 409)
    pgid = int(cur.get("pgid") or 0)
    with contextlib.suppress(ProcessLookupError):
        if pgid and pgid != os.getpgid(0):
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(int(cur["pid"]), signal.SIGTERM)


def last_run(name):
    try:
        lines = (core.master_state(name) / "history.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        with contextlib.suppress(ValueError):
            return json.loads(line)
    return None


def overview():
    """Everything the UI shows about the masters. Says whether a password is set, never what it is."""
    used = {}
    for n, i in core.load().items():
        used.setdefault(core.master_of(i), []).append(n)
    out = []
    for name, m in load().items():
        shown = {k: v for k, v in m.items() if k not in ("created", "schedule_set", "last_auto")}
        out.append({**shown, "name": name, "password_var": password_var(name), "problem": problem(name, m),
                    "running": core.current_run(core.master_state(name)), "job": job(name), "last_run": last_run(name),
                    "instances": sorted(used.get(name, [])),
                    "log": f"master_{name}.log" if _log_path(name).exists() else None})
    return out


def run_due(now=None):
    now = now or time.time()
    for name, m in core.load_masters().items():
        every = m.get("schedule") or 0
        if not every or now - max(m["last_auto"], m["schedule_set"]) < every * 60:
            continue
        with contextlib.suppress(InstanceError):       # busy or no password yet: next tick
            start_sync(name, trigger="schedule")
            with core.edit_json(_registry(), {}) as reg:
                if name in reg:
                    reg[name]["last_auto"] = now


# ── Connection test ───────────────────────────────────────────────────────────
def test(name):
    """Reach the server and read the version it announces. The login is checked by the first sync."""
    m = get(name)
    if not m["host"]:
        raise InstanceError("Set the host first")
    try:
        with socket.create_connection((m["host"], m["port"]), timeout=5) as s, s.makefile("rb") as f:
            head = f.read(4)
            packet = f.read(int.from_bytes(head[:3], "little")) if len(head) == 4 else b""
    except OSError as e:
        raise InstanceError(f"Cannot reach {m['host']}:{m['port']}: {e.strerror or e}", 502)
    if packet[:1] == b"\xff":
        raise InstanceError(f"The server refused this machine: {packet[3:].decode('utf-8', 'replace')}", 502)
    if packet[:1] != b"\x0a":
        raise InstanceError(f"{m['host']}:{m['port']} does not answer like MySQL or MariaDB", 502)
    version = packet[1:].split(b"\0", 1)[0].decode("ascii", "replace")
    found = "mariadb" if "mariadb" in version.lower() else "mysql"
    if found != m["engine"]:
        raise InstanceError(f"This server is {version}, but the master's type is {m['engine']}", 409)
    return {"version": version, "problem": problem(name, m)}


def main(argv):
    if argv[:1] == ["list"]:
        for name, m in load().items():
            print(f"{name:<20} {m['engine']:<8} {m['user']}@{m['host']}:{m['port']}  {problem(name, m) or 'ready'}")
        return 0
    if argv[:1] == ["sync"] and 2 <= len(argv) <= 4:
        return 0 if sync(*argv[1:]) else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except InstanceError as e:
        sys.exit(f"[ERROR] {e}")

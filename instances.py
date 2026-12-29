#!/usr/bin/env python3
"""
instances.py  –  Several writable MySQL instances on one server, one port each

Production is synced once, into the mirror container (mysql_local). Every
instance is its own container + volume and is refreshed from that mirror with
MySQL's CLONE, so extra instances put no load on production.

A refresh REPLACES everything in the instance, including its users' changes.

A "live" instance is different: it is read-only and follows the chosen production
databases through MySQL replication, without the mirror.

Usage:
  python3 instances.py list
  python3 instances.py refresh <name>
"""
import contextlib
import datetime
import hashlib
import io
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time

try:
    import fcntl
except ImportError:          # Windows: importable (tests), but locks are no-ops
    fcntl = None

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
MIRROR     = "mysql_local"
NETWORK    = "erp_instances"
LABEL      = "erp.instance"
CLONE_USER = "erp_clone_tmp"
SCHEDULED  = "@schedule"        # job trigger; '@' cannot start a username
STALLED_AFTER = 900             # give up on a copy that has not moved for 15 minutes
LOAD_TIMEOUT  = 2 * 3600        # per batch of non-InnoDB tables
SYSTEM_DBS = "('mysql','sys','performance_schema','information_schema')"

NAME_RE    = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
DB_USER_RE = re.compile(r"[A-Za-z0-9_]{1,32}")
MEMORY_RE  = re.compile(r"[1-9][0-9]{0,4}[MG]")
DB_RE      = re.compile(r"[A-Za-z0-9_$-]{1,64}")
GTID_RE    = re.compile(r"[0-9A-Fa-f:, -]*")
TIME_RE    = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
RESERVED_DB_USERS = {"root", "mysql", CLONE_USER}

# Schema-level rights an instance user gets everywhere except the mysql schema
SCHEMA_PRIVS = ("SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, REFERENCES, INDEX, ALTER, "
                "CREATE TEMPORARY TABLES, LOCK TABLES, EXECUTE, CREATE VIEW, SHOW VIEW, "
                "CREATE ROUTINE, ALTER ROUTINE, EVENT, TRIGGER")
LIVE_PRIVS = "SELECT, EXECUTE, SHOW VIEW"


class InstanceError(Exception):
    """A problem worth showing to the user as is."""
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


# ── .env (same rules as env_loader.sh) ────────────────────────────────────────
def env_value(key, default=""):
    try:
        text = (SCRIPT_DIR / ".env").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return os.environ.get(key, default)
    found, lines = None, iter(text.splitlines())
    for line in lines:
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not m:
            continue
        val, quote = m.group(2), m.group(2)[:1]
        if quote in ("'", '"') and quote:
            val = val[1:]
            while quote not in val:                 # the value goes on over several lines
                more = next(lines, None)
                if more is None:
                    break
                val += "\n" + more
            val = val[:val.rindex(quote)] if quote in val else val
        else:
            quote, val = "", re.split(r"\s#", val, maxsplit=1)[0].rstrip()
        if m.group(1) == key:
            found = (quote, val)
    if found is None:
        return os.environ.get(key, default)
    quote, val = found
    if quote != "'":
        for esc in ('\\$', '\\"', '\\`', '\\\\'):
            val = val.replace(esc, esc[1])
    return val or default


STATE_DIR = pathlib.Path(env_value("STATE_DIR") or SCRIPT_DIR / "state")
LOG_DIR   = pathlib.Path(env_value("LOG_DIR") or SCRIPT_DIR / "logs")
REGISTRY  = STATE_DIR / "instances.json"
JOBS_DIR  = STATE_DIR / "instance_jobs"


# ── Files and locks ───────────────────────────────────────────────────────────
def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


@contextlib.contextmanager
def file_lock(path, wait=True):
    """Exclusive lock, released by the OS even if the process dies. Yields False if busy."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        if fcntl:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
        yield True


_thread_lock = threading.RLock()


@contextlib.contextmanager
def edit_json(path, default):
    """Read-modify-write a JSON file; safe between the dashboard and workers."""
    with _thread_lock, file_lock(f"{path}.lock"):
        data = read_json(path, default)
        yield data
        write_json(path, data)


def sync_lock_path():
    return STATE_DIR / "sync.lock"      # the lock sync.sh takes


def mirror_busy():
    with file_lock(sync_lock_path(), wait=False) as got:
        return not got


# ── Docker / MySQL helpers ────────────────────────────────────────────────────
def docker(*args, timeout=60, check=True, data=None):
    try:
        r = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=data)
    except FileNotFoundError:
        raise InstanceError("docker was not found on this server", 500)
    except subprocess.TimeoutExpired:
        raise InstanceError(f"docker {args[0]} did not finish within {timeout}s", 504)
    out = r.stdout.decode("utf-8", "replace").strip()
    if check and r.returncode != 0:
        msg = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise InstanceError(f"docker {args[0]} failed: {msg[0] if msg else 'unknown error'}", 500)
    return out if check else (r.returncode, out)


def container(name):
    """The instance as users see it, with its port."""
    return f"erp_sql_{name}"


def staging(name):
    """Refreshes run in this one. It has no port, so copied logins are never reachable."""
    return f"erp_sql_{name}_work"


def volume(name):
    return f"erp_sql_{name}_data"


def root_env():
    pw = env_value("MYSQL_ROOT_PASSWORD")
    if not pw:
        raise InstanceError("MYSQL_ROOT_PASSWORD is not set in .env", 500)
    return {**os.environ, "MYSQL_PWD": pw}


def _mysql_cmd(cont, *extra):
    return ["docker", "exec", "-i", "-e", "MYSQL_PWD", cont, "mysql", "-uroot",
            "--batch", "--skip-column-names", "--default-character-set=utf8mb4", *extra]


def mysql_error(stderr):
    lines = [l for l in stderr.decode("utf-8", "replace").splitlines() if l.strip() and "[Warning]" not in l]
    return lines[0] if lines else "unknown MySQL error"


def sql(cont, statements, timeout=60):
    """Run SQL as root. Goes over stdin so secrets never reach a command line."""
    try:
        r = subprocess.run(_mysql_cmd(cont), input=statements.encode(), capture_output=True,
                           timeout=timeout, env=root_env())
    except subprocess.TimeoutExpired:
        raise InstanceError(f"MySQL in {cont} did not answer within {timeout}s", 504)
    if r.returncode != 0:
        raise InstanceError(f"MySQL error in {cont}: {mysql_error(r.stderr)}", 500)
    return [l.split("\t") for l in r.stdout.decode("utf-8", "replace").splitlines()]


def q(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ident(s):
    return "`" + s.replace("`", "``") + "`"


def wait_ready(cont, seconds=180):
    # TCP, not socket: the image's first-start temporary server is socket only
    end = time.time() + seconds
    while time.time() < end:
        with contextlib.suppress(subprocess.TimeoutExpired):
            r = subprocess.run(["docker", "exec", "-e", "MYSQL_PWD", cont, "mysql", "-h127.0.0.1",
                                "--protocol=tcp", "-uroot", "-e", "SELECT 1"],
                               capture_output=True, env=root_env(), timeout=30)
            # Any answer from the server will do: "access denied" and "account is locked"
            # (normal here after the first refresh) prove that it is up. 2xxx = not reachable.
            if r.returncode == 0 or re.search(rb"ERROR [13]\d{3} ", r.stderr):
                return
        state, restarts = docker("inspect", "-f", "{{.State.Status}}|{{.RestartCount}}", cont).split("|")
        if state == "exited" or int(restarts) >= 2:
            raise InstanceError(f"MySQL cannot start in {cont} — see: docker logs {cont}", 500)
        time.sleep(2)
    raise InstanceError(f"{cont} did not become ready within {seconds}s — see: docker logs {cont}", 504)


def password_hash(password):
    """mysql_native_password hash, so the clear text never has to be stored."""
    return "*" + hashlib.sha1(hashlib.sha1(password.encode()).digest()).hexdigest().upper()


# ── Registry ──────────────────────────────────────────────────────────────────
def load():
    return read_json(REGISTRY, {})


def get(name):
    inst = load().get(name)
    if inst is None:
        raise InstanceError("No such instance", 404)
    return inst


def update(name, **changes):
    with edit_json(REGISTRY, {}) as reg:
        if name in reg:
            reg[name].update(changes)


def reserved_ports():
    ports = {3307: "MariaDB"}
    for key, default, what in (("MYSQL_LOCAL_PORT", "3306", "the mirror"), ("API_PORT", "8080", "the dashboard")):
        with contextlib.suppress(ValueError):
            ports[int(env_value(key, default))] = what
    return ports


def port_open(port):
    with socket.socket() as s:
        if os.name == "posix":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def check_port(port, reg, own=None):
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise InstanceError("Port must be a number from 1024 to 65535")
    if port in reserved_ports():
        raise InstanceError(f"Port {port} is used by {reserved_ports()[port]}", 409)
    for name, inst in reg.items():
        if name != own and inst["port"] == port:
            raise InstanceError(f"Port {port} is already used by instance '{name}'", 409)
    if (own is None or reg[own]["port"] != port) and not port_open(port):
        raise InstanceError(f"Port {port} is already in use on this server", 409)


def suggest_port():
    used = {i["port"] for i in load().values()} | set(reserved_ports())
    return next((p for p in range(3310, 3400) if p not in used and port_open(p)), None)


def check_password(password):
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise InstanceError("Password must be 8 to 128 characters")
    return password


def host_memory_mb():
    return int(docker("info", "-f", "{{.MemTotal}}")) // 1024**2


def check_memory(value):
    if not isinstance(value, str) or not MEMORY_RE.fullmatch(value):
        raise InstanceError("Memory must look like 512M or 2G")
    mb = int(value[:-1]) * (1024 if value[-1] == "G" else 1)
    if mb < 128:
        raise InstanceError("Memory must be at least 128M")
    if mb > host_memory_mb():
        raise InstanceError(f"This server has only {host_memory_mb()}M of memory")
    return value


EVERY_HOURS = (1, 2, 3, 4, 6, 8, 12)     # divide a day evenly, so the times never drift


def check_live(dbs):
    """Production databases a live instance follows, or None for a normal instance."""
    if dbs is None:
        return None
    if not isinstance(dbs, list) or not dbs or not all(isinstance(d, str) and DB_RE.fullmatch(d) for d in dbs):
        raise InstanceError("Tick at least one database for the live copy")
    return sorted(set(dbs))


def check_schedule(s):
    if not isinstance(s, dict) or s.get("type") not in ("manual", "hours", "daily", "weekly"):
        raise InstanceError("Schedule must be manual, hours, daily or weekly")
    if s["type"] == "manual":
        return {"type": "manual"}
    if s["type"] == "hours":
        every, minute = s.get("every"), s.get("minute", 0)
        if isinstance(every, bool) or every not in EVERY_HOURS:
            raise InstanceError(f"Hours between copies must be one of {', '.join(map(str, EVERY_HOURS))}")
        if isinstance(minute, bool) or not isinstance(minute, int) or not 0 <= minute <= 59:
            raise InstanceError("Minutes past the hour must be 0 to 59")
        return {"type": "hours", "every": int(every), "minute": minute}
    if not isinstance(s.get("time"), str) or not TIME_RE.fullmatch(s["time"]):
        raise InstanceError("Schedule time must look like 02:30")
    out = {"type": s["type"], "time": s["time"]}
    if s["type"] == "weekly":
        if isinstance(s.get("day"), bool) or s.get("day") not in range(7):
            raise InstanceError("Schedule day must be 0 (Monday) to 6 (Sunday)")
        out["day"] = s["day"]
    return out


def create(name, port, label="", db_user="", db_password="", memory="512M", schedule=None, live=None):
    """Register an instance and start building it. Returns the password to show once."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise InstanceError("Name must be 1-31 lowercase letters, digits or dashes")
    db_user = db_user or name.replace("-", "_")
    if not isinstance(db_user, str) or not DB_USER_RE.fullmatch(db_user) or db_user.lower() in RESERVED_DB_USERS:
        raise InstanceError("MySQL user must be 1-32 letters, digits or underscores, and not root")
    if not isinstance(label, str):
        raise InstanceError("Label must be text")
    password = check_password(db_password) if db_password else secrets.token_urlsafe(12)
    check_memory(memory)
    schedule = check_schedule(schedule or {"type": "manual"})
    live = check_live(live)
    with edit_json(REGISTRY, {}) as reg:
        if name in reg:
            raise InstanceError(f"Instance '{name}' already exists", 409)
        check_port(port, reg)
        # A leftover volume could hold somebody's data; never adopt it silently
        if docker("volume", "inspect", volume(name), check=False)[0] == 0:
            raise InstanceError(f"Docker volume {volume(name)} already exists. Remove it or pick another name.", 409)
        reg[name] = {"port": port, "label": label.strip()[:80], "db_user": db_user,
                     "db_hash": password_hash(password), "memory": memory, "schedule": schedule,
                     "schedule_set": time.time(), "disabled_by": None,
                     "created": time.time(), "last_refresh": None, "ready": False, "live": None}
    start_refresh(name, "create", live)
    return password


# ── Containers ────────────────────────────────────────────────────────────────
def ready(inst):
    """Whether the volume holds a complete copy whose copied logins are locked."""
    return inst.get("ready", bool(inst["last_refresh"]))


def states():
    """name → docker state of the instances' public containers."""
    out = docker("ps", "-a", "--filter", f"label={LABEL}",
                 "--format", '{{.Label "%s"}}|{{.State}}|{{.Names}}' % LABEL)
    rows = [l.split("|") for l in out.splitlines()]
    return {r[0]: r[1] for r in rows if len(r) == 3 and r[2] == container(r[0])}


def is_running(name):
    return states().get(name) == "running"


def mirror_image():
    code, out = docker("inspect", "-f", "{{.State.Running}}|{{.Image}}", MIRROR, check=False)
    if code != 0 or not out.startswith("true|"):
        raise InstanceError(f"The mirror ({MIRROR}) is not running", 409)
    return out.split("|", 1)[1]


def _config_tar(inst, public):
    files = {"custom.cnf": (SCRIPT_DIR / "mysql" / "my.cnf").read_bytes().replace(b"\r\n", b"\n")}
    if inst.get("live"):
        files["live.cnf"] = live_config(inst, public).encode()
        for key, pem in source()["pem"].items():
            files[f"source-{key}.pem"] = pem.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644      # MySQL ignores world-writable config
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def remove_containers(name):
    """Remove our containers (never the volume). Refuses anything we did not create."""
    for cont in (container(name), staging(name), f"{container(name)}_build", f"{container(name)}_dump"):
        code, label = docker("inspect", "-f", '{{index .Config.Labels "%s"}}' % LABEL, cont, check=False)
        if code != 0:
            continue
        if label != name:
            raise InstanceError(f"Container {cont} exists but does not belong to this app", 409)
        docker("stop", "-t", "60", cont, timeout=90)
        docker("rm", cont)


def ensure_network():
    if docker("network", "inspect", NETWORK, check=False)[0] != 0:
        docker("network", "create", NETWORK)


def build_container(name, inst, image, start=True, public=True):
    """Put a fresh container around the instance's volume, replacing any it has."""
    ensure_network()
    remove_containers(name)
    target, build = container(name) if public else staging(name), f"{container(name)}_build"
    access = (["--restart", "unless-stopped", "-p", f"0.0.0.0:{inst['port']}:3306"] if public
              else ["--restart", "no"])
    # A volume that was live still knows its source; only _follow() may start replication there
    quiet = [] if public and inst.get("live") else ["--skip-replica-start=ON"]
    try:
        subprocess.run(
            ["docker", "create", "--name", build, "--label", f"{LABEL}={name}", "--network", NETWORK, *access,
             "-v", f"{volume(name)}:/var/lib/mysql",
             "-e", "MYSQL_ROOT_PASSWORD", "-e", "MYSQL_ROOT_HOST=localhost",
             "-e", "MYSQL_INITDB_SKIP_TZINFO=1", "-e", "TZ=Asia/Kolkata", image,
             f"--innodb-buffer-pool-size={inst['memory']}",
             # Unlike the mirror, users' edits here cannot be re-synced: keep crash safety
             "--innodb-doublewrite=ON", "--innodb-flush-log-at-trx-commit=1",
             "--loose-innodb-redo-log-capacity=512M", "--partial-revokes=ON", *quiet],
            check=True, capture_output=True, timeout=120,
            env={**os.environ, "MYSQL_ROOT_PASSWORD": root_env()["MYSQL_PWD"]})
        docker("cp", "-", f"{build}:/etc/mysql/conf.d/", data=_config_tar(inst, public))
        # It gets its real name only when complete, so a half-built one is never used
        docker("rename", build, target)
    except subprocess.CalledProcessError as e:
        raise InstanceError(f"Could not create the container: {e.stderr.decode('utf-8', 'replace').strip()}", 500)
    except subprocess.TimeoutExpired:
        raise InstanceError("Docker did not create the container in time", 504)
    if start:
        docker("start", target)


def usable_image(inst):
    """The image the data was last used with, or the mirror's if that one is gone."""
    image = inst.get("image")
    if image and docker("image", "inspect", image, check=False)[0] == 0:
        return image
    return mirror_image()


def apply_account(cont, inst):
    """Lock every login copied from the mirror, then create the instance's own user.

    Locked rather than dropped: views and routines still need their definer accounts.
    """
    user = inst["db_user"]
    privs = LIVE_PRIVS if inst.get("live") else SCHEMA_PRIVS
    out = [f"DROP USER IF EXISTS '{CLONE_USER}'@'%';", f"DROP USER IF EXISTS {q(user)}@'%';"]
    for u, h in sql(cont, "SELECT user, host FROM mysql.user;"):
        if u.startswith("mysql.") or (u, h) in (("root", "localhost"), (user, "%"), (CLONE_USER, "%")):
            continue
        out.append(f"ALTER USER {q(u)}@{q(h)} ACCOUNT LOCK;")
    out += [f"CREATE USER {q(user)}@'%' IDENTIFIED WITH mysql_native_password AS '{inst['db_hash']}';",
            f"GRANT {privs}, PROCESS, SHOW DATABASES ON *.* TO {q(user)}@'%';",
            f"REVOKE {privs} ON mysql.* FROM {q(user)}@'%';"]
    sql(cont, "\n".join(out))


def set_enabled(name, enabled, by_admin):
    with operation(name):
        inst = get(name)
        exists = name in states()
        if not enabled:
            if exists:
                docker("stop", "-t", "60", container(name), timeout=90)
            # A user must not be able to replace an administrator's hold with their own
            held = by_admin or inst["disabled_by"] == "admin"
            update(name, disabled_by="admin" if held else "user")
            return
        if inst["disabled_by"] == "admin" and not by_admin:
            raise InstanceError("An administrator disabled this instance", 403)
        if not ready(inst):
            update(name, disabled_by=None)
            raise InstanceError("This instance has no complete data. Refresh it to open its port.", 409)
        if exists:
            docker("start", container(name))
        else:                   # e.g. removed by "docker container prune"; the data is in the volume
            build_container(name, inst, usable_image(inst))
        update(name, disabled_by=None)


def set_password(name, password=""):
    password = check_password(password) if password else secrets.token_urlsafe(12)
    inst = get(name)
    with operation(name):
        if not is_running(name):
            raise InstanceError("Enable the instance first", 409)
        hashed = password_hash(password)
        try:
            # super_read_only stops even root; read_only stays on, so users still cannot write
            if inst.get("live"):
                sql(container(name), "SET GLOBAL super_read_only = OFF;")
            sql(container(name), f"ALTER USER {q(inst['db_user'])}@'%' "
                                 f"IDENTIFIED WITH mysql_native_password AS '{hashed}';")
        finally:
            if inst.get("live"):
                sql(container(name), "SET GLOBAL super_read_only = ON;")
        update(name, db_hash=hashed)
    return password


def edit(name, label=None, port=None, memory=None):
    """Port and memory changes rebuild the container around the same data volume."""
    get(name)
    with operation(name):
        with edit_json(REGISTRY, {}) as reg:
            inst = reg[name]
            old = dict(inst)
            if label is not None:
                inst["label"] = str(label).strip()[:80]
            if port is not None:
                check_port(port, reg, own=name)
                inst["port"] = port
            if memory is not None:
                inst["memory"] = check_memory(memory)
        if (inst["port"], inst["memory"]) == (old["port"], old["memory"]) or not ready(inst):
            return                       # not ready: the next refresh uses the new values
        start = not inst["disabled_by"]
        image = usable_image(inst)
        try:
            build_container(name, inst, image, start=start)
            if start:
                wait_ready(container(name))
        except Exception as e:
            update(name, port=old["port"], memory=old["memory"])
            build_container(name, old, image, start=start)
            raise InstanceError(f"The old settings were restored. {e}", getattr(e, "code", 500))


def set_live(name, dbs, trigger):
    """Switch between live and normal, or follow other databases. Erases the instance."""
    dbs = check_live(dbs)
    if dbs != get(name).get("live"):
        start_refresh(name, trigger, dbs)


def set_schedule(name, schedule):
    get(name)
    update(name, schedule=check_schedule(schedule), schedule_set=time.time())


def delete(name):
    get(name)
    with operation(name):
        remove_containers(name)
        if docker("volume", "inspect", volume(name), check=False)[0] == 0:
            docker("volume", "rm", volume(name))
        with edit_json(REGISTRY, {}) as reg:
            reg.pop(name, None)
        with contextlib.suppress(FileNotFoundError):
            os.remove(JOBS_DIR / f"{name}.json")


# ── Jobs: a refresh runs as its own process and survives a dashboard restart ──
def job_lock(name):
    return JOBS_DIR / f"{name}.lock"


def job(name):
    """Last refresh job. 'running' is decided by the OS lock, never by a stale file."""
    j = read_json(JOBS_DIR / f"{name}.json", None)
    if j and j["status"] == "running":
        with file_lock(job_lock(name), wait=False) as got:
            idle = got
        if idle and time.time() - j["updated"] > 20:
            j.update(status="failed", error="The refresh was interrupted. Refresh again.")
    return j


@contextlib.contextmanager
def operation(name):
    """One operation per instance at a time."""
    j = job(name)
    if j and j["status"] == "running":
        raise InstanceError("A refresh is running for this instance", 409)
    with file_lock(job_lock(name), wait=False) as got:
        if not got:
            raise InstanceError("Another operation is running for this instance", 409)
        yield


def cancel_flag(name):
    return JOBS_DIR / f"{name}.cancel"


def cancel_refresh(name):
    """Stop a refresh that is still waiting. Once it has begun, the data is being replaced."""
    get(name)
    # Same lock as the worker's step from waiting to working, so the answer is always true
    with file_lock(f"{cancel_flag(name)}.lock"):
        j = job(name)
        if not j or j["status"] != "running":
            raise InstanceError("No refresh is waiting", 409)
        if not j.get("can_cancel"):
            raise InstanceError("The refresh has already started and cannot be cancelled", 409)
        cancel_flag(name).touch()


def start_refresh(name, trigger, live=...):
    """live: the databases to follow from now on, None for a normal instance, ... for no change."""
    with operation(name):
        inst = get(name)
        if inst["disabled_by"]:
            raise InstanceError("Enable the instance first", 409)
        # The registry's "live" describes the data that is there now; this is what comes next
        update(name, next_live=inst.get("live") if live is ... else live)
        cancel_flag(name).unlink(missing_ok=True)
        write_json(JOBS_DIR / f"{name}.json", {
            "status": "running", "phase": "starting", "trigger": trigger, "can_cancel": True,
            "started": time.time(), "updated": time.time()})
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / f"instance_{name}.log", "a") as lf:
        proc = subprocess.Popen([sys.executable, str(SCRIPT_DIR / "instances.py"), "refresh", name, trigger],
                                stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                cwd=str(SCRIPT_DIR), start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()     # reap


def refresh(name, trigger="manual"):
    """Worker: replace the instance's data with a new copy. Runs in its own process."""
    started = time.time()
    live = get(name).get("next_live", get(name).get("live"))
    path = JOBS_DIR / f"{name}.json"

    def phase(text, **extra):
        if "percent" not in extra:
            print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {name}: {text}", flush=True)
        write_json(path, {"status": "running", "phase": text, "trigger": trigger,
                          "started": started, "updated": time.time(), **extra})

    def finish(status, **extra):
        with edit_json(REGISTRY, {}) as reg:
            reg.get(name, {}).pop("next_live", None)
        write_json(path, {"status": status, "trigger": trigger, "started": started,
                          "updated": time.time(), "finished": time.time(), **extra})

    def cancelled():
        """Reason not to go ahead after waiting, or None."""
        inst = get(name)
        if cancel_flag(name).exists():
            return "Cancelled before anything was changed."
        if inst["disabled_by"]:
            return "The instance is disabled. Enable it first."
        if trigger == SCHEDULED:
            due = last_due(inst["schedule"], datetime.datetime.fromtimestamp(started))
            if not due or inst["schedule_set"] > started:
                return "Skipped because the schedule was changed."
            if time.time() - due.timestamp() > MISSED_AFTER:
                return "Skipped because the mirror was busy for more than an hour."
        return None

    with file_lock(job_lock(name)):
        try:
            phase("starting" if live else "waiting for the mirror", can_cancel=True)
            while True:
                why = cancelled()
                if why:
                    break
                # Never during a sync; a live copy does not use the mirror
                with contextlib.nullcontext(True) if live else file_lock(sync_lock_path(), wait=False) as got:
                    if got:
                        with file_lock(f"{cancel_flag(name)}.lock"):
                            why = cancelled()
                            if not why:
                                phase("checking")
                        if not why:
                            (_build_live if live else _refresh)(name, {**get(name), "live": live}, phase)
                        break
                time.sleep(2)
            if why:
                finish("cancelled", error=why)
                print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {name}: {why}", flush=True)
                return False
            finish("success")
            print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {name}: done in {int(time.time() - started)}s", flush=True)
            return True
        except Exception as e:
            finish("failed", error=str(e))
            print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] [ERROR] {name}: {e}", flush=True)
            return False


def mirror_problem():
    """Why the mirror may hold half-copied tables, or None. Call with the sync lock held."""
    if (STATE_DIR / "current.json").exists():       # sync.sh removes it whenever it ends normally
        return "The last sync was interrupted"
    try:
        lines = (STATE_DIR / "history.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):
        try:
            run = json.loads(line)
        except ValueError:
            continue
        if run["status"] in ("failed", "cancelled"):
            if not run["tables_total"] and not run["tables_dropped"]:
                continue                            # ended before it touched the mirror
            return f"The last sync was {run['status']}" if run["status"] == "cancelled" else "The last sync failed"
        return f"{run['tables_failed']} table(s) failed in the last sync" if run["tables_failed"] else None
    return None


def _refresh(name, inst, phase):
    image = mirror_image()
    problem = mirror_problem()
    if problem:
        raise InstanceError(f"{problem}, so the mirror may be incomplete. Run a successful sync first. "
                            "Nothing was changed.")
    size, tables = sql(MIRROR, """
        SELECT IFNULL(SUM(DATA_LENGTH + INDEX_LENGTH), 0), COUNT(*) FROM information_schema.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE'
          AND TABLE_SCHEMA NOT IN ('mysql','sys','performance_schema','information_schema');""")[0]
    if int(tables) == 0:
        raise InstanceError("The mirror has no tables yet. Run a sync first.")

    # From here to the end the instance has no port. If this process dies, it stays closed.
    cont = staging(name)
    try:
        phase("closing the port")
        build_container(name, inst, image, public=False)
        _fill(name, inst, cont, int(size), phase)
        update(name, ready=True, image=image, last_refresh=time.time())
    except Exception:
        with contextlib.suppress(Exception):
            if ready(get(name)):                    # the old data was not touched: reopen it
                build_container(name, inst, usable_image(inst))
            else:
                docker("stop", "-t", "60", cont, timeout=90)
        raise
    phase("opening the port")
    build_container(name, inst, image)
    wait_ready(container(name))


def _fill(name, inst, cont, size, phase):
    wait_ready(cont)
    free_kb = int(docker("exec", cont, "df", "-Pk", "/var/lib/mysql").splitlines()[-1].split()[3])
    used_kb = int(docker("exec", cont, "du", "-sk", "/var/lib/mysql", timeout=300).split()[0])
    if (free_kb + used_kb) * 1024 < size * 1.15:
        raise InstanceError(f"Not enough disk space: the copy needs about {size * 1.15 / 1024**3:.1f} GB. "
                            "Nothing was changed.")

    if NETWORK not in docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", MIRROR):
        docker("network", "connect", "--alias", MIRROR, NETWORK, MIRROR)
    for c in (MIRROR, cont):
        if not sql(c, "SELECT 1 FROM information_schema.PLUGINS WHERE PLUGIN_NAME = 'clone';"):
            sql(c, "INSTALL PLUGIN clone SONAME 'mysql_clone.so';")

    secret = secrets.token_hex(24)
    try:
        sql(MIRROR, f"""
            DROP USER IF EXISTS '{CLONE_USER}'@'%';
            CREATE USER '{CLONE_USER}'@'%' IDENTIFIED WITH mysql_native_password BY '{secret}';
            GRANT BACKUP_ADMIN ON *.* TO '{CLONE_USER}'@'%';""")
        phase("copying", percent=0)
        update(name, ready=False, live=None)        # CLONE starts by dropping the old data
        _clone(cont, secret, phase)
    finally:
        # Must not hide why the copy failed. A leftover user has a random password
        # and is dropped by the next refresh.
        with contextlib.suppress(InstanceError):
            sql(MIRROR, f"DROP USER IF EXISTS '{CLONE_USER}'@'%';")

    phase("setting up the login")
    wait_ready(cont)
    apply_account(cont, inst)
    _copy_other_engines(cont, phase)


def _clone(cont, secret, phase):
    sql(cont, f"SET GLOBAL clone_valid_donor_list = '{MIRROR}:3306';")
    proc = subprocess.Popen(_mysql_cmd(cont), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=root_env())
    proc.stdin.write(f"CLONE INSTANCE FROM '{CLONE_USER}'@'{MIRROR}':3306 IDENTIFIED BY '{secret}';\n".encode())
    proc.stdin.close()
    seen, moved = None, time.time()
    while proc.poll() is None:
        if time.time() - moved > STALLED_AFTER:
            proc.kill()
            raise InstanceError(f"The copy stopped making progress for {STALLED_AFTER // 60} minutes and was "
                                "aborted. The instance has no complete data; refresh it again.")
        time.sleep(2)
        with contextlib.suppress(InstanceError, ValueError, IndexError):
            done, total = sql(cont, "SELECT IFNULL(SUM(DATA),0), IFNULL(SUM(ESTIMATE),0) "
                                    "FROM performance_schema.clone_progress;")[0]
            if done != seen:
                seen, moved = done, time.time()
            if int(total):
                phase("copying", percent=min(99, int(int(done) * 100 / int(total))))
    err = proc.stderr.read()
    # Success looks like a failure here: MySQL shuts down to swap the data in, and we
    # start the container again (3707 = no supervisor, 2013 = gone away)
    if proc.returncode != 0 and b"ERROR 3707" not in err and b"ERROR 2013" not in err:
        raise InstanceError(f"Copy failed: {mysql_error(err)}. The instance has no complete data; refresh it again.")
    phase("restarting MySQL")
    end = time.time() + 600
    while time.time() < end:
        with contextlib.suppress(InstanceError):
            rows = sql(cont, "SELECT STATE, ERROR_NO, ERROR_MESSAGE FROM performance_schema.clone_status;")
            if rows and rows[0][0] == "Completed":
                return
            if rows and rows[0][0] == "Failed":
                raise RuntimeError(f"Copy failed: {rows[0][2]}. The instance has no complete data; refresh it again.")
        with contextlib.suppress(InstanceError):
            if docker("inspect", "-f", "{{.State.Status}}", cont) == "exited":
                docker("start", cont)
        time.sleep(2)
    raise InstanceError(f"MySQL did not come back after the copy — see: docker logs {cont}")


def _copy_other_engines(cont, phase):
    """CLONE copies InnoDB data only; MyISAM and friends arrive as empty tables."""
    rows = sql(MIRROR, """
        SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE' AND ENGINE <> 'InnoDB'
          AND TABLE_SCHEMA NOT IN ('mysql','sys','performance_schema','information_schema')
        ORDER BY 1, 2;""")
    if not rows:
        return
    by_db = {}
    for db, table in rows:
        by_db.setdefault(db, []).append(table)
    phase(f"copying {len(rows)} non-InnoDB table(s)")
    # my.cnf stops SELECTs after 60s, which would cut a big dump short
    limit = sql(MIRROR, "SELECT @@GLOBAL.max_execution_time;")[0][0]
    try:
        sql(MIRROR, "SET GLOBAL max_execution_time = 0;")
        for db, tables in by_db.items():
            for i in range(0, len(tables), 100):
                dump = subprocess.Popen(
                    ["docker", "exec", "-e", "MYSQL_PWD", MIRROR, "mysqldump", "-uroot", "--quick",
                     "--skip-lock-tables", "--no-tablespaces", "--set-gtid-purged=OFF", "--hex-blob",
                     "--default-character-set=utf8mb4", "--max-allowed-packet=1G", db, *tables[i:i + 100]],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=root_env())
                try:
                    load_ = subprocess.run(_mysql_cmd(cont, "--max-allowed-packet=1G", db), stdin=dump.stdout,
                                           capture_output=True, env=root_env(), timeout=LOAD_TIMEOUT)
                except subprocess.TimeoutExpired:
                    dump.kill()
                    raise InstanceError(f"Loading non-InnoDB tables of {db} took too long and was aborted")
                dump.stdout.close()
                err = dump.stderr.read()
                if dump.wait() != 0:
                    raise InstanceError(f"Could not read non-InnoDB tables of {db}: {mysql_error(err)}")
                if load_.returncode != 0:
                    raise InstanceError(f"Could not load non-InnoDB tables of {db}: {mysql_error(load_.stderr)}")
    finally:
        sql(MIRROR, f"SET GLOBAL max_execution_time = {int(limit)};")


# ── Live copies: follow production with MySQL replication ─────────────────────
def source():
    """How to reach production: the same PROD_DB_* settings sync.sh uses."""
    pem = {}
    for key in ("CA", "CERT", "KEY"):
        val = env_value(f"PROD_DB_SSL_{key}")
        if val and "-----BEGIN " not in val:
            try:
                val = (SCRIPT_DIR / val).read_text(encoding="utf-8")
            except OSError:
                raise InstanceError(f"PROD_DB_SSL_{key} is neither PEM text nor a readable file", 500)
        if val:
            # MySQL's auto-generated files end with a null byte
            pem[key.lower()] = val.replace("\\n", "\n").strip(" \t\r\n\0") + "\n"
    src = {k: env_value(f"PROD_DB_{k.upper()}") for k in ("host", "port", "user", "pass")}
    if not (src["host"] and src["user"] and src["pass"]):
        raise InstanceError("PROD_DB_HOST, PROD_DB_USER and PROD_DB_PASS must be set in .env", 500)
    return {**src, "port": int(src["port"] or 3306), "pem": pem,
            "ssl_mode": env_value("PROD_DB_SSL_MODE") or ("VERIFY_CA" if pem else "")}


def live_config(inst, public):
    lines = ["[mysqld]", f"server-id = {inst['server_id']}", "gtid-mode = ON", "enforce-gtid-consistency = ON",
             "relay-log = relay", "relay-log-recovery = ON",
             # Statements about routines and events ignore the table filter below. In databases that are
             # not followed they fail harmlessly: unknown database, routine or event missing / exists
             "replica-skip-errors = 1049,1304,1305,1537,1539"]
    # The table filter, unlike replicate-do-db, does not depend on the session's current database.
    # It also keeps production's accounts out, because those live in mysql.*
    lines += ["replicate-wild-do-table = " + db.replace("_", "\\\\_") + ".%" for db in inst["live"]]
    if public:
        lines.append("super-read-only = ON")
    return "\n".join(lines) + "\n"


# Runs in a throwaway container; secrets arrive as environment variables, never as arguments
CLIENT = r"""
set -o pipefail; umask 077
o=(--host="$ERP_HOST" --port="$ERP_PORT" --user="$ERP_USER" --default-character-set=utf8mb4 --get-server-public-key)
[ -n "$ERP_SSL_MODE" ] && o+=(--ssl-mode="$ERP_SSL_MODE")
for k in ca cert key; do v="ERP_PEM_$k"; [ -n "${!v}" ] && printf '%s' "${!v}" > "/tmp/$k.pem" && o+=("--ssl-$k=/tmp/$k.pem"); done
query() { mysql "${o[@]}" --connect-timeout=10 --batch --skip-column-names "$@"; }
gtid()  { query --raw -e "SELECT CONCAT('-- GTID ', REPLACE(@@GLOBAL.gtid_executed, '\n', ''))"; }
"""
# Prints production's position just before and just after the dump's snapshot was taken
DUMP = CLIENT + r"""
gtid || exit 1
mysqldump "${o[@]}" "$@" | {
  while IFS= read -r line; do
    printf '%s\n' "$line"
    case "$line" in '-- Current Database: '*) gtid || exit 1; break ;; esac
  done
  cat
}
"""


def _source_cmd(image, script, *args, cont=None, label=None):
    src = source()
    ensure_network()
    env = {"MYSQL_PWD": src["pass"], "ERP_HOST": src["host"], "ERP_PORT": str(src["port"]), "ERP_USER": src["user"],
           "ERP_SSL_MODE": src["ssl_mode"], **{f"ERP_PEM_{k}": v for k, v in src["pem"].items()}}
    named = ["--name", cont, "--label", f"{LABEL}={label}"] if cont else []
    # No log driver: Docker would otherwise keep a copy of the whole dump on disk
    return (["docker", "run", "--rm", "-i", "--log-driver", "none", *named, "--network", NETWORK, *(a for k in env for a in ("-e", k)),
             "--entrypoint", "bash", image, "-c", script, "client", *args], {**os.environ, **env})


def source_sql(image, statements, timeout=60):
    cmd, env = _source_cmd(image, CLIENT + "query")
    try:
        r = subprocess.run(cmd, input=statements.encode(), capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise InstanceError(f"Production did not answer within {timeout}s", 504)
    if r.returncode != 0:
        raise InstanceError(f"Production: {mysql_error(r.stderr)}", 502)
    return [l.split("\t") for l in r.stdout.decode("utf-8", "replace").splitlines()]


def source_databases():
    """Databases on production that a live copy can follow."""
    rows = source_sql(mirror_image(), f"SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                                      f"WHERE SCHEMA_NAME NOT IN {SYSTEM_DBS} ORDER BY 1;")
    return [db for db, in rows if DB_RE.fullmatch(db)]


def _check_source(image, dbs):
    """Stop before anything is erased if production cannot be followed. Returns the data size."""
    version, *settings = source_sql(image, "SELECT @@version, @@log_bin, @@binlog_format, @@binlog_row_image, "
                                           "@@gtid_mode;")[0]
    if not version.startswith(("5.7.", "8.0.")):
        raise InstanceError(f"Live copies need production on MySQL 5.7 or 8.0; it runs {version}")
    wanted = (("log_bin", "1"), ("binlog_format", "ROW"), ("binlog_row_image", "FULL"), ("gtid_mode", "ON"))
    wrong = [f"{k} must be {'ON' if v == '1' else v}" for (k, v), got in zip(wanted, settings) if got.upper() != v]
    if wrong:
        raise InstanceError(f"Production is not set up for live copies: {', '.join(wrong)}. Nothing was changed.")
    try:
        source_sql(image, "SHOW SLAVE HOSTS;")      # needs the same right as replication itself
    except InstanceError as e:
        if "denied" not in str(e):
            raise
        raise InstanceError(f"The production login '{source()['user']}' may not replicate. Ask the database "
                            "administrator to grant it REPLICATION SLAVE. Nothing was changed.")
    found = dict(source_sql(image, f"""
        SELECT s.SCHEMA_NAME, IFNULL(SUM(t.DATA_LENGTH + t.INDEX_LENGTH), 0)
        FROM information_schema.SCHEMATA s LEFT JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = s.SCHEMA_NAME
        WHERE s.SCHEMA_NAME IN ({', '.join(map(q, dbs))}) GROUP BY 1;"""))
    missing = [d for d in dbs if d not in found]
    if missing:
        raise InstanceError(f"Not found on production: {', '.join(missing)}. Nothing was changed.")
    return sum(map(int, found.values()))


def _build_live(name, inst, phase):
    image = usable_image(inst)
    cont = staging(name)
    phase("checking production")
    size = _check_source(image, inst["live"])
    used, free = docker("run", "--rm", "--label", f"{LABEL}={name}", "-v", f"{volume(name)}:/v", "--entrypoint", "sh",
                        image, "-c", "du -sk /v | cut -f1; df -Pk /v | awk 'NR==2 {print $4}'", timeout=300).split()
    if (int(used) + int(free)) * 1024 < size * 1.15:
        raise InstanceError(f"Not enough disk space: the copy needs about {size * 1.15 / 1024**3:.1f} GB. "
                            "Nothing was changed.")
    try:
        phase("closing the port")
        inst["server_id"] = secrets.randbelow(2**32 - 2**20) + 2**20       # must be unique among all replicas
        update(name, ready=False, live=inst["live"], server_id=inst["server_id"])
        remove_containers(name)
        docker("volume", "rm", volume(name))
        build_container(name, inst, image, public=False)
        wait_ready(cont)
        before, after = _load_dump(name, inst["live"], image, size, phase)
        _load_views(cont, inst["live"], image)
        phase("setting up the login")
        _add_definers(cont)
        apply_account(cont, inst)
        phase("catching up with production")
        _follow(cont, before, after)
        update(name, ready=True, image=image, last_refresh=time.time())
    except Exception:
        with contextlib.suppress(Exception):
            _stop_dump(None, f"{container(name)}_dump")
            docker("stop", "-t", "60", cont, timeout=90)
        raise
    phase("opening the port")
    build_container(name, inst, image)
    wait_ready(container(name))


def _in(dbs):
    return f"({', '.join(map(q, dbs))})"


def _stop_dump(proc, cont):
    """Client first: Docker cannot stop a container while its unread output fills the pipe."""
    if proc:
        proc.kill()
    docker("rm", "-f", cont, check=False)


def _load_dump(name, dbs, image, size, phase):
    """Copy the tables. Returns production's position before and after the snapshot was taken."""
    phase("copying", percent=0)
    cont, dump_cont = staging(name), f"{container(name)}_dump"
    views = source_sql(image, f"SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEWS "
                              f"WHERE TABLE_SCHEMA IN {_in(dbs)};")
    cmd, env = _source_cmd(
        image, DUMP, "--single-transaction", "--quick", "--skip-lock-tables", "--no-tablespaces",
        "--set-gtid-purged=OFF", "--hex-blob", "--max-allowed-packet=1G", "--routines", "--events", "--triggers",
        *(f"--ignore-table={d}.{v}" for d, v in views), "--databases", *dbs, cont=dump_cont, label=name)
    # The snapshot has an exact position only if nothing was committed around it. Taking a global
    # lock would guarantee that but can freeze production, so look for a quiet moment instead.
    for attempt in range(10):
        dump = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        head, marks = [], []
        while len(marks) < 2:
            line = dump.stdout.readline()
            if not line:
                raise InstanceError(f"Production: {mysql_error(dump.stderr.read())}", 502)
            head.append(line)
            if line.startswith(b"-- GTID "):
                marks.append(line[8:].decode().strip())
        if marks[0] == marks[1] or attempt == 9:
            break
        _stop_dump(dump, dump_cont)
        dump.communicate()
    if marks[0] != marks[1]:
        # Repeating the overlap is safe for rows with a key; without one it would duplicate them
        bare = source_sql(image, f"""
            SELECT CONCAT(t.TABLE_SCHEMA, '.', t.TABLE_NAME) FROM information_schema.TABLES t
            WHERE t.TABLE_TYPE = 'BASE TABLE' AND t.TABLE_SCHEMA IN {_in(dbs)} AND NOT EXISTS (
              SELECT 1 FROM information_schema.TABLE_CONSTRAINTS c WHERE c.CONSTRAINT_TYPE = 'PRIMARY KEY'
                AND c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME) ORDER BY 1;""")
        if bare:
            _stop_dump(dump, dump_cont)
            raise InstanceError(f"Production was too busy for an exact copy, which {len(bare)} table(s) without a "
                                f"primary key need (for example {bare[0][0]}). Try again at a quieter time.")

    load_ = subprocess.Popen(_mysql_cmd(cont, "--max-allowed-packet=1G"), stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=root_env())
    moved, stalled = [time.time()], threading.Event()
    done = threading.Event()

    def watch():
        while not done.wait(5):
            if time.time() - moved[0] > STALLED_AFTER:
                stalled.set()
                load_.kill()
                _stop_dump(dump, dump_cont)
                return
    threading.Thread(target=watch, daemon=True).start()
    copied, shown, tail = 0, time.time(), b""
    try:
        chunk = b"".join(head)
        while chunk:
            load_.stdin.write(chunk)
            moved[0], copied, tail = time.time(), copied + len(chunk), (tail + chunk)[-200:]
            if time.time() - shown > 2:
                shown = time.time()
                phase("copying", percent=min(99, int(copied * 100 / max(size, 1))))
            chunk = dump.stdout.read1(1 << 20)
        load_.stdin.close()
    except (BrokenPipeError, OSError):
        _stop_dump(dump, dump_cont)         # the loader died; its message is below
    finally:
        failed = load_.wait()
        done.set()
    dump.stdout.close()
    dump_err = dump.stderr.read()
    if stalled.is_set():
        raise InstanceError(f"The copy stopped making progress for {STALLED_AFTER // 60} minutes and was aborted")
    if failed:
        raise InstanceError(f"Could not load the copy: {mysql_error(load_.stderr.read())}")
    if dump.wait() != 0 or b"-- Dump completed" not in tail:
        raise InstanceError(f"Production: {mysql_error(dump_err)}", 502)
    if not all(GTID_RE.fullmatch(m) for m in marks):
        raise InstanceError("Production returned an unexpected replication position", 502)
    return marks


def _load_views(cont, dbs, image):
    """Views come last and separately: one that uses a database we do not follow must not stop the copy."""
    cmd, env = _source_cmd(image, CLIENT + r"""
        mapfile -t v < <(query -e "SELECT CONCAT(TABLE_SCHEMA, ' ', TABLE_NAME) FROM information_schema.VIEWS WHERE TABLE_SCHEMA IN ($1)")
        for db in $2; do
          names=(); for x in "${v[@]}"; do [ "${x%% *}" = "$db" ] && names+=("${x#* }"); done
          [ ${#names[@]} -eq 0 ] || mysqldump "${o[@]}" --force --no-data --skip-triggers --skip-lock-tables \
            --no-tablespaces --set-gtid-purged=OFF "$db" "${names[@]}" | sed "1i USE \`$db\`;"
        done""", ", ".join(map(q, dbs)), " ".join(dbs))
    dump = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=600)
    load_ = subprocess.run(_mysql_cmd(cont, "--force"), input=dump.stdout, capture_output=True, env=root_env(), timeout=600)
    if b"ERROR " in load_.stderr:
        # mysqldump first creates a stand-in ("select 1 AS ...") that must not pass for the real view
        rows = sql(cont, f"SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEWS "
                         f"WHERE TABLE_SCHEMA IN {_in(dbs)} AND VIEW_DEFINITION NOT LIKE '% from %';")
        for db, view in rows:
            sql(cont, f"DROP VIEW {ident(db)}.{ident(view)};")
            print(f"  view {db}.{view} skipped: it needs something outside the followed databases", flush=True)


def _add_definers(cont):
    """Views and routines run as the account that made them, which is not copied. Add locked, read-only ones."""
    rows = sql(cont, f"""
        SELECT DEFINER FROM information_schema.VIEWS WHERE TABLE_SCHEMA NOT IN {SYSTEM_DBS}
        UNION SELECT DEFINER FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA NOT IN {SYSTEM_DBS};""")
    for definer, in rows:
        user, host = definer.rsplit("@", 1)
        if user.startswith("mysql.") or (user, host) == ("root", "localhost"):
            continue
        who = f"{q(user)}@{q(host)}"
        sql(cont, f"CREATE USER IF NOT EXISTS {who} IDENTIFIED BY '{secrets.token_hex(24)}' ACCOUNT LOCK;"
                  f"GRANT {LIVE_PRIVS} ON *.* TO {who};")


def _follow(cont, before, after):
    src = source()
    opts = [f"SOURCE_HOST={q(src['host'])}", f"SOURCE_PORT={src['port']}", f"SOURCE_USER={q(src['user'])}",
            f"SOURCE_PASSWORD={q(src['pass'])}", "SOURCE_AUTO_POSITION=1", "GET_SOURCE_PUBLIC_KEY=1",
            "SOURCE_CONNECT_RETRY=10", "SOURCE_RETRY_COUNT=0"]              # 0 = never give up
    if src["ssl_mode"] and src["ssl_mode"] != "DISABLED":
        opts += ["SOURCE_SSL=1", f"SOURCE_SSL_VERIFY_SERVER_CERT={int(src['ssl_mode'] == 'VERIFY_IDENTITY')}"]
        opts += [f"SOURCE_SSL_{k.upper()}='/etc/mysql/conf.d/source-{k}.pem'" for k in src["pem"]]
    sql(cont, f"SET GLOBAL gtid_purged = '{before}'; CHANGE REPLICATION SOURCE TO {', '.join(opts)};")
    if before != after:
        # The snapshot already holds some of these changes: replay them without complaining
        print("  production changed while the copy started; replaying the overlap", flush=True)
        sql(cont, f"SET GLOBAL replica_exec_mode = 'IDEMPOTENT'; START REPLICA UNTIL SQL_AFTER_GTIDS = '{after}';")
        end = time.time() + STALLED_AFTER
        while sql(cont, f"SELECT WAIT_FOR_EXECUTED_GTID_SET('{after}', 5);", timeout=30)[0][0] != "0":
            error = replica_status(cont)["error"]
            if error or time.time() > end:
                raise InstanceError(error or "The live copy did not catch up with production in time")
        sql(cont, "STOP REPLICA; SET GLOBAL replica_exec_mode = 'STRICT';")
    sql(cont, "START REPLICA;")
    end = time.time() + 60
    while True:
        status = replica_status(cont)
        if status["lag"] is not None:
            return
        if time.time() > end or status["stopped"]:
            raise InstanceError(status["error"] or "The live copy could not connect to production")
        time.sleep(1)


def replica_status(cont, timeout=60):
    """lag in seconds (None = not following right now), and why."""
    try:
        r = subprocess.run(_mysql_cmd(cont, "--column-names"), input=b"SHOW REPLICA STATUS\\G", capture_output=True,
                           timeout=timeout, env=root_env())
    except subprocess.TimeoutExpired:
        raise InstanceError(f"MySQL in {cont} did not answer within {timeout}s", 504)
    if r.returncode != 0:
        raise InstanceError(f"MySQL error in {cont}: {mysql_error(r.stderr)}", 500)
    s = dict(re.findall(r"^\s*(\w+): ?(.*)$", r.stdout.decode("utf-8", "replace"), re.M))
    error = s.get("Last_IO_Error") or s.get("Last_SQL_Error") or ""
    if s.get("Last_SQL_Error"):                     # that one only says "see the worker table"
        rows = sql(cont, "SELECT LAST_ERROR_MESSAGE FROM performance_schema.replication_applier_status_by_worker "
                         "WHERE LAST_ERROR_NUMBER <> 0 LIMIT 1;", timeout)
        error = rows[0][0] if rows else error
    lag = s.get("Seconds_Behind_Source", "NULL")
    return {"lag": int(lag) if lag.isdigit() else None, "error": error[:400],
            "stopped": "No" in (s.get("Replica_IO_Running", "No"), s.get("Replica_SQL_Running", "No"))}


# ── Schedule ──────────────────────────────────────────────────────────────────
MISSED_AFTER = 3600     # never wipe an instance hours late because the server was off


def last_due(schedule, now):
    """Most recent moment this schedule should have fired, or None."""
    if schedule["type"] == "manual":
        return None
    if schedule["type"] == "hours":
        due = now.replace(minute=schedule["minute"], second=0, microsecond=0)
        due -= datetime.timedelta(hours=due > now)
        return due - datetime.timedelta(hours=due.hour % schedule["every"])
    h, m = map(int, schedule["time"].split(":"))
    due = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if schedule["type"] == "weekly":
        due -= datetime.timedelta(days=(now.weekday() - schedule["day"]) % 7)
        return due if due <= now else due - datetime.timedelta(days=7)
    return due if due <= now else due - datetime.timedelta(days=1)


def run_due(now=None):
    now = now or datetime.datetime.now()
    for name, inst in load().items():
        due = last_due(inst["schedule"], now)
        if not due or inst["disabled_by"] or inst.get("live"):
            continue
        ts = due.timestamp()
        if ts <= max(inst.get("last_auto") or 0, inst["schedule_set"]) or now.timestamp() - ts > MISSED_AFTER:
            continue
        with contextlib.suppress(InstanceError):        # busy: try again on the next tick
            start_refresh(name, SCHEDULED)
            update(name, last_auto=ts)


def main(argv):
    if argv[:1] == ["list"]:
        st = states()
        for name, inst in sorted(load().items()):
            print(f"{name:<20} port {inst['port']:<6} {st.get(name, 'missing')}")
        return 0
    if argv[:1] == ["refresh"] and len(argv) in (2, 3):
        get(argv[1])
        return 0 if refresh(*argv[1:]) else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    if not shutil.which("docker"):
        sys.exit("[ERROR] docker not found in PATH")
    try:
        sys.exit(main(sys.argv[1:]))
    except InstanceError as e:
        sys.exit(f"[ERROR] {e}")

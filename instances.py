#!/usr/bin/env python3
"""
instances.py  –  Several writable MySQL instances on one server, one port each

Every master (production server, see masters.py) is synced once, into its own
mirror container; the one from .env goes to mysql_local. An instance is its own
container + volume, runs the same engine as its master, and is refreshed from
that master's mirror: MySQL with CLONE, MariaDB with a dump. Extra instances put
no load on production.

A refresh REPLACES everything in the instance, including its users' changes.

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
import tempfile
import threading
import time

try:
    import fcntl
except ImportError:          # Windows: importable (tests), but locks are no-ops
    fcntl = None

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
MIRROR     = "mysql_local"      # mirror of the default master; docker-compose.yml creates it
DEFAULT    = "default"          # the master configured with PROD_DB_* in .env
ENGINES    = ("mysql", "mariadb")
SYSTEM_DBS = "('mysql','sys','performance_schema','information_schema')"
NETWORK    = "erp_instances"
LABEL      = "erp.instance"
CLONE_USER = "erp_clone_tmp"
SCHEDULED  = "@schedule"        # job trigger; '@' cannot start a username
STALLED_AFTER = 900             # give up on a copy that has not moved for 15 minutes
LOAD_TIMEOUT  = 2 * 3600        # per batch of non-InnoDB tables
DUMP_TIMEOUT  = 12 * 3600       # whole copy of a MariaDB mirror

NAME_RE    = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
DB_USER_RE = re.compile(r"[A-Za-z0-9_]{1,32}")
MEMORY_RE  = re.compile(r"[1-9][0-9]{0,4}[MG]")
TIME_RE    = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
RESERVED_DB_USERS = {"root", "mysql", CLONE_USER}

# Schema-level rights an instance user gets everywhere except the mysql schema
SCHEMA_PRIVS = ("SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, REFERENCES, INDEX, ALTER, "
                "CREATE TEMPORARY TABLES, LOCK TABLES, EXECUTE, CREATE VIEW, SHOW VIEW, "
                "CREATE ROUTINE, ALTER ROUTINE, EVENT, TRIGGER")
# MySQL: with these the instance user works like root (new users, grants, any DEFINER).
# Left out, because each is a way to the real root account, which refreshes depend on:
# SYSTEM_USER, SUPER, ROLE_ADMIN, SYSTEM_VARIABLES_ADMIN, FILE, SHUTDOWN.
SERVER_PRIVS  = "PROCESS, SHOW DATABASES, RELOAD, CREATE USER, REPLICATION CLIENT"
DYNAMIC_PRIVS = "SET_USER_ID, CONNECTION_ADMIN, SESSION_VARIABLES_ADMIN, SHOW_ROUTINE"


class InstanceError(Exception):
    """A problem worth showing to the user as is."""
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


# ── .env (same rules as env_loader.sh, single-line values only) ───────────────
def env_value(key, default=""):
    try:
        text = (SCRIPT_DIR / ".env").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return os.environ.get(key, default)
    found = None
    for line in text.splitlines():
        m = re.match(r"\s*(?:export\s+)?" + re.escape(key) + r"=(.*)$", line)
        if m:
            found = m.group(1)
    if found is None:
        return os.environ.get(key, default)
    quote = found[:1]
    if quote in ("'", '"') and quote in found[1:]:
        val = found[1:found.rindex(quote)]
    else:
        quote, val = "", re.split(r"\s#", found, maxsplit=1)[0].rstrip()
    if quote != "'":
        for esc in ('\\$', '\\"', '\\`', '\\\\'):
            val = val.replace(esc, esc[1])
    return val or default


EXAMPLE_TOKENS = {"change_me_strong_token", "ERP@Sync#2026!"}      # published in this repository


def token_problem():
    """Why API_TOKEN cannot be used, or None."""
    token = env_value("API_TOKEN")
    if not token:
        return "API_TOKEN is not set in .env on the server"
    if token in EXAMPLE_TOKENS:
        return "API_TOKEN in .env is still the published example. Set your own value to sign in."
    return None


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


# ── Masters: what instances need to know (everything else is in masters.py) ───
def load_masters():
    return read_json(STATE_DIR / "masters.json", {})


def engine_of(master=DEFAULT):
    if master == DEFAULT:
        return "mysql"
    m = load_masters().get(master)
    if m is None:
        raise InstanceError(f"No such master: {master}", 404)
    return m["engine"]


def mirror(master=DEFAULT):
    """The container that holds the copy of this master."""
    return MIRROR if master == DEFAULT else f"erp_mirror_{master}"


def master_state(master=DEFAULT):
    """Where sync.sh keeps its state for this master."""
    return STATE_DIR if master == DEFAULT else STATE_DIR / "masters" / master


def master_of(inst):
    return inst.get("master", DEFAULT)


def sync_lock_path(master=DEFAULT):
    return master_state(master) / "sync.lock"      # the lock sync.sh takes


def mirror_busy(master=DEFAULT):
    with file_lock(sync_lock_path(master), wait=False) as got:
        return not got


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def current_run(state_dir):
    """Progress of the sync that is running now, or None."""
    state_dir = pathlib.Path(state_dir)
    try:
        cur = json.loads((state_dir / "current.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not cur or not _pid_alive(cur.get("pid")):
        return None
    ok = failed = 0
    with contextlib.suppress(OSError), \
            open(state_dir / "current_results.tsv", encoding="utf-8", errors="replace") as f:
        for line in f:
            ok += line.startswith("OK")
            failed += line.startswith("FAIL")
    elapsed = int(time.time() - cur.get("started_epoch", time.time()))
    done, total = ok + failed, cur.get("total", 0)
    eta = int(elapsed / done * (total - done)) if cur.get("phase") == "copying" and done else None
    cur.update({"done": done, "ok": ok, "failed": failed, "elapsed_s": elapsed, "eta_s": eta})
    return cur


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


# MariaDB images have no "mysql" command any more, MySQL images have no "mariadb"
CLIENT = ["sh", "-c", 'exec "$(command -v mariadb || command -v mysql)" "$@"', "sh"]


def _mysql_cmd(cont, *extra):
    return ["docker", "exec", "-i", "-e", "MYSQL_PWD", cont, *CLIENT, "-uroot",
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
            r = subprocess.run(["docker", "exec", "-e", "MYSQL_PWD", cont, *CLIENT, "-h127.0.0.1",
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


def identified(engine, hashed):
    """The IDENTIFIED clause for a mysql_native_password hash."""
    return (f"IDENTIFIED VIA mysql_native_password USING '{hashed}'" if engine == "mariadb"
            else f"IDENTIFIED WITH mysql_native_password AS '{hashed}'")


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
    ports = {}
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


def check_schedule(s):
    if not isinstance(s, dict) or s.get("type") not in ("manual", "daily", "weekly"):
        raise InstanceError("Schedule must be manual, daily or weekly")
    if s["type"] == "manual":
        return {"type": "manual"}
    if not isinstance(s.get("time"), str) or not TIME_RE.fullmatch(s["time"]):
        raise InstanceError("Schedule time must look like 02:30")
    out = {"type": s["type"], "time": s["time"]}
    if s["type"] == "weekly":
        if isinstance(s.get("day"), bool) or s.get("day") not in range(7):
            raise InstanceError("Schedule day must be 0 (Monday) to 6 (Sunday)")
        out["day"] = s["day"]
    return out


def create(name, port, label="", db_user="", db_password="", memory="512M", schedule=None,
           master=DEFAULT):
    """Register an instance and start building it. Returns the password to show once."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise InstanceError("Name must be 1-31 lowercase letters, digits or dashes")
    db_user = db_user or name.replace("-", "_")
    if not isinstance(db_user, str) or not DB_USER_RE.fullmatch(db_user) or db_user.lower() in RESERVED_DB_USERS:
        raise InstanceError("MySQL user must be 1-32 letters, digits or underscores, and not root")
    if not isinstance(master, str):
        raise InstanceError("Master must be a name")
    engine_of(master)                    # raises if there is no such master
    if not isinstance(label, str):
        raise InstanceError("Label must be text")
    password = check_password(db_password) if db_password else secrets.token_urlsafe(12)
    check_memory(memory)
    schedule = check_schedule(schedule or {"type": "manual"})
    with edit_json(REGISTRY, {}) as reg:
        if name in reg:
            raise InstanceError(f"Instance '{name}' already exists", 409)
        check_port(port, reg)
        # A leftover volume could hold somebody's data; never adopt it silently
        if docker("volume", "inspect", volume(name), check=False)[0] == 0:
            raise InstanceError(f"Docker volume {volume(name)} already exists. Remove it or pick another name.", 409)
        engine_of(master)                # it may have been deleted meanwhile
        reg[name] = {"port": port, "master": master, "label": label.strip()[:80], "db_user": db_user,
                     "db_hash": password_hash(password), "memory": memory, "schedule": schedule,
                     "schedule_set": time.time(), "disabled_by": None,
                     "created": time.time(), "last_refresh": None, "ready": False}
    start_refresh(name, "create")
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


def mirror_image(master=DEFAULT):
    code, out = docker("inspect", "-f", "{{.State.Running}}|{{.Image}}", mirror(master), check=False)
    if code != 0 or not out.startswith("true|"):
        raise InstanceError(f"The mirror of master '{master}' ({mirror(master)}) is not running", 409)
    return out.split("|", 1)[1]


def _config_tar(engine):
    data = (SCRIPT_DIR / "mysql" / ("mariadb.cnf" if engine == "mariadb" else "my.cnf")).read_bytes().replace(b"\r\n", b"\n")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("custom.cnf")
        info.size, info.mode = len(data), 0o644      # MySQL ignores world-writable config
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def remove_containers(name):
    """Remove our containers (never the volume). Refuses anything we did not create."""
    for cont in (container(name), staging(name), f"{container(name)}_build"):
        code, label = docker("inspect", "-f", '{{index .Config.Labels "%s"}}' % LABEL, cont, check=False)
        if code != 0:
            continue
        if label != name:
            raise InstanceError(f"Container {cont} exists but does not belong to this app", 409)
        docker("stop", "-t", "60", cont, timeout=90)
        docker("rm", cont)


def create_container(target, build, options, image, engine, server_options):
    if docker("network", "inspect", NETWORK, check=False)[0] != 0:
        docker("network", "create", NETWORK)
    try:
        subprocess.run(
            ["docker", "create", "--name", build, "--network", NETWORK, *options,
             "-e", "MYSQL_ROOT_PASSWORD", "-e", "MYSQL_ROOT_HOST=localhost",
             "-e", "MYSQL_INITDB_SKIP_TZINFO=1", "-e", "TZ=Asia/Kolkata", image, *server_options],
            check=True, capture_output=True, timeout=120,
            env={**os.environ, "MYSQL_ROOT_PASSWORD": root_env()["MYSQL_PWD"]})
        docker("cp", "-", f"{build}:/etc/mysql/conf.d/", data=_config_tar(engine))
        # It gets its real name only when complete, so a half-built one is never used
        docker("rename", build, target)
    except subprocess.CalledProcessError as e:
        raise InstanceError(f"Could not create the container: {e.stderr.decode('utf-8', 'replace').strip()}", 500)
    except subprocess.TimeoutExpired:
        raise InstanceError("Docker did not create the container in time", 504)


def build_container(name, inst, image, start=True, public=True):
    """Put a fresh container around the instance's volume, replacing any it has."""
    engine = engine_of(master_of(inst))
    remove_containers(name)
    target, build = container(name) if public else staging(name), f"{container(name)}_build"
    access = (["--restart", "unless-stopped", "-p", f"0.0.0.0:{inst['port']}:3306"] if public
              else ["--restart", "no"])
    # Unlike the mirror, users' edits here cannot be re-synced: keep crash safety
    server = [f"--innodb-buffer-pool-size={inst['memory']}", "--innodb-doublewrite=ON",
              "--innodb-flush-log-at-trx-commit=1"]
    if engine == "mysql":
        server += ["--loose-innodb-redo-log-capacity=512M", "--partial-revokes=ON"]
    create_container(target, build, ["--label", f"{LABEL}={name}", *access, "-v", f"{volume(name)}:/var/lib/mysql"],
                     image, engine, server)
    if start:
        docker("start", target)


def usable_image(inst):
    """The image the data was last used with, or the mirror's if that one is gone."""
    image = inst.get("image")
    if image and docker("image", "inspect", image, check=False)[0] == 0:
        return image
    return mirror_image(master_of(inst))


def apply_account(cont, inst):
    """Lock every login copied from the mirror, then create the instance's own user.

    Locked rather than dropped: views and routines still need their definer accounts.
    """
    user = inst["db_user"]
    if engine_of(master_of(inst)) == "mariadb":
        return _apply_account_mariadb(cont, user, inst["db_hash"])
    out = [f"DROP USER IF EXISTS '{CLONE_USER}'@'%';", f"DROP USER IF EXISTS {q(user)}@'%';"]
    for u, h in sql(cont, "SELECT user, host FROM mysql.user;"):
        if u.startswith("mysql.") or (u, h) in (("root", "localhost"), (user, "%"), (CLONE_USER, "%")):
            continue
        out.append(f"ALTER USER {q(u)}@{q(h)} ACCOUNT LOCK;")
        out.append(_protect(u, h))
    out += [f"CREATE USER {q(user)}@'%' {identified('mysql', inst['db_hash'])};", *_root_rights(user)]
    sql(cont, "\n".join(out))


def _protect(user, host):
    """Only accounts with SYSTEM_USER can change, or act as, an account that has it."""
    return f"GRANT SYSTEM_USER ON *.* TO {q(user)}@{q(host)};"


def _root_rights(user):
    return [f"GRANT {SCHEMA_PRIVS}, {SERVER_PRIVS} ON *.* TO {q(user)}@'%' WITH GRANT OPTION;",
            f"GRANT {DYNAMIC_PRIVS} ON *.* TO {q(user)}@'%' WITH GRANT OPTION;",
            # MySQL applies this to every user they create, too
            f"REVOKE {SCHEMA_PRIVS} ON mysql.* FROM {q(user)}@'%';"]


def _upgrade_rights(cont, user):
    """Statements that give an instance from an older version today's rights, keeping its data."""
    if sql(cont, f"SELECT Create_user_priv FROM mysql.user WHERE user = {q(user)} AND host = '%';") != [["N"]]:
        return []                # already has them; locked accounts may now be the user's own
    copied = sql(cont, "SELECT user, host FROM mysql.user WHERE account_locked = 'Y' AND user NOT LIKE 'mysql.%';")
    return [_protect(u, h) for u, h in copied] + _root_rights(user)


def _apply_account_mariadb(cont, user, hashed):
    # MariaDB cannot take back rights on one schema, so rights are given per database
    # and never on the mysql schema. New databases therefore need an administrator.
    out = [f"DROP USER IF EXISTS {q(user)}@'%';"]
    for u, h in sql(cont, "SELECT user, host FROM mysql.global_priv WHERE IFNULL(JSON_VALUE(priv, '$.is_role'), 0) = 0;"):
        if u not in ("mariadb.sys", "PUBLIC") and (u, h) not in (("root", "localhost"), (user, "%")):
            out.append(f"ALTER USER {q(u)}@{q(h)} ACCOUNT LOCK;")
    out += [f"CREATE USER {q(user)}@'%' {identified('mariadb', hashed)};",
            f"GRANT PROCESS, SHOW DATABASES ON *.* TO {q(user)}@'%';"]
    for (db,) in sql(cont, f"SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN {SYSTEM_DBS};"):
        # _ and % are wildcards in the database part of a GRANT
        pattern = ident(db.replace("_", "\\_").replace("%", "\\%"))
        out.append(f"GRANT {SCHEMA_PRIVS} ON {pattern}.* TO {q(user)}@'%';")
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
        hashed, engine = password_hash(password), engine_of(master_of(inst))
        out = [f"ALTER USER {q(inst['db_user'])}@'%' {identified(engine, hashed)};"]
        if engine == "mysql":
            out += _upgrade_rights(container(name), inst["db_user"])
        sql(container(name), "\n".join(out))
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


def start_refresh(name, trigger):
    with operation(name):
        if get(name)["disabled_by"]:
            raise InstanceError("Enable the instance first", 409)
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
    """Worker: replace the instance's data with the mirror's. Runs in its own process."""
    started = time.time()
    path = JOBS_DIR / f"{name}.json"

    def phase(text, **extra):
        if "percent" not in extra:
            print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {name}: {text}", flush=True)
        write_json(path, {"status": "running", "phase": text, "trigger": trigger,
                          "started": started, "updated": time.time(), **extra})

    def finish(status, **extra):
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
            phase("waiting for the mirror", can_cancel=True)
            while True:
                why = cancelled()
                if why:
                    break
                with file_lock(sync_lock_path(master_of(get(name))), wait=False) as got:     # never during a sync
                    if got:
                        with file_lock(f"{cancel_flag(name)}.lock"):
                            why = cancelled()
                            if not why:
                                phase("checking")
                        if not why:
                            _refresh(name, get(name), phase)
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


def mirror_problem(master=DEFAULT):
    """Why the mirror may hold half-copied tables, or None. Call with the sync lock held."""
    if (master_state(master) / "current.json").exists():       # sync.sh removes it whenever it ends normally
        return "The last sync was interrupted"
    try:
        lines = (master_state(master) / "history.jsonl").read_text(encoding="utf-8").splitlines()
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
    master = master_of(inst)
    image = mirror_image(master)
    problem = mirror_problem(master)
    if problem:
        raise InstanceError(f"{problem}, so the mirror may be incomplete. Run a successful sync first. "
                            "Nothing was changed.")
    size, tables = sql(mirror(master), """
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
    master = master_of(inst)
    source = mirror(master)
    wait_ready(cont)
    free_kb = int(docker("exec", cont, "df", "-Pk", "/var/lib/mysql").splitlines()[-1].split()[3])
    used_kb = int(docker("exec", cont, "du", "-sk", "/var/lib/mysql", timeout=300).split()[0])
    if (free_kb + used_kb) * 1024 < size * 1.15:
        raise InstanceError(f"Not enough disk space: the copy needs about {size * 1.15 / 1024**3:.1f} GB. "
                            "Nothing was changed.")

    if engine_of(master) == "mariadb":
        phase("copying", percent=0)
        update(name, ready=False)
        _copy_dump(source, cont, size, phase)
        phase("setting up the login")
        apply_account(cont, inst)
        return

    if NETWORK not in docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", source):
        docker("network", "connect", "--alias", source, NETWORK, source)
    for c in (source, cont):
        if not sql(c, "SELECT 1 FROM information_schema.PLUGINS WHERE PLUGIN_NAME = 'clone';"):
            sql(c, "INSTALL PLUGIN clone SONAME 'mysql_clone.so';")

    secret = secrets.token_hex(24)
    try:
        sql(source, f"""
            DROP USER IF EXISTS '{CLONE_USER}'@'%';
            CREATE USER '{CLONE_USER}'@'%' IDENTIFIED WITH mysql_native_password BY '{secret}';
            GRANT BACKUP_ADMIN ON *.* TO '{CLONE_USER}'@'%';""")
        phase("copying", percent=0)
        update(name, ready=False)                   # CLONE starts by dropping the old data
        _clone(source, cont, secret, phase)
    finally:
        # Must not hide why the copy failed. A leftover user has a random password
        # and is dropped by the next refresh.
        with contextlib.suppress(InstanceError):
            sql(source, f"DROP USER IF EXISTS '{CLONE_USER}'@'%';")

    phase("setting up the login")
    wait_ready(cont)
    apply_account(cont, inst)
    _copy_other_engines(source, cont, phase)


def _copy_dump(source, cont, size, phase):
    """MariaDB has no CLONE: stream one consistent dump of the mirror into the instance."""
    listing = f"SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN {SYSTEM_DBS};"
    old, dbs = [r[0] for r in sql(cont, listing)], [r[0] for r in sql(source, listing)]
    if old:
        sql(cont, "SET foreign_key_checks = 0;" + "".join(f"DROP DATABASE {ident(d)};" for d in old), timeout=1800)
    with tempfile.TemporaryFile() as dump_err, tempfile.TemporaryFile() as load_err:
        dump = subprocess.Popen(
            ["docker", "exec", "-e", "MYSQL_PWD", source, "mariadb-dump", "-uroot", "--single-transaction", "--quick",
             "--skip-lock-tables", "--no-tablespaces", "--hex-blob", "--routines", "--events", "--triggers",
             "--default-character-set=utf8mb4", "--max-allowed-packet=1G", "--databases", *dbs],
            stdout=subprocess.PIPE, stderr=dump_err, env=root_env())
        load_ = subprocess.Popen(_mysql_cmd(cont, "--max-allowed-packet=1G"), stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=load_err, env=root_env())
        expired = threading.Event()

        def expire():
            expired.set()
            dump.kill()
            load_.kill()
        timer = threading.Timer(DUMP_TIMEOUT, expire)
        timer.daemon = True
        timer.start()
        try:
            copied, shown = 0, 0
            with contextlib.suppress(BrokenPipeError):      # the loader died; its error is reported below
                while True:
                    chunk = dump.stdout.read(1 << 20)
                    if not chunk:
                        break
                    load_.stdin.write(chunk)
                    copied += len(chunk)
                    if time.time() - shown > 2:
                        shown = time.time()
                        phase("copying", percent=min(99, copied * 100 // max(size, 1)))
            dump.stdout.close()
            with contextlib.suppress(BrokenPipeError):
                load_.stdin.close()
            load_code, dump_code = load_.wait(), dump.wait()
        finally:
            timer.cancel()
            for p in (dump, load_):
                if p.poll() is None:
                    p.kill()
        for what, code, err in (("load", load_code, load_err), ("read", dump_code, dump_err)):
            if code != 0:
                err.seek(0)
                why = "it took too long" if expired.is_set() else mysql_error(err.read())
                raise InstanceError(f"Could not {what} the copy: {why}. The instance has no complete data; refresh it again.")


def _clone(source, cont, secret, phase):
    sql(cont, f"SET GLOBAL clone_valid_donor_list = '{source}:3306';")
    proc = subprocess.Popen(_mysql_cmd(cont), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=root_env())
    proc.stdin.write(f"CLONE INSTANCE FROM '{CLONE_USER}'@'{source}':3306 IDENTIFIED BY '{secret}';\n".encode())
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


def _copy_other_engines(source, cont, phase):
    """CLONE copies InnoDB data only; MyISAM and friends arrive as empty tables."""
    rows = sql(source, """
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
    limit = sql(source, "SELECT @@GLOBAL.max_execution_time;")[0][0]
    try:
        sql(source, "SET GLOBAL max_execution_time = 0;")
        for db, tables in by_db.items():
            for i in range(0, len(tables), 100):
                dump = subprocess.Popen(
                    ["docker", "exec", "-e", "MYSQL_PWD", source, "mysqldump", "-uroot", "--quick",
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
        sql(source, f"SET GLOBAL max_execution_time = {int(limit)};")


# ── Schedule ──────────────────────────────────────────────────────────────────
MISSED_AFTER = 3600     # never wipe an instance hours late because the server was off


def last_due(schedule, now):
    """Most recent moment this schedule should have fired, or None."""
    if schedule["type"] == "manual":
        return None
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
        if not due or inst["disabled_by"]:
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

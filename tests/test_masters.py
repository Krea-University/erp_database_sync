"""Masters: settings, passwords only from .env, permissions, schedule. No Docker needed."""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import instances as core            # noqa: E402
import masters                      # noqa: E402
from test_instances import ADMIN, Base  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
HR = {"name": "hr-x", "engine": "mariadb", "host": "10.0.0.5", "user": "ro", "schema_only": r"hr\.photo"}


class MasterTests(Base):
    def setUp(self):
        super().setUp()
        self.vars = {"API_TOKEN": "admin-token", "MYSQL_ROOT_PASSWORD": "x", "PROD_DB_HOST": "prod",
                     "PROD_DB_USER": "u", "PROD_DB_PASS": "default-secret"}
        p = mock.patch.object(core, "env_value", lambda k, d="": self.vars.get(k, d))
        p.start()
        self.addCleanup(p.stop)

    def create(self, **changes):
        return self.http.post("/api/masters", headers=ADMIN, json={**HR, **changes})

    def listed(self, name="hr-x"):
        masters_ = self.http.get("/api/instances", headers=ADMIN).json["masters"]
        return next(m for m in masters_ if m["name"] == name)

    def test_password_comes_from_env_only(self):
        for key in ("password", "PROD_DB_PASS"):
            r = self.create(**{key: "secret"})
            self.assertEqual(r.status_code, 400)
            self.assertIn(".env", r.json["error"])
        r = self.create()
        self.assertEqual(r.status_code, 201)
        self.assertIn("MASTER_HR_X_PASSWORD", r.json["problem"])
        self.assertEqual(self.http.patch("/api/masters/hr-x", headers=ADMIN, json={"password": "s"}).status_code, 400)
        self.assertEqual(self.http.post("/api/masters/hr-x/sync", headers=ADMIN).status_code, 409)
        self.vars["MASTER_HR_X_PASSWORD"] = "hr-secret"
        self.assertIsNone(self.listed()["problem"])
        page = self.http.get("/api/instances", headers=ADMIN).get_data(as_text=True)
        self.assertNotIn("secret", page)

    def test_users_see_no_masters(self):
        h = self.user()
        self.assertNotIn("masters", self.http.get("/api/instances", headers=h).json)
        for method, path in (("post", "/api/masters"), ("patch", "/api/masters/default"),
                             ("delete", "/api/masters/default"), ("post", "/api/masters/default/sync")):
            self.assertEqual(getattr(self.http, method)(path, headers=h, json={}).status_code, 403, path)

    def test_bad_settings_are_rejected(self):
        for bad in ({"name": "default"}, {"name": "A b"}, {"name": "../x"}, {"engine": "oracle"}, {"engine": ["mysql"]},
                    {"version": "8.0"}, {"host": "-oops"}, {"host": "a b"}, {"port": 0}, {"port": "3306"}, {"user": ""},
                    {"user": "a'b"}, {"user": "a\nb"}, {"exclude_dbs": "("}, {"exclude_tables": "x'\nSTATE_DIR='/"},
                    {"ssl_mode": "VERIFY_CA"}, {"schedule": 7}, {"memory": "lots"}, {"full_hour": 24}, {"parallel": 0}):
            self.assertEqual(self.create(**bad).status_code, 400, bad)
        self.assertEqual(core.load_masters(), {})

    def test_default_can_be_changed_and_reset(self):
        self.assertEqual((self.listed("default")["host"], self.listed("default")["from_env"]), ("prod", True))
        r = self.http.patch("/api/masters/default", headers=ADMIN, json={"host": "newprod"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual((self.listed("default")["host"], self.listed("default")["from_env"]), ("newprod", False))
        self.assertIn("PROD_DB_HOST='newprod'", (core.STATE_DIR / "masters/default/sync.env").read_text())
        self.http.delete("/api/masters/default", headers=ADMIN, json={"confirm": "default"})
        self.assertEqual(self.listed("default")["host"], "prod")
        self.assertFalse((core.STATE_DIR / "masters/default/sync.env").exists())

    def test_new_host_forgets_fingerprints(self):
        self.create()
        fp = core.STATE_DIR / "masters/hr-x/fingerprints.tsv"
        fp.write_text("x")
        self.http.patch("/api/masters/hr-x", headers=ADMIN, json={"label": "HR"})
        self.assertTrue(fp.exists())
        self.http.patch("/api/masters/hr-x", headers=ADMIN, json={"host": "10.0.0.6"})
        self.assertFalse(fp.exists())
        self.assertEqual(self.http.patch("/api/masters/hr-x", headers=ADMIN, json={"engine": "mysql"}).status_code, 400)

    def test_instance_follows_its_master(self):
        self.create()
        with mock.patch.object(core, "start_refresh"):
            new = {"name": "gamma", "port": 3312}
            self.assertEqual(self.http.post("/api/instances", headers=ADMIN, json={**new, "master": "nope"}).status_code, 404)
            self.assertEqual(self.http.post("/api/instances", headers=ADMIN, json={**new, "master": "hr-x"}).status_code, 201)
        listed = {i["name"]: (i["master"], i["engine"]) for i in self.http.get("/api/instances", headers=ADMIN).json["instances"]}
        self.assertEqual(listed["gamma"], ("hr-x", "mariadb"))
        self.assertEqual(listed["alpha"], ("default", "mysql"))         # created before there were masters
        r = self.http.delete("/api/masters/hr-x", headers=ADMIN, json={"confirm": "hr-x"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("gamma", r.json["error"])

    def test_schedule(self):
        self.create(schedule=60)
        start = core.load_masters()["hr-x"]["schedule_set"]
        with mock.patch.object(masters, "start_sync") as sync:
            for minutes in (59, 61, 62, 122):
                masters.run_due(start + minutes * 60)
        self.assertEqual(sync.call_count, 2)

    def test_connection_test_recognises_the_engine(self):
        self.create()
        for version, status in (("5.5.5-10.11.6-MariaDB-log", 200), ("8.0.36", 409)):
            srv = socket.create_server(("127.0.0.1", 0))
            body = b"\x0a" + version.encode() + b"\0rest"

            def answer():
                c, _ = srv.accept()
                c.sendall(len(body).to_bytes(3, "little") + b"\0" + body)
                c.close()
            t = threading.Thread(target=answer)
            t.start()
            self.http.patch("/api/masters/hr-x", headers=ADMIN, json={"host": "127.0.0.1", "port": srv.getsockname()[1]})
            r = self.http.post("/api/masters/hr-x/test", headers=ADMIN)
            t.join()
            srv.close()
            self.assertEqual(r.status_code, status, r.json)


class SyncEnvironment(unittest.TestCase):
    """What sync.sh uses for a master, seen through the dump command of a worker."""
    def worker(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for f in ("sync.sh", "env_loader.sh"):
                shutil.copy(ROOT / f, root / f)
            (root / "docker").write_text('#!/bin/sh\necho "$MYSQL_PWD $*" >> "$OUT"\n')
            (root / "docker").chmod(0o755)
            (root / ".env").write_text("PROD_DB_HOST=prod\nPROD_DB_PORT=1\nPROD_DB_USER=main\nPROD_DB_PASS=default-secret\n"
                                       "MYSQL_ROOT_PASSWORD=r\nMASTER_HR_X_PASSWORD=\"hr\\$secret\"\n")
            for name in ("hr-x", "nopass"):
                (root / "state/masters" / name).mkdir(parents=True)
                (root / "state/masters" / name / "sync.env").write_text(
                    "PROD_DB_HOST='hrhost'\nPROD_DB_PORT='2'\nPROD_DB_USER='ro'\nDB_ENGINE='mariadb'\n")
            p = subprocess.run(["bash", str(root / "sync.sh"), *args, "--worker", "db\tt\tfp\t1\t0"], capture_output=True,
                               text=True, env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "OUT": str(root / "out"),
                                               "MYSQL_CONTAINER": "c", "RUN_DIR": str(root / "run"),
                                               "RESULTS_FILE": str(root / "res"), "LOG_FILE": str(root / "log")})
            out = root / "out"
            return (out.read_text().splitlines()[0] if out.exists() else ""), p

    @unittest.skipIf(subprocess.run(["bash", "-c", "((BASH_VERSINFO[0] >= 4))"]).returncode, "needs bash 4+")
    def test_each_master_uses_its_own_login_and_client(self):
        call, _ = self.worker()
        self.assertTrue(call.startswith("default-secret "))
        self.assertIn(" mysqldump --host=prod --port=1 --user=main", call)
        call, _ = self.worker("--master", "hr-x")
        self.assertTrue(call.startswith("hr$secret "))
        self.assertIn(" mariadb-dump --host=hrhost --port=2 --user=ro", call)
        self.assertNotIn("gtid", call)
        call, _ = self.worker("--master", "nopass")         # never falls back to the default's password
        self.assertNotIn("default-secret", call)
        call, p = self.worker("--master", "../x")
        self.assertEqual((call, p.returncode), ("", 1))


if __name__ == "__main__":
    unittest.main()

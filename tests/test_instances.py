"""Permissions, validation and schedule rules. No Docker needed.

Run:  python -m unittest discover -s tests
"""
import datetime
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import instances as core            # noqa: E402
import instances_api as web         # noqa: E402
from flask import Flask             # noqa: E402

ADMIN = {"X-API-Token": "admin-token"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        env = {"API_TOKEN": "admin-token", "MYSQL_ROOT_PASSWORD": "x"}
        for target, name, value in (
                (core, "STATE_DIR", root), (core, "REGISTRY", root / "instances.json"),
                (core, "JOBS_DIR", root / "jobs"), (web, "USERS", root / "users.json"),
                (core, "env_value", lambda k, d="": env.get(k, d)),
                (core, "states", lambda: {"alpha": "running", "beta": "running"}),
                (core, "docker", mock.Mock(return_value=(1, ""))),
                (core, "port_open", lambda p: True)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        web._sessions.clear()
        web._fails.clear()
        for name, port in (("alpha", 3310), ("beta", 3311)):
            with core.edit_json(core.REGISTRY, {}) as reg:
                reg[name] = {"port": port, "label": "", "db_user": name, "db_hash": "*0", "memory": "512M",
                             "schedule": {"type": "manual"}, "schedule_set": 0, "disabled_by": None,
                             "created": 0, "last_refresh": 1}
        app = Flask(__name__)
        app.register_blueprint(web.bp)
        self.http = app.test_client()
        r = self.http.put("/api/users/asha", headers=ADMIN, json={"password": "correct-horse", "instances": ["alpha"]})
        self.assertEqual(r.status_code, 200)

    def login(self, password="correct-horse"):
        return self.http.post("/api/login", json={"username": "asha", "password": password})

    def user(self):
        return {"X-Session": self.login().json["session"]}


class Permissions(Base):
    def test_anonymous_gets_nothing(self):
        for method, path in (("get", "/api/instances"), ("post", "/api/instances/alpha/disable"),
                             ("post", "/api/instances"), ("put", "/api/users/x")):
            self.assertEqual(getattr(self.http, method)(path, json={}).status_code, 401, path)

    def test_user_sees_and_controls_only_assigned(self):
        h = self.user()
        listed = self.http.get("/api/instances", headers=h).json
        self.assertEqual([i["name"] for i in listed["instances"]], ["alpha"])
        self.assertNotIn("users", listed)
        self.assertEqual(self.http.post("/api/instances/alpha/disable", headers=h).status_code, 200)
        for action in ("enable", "disable", "refresh", "password"):
            self.assertEqual(self.http.post(f"/api/instances/beta/{action}", headers=h).status_code, 404)
        self.assertEqual(self.http.patch("/api/instances/beta", headers=h, json={"schedule": {"type": "manual"}}).status_code, 404)

    def test_user_cannot_do_admin_things(self):
        h = self.user()
        self.assertEqual(self.http.post("/api/instances", headers=h, json={"name": "c", "port": 3312}).status_code, 403)
        self.assertEqual(self.http.delete("/api/instances/alpha", headers=h, json={"confirm": "alpha"}).status_code, 403)
        self.assertEqual(self.http.patch("/api/instances/alpha", headers=h, json={"port": 3333}).status_code, 403)
        self.assertEqual(self.http.put("/api/users/asha", headers=h, json={"instances": ["beta"]}).status_code, 403)

    def test_user_cannot_undo_an_admin_disable(self):
        h = self.user()
        self.http.post("/api/instances/alpha/disable", headers=ADMIN)
        self.assertEqual(self.http.post("/api/instances/alpha/enable", headers=h).status_code, 403)
        # disabling again must not turn the admin's hold into a user's
        self.http.post("/api/instances/alpha/disable", headers=h)
        self.assertEqual(self.http.post("/api/instances/alpha/enable", headers=h).status_code, 403)
        self.assertEqual(self.http.post("/api/instances/alpha/enable", headers=ADMIN).status_code, 200)

    def test_changes_apply_to_open_sessions(self):
        h = self.user()
        self.http.put("/api/users/asha", headers=ADMIN, json={"instances": []})
        self.assertEqual(self.http.post("/api/instances/alpha/disable", headers=h).status_code, 404)
        self.http.put("/api/users/asha", headers=ADMIN, json={"password": "another-pass"})
        self.assertEqual(self.http.get("/api/instances", headers=h).status_code, 401)

    def test_login_is_throttled(self):
        for _ in range(5):
            self.assertEqual(self.login("wrong").status_code, 401)
        self.assertEqual(self.login().status_code, 429)

    def test_secrets_are_not_returned_or_stored(self):
        listing = self.http.get("/api/instances", headers=ADMIN).get_data(as_text=True)
        self.assertNotIn("db_hash", listing)
        self.assertNotIn("scrypt", listing)
        self.assertNotIn("correct-horse", web.USERS.read_text())

    def test_delete_needs_the_name(self):
        self.assertEqual(self.http.delete("/api/instances/alpha", headers=ADMIN, json={}).status_code, 400)
        self.assertEqual(self.http.delete("/api/instances/alpha", headers=ADMIN, json={"confirm": "alpha"}).status_code, 200)
        self.assertEqual(self.http.get("/api/instances", headers=self.user()).json["instances"], [])


class Validation(Base):
    def test_bad_input_is_rejected(self):
        good = {"name": "gamma", "port": 3312}
        with mock.patch.object(core, "start_refresh"):
            for bad in ({"name": "../x"}, {"name": "A"}, {"name": "ok\n"}, {"name": None}, {"port": 80}, {"port": "3312"},
                        {"port": 3310}, {"port": 3306}, {"port": 8080}, {"db_user": "root"}, {"db_user": "a'b"},
                        {"db_password": "short"}, {"memory": "lots"}, {"memory": "1M"}, {"schedule": {"type": "daily", "time": "25:00"}},
                        {"schedule": {"type": "weekly", "time": "02:00", "day": 9}}):
                r = self.http.post("/api/instances", headers=ADMIN, json={**good, **bad})
                self.assertIn(r.status_code, (400, 409), bad)
            r = self.http.post("/api/instances", headers=ADMIN, json=good)
        self.assertEqual(r.status_code, 201)
        self.assertGreaterEqual(len(r.json["db_password"]), 12)

    def test_password_hash_matches_mysql(self):
        self.assertEqual(core.password_hash("password"), "*2470C0C06DEE42FD1618BB99005ADCA2EC9D1E19")


class Schedule(Base):
    def due(self, schedule, now, **changes):
        core.update("alpha", schedule=schedule, last_auto=None, **changes)
        with mock.patch.object(core, "start_refresh") as start:
            core.run_due(now)
            core.run_due(now)
        return start.call_count

    def test_fires_once_and_only_near_the_time(self):
        daily, day = {"type": "daily", "time": "02:00"}, datetime.datetime(2026, 12, 28)
        self.assertEqual(self.due(daily, day.replace(hour=1, minute=59)), 0)
        self.assertEqual(self.due(daily, day.replace(hour=2, minute=1)), 1)
        self.assertEqual(self.due(daily, day.replace(hour=11)), 0)
        self.assertEqual(self.due({"type": "manual"}, day.replace(hour=2, minute=1)), 0)

    def test_weekly_and_disabled(self):
        monday = datetime.datetime(2026, 12, 28, 2, 1)
        self.assertEqual(self.due({"type": "weekly", "time": "02:00", "day": 0}, monday), 1)
        self.assertEqual(self.due({"type": "weekly", "time": "02:00", "day": 1}, monday), 0)
        self.assertEqual(self.due({"type": "daily", "time": "02:00"}, monday, disabled_by="user"), 0)

    def test_new_schedule_does_not_fire_for_the_past(self):
        now = datetime.datetime(2026, 12, 28, 2, 10)
        self.assertEqual(self.due({"type": "daily", "time": "02:00"}, now, schedule_set=now.timestamp()), 0)


class Jobs(Base):
    def test_refresh_blocks_other_operations(self):
        core.write_json(core.JOBS_DIR / "alpha.json", {"status": "running", "updated": time.time()})
        self.assertEqual(self.http.post("/api/instances/alpha/disable", headers=ADMIN).status_code, 409)

    @unittest.skipIf(os.name == "nt", "needs POSIX locks")
    def test_crashed_refresh_is_reported_as_failed(self):
        core.write_json(core.JOBS_DIR / "alpha.json", {"status": "running", "updated": time.time() - 60})
        self.assertEqual(core.job("alpha")["status"], "failed")


if __name__ == "__main__":
    unittest.main()

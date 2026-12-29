"""Permissions, validation and schedule rules. No Docker needed.

Run:  python -m unittest discover -s tests
"""
import datetime
import json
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
                (core, "host_memory_mb", lambda: 8192),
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
                        {"db_password": "short"}, {"memory": "lots"}, {"memory": "1M"}, {"memory": "512G"}, {"schedule": {"type": "daily", "time": "25:00"}},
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

    def refresh(self, **changes):
        core.update("alpha", **changes)
        with mock.patch.object(core, "_refresh") as run:
            core.refresh("alpha", changes.pop("trigger", "admin"))
        return run.called, core.job("alpha")

    def test_worker_never_opens_a_disabled_instance(self):
        ran, job = self.refresh(disabled_by="admin")
        self.assertFalse(ran)
        self.assertEqual(job["status"], "cancelled")

    def test_waiting_refresh_can_be_cancelled(self):
        with mock.patch.object(core.subprocess, "Popen"):
            core.start_refresh("alpha", "asha")
        self.assertEqual(self.http.post("/api/instances/alpha/cancel", headers=self.user()).status_code, 200)
        self.assertFalse(self.refresh()[0])
        with mock.patch.object(core.subprocess, "Popen"):       # an old cancel must not stop a new refresh
            core.start_refresh("alpha", "asha")
        self.assertTrue(self.refresh()[0])

    def test_started_refresh_cannot_be_cancelled(self):
        core.write_json(core.JOBS_DIR / "alpha.json", {"status": "running", "phase": "copying", "updated": time.time()})
        self.assertEqual(self.http.post("/api/instances/alpha/cancel", headers=ADMIN).status_code, 409)

    def scheduled(self, minutes_late, **changes):
        due = datetime.datetime.now().replace(second=0, microsecond=0) - datetime.timedelta(minutes=1)
        core.update("alpha", schedule={"type": "daily", "time": due.strftime("%H:%M")}, **changes)
        real = time.time
        with mock.patch.object(core, "_refresh") as run, \
                mock.patch.object(core.time, "time", side_effect=[real()] + [real() + minutes_late * 60] * 50):
            core.refresh("alpha", core.SCHEDULED)
        return run.called

    def test_scheduled_refresh_is_rechecked_after_waiting(self):
        self.assertTrue(self.scheduled(0))
        self.assertFalse(self.scheduled(120))
        self.assertFalse(self.scheduled(0, schedule_set=time.time() + 5))


class Mirror(Base):
    def history(self, *runs):
        base = {"status": "success", "tables_total": 5, "tables_failed": 0, "tables_dropped": 0}
        core.STATE_DIR.joinpath("history.jsonl").write_text("".join(json.dumps({**base, **r}) + "\n" for r in runs))
        return core.mirror_problem()

    def test_only_a_complete_mirror_is_copied(self):
        self.assertIsNone(core.mirror_problem())
        self.assertIsNone(self.history({}))
        self.assertIsNone(self.history({"status": "cancelled"}, {}))
        self.assertIsNone(self.history({"status": "partial"}))              # only views or routines failed
        self.assertIsNone(self.history({}, {"status": "failed", "tables_total": 0}))    # never reached the mirror
        self.assertTrue(self.history({}, {"status": "cancelled"}))
        self.assertTrue(self.history({}, {"status": "partial", "tables_failed": 1}))
        self.assertTrue(self.history({"status": "cancelled"}, {"status": "failed", "tables_total": 0}))
        self.history({})
        core.STATE_DIR.joinpath("current.json").write_text("{}")
        self.assertTrue(core.mirror_problem())


class Containers(Base):
    def setUp(self):
        super().setUp()
        for name, value in (("build_container", mock.Mock()), ("wait_ready", mock.Mock()),
                            ("usable_image", lambda i: "img")):
            p = mock.patch.object(core, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_enable_rebuilds_a_lost_container_around_its_data(self):
        with mock.patch.object(core, "states", lambda: {}):
            core.set_enabled("alpha", True, True)
        core.build_container.assert_called_once()

    def test_incomplete_data_is_never_opened(self):
        core.update("alpha", ready=False)
        with self.assertRaises(core.InstanceError):
            core.set_enabled("alpha", True, True)
        core.build_container.assert_not_called()

    def test_edit_restores_old_settings_when_mysql_does_not_start(self):
        core.wait_ready.side_effect = core.InstanceError("no")
        with self.assertRaises(core.InstanceError):
            core.edit("alpha", memory="4G")
        self.assertEqual(core.get("alpha")["memory"], "512M")
        self.assertEqual(core.build_container.call_args.args[1]["memory"], "512M")

    def test_editing_a_disabled_instance_does_not_start_it(self):
        core.update("alpha", disabled_by="admin")
        core.edit("alpha", memory="1G")
        self.assertIs(core.build_container.call_args.kwargs["start"], False)


class Live(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(core.subprocess, "Popen")
        p.start()
        self.addCleanup(p.stop)

    def test_only_an_administrator_can_switch_to_live(self):
        path = "/api/instances/alpha"
        self.assertEqual(self.http.patch(path, headers=self.user(), json={"live": ["erp"]}).status_code, 403)
        self.assertEqual(self.http.get("/api/production/databases", headers=self.user()).status_code, 403)
        self.assertEqual(self.http.patch(path, headers=ADMIN, json={"live": ["erp"]}).status_code, 200)
        # The data there is still the old copy until the worker replaces it
        self.assertIsNone(core.get("alpha").get("live"))
        self.assertEqual(core.get("alpha")["next_live"], ["erp"])

    def test_bad_database_lists_are_refused(self):
        for dbs in ([], "erp", ["a b"], ["a`b"], ["x.y"], [1]):
            with self.assertRaises(core.InstanceError):
                core.check_live(dbs)

    def test_failed_switch_keeps_the_old_copy(self):
        core.start_refresh("alpha", "admin", ["erp"])
        with mock.patch.object(core, "_check_source", side_effect=core.InstanceError("no")), \
                mock.patch.object(core, "usable_image", lambda i: "img"):
            core.refresh("alpha", "admin")
        inst = core.get("alpha")
        self.assertTrue(core.ready(inst))
        self.assertIsNone(inst.get("live"))
        self.assertNotIn("next_live", inst)

    def test_live_build_does_not_wait_for_a_sync(self):
        core.update("alpha", live=["erp"])
        with mock.patch.object(core, "_build_live") as build, mock.patch.object(core, "_refresh") as normal, \
                mock.patch.object(core, "sync_lock_path", side_effect=AssertionError):
            self.assertTrue(core.refresh("alpha"))
        self.assertEqual(build.call_args.args[1]["live"], ["erp"])
        normal.assert_not_called()

    def test_scheduler_leaves_live_instances_alone(self):
        core.update("alpha", schedule={"type": "hours", "every": 1, "minute": 0})
        now = datetime.datetime(2026, 7, 1, 10, 5)
        with mock.patch.object(core, "start_refresh") as start:
            core.run_due(now)
            start.assert_called_once()
            core.update("alpha", live=["erp"], last_auto=0)
            core.run_due(now)
            start.assert_called_once()

    def test_source_settings(self):
        env = {"PROD_DB_HOST": "h", "PROD_DB_USER": "u", "PROD_DB_PASS": "p",
               "PROD_DB_SSL_CA": "-----BEGIN CERTIFICATE-----\\nabc\\n-----END CERTIFICATE-----"}
        with mock.patch.object(core, "env_value", lambda k, d="": env.get(k, d)):
            src = core.source()
        self.assertEqual(src["pem"]["ca"], "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n")
        self.assertEqual((src["port"], src["ssl_mode"]), (3306, "VERIFY_CA"))


class Hours(unittest.TestCase):
    def test_every_few_hours(self):
        s = core.check_schedule({"type": "hours", "every": 6, "minute": 15})
        at = lambda h, m: core.last_due(s, datetime.datetime(2026, 7, 2, h, m))
        self.assertEqual(at(6, 15), datetime.datetime(2026, 7, 2, 6, 15))
        self.assertEqual(at(6, 14), datetime.datetime(2026, 7, 2, 0, 15))
        self.assertEqual(at(0, 5), datetime.datetime(2026, 7, 1, 18, 15))
        for bad in ({"every": 5}, {"every": True}, {"every": 2, "minute": 60}, {"every": 2, "minute": "5"}):
            with self.assertRaises(core.InstanceError):
                core.check_schedule({"type": "hours", **bad})


class EnvFile(unittest.TestCase):
    def test_values_over_several_lines(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "SCRIPT_DIR", pathlib.Path(d)):
            pathlib.Path(d, ".env").write_text('A="-----BEGIN X\nC=no\n-----END X"\nB=\'[\n 1\n]\'\nC=yes # note\nD="a\\$b"\n')
            self.assertEqual(core.env_value("A"), "-----BEGIN X\nC=no\n-----END X")
            self.assertEqual([core.env_value(k) for k in "BCD"], ["[\n 1\n]", "yes", "a$b"])


if __name__ == "__main__":
    unittest.main()

"""Dashboard sign-in, public status and cron switching."""
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import api                          # noqa: E402
import instances as core            # noqa: E402

OTHERS = "0 1 * * * /opt/rsync.sh\n0 2 * * * bash /opt/hr/sync.sh"


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.http = api.app.test_client()

    def token(self, value):
        p = mock.patch.object(core, "env_value", lambda k, d="": value if k == "API_TOKEN" else d)
        p.start()
        self.addCleanup(p.stop)

    def test_token(self):
        self.token("s3cret")
        self.assertEqual(self.http.get("/api/logs", headers={"X-API-Token": "s3cret"}).status_code, 200)
        self.assertEqual(self.http.get("/api/logs", headers={"X-API-Token": "no"}).status_code, 401)
        self.assertEqual(self.http.get("/api/logs").status_code, 401)

    def test_example_or_missing_token_never_signs_in(self):
        for value in ("change_me_strong_token", ""):
            self.token(value)
            for path in ("/api/logs", "/api/instances"):
                r = self.http.get(path, headers={"X-API-Token": value or "x"})
                self.assertEqual(r.status_code, 503, path)
                self.assertIn("API_TOKEN", r.json["error"])

    def test_public_status_hides_paths(self):
        with mock.patch.object(api, "_cron_info", lambda: (True, "0 */2 * * * bash /srv/erp/sync.sh")):
            self.assertEqual(self.http.get("/api/status").json["cron_expr"], "0 */2 * * *")

    def test_cron_switch_leaves_other_jobs_alone(self):
        self.token("t")
        ours = f"# erp_database_sync\n0 3 * * * bash {api.SYNC_SH} >> /x.log"
        tab = {"text": f"{OTHERS}\n{ours}\n"}
        before = tab["text"]
        with mock.patch.object(api, "_read_crontab", lambda: tab["text"]), \
                mock.patch.object(api, "_write_crontab", lambda c: tab.update(text=c)):
            self.http.post("/api/cron/disable", headers={"X-API-Token": "t"})
            self.assertTrue(tab["text"].startswith(OTHERS + "\n"))
            self.assertIn("# DISABLED: 0 3 * * *", tab["text"])
            self.http.post("/api/cron/enable", headers={"X-API-Token": "t"})
            self.assertEqual(tab["text"], before)


if __name__ == "__main__":
    unittest.main()

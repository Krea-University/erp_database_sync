"""Run all of sync.sh against a simulated docker / MySQL. Needs bash 4+, flock and GNU tools."""
import datetime
import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

DOCKER = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["MOCK_DIR"])
world = json.loads((root / "world.json").read_text())
def out(rows):
    for r in rows: print("\t".join(map(str, r)))
if args[0] == "ps": print("mysql_local")
elif args[0] != "exec": pass
elif "mysqldump" in args:
    if world.get("bad_table") in args:
        print("mysqldump: broken", file=sys.stderr); sys.exit(1)
    print("-- dump " + " ".join(args[-2:]))
elif "-e" in args and args[-2] == "-e":
    side = "remote" if any(a.startswith("--host=") for a in args) else "local"
    q = args[-1]
    if "CHECKSUM TABLE" in q:
        if world.get("checksum") is None: print("ERROR", file=sys.stderr); sys.exit(1)
        out([["erp." + t, world["checksum"]] for t in world["remote"]])
    elif "SCHEMATA" in q: out([["erp", "utf8mb4", "utf8mb4_general_ci"]])
    elif "ROUTINE_NAME" in q: out(world.get(side + "_programs", []))
    elif "GROUP_CONCAT" in q or "SUM(" in q: pass
    elif "information_schema.TABLES" in q:
        out([["erp", t, "BASE TABLE"] + ([10, "2026-01-01|%s|1|1|1" % u] if side == "remote" else [])
             for t, u in (world["remote"].items() if side == "remote" else dict.fromkeys(world["local"]).items())])
else:
    with open(root / "loaded.sql", "a") as f: f.write(sys.stdin.read())
"""

# Lets the main script work, but makes every worker die before it can report anything
MKTEMP = """#!/bin/sh
[ -z "$KILL_WORKERS" ] || [ "$1" = "-d" ] || exit 1
exec "$REAL_MKTEMP" "$@"
"""


def supported():
    if not all(shutil.which(t) for t in ("bash", "flock", "xargs", "sha256sum")):
        return False
    major = subprocess.run(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout
    return int(major) >= 4 and subprocess.run(["xargs", "-d", "x", "-r", "true"], input=b"",
                                              capture_output=True).returncode == 0


@unittest.skipUnless(supported(), "needs bash 4+, flock and GNU xargs")
class FlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("sync.sh", "env_loader.sh"):
            shutil.copy(ROOT / name, self.root / name)
        for name, text in (("docker", DOCKER), ("mktemp", MKTEMP)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.world = {"remote": {"a": 1, "b": 1}, "local": ["a", "b"]}
        self.env(FULL_SYNC_HOUR="")

    def env(self, **extra):
        values = {"PROD_DB_HOST": "h", "PROD_DB_PORT": 3306, "PROD_DB_USER": "u", "PROD_DB_PASS": "p",
                  "MYSQL_ROOT_PASSWORD": "p", "BACKUP_DIR": self.root / "my backups", "LOG_DIR": self.root / "logs",
                  "PROD_DB_SSL_MODE": "REQUIRED", **extra}
        (self.root / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))

    def sync(self, *args, **env):
        (self.root / "world.json").write_text(json.dumps(self.world))
        p = subprocess.run(["bash", str(self.root / "sync.sh"), *args], text=True, capture_output=True, cwd=self.root,
                           env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "MOCK_DIR": str(self.root),
                                "REAL_MKTEMP": shutil.which("mktemp"), **env})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.output = p.stdout
        return json.loads((self.root / "state" / "history.jsonl").read_text().splitlines()[-1])

    def loaded(self):
        return (self.root / "loaded.sql").read_text()

    def test_only_changed_tables_are_copied(self):
        self.assertEqual(self.sync()["tables_synced"], 2)
        self.assertEqual(self.sync()["tables_synced"], 0)
        self.world["remote"]["b"] = 2
        self.assertEqual(self.sync()["tables_synced"], 1)

    def test_dead_workers_are_failures_and_retried(self):
        run = self.sync(KILL_WORKERS="1")
        self.assertEqual((run["status"], run["tables_failed"]), ("partial", 2))
        run = self.sync()
        self.assertEqual((run["status"], run["tables_synced"]), ("success", 2))

    def test_failing_table_does_not_repeat_the_full_sync(self):
        self.sync()
        (self.root / "state" / "last_full_date").unlink()
        self.env(FULL_SYNC_HOUR="00")
        self.world["bad_table"] = "b"
        first, second = self.sync(), self.sync()
        self.assertEqual((first["mode"], first["status"]), ("full", "partial"))
        self.assertEqual((second["mode"], second["tables_total"]), ("incremental", 1))

    def test_full_sync_hour_with_leading_zero(self):
        self.sync()
        (self.root / "state" / "last_full_date").unlink()
        real = shutil.which("date")
        (self.bin / "date").write_text(f'#!/bin/sh\n[ "$1" = "+%-H" ] && echo 9 && exit\nexec {real} "$@"\n')
        (self.bin / "date").chmod(0o755)
        self.env(FULL_SYNC_HOUR="08")
        self.assertEqual(self.sync()["mode"], "full")

    def test_failed_checksums_still_notice_changes(self):
        self.env(FULL_SYNC_HOUR="", SYNC_CHANGE_DETECT="checksum")
        self.sync()
        self.assertIn("No checksum for 2 table(s)", self.output)
        self.assertEqual(self.sync()["tables_synced"], 0)
        self.world["remote"]["a"] = 2
        self.assertEqual(self.sync()["tables_synced"], 1)

    def test_deleted_routines_are_dropped(self):
        self.world["remote_programs"] = [["erp", "PROCEDURE", "Keep"]]
        self.world["local_programs"] = [["erp", "PROCEDURE", "keep"], ["erp", "FUNCTION", "gone"],
                                        ["erp", "EVENT", "nightly"], ["mine", "PROCEDURE", "x"]]
        self.sync()
        drops = [l for l in self.loaded().splitlines() if l.startswith("DROP")]
        # the event stays: production listing no events at all may be a lost privilege
        self.assertEqual(drops, ["DROP FUNCTION IF EXISTS `erp`.`gone`;"])

    def test_old_dumps_are_pruned_and_private(self):
        self.env(FULL_SYNC_HOUR="", BACKUP_KEEP_COUNT=1)
        backups = self.root / "my backups"
        old = backups / "run_20200101_000000_full"
        old.mkdir(parents=True)
        past = (datetime.datetime.now() - datetime.timedelta(hours=1)).timestamp()
        os.utime(old, (past, past))
        bystander = self.root / "my"        # what "my backups" becomes when split at the space
        bystander.mkdir()
        self.sync()
        self.assertTrue(bystander.exists())
        self.assertFalse(old.exists())
        run, = backups.iterdir()
        self.assertEqual(stat.S_IMODE(run.stat().st_mode), 0o700)

    def test_install_cron_keeps_other_jobs(self):
        tab = self.root / "tab"
        others = "0 1 * * * /opt/rsync.sh\n0 2 * * * bash /opt/hr/sync.sh\n"
        tab.write_text(others + "# erp_database_sync\n0 3 * * * bash /old/place/sync.sh\n"
                       f"0 4 * * * bash {self.root}/sync.sh\n")
        (self.bin / "crontab").write_text(
            f'#!/bin/sh\nif [ "$1" = "-l" ]; then cat "{tab}"; else cat > "{tab}.new"; mv "{tab}.new" "{tab}"; fi\n')
        (self.bin / "crontab").chmod(0o755)
        for _ in range(2):
            subprocess.run(["bash", str(self.root / "sync.sh"), "--install-cron"], check=True, capture_output=True,
                           env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"})
        text = tab.read_text()
        self.assertTrue(text.startswith(others))
        self.assertNotIn("/old/place", text)
        self.assertEqual(len(text.splitlines()), 4)


if __name__ == "__main__":
    unittest.main()

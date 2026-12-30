"""Exercise the table worker with simulated MySQL client failures."""
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent

DOCKER = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["MOCK_DIR"])
if "mysqldump" in args:
    if os.environ.get("DUMP_ERROR"):
        print(os.environ["DUMP_ERROR"], file=sys.stderr)
        sys.exit(1)
    print("CREATE TABLE t (id INT);")
elif "mysql" in args and "-i" in args:
    sys.stdin.read()
    path = root / "loads.json"
    calls = json.loads(path.read_text()) if path.exists() else []
    calls.append(args)
    path.write_text(json.dumps(calls))
    errors = json.loads(os.environ["LOAD_ERRORS"])
    if len(calls) <= len(errors) and errors[len(calls) - 1]:
        print(errors[len(calls) - 1], file=sys.stderr)
        sys.exit(1)
"""


class WorkerTests(unittest.TestCase):
    def run_worker(self, errors=(), dump_error="", schema_only=False):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            for name in ("sync.sh", "env_loader.sh"):
                shutil.copy(ROOT / name, root / name)
            (root / ".env").write_text(
                "PROD_DB_HOST=remote\nPROD_DB_PORT=3306\nPROD_DB_USER=user\n"
                "PROD_DB_PASS=password\nMYSQL_ROOT_PASSWORD=password\nBACKUP_KEEP_COUNT=1\n"
            )
            (root / "docker").write_text(DOCKER)
            (root / "docker").chmod(0o755)
            # Avoid delaying deadlock tests.
            (root / "sleep").write_text("#!/bin/sh\nexit 0\n")
            (root / "sleep").chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", MOCK_DIR=str(root),
                       LOAD_ERRORS=json.dumps(errors), DUMP_ERROR=dump_error,
                       MYSQL_CONTAINER="mysql_local", RUN_DIR=str(root / "run"),
                       RESULTS_FILE=str(root / "results"), LOG_FILE=str(root / "log"))
            proc = subprocess.run(
                ["bash", str(root / "sync.sh"), "--worker",
                 f"db\ttable\tfp\t10\t{int(schema_only)}"],
                env=env, text=True, capture_output=True, check=True,
            )
            calls_path = root / "loads.json"
            calls = json.loads(calls_path.read_text()) if calls_path.exists() else []
            return proc.stdout, (root / "results").read_text(), calls

    def test_deadlock_retries_complete_restore(self):
        output, result, calls = self.run_worker(
            ["ERROR 1213 (40001) at line 22: Deadlock found", ""]
        )
        self.assertEqual(len(calls), 2)
        self.assertIn("restore deadlock", output)
        self.assertTrue(result.startswith("OK\t"))

    def test_deadlock_retries_are_bounded(self):
        output, result, calls = self.run_worker(
            ["ERROR 1213 (40001) at line 22: Deadlock found"] * 4
        )
        self.assertEqual(len(calls), 3)
        self.assertTrue(result.startswith("FAIL_RESTORE\t"))

    def test_row_size_retry_is_scoped_to_restore_session(self):
        output, result, calls = self.run_worker(
            ["ERROR 1118 (42000) at line 25: Row size too large", ""]
        )
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--init-command=SET SESSION innodb_strict_mode=OFF", calls[0])
        self.assertIn("--init-command=SET SESSION innodb_strict_mode=OFF", calls[1])
        self.assertIn("future larger rows may still fail", output)
        self.assertTrue(result.startswith("OK\t"))

    def test_unknown_column_fails_without_retry(self):
        output, result, calls = self.run_worker(
            ["ERROR 1054 (42S22) at line 58: Unknown column 'x' in 'NEW'"]
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("invalid column or trigger", output)
        self.assertTrue(result.startswith("FAIL_RESTORE\t"))

    def test_failed_relaxed_retry_reports_the_last_error(self):
        output, result, calls = self.run_worker([
            "ERROR 1118 (42000) at line 25: Row size too large",
            "ERROR 1054 (42S22) at line 58: Unknown column 'x' in 'NEW'",
        ])
        self.assertEqual(len(calls), 2)
        self.assertIn("ERROR 1054", output)
        self.assertTrue(result.startswith("FAIL_RESTORE\t"))

    def test_dump_timeout_does_not_restore(self):
        output, result, calls = self.run_worker(
            dump_error="mysqldump: Error 3024: Query execution was interrupted"
        )
        self.assertFalse(calls)
        self.assertIn("production interrupted the dump", output)
        self.assertTrue(result.startswith("FAIL_DUMP\t"))


if __name__ == "__main__":
    unittest.main()

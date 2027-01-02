"""Regression tests for simultaneous first access to a new SQLite database."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from aplat import common as C  # noqa: E402


class FirstOpen(unittest.TestCase):
    def test_concurrent_first_open_initializes_once(self):
        start = threading.Barrier(8)
        connect = sqlite3.connect
        wal_requests = []

        class RecordingConnection(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if sql == "PRAGMA journal_mode=WAL":
                    wal_requests.append(sql)
                    # Give the other workers time to reach the cold path.
                    time.sleep(0.04)
                return super().execute(sql, *args, **kwargs)

        def open_db():
            start.wait(timeout=5)
            with C.db(path) as con:
                return con.execute("SELECT COUNT(*) FROM gateway_request").fetchone()[0]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "new.db"
            with patch.object(C.sqlite3, "connect",
                              lambda p: connect(p, factory=RecordingConnection)):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    values = list(pool.map(lambda _: open_db(), range(8)))
        self.assertEqual(values, [0] * 8)
        self.assertEqual(len(wal_requests), 1)

    def test_recreated_database_has_schema_and_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "new.db"
            for fresh in (False, True):
                with C.db(path, fresh=fresh) as con:
                    self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                    self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                    con.execute("SELECT COUNT(*) FROM gateway_request")

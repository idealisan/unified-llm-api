"""SQLite 两列配置存储测试。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from unify_llm_api.storage import ConfigStore, ensure_store


class TestStorage(unittest.TestCase):
    def test_table_has_only_two_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "providers.db"
            store = ConfigStore(path)
            store.initialize()
            # sqlite3 连接的 with 只提交事务，不会关闭连接；Windows 上必须显式关闭。
            with closing(sqlite3.connect(path)) as conn:
                columns = [row[1] for row in conn.execute("PRAGMA table_info(configs)")]
            self.assertEqual(columns, ["id", "data"])

    def test_upsert_updates_single_row(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "providers.db")
            store.initialize()
            row_id = store.upsert({"provider": "a", "active": True})
            store.upsert({"provider": "b", "active": True}, row_id)
            rows = store.all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], row_id)
            self.assertEqual(rows[0]["config"]["provider"], "b")

    def test_set_active(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "providers.db")
            store.initialize()
            first = store.upsert({"provider": "a", "active": True})
            second = store.upsert({"provider": "b", "active": False})
            store.set_active(second)
            by_id = {row["id"]: row["config"] for row in store.all()}
            self.assertFalse(by_id[first]["active"])
            self.assertTrue(by_id[second]["active"])

    def test_migrate_from_json_file(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / "config.json"
            legacy.write_text(json.dumps({
                "base_url": "https://example.com",
                "headers": {"Authorization": "Bearer x"},
            }), encoding="utf-8")
            db = Path(directory) / "providers.db"
            store = ensure_store(ConfigStore(db), legacy)
            active = store.active()
            self.assertIsNotNone(active)
            self.assertTrue(active["config"]["active"])
            self.assertEqual(active["config"]["headers"]["Authorization"], "Bearer x")

            # 再次初始化不会重复迁移
            ensure_store(ConfigStore(db), legacy)
            self.assertEqual(len(store.all()), 1)


if __name__ == "__main__":
    unittest.main()

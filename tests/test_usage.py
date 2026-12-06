"""用量统计单元测试：聚合、本地时间分桶、同库共存与异常容错。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from unify_llm_api.providers import GenericAdapter
from unify_llm_api.storage import ConfigStore
from unify_llm_api.usage import UsageCounters, UsageTracker


class TestUsageCounters(unittest.TestCase):
    def test_absorb_and_merge(self) -> None:
        counters = UsageCounters()
        counters.absorb({"prompt_tokens": 3, "completion_tokens": 5})
        self.assertEqual(counters.to_dict(), {
            "requests": 0, "prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8,
        })
        counters.absorb({"total_tokens": 9})
        self.assertEqual(counters.total_tokens, 9)
        counters.absorb({"prompt_tokens": -1, "completion_tokens": "bad", "total_tokens": None})
        self.assertEqual(counters.prompt_tokens, 3)
        counters.absorb(None)
        counters.merge(UsageCounters(requests=1, prompt_tokens=1, completion_tokens=1,
                                     total_tokens=2))
        self.assertEqual(counters.to_dict(), {
            "requests": 1, "prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 11,
        })

    def test_adapter_usage_hook_default(self) -> None:
        adapter = GenericAdapter()
        self.assertEqual(adapter.usage_from_chunk({"usage": {"prompt_tokens": 1}}),
                         {"prompt_tokens": 1})
        self.assertIsNone(adapter.usage_from_chunk({}))
        self.assertIsNone(adapter.usage_from_chunk({"usage": "bad"}))


class TestUsageTracker(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "providers.db"
        self.tracker = UsageTracker(self.db, flush_interval=3600)
        await self.tracker.start()

    async def asyncTearDown(self) -> None:
        await self.tracker.close()
        self.tmp.cleanup()

    def _record(self, prompt: int, completion: int) -> None:
        self.tracker.record("workbuddy", "m1", UsageCounters(
            prompt_tokens=prompt, completion_tokens=completion,
            total_tokens=prompt + completion,
        ))

    async def test_three_scopes_and_local_time_buckets(self) -> None:
        self._record(10, 20)
        self._record(1, 2)
        snap = self.tracker.snapshot()
        expected = {"requests": 2, "prompt_tokens": 11, "completion_tokens": 22,
                    "total_tokens": 33}
        self.assertEqual(snap["all_time"]["project"], expected)
        self.assertEqual(snap["all_time"]["providers"]["workbuddy"], expected)
        self.assertEqual(snap["all_time"]["models"]["workbuddy/m1"], expected)
        now = datetime.now().astimezone()
        self.assertEqual(snap["daily"][now.strftime("%Y-%m-%d")]["project"], expected)
        self.assertEqual(snap["monthly"][now.strftime("%Y-%m")]["project"], expected)
        self.assertTrue(snap["updated_at"])
        self.assertRegex(snap["updated_at_local"],
                         r"^\d{4}年\d{2}月\d{2}日 \d{2}:\d{2}:\d{2}$")

    async def test_same_model_from_two_providers_is_separate(self) -> None:
        self._record(3, 4)
        self.tracker.record("tencent_cnb", "m1", UsageCounters(
            prompt_tokens=5, completion_tokens=6, total_tokens=11,
        ))
        snap = self.tracker.snapshot()
        self.assertEqual(snap["all_time"]["models"]["workbuddy/m1"]["total_tokens"], 7)
        self.assertEqual(snap["all_time"]["models"]["tencent_cnb/m1"]["total_tokens"], 11)

    async def test_persist_in_same_db_as_config(self) -> None:
        store = ConfigStore(self.db)
        store.initialize()
        store.upsert({"provider": "workbuddy", "active": True})
        self._record(7, 9)
        await self.tracker.close()

        reopened = UsageTracker(self.db, flush_interval=3600)
        await reopened.start()
        self.assertEqual(reopened.snapshot()["all_time"]["project"]["total_tokens"], 16)
        self.assertEqual(len(store.all()), 1)  # 配置表不受影响
        with closing(sqlite3.connect(self.db)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("configs", tables)
        self.assertIn("usage", tables)
        await reopened.close()
        self.tracker = reopened

    async def test_record_error_is_swallowed(self) -> None:
        with self.assertLogs("unify_llm_api.usage", level="WARNING"):
            self.tracker.record("workbuddy", "m1", None)  # type: ignore[arg-type]
        self.assertEqual(self.tracker.snapshot()["all_time"]["project"]["requests"], 0)


if __name__ == "__main__":
    unittest.main()

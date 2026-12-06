"""Token 用量统计：按本地自然日、自然月与总体三个时间维度聚合。

统计只读取标准化后的 usage 字典，不感知任何具体 provider；数据写在配置
所在的同一个 SQLite 文件里，单独使用一张 usage 表，不触碰 configs 表。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("unify_llm_api.usage")

_TABLE = """CREATE TABLE IF NOT EXISTS usage (
    period TEXT NOT NULL,
    period_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (period, period_key, scope, key)
)"""


@dataclass
class UsageCounters:
    """一组用量计数；非法字段直接忽略，不抛异常。"""

    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    @staticmethod
    def _number(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def absorb(self, usage: dict | None) -> None:
        """吸收上游一块 usage；同一字段以最后一次有效值为准。"""
        if not isinstance(usage, dict):
            return
        prompt = self._number(usage.get("prompt_tokens"))
        completion = self._number(usage.get("completion_tokens"))
        total = self._number(usage.get("total_tokens"))
        if prompt is not None:
            self.prompt_tokens = prompt
        if completion is not None:
            self.completion_tokens = completion
        if total is not None:
            self.total_tokens = total
        elif prompt is not None or completion is not None:
            self.total_tokens = (prompt or 0) + (completion or 0)

    def merge(self, other: UsageCounters) -> None:
        self.requests += other.requests
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens

    def to_dict(self) -> dict:
        return {
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


class UsageTracker:
    """项目 / provider / model 三层 × 总体 / 自然日 / 自然月三个时间段。"""

    def __init__(self, db_path: str | Path | None = None, flush_interval: float = 60.0):
        self.path = Path(db_path) if db_path is not None else None
        self.flush_interval = flush_interval
        self.data: dict[tuple[str, str, str, str], UsageCounters] = {}
        self.updated_at = ""
        self.updated_at_local = ""
        self._task: asyncio.Task | None = None
        self._cell("all_time", "*", "project", "*")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _cell(self, period: str, period_key: str, scope: str, key: str) -> UsageCounters:
        slot = (period, period_key, scope, key)
        if slot not in self.data:
            self.data[slot] = UsageCounters()
        return self.data[slot]

    def record(self, provider: str, model: str, counters: UsageCounters) -> None:
        """记录一次成功请求；任何异常都被吞掉，绝不影响主流程。"""
        try:
            now = datetime.now().astimezone()  # 本地时间
            entry = UsageCounters(
                requests=1,
                prompt_tokens=counters.prompt_tokens,
                completion_tokens=counters.completion_tokens,
                total_tokens=counters.total_tokens,
            )
            periods = (("all_time", "*"),
                       ("daily", now.strftime("%Y-%m-%d")),
                       ("monthly", now.strftime("%Y-%m")))
            # 模型维度带 provider 前缀，区分不同上游提供的同名模型。
            scopes = (("project", "*"), ("provider", provider),
                      ("model", f"{provider}/{model}"))
            for period, period_key in periods:
                for scope, key in scopes:
                    self._cell(period, period_key, scope, key).merge(entry)
            self.updated_at = now.isoformat(timespec="seconds")
            self.updated_at_local = now.strftime("%Y年%m月%d日 %H:%M:%S")
        except Exception:
            logger.warning("记录 token 用量失败", exc_info=True)

    def snapshot(self) -> dict:
        """返回给管理 API 的快照，日期与月份按时间升序排列。"""
        sections: dict[str, dict] = {
            "all_time": {"project": UsageCounters().to_dict(), "providers": {}, "models": {}}
        }
        daily: dict[str, dict] = {}
        monthly: dict[str, dict] = {}
        for (period, period_key, scope, key), value in sorted(self.data.items()):
            if period == "all_time":
                section = sections["all_time"]
            elif period == "daily":
                section = daily.setdefault(period_key, {
                    "project": UsageCounters().to_dict(), "providers": {}, "models": {}
                })
            elif period == "monthly":
                section = monthly.setdefault(period_key, {
                    "project": UsageCounters().to_dict(), "providers": {}, "models": {}
                })
            else:
                continue
            if scope == "project":
                section["project"] = value.to_dict()
            elif scope in ("provider", "model"):
                section[scope + "s"][key] = value.to_dict()
        return {
            "all_time": sections["all_time"],
            "daily": dict(sorted(daily.items())),
            "monthly": dict(sorted(monthly.items())),
            "updated_at": self.updated_at,
            "updated_at_local": self.updated_at_local,
        }

    async def start(self) -> None:
        if self.path is None:
            return
        try:
            await asyncio.to_thread(self._load)
        except Exception:
            logger.warning("读取 token 用量统计失败", exc_info=True)
        self._task = asyncio.create_task(self._flush_loop())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self.path is not None:
            try:
                await self._flush()
            except Exception:
                logger.warning("保存 token 用量统计失败", exc_info=True)

    def _load(self) -> None:
        with self._connect() as conn:
            conn.execute(_TABLE)
            rows = conn.execute(
                "SELECT period, period_key, scope, key, requests, prompt_tokens, "
                "completion_tokens, total_tokens FROM usage"
            ).fetchall()
        for period, period_key, scope, key, requests, prompt, completion, total in rows:
            cell = self._cell(period, period_key, scope, key)
            cell.requests = requests
            cell.prompt_tokens = prompt
            cell.completion_tokens = completion
            cell.total_tokens = total

    async def _flush(self) -> None:
        # 在事件循环里取出一份不可变快照（数据量极小），SQLite I/O 交给线程池，
        # 不阻塞请求；快照也避免写库线程与请求线程同时改字典。
        rows = [
            (period, period_key, scope, key, value.requests, value.prompt_tokens,
             value.completion_tokens, value.total_tokens)
            for (period, period_key, scope, key), value in sorted(self.data.items())
        ]
        await asyncio.to_thread(self._write_rows, rows)

    def _write_rows(self, rows: list[tuple]) -> None:
        with self._connect() as conn:
            conn.execute(_TABLE)
            conn.executemany(
                "INSERT INTO usage (period, period_key, scope, key, requests, "
                "prompt_tokens, completion_tokens, total_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(period, period_key, scope, key) DO UPDATE SET "
                "requests=excluded.requests, prompt_tokens=excluded.prompt_tokens, "
                "completion_tokens=excluded.completion_tokens, "
                "total_tokens=excluded.total_tokens",
                rows,
            )

    async def _flush_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.flush_interval)
                try:
                    await self._flush()
                except Exception:
                    logger.warning("保存 token 用量统计失败", exc_info=True)
        except asyncio.CancelledError:
            return

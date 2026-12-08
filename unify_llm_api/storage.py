"""SQLite 配置存储。

刻意保持极简：表只有两列 —— 自增序号 id 与 JSON 字符串 data。
一行就是一个 provider 的完整配置，更新某个 provider 只 UPDATE 对应那一行，
不需要每次全量读写整个配置文件。数据结构由配置本身决定，SQLite 不参与建模。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import GatewayError, require

DEFAULT_DB_PATH = "providers_configuration.db"


class ConfigStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or DEFAULT_DB_PATH)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS configs "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL)"
            )

    def all(self) -> list[dict]:
        """返回所有行：{"id": int, "config": dict}。"""
        with self._connect() as conn:
            rows = conn.execute("SELECT id, data FROM configs ORDER BY id").fetchall()
        result = []
        for row in rows:
            try:
                data = json.loads(row["data"])
            except ValueError:
                continue
            if isinstance(data, dict):
                result.append({"id": row["id"], "config": data})
        return result

    def active(self) -> dict | None:
        rows = self.all()
        for row in rows:
            if row["config"].get("active"):
                return row
        return rows[0] if rows else None

    def upsert(self, data: dict, row_id: int | None = None) -> int:
        """插入新行或只更新指定行，返回该行 id。"""
        payload = json.dumps(data, ensure_ascii=False)
        with self._connect() as conn:
            if row_id is None:
                cursor = conn.execute("INSERT INTO configs (data) VALUES (?)", (payload,))
                return int(cursor.lastrowid)
            cursor = conn.execute(
                "UPDATE configs SET data=? WHERE id=?", (payload, row_id)
            )
            require(cursor.rowcount == 1, "配置行不存在", 404, "config_not_found")
            return row_id

    def restore(self, row_id: int, data: dict) -> None:
        """按原 id 恢复一行，供配置热切换失败时回滚。"""
        payload = json.dumps(data, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO configs (id, data) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (row_id, payload),
            )

    def set_active(self, row_id: int) -> None:
        for row in self.all():
            data = dict(row["config"])
            desired = row["id"] == row_id
            if bool(data.get("active")) == desired:
                continue  # 只写状态真正发生变化的行
            data["active"] = desired
            self.upsert(data, row["id"])

    def delete(self, row_id: int) -> None:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM configs WHERE id=?", (row_id,))
            require(cursor.rowcount == 1, "配置行不存在", 404, "config_not_found")

    def get_model_configs(self, row_id: int) -> dict:
        """返回指定配置行里已显式配置的模型覆盖：{model_id: {vision, tools, ...}}。"""
        row = next((item for item in self.all() if item["id"] == row_id), None)
        if row is None:
            return {}
        models = row["config"].get("models")
        return models if isinstance(models, dict) else {}

    def set_model_config(self, row_id: int, model_id: str, overrides: dict) -> None:
        """设置或更新指定模型的能力覆盖；模型 ID 在同一配置行内不可重复。"""
        require(isinstance(overrides, dict), "模型覆盖必须是 JSON 对象", 400, "invalid_config")
        row = next((item for item in self.all() if item["id"] == row_id), None)
        require(row is not None, "配置行不存在", 404, "config_not_found")
        data = dict(row["config"])
        models = dict(data.get("models") or {})
        models[model_id] = overrides
        data["models"] = models
        self.upsert(data, row_id)

    def remove_model_config(self, row_id: int, model_id: str) -> None:
        """删除指定模型的能力覆盖；模型不存在时不报错。"""
        row = next((item for item in self.all() if item["id"] == row_id), None)
        require(row is not None, "配置行不存在", 404, "config_not_found")
        data = dict(row["config"])
        models = dict(data.get("models") or {})
        if model_id in models:
            del models[model_id]
            data["models"] = models
            self.upsert(data, row_id)

    def migrate_from_file(self, path: str | Path) -> bool:
        """库为空时把旧 config.json 导入为第一条激活配置。"""
        source = Path(path)
        if not source.exists():
            return False
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GatewayError(500, f"无法读取旧配置 {source}: {exc}", "invalid_config") from exc
        require(isinstance(data, dict), "旧配置根节点必须是 JSON 对象", 500, "invalid_config")
        data = dict(data)
        data["active"] = True
        self.upsert(data)
        return True


def ensure_store(store: ConfigStore, legacy_path: str | Path | None = None) -> ConfigStore:
    """建表，并在首次运行时从旧配置文件迁移。"""
    store.initialize()
    if store.all():
        return store
    if legacy_path:
        store.migrate_from_file(legacy_path)
    return store

"""运行日志配置测试：文件日志与 5 MB 轮转。"""

from __future__ import annotations

import logging
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from unify_llm_api import __main__ as entry


class TestLogging(unittest.TestCase):
    def test_rotation_settings(self) -> None:
        self.assertEqual(entry.LOG_MAX_BYTES, 5 * 1024 * 1024)
        self.assertEqual(entry.LOG_PATH.name, "gateway.log")

    def test_setup_logging_writes_to_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway.log"
            root = logging.getLogger()
            before = list(root.handlers)
            try:
                with patch.object(entry, "LOG_PATH", path):
                    entry._setup_logging()
                logging.getLogger("unify_llm_api.test").info("日志写入测试")
                for handler in root.handlers:
                    handler.flush()
                text = path.read_text(encoding="utf-8")
                self.assertIn("日志写入测试", text)
                self.assertTrue(any(isinstance(h, RotatingFileHandler) for h in root.handlers))
            finally:
                for handler in list(logging.getLogger().handlers):
                    if handler not in before:
                        logging.getLogger().removeHandler(handler)
                        handler.close()


if __name__ == "__main__":
    unittest.main()

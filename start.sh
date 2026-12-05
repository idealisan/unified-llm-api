#!/usr/bin/env bash
# 在 macOS / Linux 上一键启动 unify-llm-api。
# 用法：./start.sh [--mimic vllm|ollama|lmstudio] [--host 127.0.0.1] [--port 8000]
# --mimic 会按服务自动选默认端口（vLLM 8000 / Ollama 11434 / LM Studio 1234）。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$ROOT_DIR/.venv"
PYTHON_BIN="${PYTHON:-python3}"

cd "$ROOT_DIR"

if [ ! -d "$VENV_DIR" ]; then
  echo "==> 创建虚拟环境: $VENV_DIR"
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

PY="$VENV_DIR/bin/python"
if [ ! -x "$PY" ]; then
  echo "错误: 未找到 $PY，请检查虚拟环境或损坏后删除 .venv 重试" >&2
  exit 1
fi

if ! "$PY" -c "import aiohttp" >/dev/null 2>&1; then
  echo "==> 安装依赖"
  "$PY" -m pip install --upgrade pip
  "$PY" -m pip install -r "$ROOT_DIR/requirements.txt"
fi

echo "==> 启动网关（管理界面: http://127.0.0.1:8000/ui/）"
exec "$PY" -m unify_llm_api \
  --db "$ROOT_DIR/providers_configuration.db" \
  --config "$ROOT_DIR/config.json" \
  "$@"

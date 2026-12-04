"""Web 管理界面：在浏览器里编辑配置，无需手写 config.json。"""

from __future__ import annotations

import json

from aiohttp import web

from .catalog import to_openai_models
from .config import MASK, Config, config_from_data, save_config
from .errors import GatewayError, require
from .providers import PROVIDERS
from .upstream import Upstream

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>unify-llm-api 管理</title>
<style>
  :root { color-scheme: light dark; --bg:#f7f8fa; --card:#fff; --fg:#1f2329; --mut:#6b7280; --line:#e5e7eb; --ok:#16a34a; --err:#dc2626; }
  @media (prefers-color-scheme: dark) { :root { --bg:#14161a; --card:#1f2329; --fg:#e5e7eb; --mut:#9ca3af; --line:#374151; } }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--fg); font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
  .wrap { max-width:900px; margin:32px auto; padding:0 16px; }
  h1 { font-size:22px; margin:0 0 4px; }
  .sub { color:var(--mut); margin-bottom:20px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:20px; margin-bottom:16px; }
  .grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
  label { display:block; font-weight:600; margin-bottom:5px; }
  input[type=text], input[type=number], select { width:100%; padding:8px 10px; border:1px solid var(--line); border-radius:6px; background:transparent; color:var(--fg); }
  .hint { color:var(--mut); font-size:12px; margin-top:4px; }
  table { width:100%; border-collapse:collapse; }
  th,td { text-align:left; padding:5px 4px; }
  th { color:var(--mut); font-size:12px; }
  .btn { padding:9px 16px; border:1px solid var(--line); border-radius:6px; background:var(--card); color:var(--fg); cursor:pointer; font-weight:600; }
  .btn:hover { border-color:var(--mut); }
  .btn.primary { background:#2563eb; color:#fff; border-color:#2563eb; }
  .actions { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  #msg { min-height:22px; font-weight:600; }
  #msg.ok { color:var(--ok); } #msg.err { color:var(--err); }
  pre { background:var(--bg); border:1px solid var(--line); border-radius:6px; padding:12px; overflow:auto; max-height:260px; white-space:pre-wrap; word-break:break-all; }
  .del { color:var(--err); cursor:pointer; border:0; background:none; font-size:18px; line-height:1; }
</style>
</head>
<body>
<div class="wrap">
  <h1>unify-llm-api 管理</h1>
  <div class="sub">在这里填写上游地址、请求头和代理，保存后立即生效。仅监听本机，请勿暴露到公网。</div>

  <div class="card">
    <div class="grid">
      <div>
        <label for="provider">提供商预设</label>
        <select id="provider"></select>
        <div class="hint">选择预设会自动带出默认地址与路径，仍可手动修改。留空为通用模式。</div>
      </div>
      <div>
        <label for="proxy">HTTP 代理</label>
        <input id="proxy" type="text" placeholder="http://127.0.0.1:3030，留空则不使用">
        <div class="hint">留空且开启下方开关时，读取 HTTP_PROXY 等环境变量。</div>
      </div>
      <div>
        <label for="base_url">上游 base_url</label>
        <input id="base_url" type="text" placeholder="https://api.example.com">
      </div>
      <div>
        <label for="timeout">超时（秒）</label>
        <input id="timeout" type="number" min="1" step="1">
      </div>
      <div>
        <label for="chat_path">对话接口路径</label>
        <input id="chat_path" type="text">
      </div>
      <div>
        <label for="models_path">模型列表接口路径</label>
        <input id="models_path" type="text">
      </div>
      <div>
        <label for="host">监听地址</label>
        <input id="host" type="text">
        <div class="hint">修改 host/port 需重启网关。</div>
      </div>
      <div>
        <label for="port">监听端口</label>
        <input id="port" type="number" min="1" max="65535">
      </div>
    </div>
    <div style="margin-top:12px">
      <label><input id="trust_env_proxy" type="checkbox"> 从环境变量读取代理（HTTP_PROXY / HTTPS_PROXY / NO_PROXY）</label>
    </div>
  </div>

  <div class="card">
    <label>自定义请求头（鉴权、IDE 头等）</label>
    <table>
      <thead><tr><th style="width:32%">名称</th><th>值</th><th style="width:36px"></th></tr></thead>
      <tbody id="headers-body"></tbody>
    </table>
    <button class="btn" onclick="addHeaderRow()">+ 添加一行</button>
    <div class="hint">保存后敏感字段显示为 ********；不修改就会保留原值。</div>
  </div>

  <div class="card">
    <div class="actions">
      <button class="btn primary" onclick="save()">保存并生效</button>
      <button class="btn" onclick="testConn()">测试上游连接</button>
      <button class="btn" onclick="load()">重新载入</button>
      <button class="btn" onclick="loadModels()">查看当前模型</button>
      <span id="msg"></span>
    </div>
  </div>

  <div class="card">
    <label>当前模型列表（来自 /v1/models）</label>
    <pre id="models">尚未查询</pre>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
let presets = {};

function msg(text, kind) {
  const el = $('msg'); el.textContent = text; el.className = kind || '';
}
function addHeaderRow(name='', value='') {
  const tr = document.createElement('tr');
  const tdName = document.createElement('td');
  const tdValue = document.createElement('td');
  const tdDel = document.createElement('td');
  const n = document.createElement('input'); n.type='text'; n.className='h-name'; n.value=name;
  const v = document.createElement('input'); v.type='text'; v.className='h-value'; v.value=value;
  const d = document.createElement('button'); d.className='del'; d.textContent='×'; d.onclick=()=>tr.remove();
  tdName.appendChild(n); tdValue.appendChild(v); tdDel.appendChild(d);
  tr.append(tdName, tdValue, tdDel); $('headers-body').appendChild(tr);
}
function renderHeaders(headers) {
  $('headers-body').innerHTML = '';
  Object.entries(headers).forEach(([k,v]) => addHeaderRow(k, v));
}
function collect() {
  const headers = {};
  document.querySelectorAll('#headers-body tr').forEach(tr => {
    const k = tr.querySelector('.h-name').value.trim();
    if (k) headers[k] = tr.querySelector('.h-value').value;
  });
  return {
    provider: $('provider').value || null,
    base_url: $('base_url').value.trim(),
    headers: headers,
    chat_path: $('chat_path').value.trim(),
    models_path: $('models_path').value.trim(),
    timeout: Number($('timeout').value),
    proxy: $('proxy').value.trim() || null,
    trust_env_proxy: $('trust_env_proxy').checked,
    host: $('host').value.trim(),
    port: Number($('port').value)
  };
}
async function load() {
  try {
    const d = await (await fetch('/api/config')).json();
    presets = d.providers || {};
    const sel = $('provider');
    sel.innerHTML = '<option value="">custom（通用）</option>' +
      Object.keys(presets).map(p => '<option value="'+p+'">'+p+'</option>').join('');
    sel.value = d.provider || '';
    $('base_url').value = d.base_url || '';
    $('chat_path').value = d.chat_path || '';
    $('models_path').value = d.models_path || '';
    $('timeout').value = d.timeout || 120;
    $('proxy').value = d.proxy || '';
    $('trust_env_proxy').checked = !!d.trust_env_proxy;
    $('host').value = d.host || '127.0.0.1';
    $('port').value = d.port || 8000;
    renderHeaders(d.headers || {});
    msg('配置文件: ' + d.config_path, '');
  } catch (e) { msg('读取配置失败: ' + e, 'err'); }
}
async function save() {
  try {
    const r = await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(collect())});
    const d = await r.json();
    if (d.ok) {
      msg('已保存并生效' + (d.restart_required ? '；host/port 变更需重启网关' : ''), 'ok');
      await load();
    } else msg('保存失败: ' + (d.error && d.error.message || '未知错误'), 'err');
  } catch (e) { msg('保存失败: ' + e, 'err'); }
}
async function testConn() {
  msg('正在测试上游连接...', '');
  try {
    const r = await fetch('/api/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(collect())});
    const d = await r.json();
    msg(d.ok ? ('连接成功，发现 ' + d.models + ' 个模型') : ('连接失败: ' + d.error), d.ok ? 'ok' : 'err');
  } catch (e) { msg('测试失败: ' + e, 'err'); }
}
async function loadModels() {
  try {
    const r = await fetch('/v1/models');
    const d = await r.json();
    $('models').textContent = d.data
      ? d.data.map(m => m.id + '  max_model_len=' + m.max_model_len).join('\n')
      : JSON.stringify(d, null, 2);
  } catch (e) { $('models').textContent = '查询失败: ' + e; }
}
load();
</script>
</body>
</html>"""


def _json(value: dict, status: int = 200) -> web.Response:
    return web.json_response(
        value, status=status,
        headers={"Cache-Control": "no-store"},
        dumps=lambda v: json.dumps(v, ensure_ascii=False),
    )


def _restore_masks(body: dict, current: Config) -> dict:
    """界面提交的 ******** 表示保留原值。"""
    result = dict(body)
    headers = dict(result.get("headers") or {})
    for key, value in headers.items():
        if value == MASK:
            headers[key] = current.headers.get(key, "")
    result["headers"] = headers
    return result


def register_admin(app: web.Application, gateway) -> None:
    async def ui(_req: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html", charset="utf-8")

    async def get_config(_req: web.Request) -> web.Response:
        data = gateway.config.to_dict(mask_secrets=True)
        data["providers"] = {
            name: {
                "base_url": preset.get("base_url"),
                "chat_path": preset.get("chat_path"),
                "models_path": preset.get("models_path"),
            }
            for name, preset in PROVIDERS.items()
        }
        data["config_path"] = str(gateway.config_path or "config.json")
        return _json(data)

    async def post_config(req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc
        require(isinstance(body, dict), "请求体必须是 JSON 对象")
        config = config_from_data(_restore_masks(body, gateway.config), apply_env=False)
        old = gateway.config
        if gateway.config_path is not None:
            save_config(gateway.config_path, config.to_dict())
        await gateway.reload(config)
        return _json({
            "ok": True,
            "config": config.to_dict(mask_secrets=True),
            "restart_required": (config.host, config.port) != (old.host, old.port),
        })

    async def test_config(req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except (ValueError, UnicodeError):
            body = {}
        if isinstance(body, dict) and body:
            config = config_from_data(_restore_masks(body, gateway.config), apply_env=False)
        else:
            config = gateway.config
        upstream = Upstream(config)
        await upstream.start()
        try:
            product = await upstream.get_json(config.models_path)
            ids = [m["id"] for m in to_openai_models(product)["data"]]
            return _json({"ok": True, "models": len(ids), "ids": ids})
        except Exception as exc:
            return _json({"ok": False, "error": str(exc)})
        finally:
            await upstream.close()

    app.router.add_get("/ui", ui)
    app.router.add_get("/ui/", ui)
    app.router.add_get("/api/config", get_config)
    app.router.add_post("/api/config", post_config)
    app.router.add_post("/api/test", test_config)

"""Web 管理界面：在浏览器里编辑配置，无需手写 config.json。"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

from aiohttp import web

from .config import MASK, Config, config_from_data
from .errors import GatewayError, require
from .profiles import list_profiles
from .providers import PROVIDERS, get_adapter
from .upstream import Upstream

logger = logging.getLogger("unify_llm_api.admin")

FAVICON_PATH = Path(__file__).with_name("favicon.svg")


def _mimic_status(gateway) -> dict:
    """返回运行时真实模仿监听地址；未启动独立监听器时回退到配置值。"""
    host = (gateway.runtime_mimic_host if gateway.runtime_mimic_host is not None
            else gateway.config.host)
    port = (gateway.runtime_mimic_port if gateway.runtime_mimic_port is not None
            else gateway.config.port)
    return {
        "host": host,
        "port": port,
        "listening": gateway.mimic_listening,
        "error": gateway.mimic_error,
    }


def _restart_required(gateway, config: Config, old: Config) -> bool:
    """只有管理端监听地址/端口变化需要重启；模仿端口由运行时切换。"""
    runtime = getattr(gateway, "runtime", None)
    if runtime is not None:
        return (config.host, config.admin_port) != (runtime.admin_host,
                                                    runtime.admin_port)
    return (config.host, config.port, config.admin_port) != (
        old.host, old.port, old.admin_port)


def _snapshot_rows(gateway) -> list[tuple[int, dict]]:
    if gateway.store is None:
        return []
    return [(row["id"], copy.deepcopy(row["config"])) for row in gateway.store.all()]


def _restore_rows(gateway, snapshot: list[tuple[int, dict]]) -> None:
    if gateway.store is None:
        return
    snapshot_ids = {row_id for row_id, _data in snapshot}
    for row in gateway.store.all():
        if row["id"] not in snapshot_ids:
            gateway.store.delete(row["id"])
    for row_id, data in snapshot:
        gateway.store.restore(row_id, data)


async def _apply_config_change_locked(gateway, config: Config, persist) -> None:
    """调用方已持有 config_lock；执行预绑定、持久化、热重载与提交/回滚。"""
    old_config = gateway.config
    old_active_id = gateway.active_id
    snapshot = _snapshot_rows(gateway)
    runtime = getattr(gateway, "runtime", None)
    txn = None
    mutation_started = False
    try:
        if runtime is not None:
            txn = await runtime.prepare(config)
        mutation_started = True
        persist()
        await gateway.reload(config)
        if txn is not None:
            await txn.commit()
    except Exception as exc:
        if txn is not None:
            await txn.rollback()
        if mutation_started:
            try:
                _restore_rows(gateway, snapshot)
            except Exception:
                logger.exception("回滚配置数据库失败")
        gateway.active_id = old_active_id
        if gateway.config is not old_config:
            try:
                await gateway.reload(old_config)
            except Exception:
                logger.exception("恢复旧上游配置失败")
        if isinstance(exc, GatewayError):
            raise
        raise GatewayError(500, f"应用配置失败: {exc}",
                           "config_apply_failed") from exc


async def _apply_config_change(gateway, config: Config, persist) -> None:
    """串行化配置变更，避免并发保存/删除与回滚互相覆盖。"""
    async with gateway.config_lock:
        await _apply_config_change_locked(gateway, config, persist)

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>unify-llm-api 管理</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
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
  .switch { display:flex; align-items:center; gap:8px; margin:8px 0 0; font-weight:600; cursor:pointer; }
  .switch input { position:absolute; opacity:0; width:0; height:0; }
  .switch .track { flex:none; width:38px; height:22px; border-radius:22px; background:var(--line); position:relative; transition:background .2s; }
  .switch .track::after { content:""; position:absolute; top:3px; left:3px; width:16px; height:16px; border-radius:50%; background:var(--card); transition:transform .2s; }
  .switch input:checked + .track { background:#2563eb; }
  .switch input:checked + .track::after { transform:translateX(16px); }
  .switch input:focus-visible + .track { outline:2px solid #2563eb; outline-offset:2px; }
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
  .tab-bar { display:flex; gap:6px; border-bottom:1px solid var(--line); margin-bottom:16px; }
  .tab { padding:8px 14px; border:0; border-bottom:2px solid transparent; background:none; color:var(--mut); font-weight:600; cursor:pointer; }
  .tab.active { color:var(--fg); border-bottom-color:#2563eb; }
  .tab-panel[hidden] { display:none; }
  .model-table { margin-top:10px; }
  .model-table th { text-transform:uppercase; letter-spacing:.04em; }
  .model-table td { padding:8px 6px; border-top:1px solid var(--line); vertical-align:middle; }
  .model-table tr:hover td { background:rgba(127,127,127,.08); }
  .model-id { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-weight:600; }
  .model-num { font-variant-numeric:tabular-nums; }
  .badge { display:inline-block; padding:2px 9px; border-radius:999px; background:rgba(37,99,235,.12); color:#2563eb; font-size:12px; }
  .sortable { cursor:pointer; user-select:none; }
  .sortable::after { content:" ⇅"; color:var(--mut); font-weight:400; }
  .sortable.sort-asc::after { content:" ↑"; color:#2563eb; }
  .sortable.sort-desc::after { content:" ↓"; color:#2563eb; }
  .tip-value { cursor:help; text-decoration:underline dotted var(--mut); text-underline-offset:3px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>unify-llm-api 管理</h1>
  <div class="sub">在这里管理上游配置。仅监听本机，请勿暴露到公网。</div>

  <div class="tab-bar">
    <button class="tab active" id="tab-list-btn" onclick="showTab('list')">配置列表</button>
    <button class="tab" id="tab-form-btn" onclick="showTab('form')">新增 / 编辑配置</button>
    <button class="tab" id="tab-usage-btn" onclick="showTab('usage')">用量统计</button>
  </div>

  <div id="panel-list" class="tab-panel">
    <div class="card">
      <div class="actions">
        <button class="btn primary" onclick="beginAdd()">+ 新增配置</button>
      </div>
      <div class="hint" style="margin-top:10px">每条配置独立存为数据库里的一行 JSON；点每行的「编辑」可在表单中修改任意一条。</div>
    </div>

    <div class="card">
      <label>模仿接口状态</label>
      <div id="mimic-status" class="hint">载入中…</div>
    </div>

    <div class="card">
      <label>已保存的配置（SQLite 列表）</label>
      <div id="saved-list" class="hint">载入中…</div>
    </div>

    <div class="card">
      <div class="actions">
        <button class="btn" onclick="testConn()">测试上游连接</button>
        <button class="btn" onclick="loadModels()">查看当前模型</button>
        <span id="msg"></span>
      </div>
      <div class="hint">以上两项针对当前激活的配置。</div>
    </div>

    <div class="card">
      <div class="actions" style="justify-content:space-between">
        <label style="margin:0">当前模型列表（来自 /v1/models）</label>
        <span id="models-count" class="hint">尚未查询</span>
      </div>
      <div id="models" class="hint" style="margin-top:10px">尚未查询</div>
      <table id="models-table" class="model-table" hidden>
        <thead><tr>
          <th style="width:180px">模型 ID</th>
          <th class="sortable" data-sort="name" onclick="sortModels('name')">名称</th>
          <th style="width:110px">最大上下文</th>
          <th style="width:120px">Owner</th>
          <th id="models-price-th" class="sortable" data-sort="price" style="width:160px" hidden onclick="sortModels('price')">价格 / 费率</th>
        </tr></thead>
        <tbody id="models-body"></tbody>
      </table>
    </div>
  </div>

  <div id="panel-form" class="tab-panel" hidden>
    <div class="card">
      <h2 id="form-title" style="margin:0 0 14px;font-size:18px">新增配置</h2>
      <div class="grid">
        <div>
          <label for="name">配置名称（可选）</label>
          <input id="name" type="text" placeholder="如 workbuddy-主号，留空则用默认名称">
          <div class="hint">同一 provider 保存多行时用于区分；也是用量统计里显示的 provider 名称。</div>
        </div>
        <div>
          <label for="provider">提供商预设</label>
          <select id="provider" onchange="updateProviderFields(); updateWbCard()"></select>
          <div class="hint">选择预设会自动带出默认地址与路径，仍可手动修改。留空为通用模式。</div>
        </div>
        <div>
          <label for="mimic">模仿的服务</label>
          <select id="mimic" onchange="onMimicChange(true)"></select>
          <div class="hint" id="mimic-hint">决定默认端口与模型卡 owner；Ollama / LM Studio 原生端点始终可用。</div>
        </div>
        <div>
          <label for="proxy">HTTP 代理</label>
          <input id="proxy" type="text" placeholder="http://127.0.0.1:3030，留空则不使用">
          <div class="hint">此处填写的值优先于 UNIFY_PROXY 环境变量；留空时才回退到环境变量。</div>
          <label class="switch" for="trust_env_proxy">
            <input id="trust_env_proxy" type="checkbox">
            <span class="track" aria-hidden="true"></span>
            <span>从环境变量读取代理（HTTP_PROXY / HTTPS_PROXY / NO_PROXY）</span>
          </label>
        </div>
        <div id="field-base-url">
          <label for="base_url">上游 base_url</label>
          <input id="base_url" type="text" placeholder="https://api.example.com">
        </div>
        <div>
          <label for="timeout">超时（秒）</label>
          <input id="timeout" type="number" min="1" step="1">
        </div>
        <div>
          <label for="max_context_tokens">最大上下文 Token</label>
          <input id="max_context_tokens" type="number" min="1" step="1" placeholder="留空不限制">
          <div class="hint">限制后模型卡的 max_model_len / max_input_tokens 不超过该值，可缩小窗口、节省费用。</div>
        </div>
        <div id="field-chat-path">
          <label for="chat_path">对话接口路径</label>
          <input id="chat_path" type="text">
        </div>
        <div id="field-models-path">
          <label for="models_path">模型列表接口路径</label>
          <input id="models_path" type="text">
        </div>
        <div>
          <label for="host">监听地址</label>
          <input id="host" type="text">
          <div class="hint">模仿端口保存后自动切换；修改 host 或管理端口需重启网关。</div>
        </div>
        <div>
          <label for="port">监听端口</label>
          <input id="port" type="number" min="1" max="65535">
        </div>
      </div>
    </div>

    <div class="card" id="headers-card">
      <label>自定义请求头（鉴权、IDE 头等）</label>
      <table>
        <thead><tr><th style="width:32%">名称</th><th>值</th><th style="width:36px"></th></tr></thead>
        <tbody id="headers-body"></tbody>
      </table>
      <button class="btn" onclick="addHeaderRow()">+ 添加一行</button>
      <div class="hint">保存后除 Authorization 外的敏感字段显示为 ********；不修改就会保留原值。</div>
    </div>

    <div class="card" id="wb-card" hidden>
      <label>WorkBuddy 官方账号授权</label>
      <div id="wb-accounts" class="hint">载入中…</div>
      <div class="actions" style="margin-top:10px">
        <button class="btn" onclick="wbStart('cn')">授权国区账号 (cn)</button>
        <button class="btn" onclick="wbStart('intl')">授权国际账号 (gl)</button>
        <button class="btn" onclick="wbRefreshAccounts()">刷新账号列表</button>
      </div>
      <div class="hint">令牌与账号资料保存在当前配置行的 SQLite JSON 中，不写任何文件。对话请求会自动使用已授权账号。</div>
    </div>

    <div class="card">
      <div class="actions">
        <button class="btn primary" id="save-btn" onclick="save()">保存并生效</button>
        <button class="btn" onclick="reloadForm()">重新载入</button>
        <button class="btn" onclick="showTab('list')">返回列表</button>
        <span id="form-msg"></span>
      </div>
    </div>
  </div>

  <div id="panel-usage" class="tab-panel" hidden>
    <div class="card">
      <div class="actions">
        <button class="btn" onclick="loadUsage()">刷新统计</button>
        <span id="usage-msg" class="hint"></span>
      </div>
      <div class="hint" style="margin-top:10px">按请求完成时的本地时间归档；只统计完整成功的请求，失败或中途断开的请求不计入。数据保存在配置使用的同一数据库。</div>
    </div>
    <div class="card">
      <div class="tab-bar">
        <button class="tab active" id="usage-all_time-btn" onclick="showUsage('all_time')">总体</button>
        <button class="tab" id="usage-daily-btn" onclick="showUsage('daily')">按自然日</button>
        <button class="tab" id="usage-monthly-btn" onclick="showUsage('monthly')">按自然月</button>
      </div>
      <table id="usage-table" class="model-table">
        <thead><tr>
          <th>时间段 / 维度</th>
          <th style="width:110px">请求数</th>
          <th style="width:130px">输入 Token</th>
          <th style="width:130px">输出 Token</th>
          <th style="width:130px">总 Token</th>
        </tr></thead>
        <tbody id="usage-body"><tr><td colspan="5" class="hint">尚未查询</td></tr></tbody>
      </table>
      <div id="usage-updated" class="hint" style="margin-top:10px"></div>
    </div>
  </div>

  <dialog id="wb-dialog">
    <h3>WorkBuddy 官方授权</h3>
    <p id="wb-status">请在官方页面完成授权。</p>
    <p><a id="wb-link" href="#" target="_blank" rel="noopener">打开官方授权页面</a></p>
    <button class="btn" onclick="wbCancel()">取消</button>
  </dialog>
</div>

<script>
const $ = id => document.getElementById(id);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let presets = {};
let mimics = {};
let wbLogin = null;
let formMode = 'add';      // add | edit
let editId = null;
let activeId = null;
let activeConfig = null;
let usageData = null;
let usageView = 'all_time';

function onMimicChange(updatePort) {
  const p = mimics[$('mimic').value];
  if (!p) return;
  $('mimic-hint').textContent = (p.description || '') + ' · 默认端口 ' + p.default_port + ' · owner=' + p.model_owner;
  if (updatePort) $('port').value = p.default_port;
}

function msg(text, kind) {
  ['msg', 'form-msg'].forEach(id => {
    const el = $(id);
    if (el) { el.textContent = text; el.className = kind || ''; }
  });
}
function showTab(name) {
  $('panel-list').hidden = name !== 'list';
  $('panel-form').hidden = name !== 'form';
  $('panel-usage').hidden = name !== 'usage';
  ['list', 'form', 'usage'].forEach(n => $('tab-' + n + '-btn').classList.toggle('active', name === n));
  if (name === 'usage') loadUsage();
}
function updateProviderFields() {
  // WorkBuddy 的 URL / 路径 / 请求头由预设固定，不暴露给用户填写。
  const isWb = $('provider').value === 'workbuddy';
  ['field-base-url', 'field-chat-path', 'field-models-path', 'headers-card']
    .forEach(id => { $(id).hidden = isWb; });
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
function renderWbAccounts(accounts) {
  const el = $('wb-accounts');
  el.innerHTML = '';
  if (!accounts || !accounts.length) { el.textContent = '暂无已授权账号'; return; }
  accounts.forEach(a => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid var(--line);';
    const name = document.createElement('span');
    name.style.flex = '1';
    const p = a.profile || {};
    name.textContent = (a.region === 'cn' ? '国区' : '国际') + ' · ' + (p.nickname || p.uid || a.id);
    row.appendChild(name);
    const del = document.createElement('button'); del.className = 'btn'; del.textContent = '移除';
    del.onclick = () => wbRemove(a.id); row.appendChild(del);
    el.appendChild(row);
  });
}
async function wbRefreshAccounts() {
  try {
    const d = await (await fetch('/api/workbuddy/accounts' + wbQuery())).json();
    renderWbAccounts(d.accounts || []);
  } catch (e) { $('wb-accounts').textContent = '读取失败: ' + e; }
}
async function wbStart(region) {
  try {
    const query = wbQuery();
    const r = await fetch('/api/workbuddy/login' + query, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({region})});
    const d = await r.json();
    if (!d.ok) { msg('发起授权失败: ' + (d.error && d.error.message || ''), 'err'); return; }
    wbLogin = d.login_id;
    $('wb-link').href = d.auth_url;
    $('wb-status').textContent = '请在官方页面完成网页授权，完成后此窗口会自动关闭。';
    $('wb-dialog').showModal();
    wbPoll(d.interval_ms || 1000, query);
  } catch (e) { msg('发起授权失败: ' + e, 'err'); }
}
async function wbPoll(interval, query) {
  if (!wbLogin) return;
  await sleep(interval);
  const id = wbLogin;
  try {
    const d = await (await fetch('/api/workbuddy/login/' + id + query)).json();
    if (!wbLogin || wbLogin !== id) return;
    if (d.status === 'complete') {
      wbLogin = null; $('wb-dialog').close(); msg('授权成功，账号已保存到配置行', 'ok');
      await wbRefreshAccounts(); return;
    }
    wbPoll(d.interval_ms || interval, query);
  } catch (e) { msg('轮询授权失败: ' + e, 'err'); }
}
async function wbCancel() {
  const id = wbLogin;
  const query = wbQuery();
  wbLogin = null;
  if (id) await fetch('/api/workbuddy/login/' + id + query, {method:'DELETE'}).catch(()=>{});
  $('wb-dialog').close();
}
async function wbRemove(id) {
  if (!confirm('确认移除这个本地授权账号？')) return;
  const d = await (await fetch('/api/workbuddy/accounts/' + id + wbQuery(), {method:'DELETE'})).json();
  msg(d.ok ? '已移除账号' : '移除失败', d.ok ? 'ok' : 'err');
  renderWbAccounts(d.accounts || []);
}
function renderHeaders(headers) {
  $('headers-body').innerHTML = '';
  Object.entries(headers).forEach(([k,v]) => addHeaderRow(k, v));
}
function fillForm(d) {
  $('provider').value = d.provider || '';
  updateProviderFields();
  $('mimic').value = d.mimic || 'vllm';
  onMimicChange();
  $('base_url').value = d.base_url || '';
  $('chat_path').value = d.chat_path || '';
  $('models_path').value = d.models_path || '';
  $('timeout').value = d.timeout || 120;
  $('max_context_tokens').value = d.max_context_tokens || '';
  $('proxy').value = d.proxy || '';
  $('trust_env_proxy').checked = !!d.trust_env_proxy;
  $('host').value = d.host || '127.0.0.1';
  $('port').value = d.port || 8000;
  renderHeaders(d.headers || {});
  updateWbCard();
}
async function updateWbCard() {
  // 任意 workbuddy 配置行（含未激活、新增）都可以做账号授权；授权数据写到该行。
  const isWb = $('provider').value === 'workbuddy';
  const visible = isWb && formMode === 'edit' && editId != null;
  $('wb-card').hidden = !visible;
  if (!visible) {
    if (isWb && formMode === 'add') {
      $('wb-accounts').textContent = '请先保存这条配置，再回来做账号授权。';
    }
    return;
  }
  await wbRefreshAccounts();
}
function wbQuery() {
  return editId != null ? '?row_id=' + encodeURIComponent(editId) : '';
}
function beginAdd() {
  formMode = 'add'; editId = null;
  $('form-title').textContent = '新增配置';
  $('save-btn').textContent = '保存并生效';
  fillForm({ mimic: 'vllm', host: '127.0.0.1', port: (mimics.vllm || {}).default_port || 8000, timeout: 120 });
  msg('', '');
  showTab('form');
}
async function beginEdit(id) {
  try {
    const d = await (await fetch('/api/providers/' + id)).json();
    formMode = 'edit'; editId = id;
    $('form-title').textContent = '编辑配置 #' + id;
    $('save-btn').textContent = '保存修改';
    fillForm(d);
    msg('', '');
    showTab('form');
  } catch (e) { msg('载入配置失败: ' + e, 'err'); }
}
function reloadForm() {
  if (formMode === 'edit' && editId != null) beginEdit(editId);
  else beginAdd();
}
function renderSaved(saved) {
  const el = $('saved-list');
  el.innerHTML = '';
  if (!saved || !saved.length) { el.textContent = '暂无配置'; return; }
  saved.forEach(s => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid var(--line);';
    const name = document.createElement('span');
    name.style.flex = '1';
    name.textContent = '#' + s.id + '  ' + (s.name || s.provider) + (s.active ? '  （当前）' : '');
    row.appendChild(name);
    const edit = document.createElement('button'); edit.className='btn'; edit.textContent='编辑';
    edit.onclick = () => beginEdit(s.id); row.appendChild(edit);
    if (!s.active) {
      const act = document.createElement('button'); act.className='btn'; act.textContent='激活';
      act.onclick = () => activateProvider(s.id); row.appendChild(act);
    }
    const del = document.createElement('button'); del.className='btn'; del.textContent='删除';
    del.onclick = () => deleteProvider(s.id, s.active); row.appendChild(del);
    el.appendChild(row);
  });
}
async function activateProvider(id) {
  const r = await fetch('/api/providers/' + id + '/activate', {method:'POST'});
  const d = await r.json();
  if (d.ok) {
    await load(); await loadModels();
    const ms = d.mimic_status || {};
    msg('已切换配置' + (ms.listening ? '，模仿接口 http://' + ms.host + ':' + ms.port : '') +
        (d.restart_required ? '；管理监听地址/端口变更需重启网关' : ''), 'ok');
  } else msg('切换失败: ' + (d.error && d.error.message || ''), 'err');
}
async function deleteProvider(id, isActive) {
  const tip = isActive ? '删除当前激活的配置？会自动切换到剩下的一条。' : '确认删除这条配置？';
  if (!confirm(tip)) return;
  const r = await fetch('/api/providers/' + id, {method:'DELETE'});
  const d = await r.json();
  if (d.ok) {
    if (editId === id) { formMode = 'add'; editId = null; showTab('list'); }
    await load();
    const ms = d.mimic_status || {};
    msg((d.takeover_id ? ('已删除，已自动切换到 #' + d.takeover_id) : '已删除') +
        (d.takeover_id && ms.listening ? '，模仿接口 http://' + ms.host + ':' + ms.port : '') +
        (d.restart_required ? '；管理监听地址/端口变更需重启网关' : ''), 'ok');
  } else msg('删除失败: ' + (d.error && d.error.message || ''), 'err');
}
function collect() {
  const headers = {};
  document.querySelectorAll('#headers-body tr').forEach(tr => {
    const k = tr.querySelector('.h-name').value.trim();
    if (k) headers[k] = tr.querySelector('.h-value').value;
  });
  const data = {
    provider: $('provider').value || null,
    name: $('name').value.trim() || null,
    mimic: $('mimic').value || 'vllm',
    timeout: Number($('timeout').value),
    max_context_tokens: $('max_context_tokens').value === '' ? null : Number($('max_context_tokens').value),
    proxy: $('proxy').value.trim() || null,
    trust_env_proxy: $('trust_env_proxy').checked,
    host: $('host').value.trim(),
    port: Number($('port').value)
  };
  // WorkBuddy 的 URL / 路径 / 请求头由预设固定，不提交，后端自动补全。
  if ($('provider').value !== 'workbuddy') {
    data.base_url = $('base_url').value.trim();
    data.chat_path = $('chat_path').value.trim();
    data.models_path = $('models_path').value.trim();
    data.headers = headers;
  }
  return data;
}
async function load() {
  try {
    const d = await (await fetch('/api/config')).json();
    presets = d.providers || {};
    const sel = $('provider');
    sel.innerHTML = '<option value="">custom（通用）</option>' +
      Object.keys(presets).map(p => '<option value="'+p+'">'+p+'</option>').join('');
    mimics = d.mimics || {};
    const msel = $('mimic');
    msel.innerHTML = Object.keys(mimics).map(p =>
      '<option value="'+p+'">'+p+'（默认 '+mimics[p].default_port+'）</option>').join('');
    activeId = d.active_id;
    activeConfig = d;
    renderSaved(d.saved || []);
    const ms = d.mimic_status || {};
    const statusEl = $('mimic-status');
    if (ms.listening === true) {
      statusEl.textContent = '已监听 http://' + ms.host + ':' + ms.port +
        '（mimic=' + (d.mimic || 'vllm') + '）';
      statusEl.style.color = 'var(--ok)';
    } else if (ms.listening === false) {
      statusEl.textContent = '未监听 http://' + ms.host + ':' + ms.port +
        '：' + (ms.error || '未知原因') + '；管理界面不受影响';
      statusEl.style.color = 'var(--err)';
    } else {
      statusEl.textContent = '状态未知（mimic=' + (d.mimic || 'vllm') +
        '，端口 ' + ms.port + '）';
      statusEl.style.color = '';
    }
    msg('数据库: ' + d.config_path, '');
  } catch (e) { msg('读取配置失败: ' + e, 'err'); }
}
async function save() {
  try {
    const url = formMode === 'add' ? '/api/providers' : '/api/providers/' + editId;
    const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(collect())});
    const d = await r.json();
    if (d.ok) {
      renderSaved(d.saved || []);
      await load();
      showTab('list');
      if (formMode === 'add') {
        msg('已新增配置，未激活；点列表中的「激活」后生效', 'ok');
      } else {
        const ms = d.mimic_status || {};
        msg('已保存修改' + (d.active ? '（当前激活配置已热重载）' : '') +
            (d.active && ms.listening ? '；模仿接口 http://' + ms.host + ':' + ms.port : '') +
            (d.restart_required ? '；管理监听地址/端口变更需重启网关' : ''), 'ok');
      }
    } else msg('保存失败: ' + (d.error && d.error.message || '未知错误'), 'err');
  } catch (e) { msg('保存失败: ' + e, 'err'); }
}
async function testConn() {
  msg('正在测试上游连接...', '');
  try {
    const r = await fetch('/api/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
    const d = await r.json();
    msg(d.ok ? ('连接成功，发现 ' + d.models + ' 个模型') : ('连接失败: ' + d.error), d.ok ? 'ok' : 'err');
  } catch (e) { msg('测试失败: ' + e, 'err'); }
}
function formatPricing(value) {
  if (value == null || value === '') return '-';
  if (typeof value === 'number' || typeof value === 'string') return String(value);
  if (Array.isArray(value)) return value.map(formatPricing).join(' / ');
  if (typeof value === 'object') {
    const parts = Object.entries(value).map(([k, v]) => k + ': ' + formatPricing(v));
    return parts.length ? parts.join(' · ') : '-';
  }
  return '-';
}
let modelsData = [];
let modelSort = { key: null, dir: 1 };
function modelPriceValue(m) {
  const p = (m.metadata || {}).pricing;
  if (!p) return null;
  const values = Object.values(p);
  if (!values.length) return null;
  const n = parseFloat(String(values[0]).replace(/[^0-9.eE+-]/g, ''));
  return Number.isFinite(n) ? n : null;
}
function sortModels(key) {
  if (modelSort.key === key) modelSort.dir = -modelSort.dir;
  else modelSort = { key, dir: 1 };
  document.querySelectorAll('#models-table th.sortable').forEach(th => {
    th.classList.toggle('sort-asc', th.dataset.sort === modelSort.key && modelSort.dir === 1);
    th.classList.toggle('sort-desc', th.dataset.sort === modelSort.key && modelSort.dir === -1);
  });
  renderModelRows();
}
function renderModelRows() {
  const body = $('models-body');
  body.innerHTML = '';
  const withPrice = $('models-price-th').hidden === false;
  const list = modelsData.slice();
  if (modelSort.key) {
    const { key, dir } = modelSort;
    list.sort((a, b) => {
      if (key === 'name') {
        const av = (a.metadata || {}).name || a.id || '';
        const bv = (b.metadata || {}).name || b.id || '';
        return av.localeCompare(bv, undefined, { numeric: true, sensitivity: 'base' }) * dir;
      }
      const av = modelPriceValue(a);
      const bv = modelPriceValue(b);
      if (av == null && bv == null) return 0;
      if (av == null) return 1;   // 无费率的排最后
      if (bv == null) return -1;
      return (av - bv) * dir;
    });
  }
  list.forEach(m => {
    const tr = document.createElement('tr');
    const idCell = document.createElement('td');
    const id = document.createElement('span'); id.className = 'model-id'; id.textContent = m.id || '-';
    idCell.appendChild(id);
    const nameCell = document.createElement('td');
    nameCell.textContent = (m.metadata || {}).name || m.id || '-';
    const ctx = document.createElement('td'); ctx.className = 'model-num';
    ctx.textContent = m.max_model_len != null ? Number(m.max_model_len).toLocaleString() : '-';
    const ownerCell = document.createElement('td');
    const badge = document.createElement('span'); badge.className = 'badge'; badge.textContent = m.owned_by || '-';
    ownerCell.appendChild(badge);
    tr.append(idCell, nameCell, ctx, ownerCell);
    if (withPrice) {
      const price = document.createElement('td'); price.className = 'model-num';
      price.textContent = formatPricing((m.metadata || {}).pricing);
      tr.appendChild(price);
    }
    body.appendChild(tr);
  });
}
function renderModels(d) {
  const models = d && Array.isArray(d.data) ? d.data : [];
  modelsData = models;
  if (!models.length) {
    $('models-table').hidden = true;
    $('models').hidden = false;
    $('models').textContent = '暂无模型';
    $('models-count').textContent = '';
    return;
  }
  $('models-table').hidden = false;
  $('models').hidden = true;
  $('models-count').textContent = models.length + ' 个模型';
  $('models-price-th').hidden = !models.some(m => (m.metadata || {}).pricing);
  renderModelRows();
}
async function loadModels() {
  try {
    const r = await fetch('/v1/models');
    renderModels(await r.json());
  } catch (e) {
    $('models-table').hidden = true;
    $('models').hidden = false;
    $('models').textContent = '查询失败: ' + e;
    $('models-count').textContent = '';
  }
}
function formatTokens(value) {
  const n = Number(value) || 0;
  for (const [size, suffix] of [[1e9, 'B'], [1e6, 'M'], [1e3, 'K']]) {
    if (n >= size) {
      const scaled = n / size;
      const text = scaled < 10 ? scaled.toFixed(1).replace(/\.0$/, '') : String(Math.round(scaled));
      return text + suffix;
    }
  }
  return String(n);
}
function usageRow(label, value) {
  const tr = document.createElement('tr');
  const cells = [
    [label, null],
    [value.requests, null],
    [formatTokens(value.prompt_tokens), value.prompt_tokens],
    [formatTokens(value.completion_tokens), value.completion_tokens],
    [formatTokens(value.total_tokens), value.total_tokens],
  ];
  cells.forEach(([text, exact]) => {
    const td = document.createElement('td');
    td.textContent = text;
    if (exact !== null) {
      td.title = Number(exact).toLocaleString('zh-CN');  // 悬停显示精确值
      td.classList.add('tip-value');
    }
    tr.appendChild(td);
  });
  return tr;
}
function showUsage(view) {
  usageView = view;
  ['all_time', 'daily', 'monthly'].forEach(v =>
    $('usage-' + v + '-btn').classList.toggle('active', v === view));
  const body = $('usage-body');
  body.innerHTML = '';
  if (!usageData) return;
  const render = (section, prefix) => {
    const label = text => prefix ? prefix + ' · ' + text : text;
    body.appendChild(usageRow(label('全部项目'), section.project));
    Object.entries(section.providers || {}).forEach(([name, value]) =>
      body.appendChild(usageRow(label('provider: ' + name), value)));
    Object.entries(section.models || {}).forEach(([name, value]) =>
      body.appendChild(usageRow(label('model: ' + name), value)));
  };
  if (view === 'all_time') {
    render(usageData.all_time, '');
  } else {
    Object.entries(usageData[view] || {}).reverse().forEach(([key, section]) => render(section, key));
  }
}
async function loadUsage() {
  try {
    const r = await fetch('/api/usage');
    if (!r.ok) throw new Error('HTTP ' + r.status);
    usageData = await r.json();
    $('usage-msg').textContent = '';
    const updated = usageData.updated_at_local
      || (usageData.updated_at ? new Date(usageData.updated_at).toLocaleString('zh-CN') : '');
    $('usage-updated').textContent = updated ? '最近更新：' + updated : '尚无统计';
    showUsage(usageView);
  } catch (e) {
    $('usage-msg').textContent = '查询失败: ' + e;
  }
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
    # 表单不编辑管理端口；缺省时沿用当前值，避免保存模仿配置时误改管理端。
    if "admin_port" not in result:
        result["admin_port"] = current.admin_port
    headers = dict(result.get("headers") or {})
    for key, value in headers.items():
        if value == MASK:
            headers[key] = current.headers.get(key, "")
    result["headers"] = headers

    # 配置行里的 workbuddy 授权令牌同样以 MASK 展示，保存时按账号 id 还原。
    submitted = result.get("workbuddy")
    old_workbuddy = current.extras.get("workbuddy")
    old_accounts = old_workbuddy.get("accounts") if isinstance(old_workbuddy, dict) else None
    if isinstance(submitted, dict) and isinstance(old_accounts, list):
        by_id = {item.get("id"): item for item in old_accounts if isinstance(item, dict)}
        for account in submitted.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            old = by_id.get(account.get("id"))
            if not old:
                continue
            auth = account.get("auth")
            if isinstance(auth, dict):
                for key in ("accessToken", "refreshToken"):
                    if auth.get(key) == MASK:
                        auth[key] = (old.get("auth") or {}).get(key, "")
    return result


def _saved_list(gateway) -> list[dict]:
    if gateway.store is None:
        return []
    return [
        {
            "id": row["id"],
            "provider": row["config"].get("provider") or "custom",
            "name": row["config"].get("name"),
            "active": bool(row["config"].get("active")),
        }
        for row in gateway.store.all()
    ]


def _provider_row(gateway, row_id: int) -> dict:
    """按 id 取配置行，复用现有 404 语义。"""
    require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
    row = next((item for item in gateway.store.all() if item["id"] == row_id), None)
    require(row is not None, "配置行不存在", 404, "config_not_found")
    return row


def register_admin(app: web.Application, gateway) -> None:
    async def ui(_req: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html", charset="utf-8")

    async def favicon(_req: web.Request) -> web.Response:
        try:
            data = FAVICON_PATH.read_bytes()
        except OSError:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type="image/svg+xml",
                            headers={"Cache-Control": "public, max-age=86400"})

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
        data["mimics"] = list_profiles()
        data["config_path"] = str(gateway.store.path) if gateway.store else "config.json"
        data["active_id"] = gateway.active_id
        data["saved"] = _saved_list(gateway)
        data["mimic_status"] = _mimic_status(gateway)
        return _json(data)

    async def get_usage(_req: web.Request) -> web.Response:
        return _json(gateway.usage_stats())

    async def post_config(req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc
        require(isinstance(body, dict), "请求体必须是 JSON 对象")
        async with gateway.config_lock:
            config = config_from_data(_restore_masks(body, gateway.config),
                                      apply_env=False)
            old = gateway.config

            def persist() -> None:
                if gateway.store is None:
                    return
                payload = config.to_dict()
                # 表单不提交 workbuddy 等扩展字段，按原行补齐，避免抹掉已授权账号。
                old_row = next(
                    (item["config"] for item in gateway.store.all()
                     if item["id"] == gateway.active_id), {}
                )
                for key, value in old_row.items():
                    if key not in payload and key != "active":
                        payload[key] = value
                payload["active"] = True
                gateway.active_id = gateway.store.upsert(payload, gateway.active_id)

            await _apply_config_change_locked(gateway, config, persist)
            logger.info("保存配置 row_id=%s provider=%s name=%s mimic=%s",
                        gateway.active_id, config.provider, config.name, config.mimic)
            return _json({
                "ok": True,
                "config": config.to_dict(mask_secrets=True),
                "saved": _saved_list(gateway),
                "mimic_status": _mimic_status(gateway),
                "restart_required": _restart_required(gateway, config, old),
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
        adapter = get_adapter(config.provider)
        upstream = Upstream(config, adapter, gateway.auth if config is gateway.config else None)
        await upstream.start()
        try:
            product = await upstream.get_json(config.models_path)
            ids = [m["id"] for m in adapter.to_openai_models(product)["data"]]
            return _json({"ok": True, "models": len(ids), "ids": ids})
        except Exception as exc:
            logger.warning("测试上游连接失败 provider=%s", config.provider, exc_info=True)
            return _json({"ok": False, "error": str(exc)})
        finally:
            await upstream.close()

    async def add_provider(req: web.Request) -> web.Response:
        require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
        try:
            body = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc
        async with gateway.config_lock:
            config = config_from_data(_restore_masks(body, gateway.config),
                                      apply_env=False)
            payload = config.to_dict()
            payload["active"] = False
            new_id = gateway.store.upsert(payload)
            logger.info("新增配置 row_id=%s provider=%s name=%s",
                        new_id, config.provider, config.name)
            return _json({"ok": True, "saved": _saved_list(gateway)})

    async def get_provider(req: web.Request) -> web.Response:
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        row = _provider_row(gateway, row_id)
        data = config_from_data(row["config"], apply_env=False).to_dict(mask_secrets=True)
        data["id"] = row_id
        data["active"] = bool(row["config"].get("active"))
        return _json(data)

    async def update_provider(req: web.Request) -> web.Response:
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        try:
            body = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc
        require(isinstance(body, dict), "请求体必须是 JSON 对象")
        async with gateway.config_lock:
            row = _provider_row(gateway, row_id)
            # 脱敏值必须按被编辑行还原，否则会把激活行的密钥写进目标行。
            current = config_from_data(row["config"], apply_env=False)
            config = config_from_data(_restore_masks(body, current), apply_env=False)
            payload = config.to_dict()
            for key, value in row["config"].items():
                if key not in payload and key != "active":
                    payload[key] = value
            was_active = bool(row["config"].get("active"))
            restart_required = False
            if was_active and row_id == gateway.active_id:
                old = gateway.config

                def persist() -> None:
                    payload["active"] = True
                    gateway.active_id = gateway.store.upsert(payload, row_id)

                await _apply_config_change_locked(gateway, config, persist)
                restart_required = _restart_required(gateway, config, old)
            else:
                # 非激活行只落库，不热重载也不改激活指针。
                payload["active"] = was_active
                gateway.store.upsert(payload, row_id)
            logger.info("编辑配置 row_id=%s provider=%s active=%s",
                        row_id, config.provider, was_active)
            return _json({
                "ok": True,
                "saved": _saved_list(gateway),
                "active": was_active,
                "mimic_status": _mimic_status(gateway),
                "restart_required": restart_required,
            })

    async def activate_provider(req: web.Request) -> web.Response:
        require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        async with gateway.config_lock:
            rows = gateway.store.all()
            row = next((item for item in rows if item["id"] == row_id), None)
            require(row is not None, "配置行不存在", 404, "config_not_found")
            old = gateway.config
            config = config_from_data(row["config"], apply_env=False)

            def persist() -> None:
                gateway.store.set_active(row_id)
                gateway.active_id = row_id

            await _apply_config_change_locked(gateway, config, persist)
            logger.info("激活配置 row_id=%s provider=%s", row_id, config.provider)
            return _json({
                "ok": True,
                "config": config.to_dict(mask_secrets=True),
                "saved": _saved_list(gateway),
                "mimic_status": _mimic_status(gateway),
                "restart_required": _restart_required(gateway, config, old),
            })

    async def delete_provider(req: web.Request) -> web.Response:
        require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        async with gateway.config_lock:
            rows = gateway.store.all()
            require(any(item["id"] == row_id for item in rows),
                    "配置行不存在", 404, "config_not_found")
            require(len(rows) > 1, "至少保留一条配置")
            was_active = row_id == gateway.active_id
            takeover_id = None
            old = gateway.config
            if was_active:
                # 删掉激活行后自动接管到剩下的一条；先预绑定接管配置的端口。
                takeover = next((item for item in rows if item["id"] != row_id), None)
                require(takeover is not None, "至少保留一条配置", 500, "invalid_state")
                takeover_id = takeover["id"]
                config = config_from_data(takeover["config"], apply_env=False)

                def persist() -> None:
                    gateway.store.delete(row_id)
                    gateway.store.set_active(takeover_id)
                    gateway.active_id = takeover_id

                await _apply_config_change_locked(gateway, config, persist)
            else:
                gateway.store.delete(row_id)
            logger.info("删除配置 row_id=%s takeover_id=%s active_id=%s",
                        row_id, takeover_id, gateway.active_id)
            return _json({
                "ok": True,
                "saved": _saved_list(gateway),
                "active_id": gateway.active_id,
                "takeover_id": takeover_id,
                "mimic_status": _mimic_status(gateway),
                "restart_required": _restart_required(gateway, gateway.config, old),
            })

    async def get_models(req: web.Request) -> web.Response:
        """获取指定配置行的模型能力覆盖列表。"""
        require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        row = _provider_row(gateway, row_id)
        models = gateway.store.get_model_configs(row_id)
        return _json({"ok": True, "models": models, "id": row_id})

    async def set_model(req: web.Request) -> web.Response:
        """设置或更新指定模型的能力覆盖。"""
        require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        try:
            body = await req.json()
        except (ValueError, UnicodeError) as exc:
            raise GatewayError(400, "请求体不是合法 JSON", "invalid_json") from exc
        model_id = body.get("model_id")
        overrides = body.get("overrides")
        if not isinstance(model_id, str) or not model_id:
            raise GatewayError(400, "model_id 必须是非空字符串", "invalid_model_id")
        if not isinstance(overrides, dict):
            raise GatewayError(400, "overrides 必须是 JSON 对象", "invalid_overrides")
        async with gateway.config_lock:
            row = _provider_row(gateway, row_id)
            gateway.store.set_model_config(row_id, model_id, overrides)
        logger.info("设置模型覆盖 row_id=%s model_id=%s overrides=%s",
                    row_id, model_id, overrides)
        return _json({"ok": True, "model_id": model_id, "overrides": overrides})

    async def delete_model(req: web.Request) -> web.Response:
        """删除指定模型的能力覆盖。"""
        require(gateway.store is not None, "未启用数据库存储", 500, "store_unavailable")
        try:
            row_id = int(req.match_info["id"])
        except ValueError as exc:
            raise GatewayError(400, "配置 id 无效", "invalid_id") from exc
        model_id = req.match_info["model_id"]
        async with gateway.config_lock:
            row = _provider_row(gateway, row_id)
            gateway.store.remove_model_config(row_id, model_id)
        logger.info("删除模型覆盖 row_id=%s model_id=%s", row_id, model_id)
        return _json({"ok": True, "model_id": model_id})

    def workbuddy_auth(req: web.Request):
        """按请求的 row_id 取授权实例；未指定时回退到当前激活行。"""
        raw = req.query.get("row_id") or req.headers.get("X-Provider-Row")
        row_id = None
        if raw is not None:
            try:
                row_id = int(raw)
            except (TypeError, ValueError):
                raise GatewayError(400, "配置 id 无效", "invalid_id")
        auth = gateway.auth_for_row(row_id) if row_id is not None else gateway.auth
        if auth is None:
            # 未指定 row_id 时兼容旧路径：用当前激活的 workbuddy 配置。
            auth = gateway.auth
        require(auth is not None,
                "目标配置不是 WorkBuddy，或尚未指定配置行", 400, "workbuddy_auth_unavailable")
        return auth

    async def wb_accounts(req: web.Request) -> web.Response:
        return _json({"ok": True, "accounts": workbuddy_auth(req).accounts()})

    async def wb_login(req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except (ValueError, UnicodeError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        data = await workbuddy_auth(req).start_login(body.get("region", "cn"))
        return _json({"ok": True, **data})

    async def wb_poll(req: web.Request) -> web.Response:
        data = await workbuddy_auth(req).poll_login(req.match_info["id"])
        return _json({"ok": True, **data})

    async def wb_cancel(req: web.Request) -> web.Response:
        workbuddy_auth(req).cancel_login(req.match_info["id"])
        return _json({"ok": True})

    async def wb_remove(req: web.Request) -> web.Response:
        auth = workbuddy_auth(req)
        auth.remove_account(req.match_info["id"])
        return _json({"ok": True, "accounts": auth.accounts()})

    app.router.add_get("/ui", ui)
    app.router.add_get("/ui/", ui)
    app.router.add_get("/favicon.svg", favicon)
    app.router.add_get("/api/config", get_config)
    app.router.add_get("/api/usage", get_usage)
    app.router.add_post("/api/config", post_config)
    app.router.add_post("/api/test", test_config)
    app.router.add_post("/api/providers", add_provider)
    app.router.add_get("/api/providers/{id}", get_provider)
    app.router.add_post("/api/providers/{id}", update_provider)
    app.router.add_post("/api/providers/{id}/activate", activate_provider)
    app.router.add_delete("/api/providers/{id}", delete_provider)
    app.router.add_get("/api/providers/{id}/models", get_models)
    app.router.add_post("/api/providers/{id}/models", set_model)
    app.router.add_delete("/api/providers/{id}/models/{model_id}", delete_model)
    app.router.add_get("/api/workbuddy/accounts", wb_accounts)
    app.router.add_post("/api/workbuddy/login", wb_login)
    app.router.add_get("/api/workbuddy/login/{id}", wb_poll)
    app.router.add_delete("/api/workbuddy/login/{id}", wb_cancel)
    app.router.add_delete("/api/workbuddy/accounts/{id}", wb_remove)

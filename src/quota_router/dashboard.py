"""Zero-build interactive Web Console served at GET /_dashboard (XSS-safe DOM rendering)."""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>quota-router Console</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8;
    --green: #22c55e; --amber: #f59e0b; --red: #ef4444; --blue: #38bdf8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 20px; }
  header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; flex-wrap: wrap; gap: 12px; }
  h1 { margin: 0; font-size: 20px; font-weight: 600; }
  .toolbar { display: flex; gap: 8px; flex-wrap: wrap; }
  button { background: #334155; color: var(--text); border: 1px solid #475569; border-radius: 7px; padding: 7px 12px; font-size: 13px; cursor: pointer; }
  button:hover { background: #475569; }
  button.primary { background: #0284c7; border-color: #38bdf8; color: #fff; }
  button.primary:hover { background: #0369a1; }
  button.danger { background: rgba(239,68,68,.15); border-color: rgba(239,68,68,.4); color: #fca5a5; }
  button.sm { padding: 4px 8px; font-size: 12px; }
  .meta { color: var(--muted); font-size: 12px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 16px; margin-bottom: 20px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
  .card h2 { margin: 0 0 8px; font-size: 15px; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .card-actions { display: flex; gap: 6px; margin-top: 12px; flex-wrap: wrap; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
  .ok { background: rgba(34,197,94,.18); color: var(--green); }
  .info { background: rgba(56,189,248,.18); color: var(--blue); }
  .warn { background: rgba(245,158,11,.18); color: var(--amber); }
  .err { background: rgba(239,68,68,.18); color: var(--red); }
  .pref-bar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; margin-bottom: 16px; }
  .pref-bar input[type=range] { width: 180px; accent-color: var(--blue); }
  .rec-box { margin-top: 10px; padding: 9px 10px; background: rgba(15,23,42,.55); border: 1px solid var(--border); border-radius: 8px; font-size: 12px; }
  .rec-head { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 4px; }
  .pareto-table { margin-top: 6px; font-size: 11px; }
  .pareto-table th, .pareto-table td { padding: 4px 6px; }
  .bar-row { margin: 8px 0; }
  .bar-label { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .bar-track { height: 8px; background: #0f172a; border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; transition: width .3s ease; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 500; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .section-title { font-size: 15px; margin: 18px 0 10px; color: var(--blue); }
  .modal-backdrop { position: fixed; inset: 0; background: rgba(2,6,23,.75); display: none; align-items: center; justify-content: center; z-index: 50; padding: 16px; }
  .modal-backdrop.open { display: flex; }
  .modal { background: var(--card); border: 1px solid var(--border); border-radius: 12px; width: 100%; max-width: 580px; max-height: 90vh; overflow-y: auto; padding: 20px; }
  .modal h3 { margin: 0 0 12px; font-size: 16px; }
  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  input[type=text], input[type=password], input[type=number], select { width: 100%; padding: 8px 10px; background: #0f172a; border: 1px solid var(--border); color: var(--text); border-radius: 6px; font-size: 13px; }
  .row { display: flex; gap: 8px; align-items: center; }
  .row > * { flex: 1; }
  .sec-banner { background: rgba(245,158,11,.14); border: 1px solid rgba(245,158,11,.45); color: #fde68a; border-radius: 8px; padding: 10px 12px; font-size: 12px; line-height: 1.5; margin-bottom: 12px; }
  .cal-panel { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--border); display: none; }
  .cal-panel.open { display: block; }
  .mode-tabs { display: flex; gap: 8px; margin-bottom: 12px; }
  .mode-tabs button.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #1e293b; border: 1px solid var(--blue); color: var(--text); padding: 10px 14px; border-radius: 8px; font-size: 13px; display: none; z-index: 60; }
  .toast.show { display: block; }
  .check-list { display: flex; gap: 12px; flex-wrap: wrap; font-size: 13px; }
  .check-list label { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; color: var(--text); }
</style>
</head>
<body>
<header>
  <div>
    <h1>quota-router &middot; 本地控制台</h1>
    <div class="meta" id="updated">Loading...</div>
  </div>
  <div class="toolbar">
    <button id="btn-discover">扫描本机已有配置</button>
    <button class="primary" id="btn-add">+ 添加套餐</button>
    <button id="btn-refresh-all">刷新全部额度</button>
  </div>
</header>

<div class="pref-bar">
  <span style="font-size:13px;font-weight:600;">模型偏好滑块</span>
  <span class="meta">省额度 (-1.0)</span>
  <input type="range" id="pref-slider" min="-1.0" max="1.0" step="0.1" value="0.0" />
  <span class="meta">优先质量 (+1.0)</span>
  <span class="badge info mono" id="pref-val">0.0</span>
  <button type="button" class="sm" id="btn-pref-reset">重置默认</button>
  <span class="meta">（仅影响推荐权衡，绝不覆盖安全限流与撞墙保护）</span>
</div>

<div class="section-title">套餐与额度池</div>
<div class="grid" id="pools"></div>

<div class="section-title">档位实时推荐（Tier Recommendations）</div>
<div class="card"><table id="tiers"><thead><tr><th>档位</th><th>当前推荐</th><th>综合分</th><th>决策依据</th></tr></thead><tbody></tbody></table></div>

<div class="section-title">近期路由记录（已脱敏）</div>
<div class="card"><table id="events"><thead><tr><th>时间</th><th>协议</th><th>档位</th><th>套餐 / 模型</th><th>状态</th><th>Tokens</th><th>耗时</th></tr></thead><tbody></tbody></table></div>

<!-- Guided Add Pool Modal -->
<div class="modal-backdrop" id="modal-add">
  <div class="modal">
    <h3>添加套餐（无需了解底层探针类型）</h3>
    <div class="meta" style="margin-bottom:10px;">你平时是怎么使用这个套餐的？</div>
    <div class="mode-tabs">
      <button type="button" id="tab-api" class="active">我有 API 地址和 Key</button>
      <button type="button" id="tab-closed">客户端 / 网页订阅（无 API Key）</button>
    </div>

    <div class="row">
      <div class="field"><label>套餐标识 (英文 ID)</label><input type="text" id="f-id" placeholder="例如: my_provider_a" /></div>
      <div class="field"><label>显示名称</label><input type="text" id="f-name" placeholder="例如: 主力编码套餐" /></div>
    </div>

    <div id="section-api">
      <div class="field">
        <label>API Base URL</label>
        <div class="row">
          <input type="text" id="f-url" placeholder="https://api.example.com/v1" />
          <button type="button" id="btn-detect" style="flex:0 0 auto;">自动检测协议与模型</button>
        </div>
        <div class="meta" id="detect-msg" style="margin-top:4px;">系统会自动识别协议并匹配最合适的额度采集方式，若无官方查询接口将自动启用本地统计与 429 感知。</div>
      </div>

      <div class="sec-banner">
        <strong>安全提示：</strong>强烈建议使用「环境变量 / .env 引用」方式，尽量不要在网页中直接粘贴或暴露你的 API Key。若选择粘贴，后端仅会写入本机 <code>0600</code> 权限的 <code>~/.config/quota-router/.env</code>，绝不写入 <code>config.toml</code> 且永不回显。
      </div>

      <div class="mode-tabs">
        <button type="button" id="cred-ref-btn" class="active">引用方式（强烈推荐）</button>
        <button type="button" id="cred-paste-btn">直接粘贴 Key（仅存本机 .env）</button>
      </div>

      <div id="cred-ref-box" class="row">
        <div class="field"><label>环境变量名</label><input type="text" id="f-env" placeholder="例如: PROVIDER_A_API_KEY" /></div>
        <div class="field"><label>可选 .env 文件路径</label><input type="text" id="f-envfile" placeholder="例如: ~/.config/quota-router/.env" /></div>
      </div>
      <div id="cred-paste-box" class="field" style="display:none;">
        <label>API Key（仅写入本机 0600 权限 .env，保存后页面自动清空）</label>
        <input type="password" id="f-secret" placeholder="输入后将自动绑定到环境变量引用" autocomplete="off" />
      </div>

      <div class="field">
        <label>可用模型（逗号分隔，自动检测后会自动填充）</label>
        <input type="text" id="f-models" placeholder="例如: model-fast, model-strong" />
      </div>
    </div>

    <div id="section-closed" style="display:none;">
      <div class="meta" style="margin-bottom:10px;">适用于无公开 API 的桌面 App / 网页 / OAuth 订阅。添加后可通过 MCP/Skill 参与统一派单，并在卡片上随时校准余量或一键标记限流。</div>
      <div class="field"><label>使用备注（可选）</label><input type="text" id="f-hint" placeholder="例如: 复杂多文件任务优先使用" /></div>
    </div>

    <div class="field">
      <label>加入调度档位</label>
      <div class="check-list" id="f-tiers"></div>
    </div>

    <div class="field"><label>套餐到期日（可选，ISO 格式，如 2099-12-31T23:59:59+00:00）</label><input type="text" id="f-expires" placeholder="留空表示按周期自动续费" /></div>

    <details style="margin-bottom:14px;">
      <summary class="meta" style="cursor:pointer;">高级选项（一般无需填写）</summary>
      <div class="field" style="margin-top:8px;"><label>自定义 CLI 额度查询命令（可选）</label><input type="text" id="f-probecmd" placeholder="留空由系统自动选择" /></div>
    </details>

    <div class="row" style="justify-content:flex-end;">
      <button type="button" id="btn-cancel-add" style="flex:0 0 auto;">取消</button>
      <button type="button" class="primary" id="btn-save-pool" style="flex:0 0 auto;">保存并立即生效</button>
    </div>
  </div>
</div>

<!-- Auto-Discover Modal -->
<div class="modal-backdrop" id="modal-discover">
  <div class="modal">
    <h3>本机自动发现（只读扫描，绝不读取明文 Key）</h3>
    <div class="meta" style="margin-bottom:12px;">已扫描常见 Harness 配置与环境变量名，勾选需要纳入统一调度的套餐即可一键导入：</div>
    <div id="discover-list" style="margin-bottom:14px;"></div>
    <div class="row" style="justify-content:flex-end;">
      <button type="button" id="btn-cancel-discover" style="flex:0 0 auto;">关闭</button>
      <button type="button" class="primary" id="btn-import-discover" style="flex:0 0 auto;">导入选中套餐</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
let currentMode = 'api';
let currentCredMode = 'ref';
let inferredProbe = 'metering';
let inferredProtocols = ['chat_completions'];
let availableTiers = ['long', 'fast', 'boss', 'heavy_package'];
let discoveredItems = [];

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 3200);
}
function barColor(pct) { return pct >= 85 ? 'var(--red)' : pct >= 65 ? 'var(--amber)' : 'var(--green)'; }
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function renderTierCheckboxes() {
  const box = document.getElementById('f-tiers');
  box.replaceChildren();
  for (const t of availableTiers) {
    const lbl = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = t;
    cb.checked = (currentMode === 'closed' ? t === 'heavy_package' : (t === 'long' || t === 'fast'));
    lbl.append(cb, document.createTextNode(t));
    box.append(lbl);
  }
}

document.getElementById('tab-api').onclick = () => {
  currentMode = 'api';
  document.getElementById('tab-api').classList.add('active');
  document.getElementById('tab-closed').classList.remove('active');
  document.getElementById('section-api').style.display = 'block';
  document.getElementById('section-closed').style.display = 'none';
  renderTierCheckboxes();
};
document.getElementById('tab-closed').onclick = () => {
  currentMode = 'closed';
  document.getElementById('tab-closed').classList.add('active');
  document.getElementById('tab-api').classList.remove('active');
  document.getElementById('section-api').style.display = 'none';
  document.getElementById('section-closed').style.display = 'block';
  renderTierCheckboxes();
};
document.getElementById('cred-ref-btn').onclick = () => {
  currentCredMode = 'ref';
  document.getElementById('cred-ref-btn').classList.add('active');
  document.getElementById('cred-paste-btn').classList.remove('active');
  document.getElementById('cred-ref-box').style.display = 'flex';
  document.getElementById('cred-paste-box').style.display = 'none';
};
document.getElementById('cred-paste-btn').onclick = () => {
  currentCredMode = 'paste';
  document.getElementById('cred-paste-btn').classList.add('active');
  document.getElementById('cred-ref-btn').classList.remove('active');
  document.getElementById('cred-ref-box').style.display = 'none';
  document.getElementById('cred-paste-box').style.display = 'block';
};

document.getElementById('btn-add').onclick = () => {
  renderTierCheckboxes();
  document.getElementById('modal-add').classList.add('open');
};
document.getElementById('btn-cancel-add').onclick = () => {
  document.getElementById('modal-add').classList.remove('open');
};

document.getElementById('btn-detect').onclick = async () => {
  const url = document.getElementById('f-url').value.trim();
  if (!url) { toast('请先输入 Base URL'); return; }
  document.getElementById('detect-msg').textContent = '正在自动检测协议与模型列表...';
  const payload = { base_url: url };
  if (currentCredMode === 'ref') {
    payload.env = document.getElementById('f-env').value.trim();
    payload.env_file = document.getElementById('f-envfile').value.trim();
  } else {
    payload.pasted_secret = document.getElementById('f-secret').value.trim();
  }
  const res = await fetch('/_api/detect', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (data.ok) {
    inferredProbe = data.inferred_probe || 'metering';
    inferredProtocols = data.protocols || ['chat_completions'];
    if (data.models && data.models.length > 0 && !document.getElementById('f-models').value.trim()) {
      document.getElementById('f-models').value = data.models.slice(0, 6).join(', ');
    }
    document.getElementById('detect-msg').textContent = `已识别协议: ${inferredProtocols.join(', ')} | 采集方式: ${inferredProbe} (${data.note || ''})`;
  } else {
    document.getElementById('detect-msg').textContent = '检测失败: ' + (data.error || '请检查 URL');
  }
};

document.getElementById('btn-save-pool').onclick = async () => {
  const poolId = document.getElementById('f-id').value.trim();
  if (!poolId) { toast('请填写套餐标识 (ID)'); return; }
  const tiers = Array.from(document.querySelectorAll('#f-tiers input:checked')).map(c => c.value);
  const modelsRaw = document.getElementById('f-models').value.trim();
  const models = modelsRaw ? modelsRaw.split(',').map(s => s.trim()).filter(Boolean) : [];
  const payload = {
    pool_id: poolId,
    display_name: document.getElementById('f-name').value.trim() || poolId,
    mode: currentMode,
    tiers,
    expires_at: document.getElementById('f-expires').value.trim() || null,
    probe_command: document.getElementById('f-probecmd').value.trim() || null,
  };
  if (currentMode === 'api') {
    payload.base_url = document.getElementById('f-url').value.trim();
    payload.probe = inferredProbe;
    payload.protocols = inferredProtocols;
    payload.models = models;
    if (currentCredMode === 'ref') {
      payload.env = document.getElementById('f-env').value.trim();
      payload.env_file = document.getElementById('f-envfile').value.trim();
    } else {
      payload.pasted_secret = document.getElementById('f-secret').value.trim();
    }
  } else {
    payload.probe = 'manual';
    payload.dispatch_hint = document.getElementById('f-hint').value.trim();
  }
  const res = await fetch('/_api/pools', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (res.ok && data.ok) {
    document.getElementById('f-secret').value = '';
    document.getElementById('modal-add').classList.remove('open');
    toast(`已保存套餐 ${poolId} 并热重载生效`);
    refresh();
  } else {
    toast('保存失败: ' + ((data.error && data.error.message) || '请检查输入'));
  }
};

document.getElementById('btn-discover').onclick = async () => {
  const res = await fetch('/_api/discover');
  const data = await res.json();
  discoveredItems = data.discovered || [];
  const box = document.getElementById('discover-list');
  box.replaceChildren();
  if (discoveredItems.length === 0) {
    box.append(el('div', 'meta', '未在本机常见配置或环境变量中发现可导入的套餐，请点击「+ 添加套餐」手动引导录入。'));
  } else {
    discoveredItems.forEach((item, idx) => {
      const row = el('div', 'card');
      row.style.marginBottom = '8px';
      row.style.padding = '10px';
      const lbl = document.createElement('label');
      lbl.style.display = 'flex';
      lbl.style.gap = '8px';
      lbl.style.alignItems = 'flex-start';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.dataset.idx = String(idx);
      cb.checked = true;
      const info = document.createElement('div');
      info.append(
        el('div', '', `${item.display_name} (${item.pool_id})`),
        el('div', 'meta mono', `${item.base_url} | 来源: ${item.source} | 变量: ${item.env || '未设置'}`)
      );
      lbl.append(cb, info);
      row.append(lbl);
      box.append(row);
    });
  }
  document.getElementById('modal-discover').classList.add('open');
};
document.getElementById('btn-cancel-discover').onclick = () => {
  document.getElementById('modal-discover').classList.remove('open');
};
document.getElementById('btn-import-discover').onclick = async () => {
  const checks = Array.from(document.querySelectorAll('#discover-list input:checked'));
  let count = 0;
  for (const cb of checks) {
    const item = discoveredItems[Number(cb.dataset.idx)];
    if (!item) continue;
    const res = await fetch('/_api/pools', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pool_id: item.pool_id,
        display_name: item.display_name,
        mode: 'api',
        base_url: item.base_url,
        probe: item.probe,
        protocols: item.protocols,
        env: item.env,
        env_file: item.env_file,
        models: item.models || {},
        tiers: ['long', 'fast'],
      }),
    });
    if (res.ok) count++;
  }
  document.getElementById('modal-discover').classList.remove('open');
  toast(`已导入 ${count} 个套餐`);
  refresh();
};

document.getElementById('btn-refresh-all').onclick = async () => {
  toast('正在刷新所有套餐额度...');
  await fetch('/_api/refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  refresh();
};

let prefDebounceTimer = null;
let prefDragging = false;
const prefSlider = document.getElementById('pref-slider');
const prefValEl = document.getElementById('pref-val');
if (prefSlider) {
  prefSlider.oninput = () => {
    prefDragging = true;
    const val = Number(prefSlider.value);
    prefValEl.textContent = val.toFixed(1);
    if (prefDebounceTimer) clearTimeout(prefDebounceTimer);
    prefDebounceTimer = setTimeout(async () => {
      try {
        const res = await fetch('/_api/preferences', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-QRouter-CSRF': '1' },
          body: JSON.stringify({ preference_bias: val }),
        });
        if (res.ok) {
          toast(`已更新模型偏好: ${val.toFixed(1)}`);
          refresh();
        } else {
          const err = await res.json().catch(() => ({}));
          toast('偏好更新失败: ' + ((err.error && err.error.message) || res.status));
        }
      } finally {
        prefDragging = false;
      }
    }, 250);
  };
}
const prefResetBtn = document.getElementById('btn-pref-reset');
if (prefResetBtn) {
  prefResetBtn.onclick = async () => {
    const res = await fetch('/_api/preferences/preference_bias', {
      method: 'DELETE',
      headers: { 'X-QRouter-CSRF': '1' },
    });
    if (res.ok) {
      toast('已重置模型偏好为配置默认值');
      refresh();
    }
  };
}

function paceBadgeClass(paceState) {
  if (paceState === 'fast_burn' || paceState === 'throttled_or_exhausted') return 'err';
  if (paceState === 'slow_burn') return 'info';
  return 'ok';
}

async function refresh() {
  try {
    const res = await fetch('/_status');
    const data = await res.json();
    if (data.tiers && data.tiers.length > 0) availableTiers = data.tiers;
    if (typeof data.preference_bias === 'number' && !prefDragging && prefSlider) {
      prefSlider.value = String(data.preference_bias);
      prefValEl.textContent = data.preference_bias.toFixed(1);
    }
    document.getElementById('updated').textContent = `更新时间: ${data.now_utc} | 冷却中: ${(data.cooldowns || []).length}`;
    const poolsEl = document.getElementById('pools');
    poolsEl.replaceChildren();
    for (const [id, p] of Object.entries(data.pools || {})) {
      const snap = p.snapshot || {};
      const badgeCls = snap.ok ? (snap.throttled_until ? 'warn' : 'ok') : 'err';
      const badgeTxt = snap.ok ? (snap.throttled_until ? '已限流' : snap.source || 'ok') : '待检查';
      const card = el('div', 'card');
      const h2 = el('h2');
      h2.append(el('span', '', p.display_name || id), el('span', 'badge ' + badgeCls, badgeTxt));
      card.append(h2);
      const burn = Number(p.burn_rate_5h_pct_per_hour || 0).toFixed(2);
      card.append(el('div', 'meta mono', `${id} · 5h速率: ${burn}%/h · 凭证: ${p.credential_hint || '-'}`));
      for (const wname of ['five_hour', 'weekly', 'monthly']) {
        const w = (snap.windows || {})[wname];
        if (!w) continue;
        const pct = Number(w.used_percent || 0);
        const row = el('div', 'bar-row');
        const lbl = el('div', 'bar-label');
        lbl.append(el('span', '', wname), el('span', '', pct.toFixed(1) + '%'));
        const track = el('div', 'bar-track');
        const fill = el('div', 'bar-fill');
        fill.style.width = Math.min(100, Math.max(0, pct)) + '%';
        fill.style.background = barColor(pct);
        track.append(fill);
        row.append(lbl, track);
        card.append(row);
      }
      if (snap.error) {
        const errDiv = el('div', 'meta', snap.error);
        errDiv.style.color = 'var(--red)';
        errDiv.style.marginTop = '6px';
        card.append(errDiv);
      }

      const mrec = p.model_recommendation || (data.model_recommendations || {})[id];
      if (mrec) {
        const recBox = el('div', 'rec-box');
        const recHead = el('div', 'rec-head');
        recHead.append(
          el('span', 'mono', `推荐模型: ${mrec.new_session_model || 'NONE'}`),
          el('span', 'badge ' + paceBadgeClass(mrec.pace_state), mrec.pace_state || 'balanced')
        );
        recBox.append(recHead);
        const bPhys = Number(mrec.b_physical || 1.0).toFixed(2);
        const bScore = Number(mrec.b_score || 1.0).toFixed(2);
        recBox.append(el('div', 'meta mono', `撞墙预测: ${mrec.wall_display || 'unknown'} · B=${bPhys}/${bScore} · 置信度: ${mrec.confidence || 'none'}`));
        if (mrec.candidates && mrec.candidates.length > 0) {
          const det = document.createElement('details');
          det.style.marginTop = '6px';
          const sum = el('summary', 'meta', `透明 Pareto 候选表 (${mrec.candidates.length})`);
          sum.style.cursor = 'pointer';
          det.append(sum);
          const tbl = el('table', 'pareto-table');
          const thead = document.createElement('thead');
          const htr = document.createElement('tr');
          for (const h of ['模型', '能力分', '成本', '有效成本', 'Pareto']) {
            htr.append(el('th', '', h));
          }
          thead.append(htr);
          tbl.append(thead);
          const tbody = document.createElement('tbody');
          for (const c of mrec.candidates) {
            const tr = el('tr');
            const pTxt = !c.route_eligible ? '不可路由' : (!c.context_eligible ? '超上下文' : (c.pareto_optimal ? '✓ Pareto' : `被支配(${(c.dominated_by || []).join(',')})`));
            tr.append(
              el('td', 'mono', c.model_id),
              el('td', 'mono', Number(c.task_quality || 0).toFixed(1)),
              el('td', 'mono', c.display_cost || '-'),
              el('td', 'mono', Number(c.effective_cost || 0).toFixed(2)),
              el('td', 'meta', pTxt)
            );
            tbody.append(tr);
          }
          tbl.append(tbody);
          det.append(tbl);
          recBox.append(det);
        }
        card.append(recBox);
      }

      const actions = el('div', 'card-actions');
      const btnRef = el('button', 'sm', '刷新额度');
      btnRef.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}/refresh`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        toast(`已刷新 ${id}`);
        refresh();
      };
      const calPanel = el('div', 'cal-panel');
      const btnCalToggle = el('button', 'sm', '校准 / 限流');
      btnCalToggle.onclick = () => calPanel.classList.toggle('open');
      const btnDel = el('button', 'sm danger', '删除');
      btnDel.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}`, { method: 'DELETE' });
        toast(`已删除 ${id}`);
        refresh();
      };
      actions.append(btnRef, btnCalToggle, btnDel);
      card.append(actions);

      const calRow = el('div', 'row');
      calRow.style.marginBottom = '8px';
      const in5h = document.createElement('input');
      in5h.type = 'number'; in5h.min = '0'; in5h.max = '100'; in5h.placeholder = '5h %';
      const inWk = document.createElement('input');
      inWk.type = 'number'; inWk.min = '0'; inWk.max = '100'; inWk.placeholder = '周 %';
      calRow.append(in5h, inWk);
      const calBtns = el('div', 'card-actions');
      const bSaveCal = el('button', 'sm primary', '保存百分比');
      bSaveCal.onclick = async () => {
        const body = {};
        if (in5h.value !== '') body.five_hour_pct = Number(in5h.value);
        if (inWk.value !== '') body.weekly_pct = Number(inWk.value);
        await fetch(`/_api/pools/${encodeURIComponent(id)}/calibrate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        toast(`已校准 ${id}`);
        refresh();
      };
      const bThrottle = el('button', 'sm', '标记 5h 限流');
      bThrottle.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}/calibrate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ throttled_minutes: 300 }) });
        toast(`已标记 ${id} 限流 5 小时`);
        refresh();
      };
      const bReset = el('button', 'sm', '重置/清冷却');
      bReset.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}/calibrate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reset: true }) });
        toast(`已重置 ${id}`);
        refresh();
      };
      calBtns.append(bSaveCal, bThrottle, bReset);
      calPanel.append(calRow, calBtns);
      card.append(calPanel);

      poolsEl.append(card);
    }
    const tierBody = document.querySelector('#tiers tbody');
    tierBody.replaceChildren();
    for (const [tname, rec] of Object.entries(data.tier_recommendations || {})) {
      const sel = rec.selected;
      const tr = el('tr');
      tr.append(
        el('td', 'mono', 'auto:' + tname),
        el('td', 'mono', sel ? `${sel.pool_id} / ${sel.model}` : 'NONE (503)'),
        el('td', 'mono', sel ? sel.score : '-'),
        el('td', 'meta', sel ? sel.reason : 'All candidates exhausted or cooling down')
      );
      tierBody.append(tr);
    }
    const evBody = document.querySelector('#events tbody');
    evBody.replaceChildren();
    for (const ev of (data.recent_events || []).slice(0, 20)) {
      const cls = ev.status_code >= 500 ? 'err' : ev.status_code >= 400 ? 'warn' : 'ok';
      const tr = el('tr');
      const tdStatus = el('td');
      tdStatus.append(el('span', 'badge ' + cls, ev.status_code));
      tr.append(
        el('td', 'mono', ev.ts_iso),
        el('td', 'mono', ev.protocol),
        el('td', 'mono', ev.tier),
        el('td', 'mono', `${ev.pool_id} / ${ev.upstream_model}`),
        tdStatus,
        el('td', 'mono', `${ev.prompt_tokens}/${ev.completion_tokens}`),
        el('td', 'mono', `${Math.round(ev.latency_ms)}ms`)
      );
      evBody.append(tr);
    }
  } catch (e) {
    document.getElementById('updated').textContent = 'Refresh error: ' + e;
  }
}
refresh();
setInterval(refresh, 8000);
</script>
</body>
</html>
"""

"""Zero-build embedded Web Dashboard served at GET /_dashboard (XSS-safe DOM rendering)."""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>quota-router Dashboard</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8;
    --green: #22c55e; --amber: #f59e0b; --red: #ef4444; --blue: #38bdf8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 20px; }
  header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px; flex-wrap: wrap; gap: 12px; }
  h1 { margin: 0; font-size: 20px; font-weight: 600; }
  .meta { color: var(--muted); font-size: 13px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 16px; margin-bottom: 20px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
  .card h2 { margin: 0 0 10px; font-size: 15px; display: flex; justify-content: space-between; align-items: center; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
  .ok { background: rgba(34,197,94,.18); color: var(--green); }
  .warn { background: rgba(245,158,11,.18); color: var(--amber); }
  .err { background: rgba(239,68,68,.18); color: var(--red); }
  .bar-row { margin: 8px 0; }
  .bar-label { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .bar-track { height: 8px; background: #0f172a; border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; transition: width .3s ease; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 500; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .section-title { font-size: 15px; margin: 18px 0 10px; color: var(--blue); }
</style>
</head>
<body>
<header>
  <h1>quota-router &middot; Live Dashboard</h1>
  <div class="meta" id="updated">Loading...</div>
</header>
<div class="section-title">Subscription &amp; API Pools</div>
<div class="grid" id="pools"></div>
<div class="section-title">Tier Recommendations</div>
<div class="card"><table id="tiers"><thead><tr><th>Tier</th><th>Recommended</th><th>Score</th><th>Reason</th></tr></thead><tbody></tbody></table></div>
<div class="section-title">Recent Requests (Sanitized)</div>
<div class="card"><table id="events"><thead><tr><th>Time</th><th>Protocol</th><th>Tier</th><th>Pool / Model</th><th>Status</th><th>Tokens</th><th>Latency</th></tr></thead><tbody></tbody></table></div>
<script>
function barColor(pct) { return pct >= 85 ? 'var(--red)' : pct >= 65 ? 'var(--amber)' : 'var(--green)'; }
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = String(text);
  return node;
}
async function refresh() {
  try {
    const res = await fetch('/_status');
    const data = await res.json();
    document.getElementById('updated').textContent = `Updated: ${data.now_utc} | Cooldowns: ${(data.cooldowns || []).length}`;
    const poolsEl = document.getElementById('pools');
    poolsEl.replaceChildren();
    for (const [id, p] of Object.entries(data.pools || {})) {
      const snap = p.snapshot || {};
      const badgeCls = snap.ok ? (snap.throttled_until ? 'warn' : 'ok') : 'err';
      const badgeTxt = snap.ok ? (snap.throttled_until ? 'throttled' : snap.source || 'ok') : 'error';
      const card = el('div', 'card');
      const h2 = el('h2');
      h2.append(el('span', '', p.display_name || id), el('span', 'badge ' + badgeCls, badgeTxt));
      card.append(h2);
      const burn = Number(p.burn_rate_5h_pct_per_hour || 0).toFixed(2);
      card.append(el('div', 'meta mono', `${id} · 5h burn: ${burn}%/h`));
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
setInterval(refresh, 5000);
</script>
</body>
</html>
"""

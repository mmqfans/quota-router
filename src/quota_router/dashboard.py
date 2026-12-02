"""Zero-build interactive Web Console served at GET /_dashboard (XSS-safe DOM rendering)."""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN" class="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>quota-router · 本地控制台</title>
<style>
  :root {
    --obsidian: #090D16;
    --chrome: #0B101B;
    --card: #111827;
    --elevated: #161F30;
    --recessed: #0A0F1A;
    --footer-bg: #0D1320;
    --border: rgba(255, 255, 255, 0.08);
    --border-strong: rgba(255, 255, 255, 0.12);
    --text: #E2E8F0;
    --text-bright: #F8FAFC;
    --text-secondary: #CBD5E1;
    --muted: #94A3B8;
    --dim: #64748B;
    --cyan: #38BDF8;
    --cyan-hover: #7DD3FC;
    --green: #22C55E;
    --amber: #F59E0B;
    --red: #F43F5E;
    --shadow-card: inset 0 1px 0 0 rgba(255, 255, 255, 0.04), 0 1px 2px 0 rgba(0, 0, 0, 0.45);
    --shadow-modal: 0 24px 64px -12px rgba(0, 0, 0, 0.85), inset 0 1px 0 0 rgba(255, 255, 255, 0.05);
    --shadow-cyan: 0 0 16px -2px rgba(56, 189, 248, 0.45);
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    min-height: 100vh;
    background: var(--obsidian);
    color: var(--text);
    font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  ::selection { background: rgba(56, 189, 248, 0.22); color: var(--cyan); }
  .shell {
    max-width: 1360px;
    margin: 0 auto;
    padding: 20px 24px 36px;
    display: flex;
    flex-direction: column;
    gap: 20px;
  }
  .mono {
    font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-variant-numeric: tabular-nums;
  }

  /* Header */
  header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 14px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--border);
  }
  h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: var(--text-bright);
  }
  .meta { color: var(--muted); font-size: 12px; }
  .meta-line { margin-top: 4px; font-size: 12px; color: var(--muted); }
  .toolbar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }

  /* Buttons */
  button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    background: rgba(255, 255, 255, 0.04);
    color: var(--text-secondary);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 12px;
    font-weight: 500;
    font-family: inherit;
    cursor: pointer;
    transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease, box-shadow 140ms ease;
    white-space: nowrap;
  }
  button:hover {
    background: rgba(255, 255, 255, 0.08);
    border-color: var(--border-strong);
    color: #fff;
  }
  button.surface {
    background: var(--card);
    border-color: var(--border);
    color: var(--text);
  }
  button.surface:hover {
    background: var(--elevated);
    border-color: var(--border-strong);
  }
  button.primary {
    background: var(--cyan);
    border-color: var(--cyan);
    color: var(--obsidian);
    font-weight: 600;
    box-shadow: var(--shadow-cyan);
  }
  button.primary:hover {
    background: var(--cyan-hover);
    border-color: var(--cyan-hover);
    color: var(--obsidian);
  }
  button.warn-btn {
    background: rgba(245, 158, 11, 0.14);
    border-color: rgba(245, 158, 11, 0.32);
    color: var(--amber);
  }
  button.warn-btn:hover {
    background: rgba(245, 158, 11, 0.24);
    color: #FCD34D;
  }
  button.danger-soft {
    background: rgba(244, 63, 94, 0.14);
    border-color: rgba(244, 63, 94, 0.32);
    color: var(--red);
  }
  button.danger-soft:hover {
    background: rgba(244, 63, 94, 0.24);
    color: #FDA4AF;
  }
  button.danger-ghost {
    background: transparent;
    border-color: transparent;
    color: var(--muted);
  }
  button.danger-ghost:hover {
    background: rgba(244, 63, 94, 0.12);
    border-color: rgba(244, 63, 94, 0.25);
    color: var(--red);
  }
  button.sm { padding: 5px 10px; font-size: 12px; border-radius: 6px; }
  button.xs { padding: 5px 8px; font-size: 11px; border-radius: 6px; }

  /* Badges & Dots */
  .badge {
    display: inline-flex;
    align-items: center;
    font-size: 10px;
    line-height: 1.2;
    padding: 3px 7px;
    border-radius: 5px;
    font-weight: 600;
    letter-spacing: 0.01em;
    border: 1px solid transparent;
  }
  .badge.ok { background: rgba(34, 197, 94, 0.12); color: var(--green); border-color: rgba(34, 197, 94, 0.26); }
  .badge.info { background: rgba(56, 189, 248, 0.12); color: var(--cyan); border-color: rgba(56, 189, 248, 0.28); }
  .badge.payg { background: rgba(168, 85, 247, 0.14); color: #C084FC; border-color: rgba(168, 85, 247, 0.32); }
  .badge.warn { background: rgba(245, 158, 11, 0.15); color: var(--amber); border-color: rgba(245, 158, 11, 0.30); }
  .badge.err { background: rgba(244, 63, 94, 0.15); color: var(--red); border-color: rgba(244, 63, 94, 0.30); }
  .dot { width: 8px; height: 8px; border-radius: 999px; flex-shrink: 0; }
  .dot.ok { background: var(--green); }
  .dot.info { background: var(--cyan); }
  .dot.payg { background: #C084FC; }
  .dot.warn { background: var(--amber); }
  .dot.err { background: var(--red); }
  .payg-metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .payg-tile {
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.06);
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .payg-tile-label { font-size: 11px; color: var(--muted); }
  .payg-tile-val { font-size: 14px; font-weight: 600; color: var(--text-bright); }
  .payg-tile-sub { font-size: 11px; color: var(--dim); }
  .payg-model-box {
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.07);
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .payg-model-row { display: flex; align-items: center; gap: 8px; }
  .payg-model-row select { flex: 1; padding: 6px 8px; font-size: 12px; }

  /* Preference Slider Card */
  .pref-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 18px;
    flex-wrap: wrap;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 20px;
    box-shadow: var(--shadow-card);
  }
  .pref-head { display: flex; flex-direction: column; gap: 3px; }
  .pref-title-row { display: flex; align-items: center; gap: 8px; }
  .pref-title { font-size: 13px; font-weight: 600; color: var(--text-bright); }
  .pref-pill {
    font-size: 11px;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 6px;
    background: rgba(56, 189, 248, 0.15);
    color: var(--cyan);
    border: 1px solid rgba(56, 189, 248, 0.32);
    box-shadow: var(--shadow-cyan);
  }
  .pref-control {
    flex: 1;
    min-width: 260px;
    max-width: 560px;
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .pref-end { font-size: 12px; color: var(--text-secondary); white-space: nowrap; }
  .pref-end span { color: var(--dim); font-size: 11px; }
  .slider-wrap {
    position: relative;
    flex: 1;
    height: 24px;
    display: flex;
    align-items: center;
  }
  .slider-track {
    width: 100%;
    height: 4px;
    border-radius: 999px;
    background: #1E293B;
    position: relative;
    overflow: hidden;
  }
  .slider-fill {
    position: absolute;
    top: 0;
    bottom: 0;
    background: var(--cyan);
    box-shadow: var(--shadow-cyan);
    left: 50%;
    width: 0%;
  }
  .slider-zero {
    position: absolute;
    left: 50%;
    transform: translateX(-50%);
    width: 2px;
    height: 10px;
    background: #475569;
    pointer-events: none;
  }
  input[type=range].pref-range {
    -webkit-appearance: none;
    appearance: none;
    position: absolute;
    inset: 0;
    width: 100%;
    margin: 0;
    background: transparent;
    cursor: pointer;
    z-index: 2;
  }
  input[type=range].pref-range::-webkit-slider-thumb {
    -webkit-appearance: none;
    appearance: none;
    width: 14px;
    height: 14px;
    border-radius: 999px;
    background: var(--cyan);
    border: 2px solid #F8FAFC;
    box-shadow: 0 0 12px rgba(56, 189, 248, 0.75);
    transition: transform 140ms ease;
  }
  input[type=range].pref-range::-webkit-slider-thumb:hover { transform: scale(1.15); }
  input[type=range].pref-range::-moz-range-thumb {
    width: 14px;
    height: 14px;
    border-radius: 999px;
    background: var(--cyan);
    border: 2px solid #F8FAFC;
    box-shadow: 0 0 12px rgba(56, 189, 248, 0.75);
  }

  /* Section Headings */
  .section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 12px;
  }
  .section-title {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--text-bright);
  }

  /* Pool Cards Grid */
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
    gap: 16px;
    align-items: start;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    box-shadow: var(--shadow-card);
  }
  .pool-card {
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .pool-card.is-warn { border-color: rgba(245, 158, 11, 0.35); }
  .pool-card.is-err { border-color: rgba(244, 63, 94, 0.35); }
  .pool-head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 10px;
  }
  .pool-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .pool-name { margin: 0; font-size: 14px; font-weight: 600; color: var(--text-bright); }
  .pool-id { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .meta-strip {
    padding: 7px 10px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.06);
    font-size: 11px;
    color: var(--muted);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
  }

  /* Quota Progress Bars */
  .bars { display: flex; flex-direction: column; gap: 10px; }
  .bar-row { display: flex; flex-direction: column; gap: 5px; }
  .bar-label {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    font-size: 12px;
    color: var(--text-secondary);
  }
  .bar-label-left {
    min-width: 0;
    display: flex;
    align-items: baseline;
    gap: 6px;
    flex-wrap: wrap;
  }
  .bar-reset {
    font-size: 11px;
    color: var(--dim);
    white-space: nowrap;
  }
  .bar-reset.is-warn { color: var(--amber); }
  .bar-pct { font-weight: 500; flex-shrink: 0; }
  .bar-track {
    height: 6px;
    background: rgba(30, 41, 59, 0.9);
    border-radius: 999px;
    overflow: hidden;
  }
  .bar-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 280ms ease;
  }

  /* Recommendation Box & Pareto Table */
  .rec-box {
    padding: 12px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    font-size: 12px;
  }
  .rec-box.is-fast { border-color: rgba(244, 63, 94, 0.28); }
  .model-compare {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .model-col {
    padding: 8px 10px;
    border-radius: 7px;
    background: rgba(17, 24, 39, 0.75);
    border: 1px solid rgba(255, 255, 255, 0.06);
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
  }
  .model-col.is-rec {
    border-color: rgba(56, 189, 248, 0.24);
    background: rgba(56, 189, 248, 0.05);
  }
  .model-col-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    font-size: 11px;
    color: var(--muted);
  }
  .model-col-body {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    min-width: 0;
  }
  .model-name-val {
    font-size: 12px;
    font-weight: 600;
    color: var(--text-bright);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .model-col.is-rec .model-name-val { color: var(--cyan); }
  .switch-btn {
    padding: 3px 8px;
    font-size: 11px;
    border-radius: 6px;
    flex-shrink: 0;
  }
  .switch-btn.is-synced {
    background: rgba(34, 197, 94, 0.12);
    border-color: rgba(34, 197, 94, 0.26);
    color: var(--green);
    cursor: default;
    box-shadow: none;
  }
  .rec-meta { font-size: 11px; color: var(--muted); }
  .pareto-details {
    margin-top: 4px;
    padding-top: 8px;
    border-top: 1px solid var(--border);
  }
  .pareto-details summary {
    cursor: pointer;
    font-size: 11px;
    font-weight: 500;
    color: var(--text-secondary);
    list-style: none;
    user-select: none;
  }
  .pareto-details summary::-webkit-details-marker { display: none; }
  .pareto-table {
    width: 100%;
    border-collapse: collapse;
    margin-top: 8px;
    font-size: 11px;
  }
  .pareto-table th {
    padding: 4px 4px 6px;
    color: var(--dim);
    font-weight: 500;
    border-bottom: 1px solid var(--border);
    text-align: right;
  }
  .pareto-table th:first-child, .pareto-table td:first-child { text-align: left; }
  .pareto-table td {
    padding: 6px 4px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.05);
    text-align: right;
    color: var(--text);
  }
  .pareto-table tr:last-child td { border-bottom: none; }
  .pareto-table tr.is-selected td:first-child { color: var(--cyan); font-weight: 600; }
  .pareto-table tr.is-dim td { color: var(--dim); }

  /* Card Footer & Inline Calibration Drawer */
  .card-footer {
    padding-top: 12px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .card-actions-left { display: flex; gap: 6px; flex-wrap: wrap; }
  .cal-panel {
    display: none;
    padding: 12px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(245, 158, 11, 0.25);
    flex-direction: column;
    gap: 10px;
  }
  .cal-panel.open { display: flex; }
  .cal-inputs { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .cal-inputs label { display: block; font-size: 11px; color: var(--muted); margin-bottom: 4px; }
  .cal-btns { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }

  /* Telemetry Tables */
  .table-wrap { overflow-x: auto; }
  table.data-table { width: 100%; border-collapse: collapse; font-size: 12px; }
  table.data-table th {
    text-align: left;
    padding: 0 12px 10px 0;
    color: var(--muted);
    font-size: 11px;
    font-weight: 500;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  table.data-table td {
    padding: 10px 12px 10px 0;
    border-bottom: 1px solid rgba(255, 255, 255, 0.05);
    vertical-align: middle;
  }
  table.data-table tbody tr:last-child td { border-bottom: none; }
  table.data-table tbody tr:hover { background: rgba(255, 255, 255, 0.02); }
  table.data-table tbody tr.row-warn { background: rgba(245, 158, 11, 0.03); }
  .num-col { text-align: right !important; }
  .nowrap { white-space: nowrap; }

  /* Modals */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(5, 8, 15, 0.78);
    backdrop-filter: blur(4px);
    -webkit-backdrop-filter: blur(4px);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 50;
    padding: 16px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--card);
    border: 1px solid rgba(255, 255, 255, 0.09);
    border-radius: 10px;
    width: 100%;
    max-width: 680px;
    max-height: 92vh;
    display: flex;
    flex-direction: column;
    box-shadow: var(--shadow-modal);
    overflow: hidden;
  }
  .modal-head {
    padding: 18px 20px 14px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
  }
  .modal-head h3 { margin: 0; font-size: 16px; font-weight: 600; color: var(--text-bright); }
  .modal-head p { margin: 4px 0 0; font-size: 12px; color: var(--muted); }
  .modal-close {
    width: 28px;
    height: 28px;
    padding: 0;
    border-radius: 6px;
    border-color: transparent;
    background: transparent;
    color: var(--muted);
    font-size: 16px;
  }
  .modal-body {
    padding: 16px 20px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .modal-foot {
    padding: 14px 20px;
    background: var(--footer-bg);
    border-top: 1px solid var(--border);
    display: flex;
    justify-content: flex-end;
    gap: 10px;
  }

  /* Form Controls */
  .seg-tabs {
    padding: 4px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.07);
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 4px;
  }
  .seg-tabs button {
    border-radius: 6px;
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    padding: 7px 10px;
  }
  .seg-tabs button:hover { color: var(--text); background: rgba(255, 255, 255, 0.03); }
  .seg-tabs button.active-cyan {
    background: rgba(56, 189, 248, 0.15);
    border-color: rgba(56, 189, 248, 0.35);
    color: var(--cyan);
    box-shadow: var(--shadow-cyan);
  }
  .seg-tabs button.active-subtle {
    background: rgba(255, 255, 255, 0.08);
    border-color: rgba(255, 255, 255, 0.12);
    color: var(--text-bright);
  }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  @media (max-width: 600px) { .grid-2 { grid-template-columns: 1fr; } }
  .field label {
    display: block;
    font-size: 12px;
    font-weight: 500;
    color: var(--text-secondary);
    margin-bottom: 6px;
  }
  input[type=text], input[type=password], input[type=number], select {
    width: 100%;
    padding: 8px 11px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.1);
    color: var(--text-bright);
    border-radius: 8px;
    font-size: 12px;
    font-family: inherit;
    outline: none;
    transition: border-color 140ms ease;
  }
  input[type=text]:focus, input[type=password]:focus, input[type=number]:focus {
    border-color: var(--cyan);
  }
  input::placeholder { color: var(--dim); }
  .inline-row { display: flex; gap: 8px; align-items: center; }
  .inline-row > input { flex: 1; }
  .detect-btn {
    background: var(--elevated);
    border-color: rgba(255, 255, 255, 0.1);
    color: var(--cyan);
    padding: 8px 12px;
  }
  .detect-btn:hover { background: rgba(255, 255, 255, 0.1); color: var(--cyan-hover); }
  .sec-banner {
    background: rgba(245, 158, 11, 0.08);
    border: 1px solid rgba(245, 158, 11, 0.25);
    color: rgba(253, 230, 138, 0.92);
    border-radius: 8px;
    padding: 11px 12px;
    font-size: 11px;
    line-height: 1.55;
    display: flex;
    align-items: flex-start;
    gap: 10px;
  }
  .sec-banner code { color: var(--amber); font-family: "JetBrains Mono", ui-monospace, monospace; }
  .tier-chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .tier-chip {
    padding: 5px 12px;
    border-radius: 999px;
    background: var(--recessed);
    border: 1px solid var(--border);
    color: var(--muted);
    font-size: 12px;
    cursor: pointer;
    user-select: none;
  }
  .tier-chip.active {
    background: rgba(56, 189, 248, 0.15);
    border-color: rgba(56, 189, 248, 0.42);
    color: var(--cyan);
  }
  .model-tags-box {
    width: 100%;
    padding: 6px 8px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.1);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .model-tags-box:focus-within { border-color: var(--cyan); }
  .model-tag {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 8px;
    border-radius: 6px;
    background: var(--elevated);
    border: 1px solid rgba(255, 255, 255, 0.1);
    font-size: 11px;
    color: var(--text);
  }
  .model-tag button {
    padding: 0 2px;
    border: none;
    background: transparent;
    color: var(--muted);
    font-size: 13px;
    line-height: 1;
  }
  .model-tag button:hover { color: #fff; background: transparent; }
  .model-tags-input {
    flex: 1;
    min-width: 150px;
    border: none !important;
    background: transparent !important;
    padding: 4px !important;
  }
  .adv-details summary {
    cursor: pointer;
    font-size: 12px;
    color: var(--muted);
    user-select: none;
  }
  .adv-panel {
    margin-top: 8px;
    padding: 12px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid rgba(255, 255, 255, 0.07);
  }
  .discover-item {
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--recessed);
    border: 1px solid var(--border);
    margin-bottom: 8px;
  }
  .discover-item label {
    display: flex;
    gap: 10px;
    align-items: flex-start;
    cursor: pointer;
  }
  .empty-state {
    padding: 24px;
    text-align: center;
    color: var(--muted);
    font-size: 12px;
  }

  /* Toast */
  .toast {
    position: fixed;
    bottom: 20px;
    right: 20px;
    background: var(--elevated);
    border: 1px solid rgba(56, 189, 248, 0.45);
    color: var(--text-bright);
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 12px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.55);
    display: none;
    z-index: 60;
  }
  .toast.show { display: block; }
</style>
</head>
<body>
<div class="shell">
  <header>
    <div>
      <h1>quota-router &middot; 本地控制台</h1>
      <div class="meta-line mono" id="updated">Loading...</div>
    </div>
    <div class="toolbar">
      <button type="button" class="surface" id="btn-discover">扫描本机已有配置</button>
      <button type="button" class="surface" id="btn-refresh-all">刷新全部额度</button>
      <button type="button" class="primary" id="btn-add">+ 添加套餐</button>
    </div>
  </header>

  <section class="pref-bar">
    <div class="pref-head">
      <div class="pref-title-row">
        <span class="pref-title">模型偏好滑块</span>
        <span class="pref-pill mono" id="pref-val">0.0</span>
      </div>
      <div class="meta">仅影响推荐权衡，绝不覆盖安全限流与撞墙保护</div>
    </div>

    <div class="pref-control">
      <span class="pref-end">省额度 <span class="mono">(-1.0)</span></span>
      <div class="slider-wrap">
        <div class="slider-track">
          <div class="slider-fill" id="pref-fill"></div>
        </div>
        <span class="slider-zero"></span>
        <input type="range" class="pref-range" id="pref-slider" min="-1.0" max="1.0" step="0.1" value="0.0" aria-label="模型偏好滑块" />
      </div>
      <span class="pref-end">优先质量 <span class="mono">(+1.0)</span></span>
    </div>

    <div>
      <button type="button" class="sm" id="btn-pref-reset">重置默认</button>
    </div>
  </section>

  <section>
    <div class="section-head">
      <h2 class="section-title">套餐与额度池</h2>
      <span class="meta mono" id="pools-summary">0 个池</span>
    </div>
    <div class="grid" id="pools"></div>
  </section>

  <section id="payg-section" style="display:none;">
    <div class="section-head">
      <h2 class="section-title">API 按量计价</h2>
      <span class="meta mono" id="payg-summary">0 个 API</span>
    </div>
    <div class="grid" id="payg-pools"></div>
  </section>

  <section class="card">
    <div class="section-head">
      <h2 class="section-title">档位实时推荐 (Tier Recommendations)</h2>
      <span class="meta mono" id="tiers-summary">0 个路由档位</span>
    </div>
    <div class="table-wrap">
      <table class="data-table" id="tiers">
        <thead>
          <tr>
            <th>档位</th>
            <th>当前推荐</th>
            <th class="num-col">综合分</th>
            <th>决策依据</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <div class="section-head">
      <h2 class="section-title">近期路由记录（已脱敏）</h2>
      <span class="meta mono" id="events-summary">最近 0 条请求</span>
    </div>
    <div class="table-wrap">
      <table class="data-table" id="events">
        <thead>
          <tr>
            <th>时间</th>
            <th>协议</th>
            <th>档位</th>
            <th>套餐 / 模型</th>
            <th>状态</th>
            <th class="num-col">Tokens</th>
            <th class="num-col">耗时</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </section>
</div>

<!-- Guided Add Pool Modal -->
<div class="modal-backdrop" id="modal-add">
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="modal-add-title">
    <div class="modal-head">
      <div>
        <h3 id="modal-add-title">添加套餐</h3>
        <p>无需了解底层探针类型，系统将自动匹配协议与额度采集方式</p>
      </div>
      <button type="button" class="modal-close" id="btn-close-add" aria-label="关闭弹窗">&times;</button>
    </div>

    <div class="modal-body">
      <div class="seg-tabs">
        <button type="button" id="tab-api" class="active-cyan">我有 API 地址和 Key</button>
        <button type="button" id="tab-closed">客户端 / 网页订阅（无 API Key）</button>
      </div>

      <div class="grid-2">
        <div class="field">
          <label for="f-id">套餐标识 (英文 ID)</label>
          <input type="text" class="mono" id="f-id" placeholder="例如: volcengine_ark" />
        </div>
        <div class="field">
          <label for="f-name">显示名称</label>
          <input type="text" id="f-name" placeholder="例如: 主力编码套餐" />
        </div>
      </div>

      <div id="section-api" style="display:flex;flex-direction:column;gap:14px;">
        <div class="field">
          <label for="f-url">API Base URL</label>
          <div class="inline-row">
            <input type="text" class="mono" id="f-url" placeholder="https://api.example.com/v1" />
            <button type="button" class="detect-btn" id="btn-detect">自动检测协议与模型</button>
          </div>
          <div class="meta mono" id="detect-msg" style="margin-top:6px;">系统会自动识别协议并匹配最合适的额度采集方式，若无官方查询接口将自动启用本地统计与 429 感知。</div>
        </div>

        <div class="sec-banner">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#F59E0B" stroke-width="1.8" style="flex-shrink:0;margin-top:1px;">
            <path stroke-linecap="round" stroke-linejoin="round" d="M12 3l7 4v5c0 5-3.5 8.5-7 9-3.5-.5-7-4-7-9V7l7-4z"/>
            <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v4m0 4h.01"/>
          </svg>
          <div>
            <strong>安全提示：</strong>强烈建议使用「环境变量 / .env 引用」方式，尽量不要在网页中直接粘贴或暴露你的 API Key。若选择粘贴，后端仅会写入本机 <code>0600</code> 权限的 <code>~/.config/quota-router/.env</code>，绝不写入 <code>config.toml</code> 且永不回显。
          </div>
        </div>

        <div class="seg-tabs">
          <button type="button" id="cred-ref-btn" class="active-subtle">引用方式（强烈推荐）</button>
          <button type="button" id="cred-paste-btn">直接粘贴 Key（仅存本机 .env）</button>
        </div>

        <div id="cred-ref-box" class="grid-2">
          <div class="field">
            <label for="f-env">环境变量名</label>
            <input type="text" class="mono" id="f-env" placeholder="例如: PROVIDER_A_API_KEY" />
          </div>
          <div class="field">
            <label for="f-envfile">可选 .env 文件路径</label>
            <input type="text" class="mono" id="f-envfile" placeholder="~/.config/quota-router/.env" />
          </div>
        </div>
        <div id="cred-paste-box" class="field" style="display:none;">
          <label for="f-secret">API Key（仅写入本机 0600 权限 .env，保存后页面自动清空）</label>
          <input type="password" class="mono" id="f-secret" placeholder="输入后将自动绑定到环境变量引用" autocomplete="off" />
        </div>

        <div class="field">
          <label for="f-models">可用模型（输入模型 ID 回车或逗号分隔，自动检测后会自动填充）</label>
          <div class="model-tags-box" id="model-tags-box">
            <input type="text" class="mono model-tags-input" id="f-models" placeholder="输入模型 ID 回车添加..." />
          </div>
        </div>
      </div>

      <div id="section-closed" style="display:none;flex-direction:column;gap:12px;">
        <div class="meta">适用于无公开 API 的桌面 App / 网页 / OAuth 订阅。添加后可通过 MCP/Skill 参与统一派单，并在卡片上随时校准余量或一键标记限流。</div>
        <div class="field">
          <label for="f-hint">使用备注（可选）</label>
          <input type="text" id="f-hint" placeholder="例如: 复杂多文件任务优先使用" />
        </div>
      </div>

      <div class="field">
        <label>加入调度档位</label>
        <div class="tier-chips" id="f-tiers"></div>
      </div>

      <div class="field">
        <label for="f-expires">套餐到期日（可选，ISO 格式，如 2099-12-31T23:59:59+00:00）</label>
        <input type="text" class="mono" id="f-expires" placeholder="留空表示按周期自动续费" />
      </div>

      <details class="adv-details">
        <summary>▸ 高级选项（自定义 CLI 额度查询命令）</summary>
        <div class="adv-panel">
          <div class="field">
            <label for="f-probecmd">CLI 额度探针命令（可选，留空由系统自动选择）</label>
            <input type="text" class="mono" id="f-probecmd" placeholder="例如: quota-probe --provider custom --json" />
          </div>
        </div>
      </details>
    </div>

    <div class="modal-foot">
      <button type="button" id="btn-cancel-add">取消</button>
      <button type="button" class="primary" id="btn-save-pool">保存并立即生效</button>
    </div>
  </div>
</div>

<!-- Auto-Discover Modal -->
<div class="modal-backdrop" id="modal-discover">
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="modal-discover-title">
    <div class="modal-head">
      <div>
        <h3 id="modal-discover-title">本机自动发现（只读扫描，绝不读取明文 Key）</h3>
        <p>已扫描常见 Harness 配置与环境变量名，勾选需要纳入统一调度的套餐即可一键导入</p>
      </div>
      <button type="button" class="modal-close" id="btn-close-discover" aria-label="关闭弹窗">&times;</button>
    </div>
    <div class="modal-body">
      <div id="discover-list"></div>
    </div>
    <div class="modal-foot">
      <button type="button" id="btn-cancel-discover">关闭</button>
      <button type="button" class="primary" id="btn-import-discover">导入选中套餐</button>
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
let selectedTiers = new Set(['long', 'fast']);
let modelTags = [];
let discoveredItems = [];
let openCalPools = new Set();

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 3200);
}
let clockOffsetMs = 0;
let refreshTimer = null;

function barColor(pct) { return pct >= 85 ? 'var(--red)' : pct >= 65 ? 'var(--amber)' : 'var(--green)'; }
function windowLabel(wname) {
  if (wname === 'five_hour') return '5小时窗口';
  if (wname === 'weekly') return '周窗口';
  if (wname === 'monthly') return '月窗口';
  return wname;
}
function pad2(n) { return String(n).padStart(2, '0'); }
function _isValidCalendarDate(y, m, d) {
  if (m < 1 || m > 12 || d < 1 || d > 31) return false;
  const u = new Date(Date.UTC(y, m - 1, d));
  return u.getUTCFullYear() === y && (u.getUTCMonth() + 1) === m && u.getUTCDate() === d;
}
function parseIsoSafe(raw) {
  if (typeof raw !== 'string') return null;
  if (raw.length > 64 || /[\\x00-\\x1f\\x7f]/.test(raw)) return null;
  const s = raw.trim();
  if (!s) return null;
  const dateOnly = /^(\\d{4})-(\\d{2})-(\\d{2})$/.exec(s);
  if (dateOnly) {
    const y = Number(dateOnly[1]), m = Number(dateOnly[2]), d = Number(dateOnly[3]);
    if (!_isValidCalendarDate(y, m, d)) return null;
    return new Date(y, m - 1, d, 23, 59, 59);
  }
  const fullIso = /^(\\d{4})-(\\d{2})-(\\d{2})T\\d{2}:\\d{2}(?::\\d{2}(?:\\.\\d+)?)?(?:Z|[+-]\\d{2}:?\\d{2})$/i.exec(s);
  if (!fullIso) return null;
  const y = Number(fullIso[1]), m = Number(fullIso[2]), d = Number(fullIso[3]);
  if (!_isValidCalendarDate(y, m, d)) return null;
  const dt = new Date(s);
  return Number.isFinite(dt.getTime()) ? dt : null;
}
function syncClockOffset(nowUtcRaw) {
  const dt = parseIsoSafe(nowUtcRaw);
  if (dt && Number.isFinite(dt.getTime())) {
    clockOffsetMs = dt.getTime() - Date.now();
  } else {
    clockOffsetMs = 0;
  }
}
function formatResetTitle(dt, rawIso, isStale) {
  let localStr;
  try {
    localStr = new Intl.DateTimeFormat(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      timeZoneName: 'short',
    }).format(dt);
  } catch (_e) {
    localStr = dt.toLocaleString();
  }
  const safeIso = typeof rawIso === 'string' ? rawIso.replace(/[\\x00-\\x1f\\x7f]/g, '').trim().slice(0, 40) : '';
  const staleNote = isStale ? ' · 数据已过期' : '';
  return safeIso ? `${localStr} (${safeIso})${staleNote}` : `${localStr}${staleNote}`;
}
function formatWindowReset(w, snap, wname, nowMs) {
  const nowRef = Number.isFinite(nowMs) ? nowMs : (Date.now() + clockOffsetMs);
  const nowYear = new Date(nowRef).getFullYear();
  const dt = w && w.resets_at ? parseIsoSafe(w.resets_at) : null;
  if (dt) {
    const diffSec = Math.floor((dt.getTime() - nowRef) / 1000);
    const sameYear = dt.getFullYear() === nowYear;
    const dateStr = sameYear
      ? `${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())}`
      : `${dt.getFullYear()}-${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())}`;
    const timeStr = `${pad2(dt.getHours())}:${pad2(dt.getMinutes())}`;
    const title = formatResetTitle(dt, w.resets_at, Boolean(w.stale));
    if (diffSec <= -300) return { text: '待刷新', title, warn: true };
    if (diffSec <= 0) return { text: '即将刷新', title, warn: false };
    if (diffSec < 60) return { text: `<1m后 · ${timeStr}`, title, warn: false };
    if (diffSec < 3600) {
      const mins = Math.floor(diffSec / 60);
      return { text: `${mins}m后 · ${timeStr}`, title, warn: false };
    }
    if (diffSec < 86400) {
      const hrs = Math.floor(diffSec / 3600);
      const mins = Math.floor((diffSec % 3600) / 60);
      const rel = mins > 0 ? `${hrs}h${mins}m后` : `${hrs}h后`;
      return { text: `${rel} · ${timeStr}`, title, warn: false };
    }
    const days = Math.floor(diffSec / 86400);
    const hrs = Math.floor((diffSec % 86400) / 3600);
    const rel = hrs > 0 ? `${days}d${hrs}h` : `${days}d`;
    return { text: `${dateStr} ${timeStr} (${rel})`, title, warn: false };
  }
  if (wname === 'monthly' && snap && snap.expires_at) {
    const expDt = parseIsoSafe(snap.expires_at);
    if (expDt) {
      const sameYear = expDt.getFullYear() === nowYear;
      const dateStr = sameYear
        ? `${pad2(expDt.getMonth() + 1)}-${pad2(expDt.getDate())}`
        : `${expDt.getFullYear()}-${pad2(expDt.getMonth() + 1)}-${pad2(expDt.getDate())}`;
      const title = formatResetTitle(expDt, snap.expires_at, false);
      if (expDt.getTime() <= nowRef) {
        return { text: `周期已到期 ${dateStr}`, title, warn: true };
      }
      return { text: `周期至 ${dateStr}`, title, warn: false };
    }
  }
  if (w && w.reset_mode === 'rolling_idle') {
    return { text: '闲置滚动', title: '滚动窗口当前处于闲置态，下次请求后开始计时', warn: false };
  }
  return { text: '未提供刷新时间', title: '上游探针未返回该窗口的刷新时间', warn: false };
}
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function updateSliderVisual(val) {
  const num = Number(val);
  const pill = document.getElementById('pref-val');
  const fill = document.getElementById('pref-fill');
  if (pill) pill.textContent = num > 0 ? '+' + num.toFixed(1) : num.toFixed(1);
  if (fill) {
    const pct = ((num + 1) / 2) * 100;
    if (pct >= 50) {
      fill.style.left = '50%';
      fill.style.width = (pct - 50) + '%';
    } else {
      fill.style.left = pct + '%';
      fill.style.width = (50 - pct) + '%';
    }
  }
}

function renderTierChips() {
  const box = document.getElementById('f-tiers');
  box.replaceChildren();
  for (const t of availableTiers) {
    const btn = el('button', 'tier-chip mono' + (selectedTiers.has(t) ? ' active' : ''), t);
    btn.type = 'button';
    btn.onclick = () => {
      if (selectedTiers.has(t)) selectedTiers.delete(t);
      else selectedTiers.add(t);
      renderTierChips();
    };
    box.append(btn);
  }
}

function renderModelTags() {
  const box = document.getElementById('model-tags-box');
  const input = document.getElementById('f-models');
  box.replaceChildren();
  for (const m of modelTags) {
    const tag = el('span', 'model-tag mono');
    tag.append(el('span', '', m));
    const rm = el('button', '', '×');
    rm.type = 'button';
    rm.setAttribute('aria-label', '移除 ' + m);
    rm.onclick = () => {
      modelTags = modelTags.filter(x => x !== m);
      renderModelTags();
    };
    tag.append(rm);
    box.append(tag);
  }
  box.append(input);
}

function commitModelInput() {
  const input = document.getElementById('f-models');
  const raw = input.value.trim();
  if (!raw) return;
  for (const part of raw.split(',')) {
    const m = part.trim();
    if (m && !modelTags.includes(m)) modelTags.push(m);
  }
  input.value = '';
  renderModelTags();
}

const modelsInputEl = document.getElementById('f-models');
modelsInputEl.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ',') {
    e.preventDefault();
    commitModelInput();
  } else if (e.key === 'Backspace' && !modelsInputEl.value && modelTags.length > 0) {
    modelTags.pop();
    renderModelTags();
  }
});
modelsInputEl.addEventListener('blur', commitModelInput);

document.getElementById('tab-api').onclick = () => {
  currentMode = 'api';
  document.getElementById('tab-api').classList.add('active-cyan');
  document.getElementById('tab-closed').classList.remove('active-cyan');
  document.getElementById('section-api').style.display = 'flex';
  document.getElementById('section-closed').style.display = 'none';
  selectedTiers = new Set(['long', 'fast'].filter(t => availableTiers.includes(t)));
  renderTierChips();
};
document.getElementById('tab-closed').onclick = () => {
  currentMode = 'closed';
  document.getElementById('tab-closed').classList.add('active-cyan');
  document.getElementById('tab-api').classList.remove('active-cyan');
  document.getElementById('section-api').style.display = 'none';
  document.getElementById('section-closed').style.display = 'flex';
  selectedTiers = new Set(availableTiers.includes('heavy_package') ? ['heavy_package'] : availableTiers.slice(0, 1));
  renderTierChips();
};
document.getElementById('cred-ref-btn').onclick = () => {
  currentCredMode = 'ref';
  document.getElementById('cred-ref-btn').classList.add('active-subtle');
  document.getElementById('cred-paste-btn').classList.remove('active-subtle');
  document.getElementById('cred-ref-box').style.display = 'grid';
  document.getElementById('cred-paste-box').style.display = 'none';
};
document.getElementById('cred-paste-btn').onclick = () => {
  currentCredMode = 'paste';
  document.getElementById('cred-paste-btn').classList.add('active-subtle');
  document.getElementById('cred-ref-btn').classList.remove('active-subtle');
  document.getElementById('cred-ref-box').style.display = 'none';
  document.getElementById('cred-paste-box').style.display = 'block';
};

function closeAddModal() { document.getElementById('modal-add').classList.remove('open'); }
function closeDiscoverModal() { document.getElementById('modal-discover').classList.remove('open'); }

document.getElementById('btn-add').onclick = () => {
  renderTierChips();
  renderModelTags();
  document.getElementById('modal-add').classList.add('open');
};
document.getElementById('btn-cancel-add').onclick = closeAddModal;
document.getElementById('btn-close-add').onclick = closeAddModal;
document.getElementById('btn-cancel-discover').onclick = closeDiscoverModal;
document.getElementById('btn-close-discover').onclick = closeDiscoverModal;

document.getElementById('btn-detect').onclick = async () => {
  const url = document.getElementById('f-url').value.trim();
  if (!url) { toast('请先输入 Base URL'); return; }
  const msgEl = document.getElementById('detect-msg');
  msgEl.style.color = 'var(--muted)';
  msgEl.textContent = '正在自动检测协议与模型列表...';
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
    if (data.models && data.models.length > 0 && modelTags.length === 0) {
      modelTags = data.models.slice(0, 6);
      renderModelTags();
    }
    msgEl.style.color = 'var(--green)';
    msgEl.textContent = `✓ 已识别协议: ${inferredProtocols.join(', ')} · 采集方式: ${inferredProbe}${data.note ? ' (' + data.note + ')' : ''}`;
  } else {
    msgEl.style.color = 'var(--red)';
    msgEl.textContent = '检测失败: ' + (data.error || '请检查 URL');
  }
};

document.getElementById('btn-save-pool').onclick = async () => {
  commitModelInput();
  const poolId = document.getElementById('f-id').value.trim();
  if (!poolId) { toast('请填写套餐标识 (ID)'); return; }
  const tiers = Array.from(selectedTiers);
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
    payload.models = modelTags.slice();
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
    modelTags = [];
    renderModelTags();
    closeAddModal();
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
    box.append(el('div', 'empty-state', '未在本机常见配置或环境变量中发现可导入的套餐，请点击「+ 添加套餐」手动引导录入。'));
  } else {
    discoveredItems.forEach((item, idx) => {
      const row = el('div', 'discover-item');
      const lbl = document.createElement('label');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.dataset.idx = String(idx);
      cb.checked = true;
      const info = document.createElement('div');
      info.append(
        el('div', '', `${item.display_name} (${item.pool_id})`),
        el('div', 'meta mono', `${item.base_url} · 来源: ${item.source}`)
      );
      lbl.append(cb, info);
      row.append(lbl);
      box.append(row);
    });
  }
  document.getElementById('modal-discover').classList.add('open');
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
  closeDiscoverModal();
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
if (prefSlider) {
  updateSliderVisual(prefSlider.value);
  prefSlider.oninput = () => {
    prefDragging = true;
    const val = Number(prefSlider.value);
    updateSliderVisual(val);
    if (prefDebounceTimer) clearTimeout(prefDebounceTimer);
    prefDebounceTimer = setTimeout(async () => {
      try {
        const res = await fetch('/_api/preferences', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-QRouter-CSRF': '1' },
          body: JSON.stringify({ preference_bias: val }),
        });
        if (res.ok) {
          toast(`已更新模型偏好: ${val > 0 ? '+' : ''}${val.toFixed(1)}`);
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
    syncClockOffset(data.now_utc);
    const nowMs = Date.now() + clockOffsetMs;
    if (data.tiers && data.tiers.length > 0) availableTiers = data.tiers;
    if (typeof data.preference_bias === 'number' && !prefDragging && prefSlider) {
      prefSlider.value = String(data.preference_bias);
      updateSliderVisual(data.preference_bias);
    }

    const cooldownCount = (data.cooldowns || []).length;
    const updatedEl = document.getElementById('updated');
    updatedEl.replaceChildren();
    updatedEl.append(
      document.createTextNode('更新时间: '),
      el('span', '', data.now_utc || '-'),
      document.createTextNode('  ·  冷却中: ')
    );
    const cdSpan = el('span', '', String(cooldownCount));
    cdSpan.style.color = cooldownCount > 0 ? 'var(--amber)' : 'var(--green)';
    cdSpan.style.fontWeight = '600';
    updatedEl.append(cdSpan);

    const poolEntries = Object.entries(data.pools || {});
    const quotaEntries = poolEntries.filter(([, p]) => p.pool_kind !== 'payg_api');
    const paygEntries = poolEntries.filter(([, p]) => p.pool_kind === 'payg_api');
    let throttledCount = 0;
    const poolsEl = document.getElementById('pools');
    poolsEl.replaceChildren();

    if (quotaEntries.length === 0) {
      const emptyCard = el('div', 'card empty-state', '尚未配置任何套餐额度池，点击右上角「+ 添加套餐」或「扫描本机已有配置」开始。');
      poolsEl.append(emptyCard);
    }

    for (const [id, p] of quotaEntries) {
      const snap = p.snapshot || {};
      const isThrottled = Boolean(snap.ok && snap.throttled_until);
      if (isThrottled) throttledCount++;
      const isManual = snap.source === 'manual';
      const badgeCls = snap.ok ? (isThrottled ? 'warn' : (isManual ? 'info' : 'ok')) : 'err';
      const badgeTxt = snap.ok ? (isThrottled ? '已限流' : (snap.source || 'probe:ok')) : '待检查';

      const card = el('article', 'card pool-card' + (isThrottled ? ' is-warn' : (!snap.ok ? ' is-err' : '')));

      const head = el('div', 'pool-head');
      const headLeft = document.createElement('div');
      const titleRow = el('div', 'pool-title-row');
      titleRow.append(el('h3', 'pool-name', p.display_name || id), el('span', 'badge mono ' + badgeCls, badgeTxt));
      headLeft.append(titleRow, el('div', 'pool-id mono', id));
      head.append(headLeft, el('span', 'dot ' + badgeCls));
      card.append(head);

      const burn = Number(p.burn_rate_5h_pct_per_hour || 0).toFixed(2);
      const metaStrip = el('div', 'meta-strip mono');
      const burnSpan = el('span');
      burnSpan.append(document.createTextNode('5h速率: '));
      const burnVal = el('span', '', `${burn}%/h`);
      burnVal.style.color = Number(burn) >= 22 ? 'var(--red)' : 'var(--text)';
      burnVal.style.fontWeight = '500';
      burnSpan.append(burnVal);
      metaStrip.append(burnSpan);
      card.append(metaStrip);

      const barsWrap = el('div', 'bars');
      for (const wname of ['five_hour', 'weekly', 'monthly']) {
        const w = (snap.windows || {})[wname];
        if (!w) continue;
        const pct = Number(w.used_percent || 0);
        const color = barColor(pct);
        const row = el('div', 'bar-row');
        const lbl = el('div', 'bar-label');
        const leftGrp = el('span', 'bar-label-left');
        leftGrp.append(el('span', '', windowLabel(wname)));
        const resetInfo = formatWindowReset(w, snap, wname, nowMs);
        const resetEl = el('span', 'bar-reset mono' + (resetInfo.warn ? ' is-warn' : ''), '· ' + resetInfo.text);
        resetEl.title = resetInfo.title;
        resetEl.dataset.resetKey = `${id}:${wname}`;
        leftGrp.append(resetEl);
        const pctEl = el('span', 'bar-pct mono', pct.toFixed(1) + '%');
        pctEl.style.color = color;
        lbl.append(leftGrp, pctEl);
        const track = el('div', 'bar-track');
        const fill = el('div', 'bar-fill');
        fill.style.width = Math.min(100, Math.max(0, pct)) + '%';
        fill.style.background = color;
        track.append(fill);
        row.append(lbl, track);
        barsWrap.append(row);
      }
      if (barsWrap.childNodes.length > 0) card.append(barsWrap);

      if (snap.error) {
        const errDiv = el('div', 'meta mono', snap.error);
        errDiv.style.color = 'var(--red)';
        card.append(errDiv);
      }

      const mrec = p.model_recommendation || (data.model_recommendations || {})[id];
      if (mrec) {
        const pCls = paceBadgeClass(mrec.pace_state);
        const recBox = el('div', 'rec-box' + (pCls === 'err' ? ' is-fast' : ''));
        const activeModel = p.active_model || '-';
        const recModelName = mrec.new_session_model || 'NONE';

        const cmp = el('div', 'model-compare');

        const activeCol = el('div', 'model-col');
        const activeHead = el('div', 'model-col-head');
        activeHead.append(el('span', '', '当前模型'));
        const activeBody = el('div', 'model-col-body');
        const activeVal = el('span', 'model-name-val mono', activeModel);
        activeVal.title = activeModel;
        activeBody.append(activeVal);
        activeCol.append(activeHead, activeBody);

        const recCol = el('div', 'model-col is-rec');
        const recHead = el('div', 'model-col-head');
        recHead.append(el('span', '', '推荐模型'), el('span', 'badge mono ' + pCls, mrec.pace_state || 'balanced'));
        const recBody = el('div', 'model-col-body');
        const recVal = el('span', 'model-name-val mono', recModelName);
        recVal.title = recModelName;
        recBody.append(recVal);

        if (recModelName && recModelName !== 'NONE') {
          const isSame = activeModel === recModelName;
          const btnSwitch = el('button', 'switch-btn ' + (isSame ? 'is-synced' : 'primary'), isSame ? '✓ 已使用' : '一键切换');
          btnSwitch.type = 'button';
          btnSwitch.disabled = isSame;
          if (!isSame) {
            btnSwitch.onclick = async () => {
              btnSwitch.disabled = true;
              btnSwitch.textContent = '切换中...';
              try {
                const swRes = await fetch(`/_api/pools/${encodeURIComponent(id)}/switch-model`, {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json', 'X-QRouter-CSRF': '1' },
                  body: JSON.stringify({ model: recModelName }),
                });
                const swData = await swRes.json().catch(() => ({}));
                if (swRes.ok && swData.ok) {
                  toast(`已将 ${p.display_name || id} 切换为 ${recModelName}`);
                  refresh();
                } else {
                  toast('切换失败: ' + ((swData.error && swData.error.message) || swRes.status));
                  btnSwitch.disabled = false;
                  btnSwitch.textContent = '一键切换';
                }
              } catch (err) {
                toast('切换失败: ' + err);
                btnSwitch.disabled = false;
                btnSwitch.textContent = '一键切换';
              }
            };
          }
          recBody.append(btnSwitch);
        }
        recCol.append(recHead, recBody);

        cmp.append(activeCol, recCol);
        recBox.append(cmp);

        const bPhys = Number(mrec.b_physical || 1.0).toFixed(2);
        const bScore = Number(mrec.b_score || 1.0).toFixed(2);
        recBox.append(el('div', 'rec-meta mono', `撞墙预测: ${mrec.wall_display || 'unknown'} · B=${bPhys}/${bScore} · 置信度: ${mrec.confidence || 'none'}`));

        if (mrec.candidates && mrec.candidates.length > 0) {
          const det = el('details', 'pareto-details');
          det.append(el('summary', '', `▸ 透明 Pareto 候选表 (${mrec.candidates.length})`));
          const tbl = el('table', 'pareto-table mono');
          const thead = document.createElement('thead');
          const htr = document.createElement('tr');
          for (const h of ['模型', '能力分', '成本', '有效成本', 'Pareto']) {
            htr.append(el('th', '', h));
          }
          thead.append(htr);
          tbl.append(thead);
          const tbody = document.createElement('tbody');
          for (const c of mrec.candidates) {
            const isSel = c.model_id === mrec.new_session_model;
            const isDim = !c.route_eligible || !c.context_eligible || !c.pareto_optimal;
            const tr = el('tr', isSel ? 'is-selected' : (isDim ? 'is-dim' : ''));
            const pTxt = !c.route_eligible ? '不可路由' : (!c.context_eligible ? '超上下文' : (c.pareto_optimal ? '✓ Pareto' : `被支配(${(c.dominated_by || []).join(',')})`));
            const tdP = el('td', '', pTxt);
            if (c.route_eligible && c.context_eligible && c.pareto_optimal) tdP.style.color = 'var(--green)';
            tr.append(
              el('td', '', c.model_id),
              el('td', '', Number(c.task_quality || 0).toFixed(1)),
              el('td', '', c.display_cost || '-'),
              el('td', '', Number(c.effective_cost || 0).toFixed(2)),
              tdP
            );
            tbody.append(tr);
          }
          tbl.append(tbody);
          det.append(tbl);
          recBox.append(det);
        }
        card.append(recBox);
      }

      const footer = el('div', 'card-footer');
      const leftBtns = el('div', 'card-actions-left');
      const btnRef = el('button', 'sm', '刷新额度');
      btnRef.type = 'button';
      btnRef.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}/refresh`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        toast(`已刷新 ${id}`);
        refresh();
      };

      const isCalOpen = openCalPools.has(id);
      const calPanel = el('div', 'cal-panel' + (isCalOpen ? ' open' : ''));
      const btnCalToggle = el('button', 'sm' + (isCalOpen ? ' warn-btn' : ''), '校准 / 限流');
      btnCalToggle.type = 'button';
      btnCalToggle.onclick = () => {
        const opened = calPanel.classList.toggle('open');
        btnCalToggle.classList.toggle('warn-btn', opened);
        if (opened) openCalPools.add(id);
        else openCalPools.delete(id);
      };

      const btnDel = el('button', 'sm danger-ghost', '删除');
      btnDel.type = 'button';
      btnDel.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}`, { method: 'DELETE' });
        openCalPools.delete(id);
        toast(`已删除 ${id}`);
        refresh();
      };
      leftBtns.append(btnRef, btnCalToggle);
      footer.append(leftBtns, btnDel);
      card.append(footer);

      const calInputs = el('div', 'cal-inputs');
      const f5 = document.createElement('div');
      f5.append(el('label', 'mono', '5h %'));
      const in5h = document.createElement('input');
      in5h.type = 'number'; in5h.min = '0'; in5h.max = '100'; in5h.step = '0.1'; in5h.className = 'mono'; in5h.placeholder = '0-100';
      f5.append(in5h);

      const fw = document.createElement('div');
      fw.append(el('label', 'mono', '周 %'));
      const inWk = document.createElement('input');
      inWk.type = 'number'; inWk.min = '0'; inWk.max = '100'; inWk.step = '0.1'; inWk.className = 'mono'; inWk.placeholder = '0-100';
      fw.append(inWk);
      calInputs.append(f5, fw);

      const calBtns = el('div', 'cal-btns');
      const bSaveCal = el('button', 'xs warn-btn', '保存百分比');
      bSaveCal.type = 'button';
      bSaveCal.onclick = async () => {
        const body = {};
        if (in5h.value !== '') body.five_hour_pct = Number(in5h.value);
        if (inWk.value !== '') body.weekly_pct = Number(inWk.value);
        await fetch(`/_api/pools/${encodeURIComponent(id)}/calibrate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        toast(`已校准 ${id}`);
        refresh();
      };
      const bThrottle = el('button', 'xs danger-soft', '标记 5h 限流');
      bThrottle.type = 'button';
      bThrottle.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}/calibrate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ throttled_minutes: 300 }) });
        toast(`已标记 ${id} 限流 5 小时`);
        refresh();
      };
      const bReset = el('button', 'xs', '重置/清冷却');
      bReset.type = 'button';
      bReset.onclick = async () => {
        await fetch(`/_api/pools/${encodeURIComponent(id)}/calibrate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reset: true }) });
        toast(`已重置 ${id}`);
        refresh();
      };
      calBtns.append(bSaveCal, bThrottle, bReset);
      calPanel.append(calInputs, calBtns);
      card.append(calPanel);

      poolsEl.append(card);
    }

    document.getElementById('pools-summary').textContent = `${quotaEntries.length} 个池${throttledCount > 0 ? ' · ' + throttledCount + ' 个已限流' : ''}`;

    const paygSection = document.getElementById('payg-section');
    const paygEl = document.getElementById('payg-pools');
    paygEl.replaceChildren();
    if (paygEntries.length === 0) {
      paygSection.style.display = 'none';
    } else {
      paygSection.style.display = 'block';
      document.getElementById('payg-summary').textContent = `${paygEntries.length} 个按量 API`;
      const fmtTok = (n) => {
        const v = Number(n || 0);
        if (v >= 1000000) return (v / 1000000).toFixed(2) + 'M';
        if (v >= 1000) return (v / 1000).toFixed(1) + 'k';
        return String(v);
      };
      const fmtCur = (cur) => (cur === 'CNY' ? '¥' : (cur === 'USD' ? '$' : cur + ' '));
      for (const [id, p] of paygEntries) {
        const usage = p.api_usage || {};
        const bal = usage.balance;
        const card = el('article', 'card pool-card');

        const head = el('div', 'pool-head');
        const headLeft = document.createElement('div');
        const titleRow = el('div', 'pool-title-row');
        titleRow.append(el('h3', 'pool-name', p.display_name || id), el('span', 'badge mono payg', 'API 计价'));
        headLeft.append(titleRow, el('div', 'pool-id mono', id));
        head.append(headLeft, el('span', 'dot payg'));
        card.append(head);

        const strip = el('div', 'meta-strip mono');
        const rateSpan = el('span', '', `单价: $${Number(usage.unit_input_per_mtok || 0).toFixed(2)} / $${Number(usage.unit_output_per_mtok || 0).toFixed(2)} per 1M`);
        strip.append(rateSpan);
        if (bal && typeof bal.total === 'number') {
          const balSpan = el('span', '', `余额: ${fmtCur(bal.currency)}${bal.total.toFixed(2)}`);
          balSpan.style.color = bal.available === false ? 'var(--red)' : 'var(--green)';
          balSpan.style.fontWeight = '600';
          strip.append(balSpan);
        } else if (usage.balance_error) {
          const bErr = el('span', '', '余额: 暂不可用');
          bErr.title = usage.balance_error;
          strip.append(bErr);
        }
        card.append(strip);

        const metrics = el('div', 'payg-metrics');
        const tile24 = el('div', 'payg-tile');
        tile24.append(
          el('div', 'payg-tile-label', '近 24 小时估算'),
          el('div', 'payg-tile-val mono', `$${Number(usage.est_cost_usd_24h || 0).toFixed(4)}`),
          el('div', 'payg-tile-sub mono', `${usage.requests_24h || 0} 次 · ${fmtTok(usage.total_tokens_24h)} tok`)
        );
        const tile30 = el('div', 'payg-tile');
        tile30.append(
          el('div', 'payg-tile-label', '近 30 天估算'),
          el('div', 'payg-tile-val mono', `$${Number(usage.est_cost_usd_30d || 0).toFixed(4)}`),
          el('div', 'payg-tile-sub mono', `${usage.requests_30d || 0} 次 · ${fmtTok(usage.total_tokens_30d)} tok`)
        );
        metrics.append(tile24, tile30);
        card.append(metrics);

        const modelBox = el('div', 'payg-model-box');
        modelBox.append(el('div', 'payg-tile-label', '当前模型（按量直连，无额度推荐）'));
        const modelKeys = Object.keys(p.models || {});
        const activeModel = p.active_model || modelKeys[0] || '-';
        if (modelKeys.length > 1) {
          const row = el('div', 'payg-model-row');
          const sel = document.createElement('select');
          sel.className = 'mono';
          for (const mk of modelKeys) {
            const opt = document.createElement('option');
            opt.value = mk;
            opt.textContent = mk;
            if (mk === activeModel) opt.selected = true;
            sel.append(opt);
          }
          const btnSw = el('button', 'sm', '切换');
          btnSw.type = 'button';
          btnSw.onclick = async () => {
            const target = sel.value;
            if (target === activeModel) { toast('当前已使用该模型'); return; }
            btnSw.disabled = true;
            const swRes = await fetch(`/_api/pools/${encodeURIComponent(id)}/switch-model`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-QRouter-CSRF': '1' },
              body: JSON.stringify({ model: target }),
            });
            const swData = await swRes.json().catch(() => ({}));
            if (swRes.ok && swData.ok) {
              toast(`已将 ${p.display_name || id} 切换为 ${target}`);
              refresh();
            } else {
              toast('切换失败: ' + ((swData.error && swData.error.message) || swRes.status));
              btnSw.disabled = false;
            }
          };
          row.append(sel, btnSw);
          modelBox.append(row);
        } else {
          modelBox.append(el('div', 'model-name-val mono', activeModel));
        }
        card.append(modelBox);

        const footer = el('div', 'card-footer');
        const leftBtns = el('div', 'card-actions-left');
        const btnRef = el('button', 'sm', '刷新余额/用量');
        btnRef.type = 'button';
        btnRef.onclick = async () => {
          await fetch(`/_api/pools/${encodeURIComponent(id)}/refresh`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
          toast(`已刷新 ${id}`);
          refresh();
        };
        const btnDel = el('button', 'sm danger-ghost', '删除');
        btnDel.type = 'button';
        btnDel.onclick = async () => {
          await fetch(`/_api/pools/${encodeURIComponent(id)}`, { method: 'DELETE' });
          toast(`已删除 ${id}`);
          refresh();
        };
        leftBtns.append(btnRef);
        footer.append(leftBtns, btnDel);
        card.append(footer);

        paygEl.append(card);
      }
    }

    const tierEntries = Object.entries(data.tier_recommendations || {});
    document.getElementById('tiers-summary').textContent = `${tierEntries.length} 个路由档位`;
    const tierBody = document.querySelector('#tiers tbody');
    tierBody.replaceChildren();
    for (const [tname, rec] of tierEntries) {
      const sel = rec.selected;
      const tr = document.createElement('tr');
      const tdTier = el('td', 'mono nowrap');
      const tierSpan = el('span', '', 'auto:' + tname);
      tierSpan.style.color = 'var(--cyan)';
      tierSpan.style.fontWeight = '500';
      tdTier.append(tierSpan);
      if (rec.task && rec.task !== 'general') {
        const tBadge = el('span', 'badge mono info', rec.task);
        tBadge.style.marginLeft = '6px';
        tdTier.append(tBadge);
      }
      if (rec.cross_family_status && rec.cross_family_status !== 'none') {
        const cfCls = rec.cross_family_status === 'avoided' ? 'ok' : (rec.cross_family_status === 'exhausted' ? 'err' : 'warn');
        const cfTxt = rec.cross_family_status === 'avoided' ? '异族' : (rec.cross_family_status === 'exhausted' ? '异族耗尽' : '同族回退');
        const cfBadge = el('span', 'badge mono ' + cfCls, cfTxt);
        cfBadge.style.marginLeft = '4px';
        tdTier.append(cfBadge);
      }
      const tdRec = el('td', 'mono nowrap', sel ? `${sel.pool_id} / ${sel.model}` : 'NONE (503)');
      tdRec.style.color = sel ? 'var(--text-bright)' : 'var(--red)';
      const tdScore = el('td', 'mono num-col nowrap', sel ? sel.score : '-');
      tdScore.style.color = sel ? 'var(--green)' : 'var(--dim)';
      tdScore.style.fontWeight = '600';
      const protoNote = rec.simulated_protocol ? `[${rec.simulated_protocol}] ` : '';
      const tdReason = el('td', '', protoNote + (sel ? sel.reason : (rec.error_code || 'All candidates exhausted or cooling down')));
      tdReason.style.color = 'var(--text-secondary)';
      tr.append(tdTier, tdRec, tdScore, tdReason);
      tierBody.append(tr);
    }

    const recentEvents = (data.recent_events || []).slice(0, 20);
    document.getElementById('events-summary').textContent = `最近 ${recentEvents.length} 条请求`;
    const evBody = document.querySelector('#events tbody');
    evBody.replaceChildren();
    for (const ev of recentEvents) {
      const cls = ev.status_code >= 500 ? 'err' : ev.status_code >= 400 ? 'warn' : 'ok';
      const tr = el('tr', ev.status_code >= 400 ? 'row-warn' : '');
      const tdTime = el('td', 'mono nowrap', ev.ts_iso);
      tdTime.style.color = 'var(--muted)';
      const tdProto = el('td', 'mono nowrap', ev.protocol);
      const tdTier = el('td', 'mono nowrap', ev.tier);
      tdTier.style.color = cls === 'ok' ? 'var(--cyan)' : (cls === 'warn' ? 'var(--amber)' : 'var(--red)');
      const tdModel = el('td', 'mono nowrap', `${ev.pool_id} / ${ev.upstream_model}`);
      const tdStatus = el('td', 'nowrap');
      tdStatus.append(el('span', 'badge mono ' + cls, ev.status_code));
      const tdTok = el('td', 'mono num-col nowrap', `${ev.prompt_tokens}/${ev.completion_tokens}`);
      const tdLat = el('td', 'mono num-col nowrap', `${Math.round(ev.latency_ms)}ms`);
      tdLat.style.color = cls === 'ok' ? 'var(--green)' : 'var(--amber)';
      tr.append(tdTime, tdProto, tdTier, tdModel, tdStatus, tdTok, tdLat);
      evBody.append(tr);
    }
  } catch (e) {
    document.getElementById('updated').textContent = 'Refresh error: ' + e;
  }
}
function startRefreshLoop() {
  if (refreshTimer !== null) return;
  refreshTimer = setInterval(() => {
    if (document.visibilityState === 'hidden') return;
    refresh();
  }, 8000);
}
function stopRefreshLoop() {
  if (refreshTimer !== null) {
    clearInterval(refreshTimer);
    refreshTimer = null;
  }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') {
    stopRefreshLoop();
  } else {
    refresh();
    startRefreshLoop();
  }
});
refresh();
startRefreshLoop();
</script>
</body>
</html>
"""

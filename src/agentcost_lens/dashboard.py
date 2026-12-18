"""Optional local-only Web Dashboard served by the standard library.

No CDN, no external fonts/scripts, no telemetry, no request-body upload. The
inline page fetches its own report JSON from the same loopback server.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from .config import LensConfig
from .db import Database
from .models import now_iso
from .pricing import PriceTable
from .reports import build_report
from .tokens import get_tokenizer


HTML_PAGE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>AgentCost Lens · 本地 Token 成本透视</title>
<style>
:root{
  --bg:#f1f3ed; --panel:#fbfcf8; --ink:#14251e; --muted:#5c6e63; --line:#dce3d8;
  --deep:#10261e; --deep-2:#173a2d; --lime:#b9e45a; --lime-soft:#eff7d9;
  --green:#1c7b5d; --green-soft:#e5f3eb; --amber:#b16c16; --amber-soft:#fbf1df;
  --red:#b44835; --red-soft:#faeae5; --blue:#396f8e; --blue-soft:#e8f2f7;
  --radius:16px; --mono:"Cascadia Mono","SFMono-Regular",Consolas,"Liberation Mono",monospace;
  --sans:"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,-apple-system,sans-serif;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased}
button,select{font:inherit}
button{cursor:pointer}
button:focus-visible,select:focus-visible,a:focus-visible{outline:3px solid #4d8f77;outline-offset:2px}
[hidden]{display:none !important}
.topbar{background:radial-gradient(1200px 300px at 82% -30%,rgba(185,228,90,.20),transparent 62%),var(--deep);color:#f4f6ec;border-bottom:1px solid #0a1b15}
.topbar-inner{max-width:1480px;margin:0 auto;padding:20px 28px;display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:13px;min-width:0}
.brandmark{width:40px;height:40px;border-radius:12px;background:var(--lime);display:grid;place-items:center;flex:0 0 auto;box-shadow:0 0 0 1px rgba(255,255,255,.16),0 8px 24px rgba(0,0,0,.18)}
.brandmark svg{width:25px;height:25px;display:block}
.brand-title{font-size:20px;font-weight:700;letter-spacing:-.02em;line-height:1.2}
.brand-sub{display:block;font-size:12px;color:#b8c9bf;letter-spacing:.04em;margin-top:2px}
.topbar-meta{display:flex;align-items:center;gap:9px;flex-wrap:wrap;justify-content:flex-end}
.pill{display:inline-flex;align-items:center;gap:7px;border:1px solid rgba(255,255,255,.17);background:rgba(255,255,255,.06);color:#e8eee6;border-radius:999px;padding:5px 11px;font-size:12px;white-space:nowrap}
.pill .dot{width:7px;height:7px;border-radius:50%;background:var(--lime);box-shadow:0 0 0 3px rgba(185,228,90,.15)}
.pill.mode{border-color:rgba(185,228,90,.35);background:rgba(185,228,90,.12);color:#edf7d9}
.pill.mode.is-warn{border-color:#f0bf79;background:rgba(231,164,72,.17);color:#ffebc9}
.pill.mode.is-warn .dot{background:#f4bd6d;box-shadow:0 0 0 3px rgba(244,189,109,.15)}
.updated{font-size:12px;color:#a8bbb0;margin-left:2px;white-space:nowrap}
.shell{max-width:1480px;margin:0 auto;padding:22px 28px 40px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);box-shadow:0 1px 0 rgba(16,38,30,.03),0 12px 34px rgba(16,38,30,.045)}
.filters{display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;padding:14px 16px;margin-bottom:16px}
.filter-field{display:flex;flex-direction:column;gap:5px;min-width:170px;flex:1 1 190px;max-width:360px}
.filter-field label{font-size:11px;color:var(--muted);font-weight:650;letter-spacing:.07em;text-transform:uppercase}
.filter-field select{width:100%;appearance:none;border:1px solid #cfd9cc;background:#fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1l5 5 5-5' fill='none' stroke='%235c6e63' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 11px center;border-radius:10px;padding:8px 32px 8px 11px;color:var(--ink);font-size:13px;min-height:37px}
.filter-actions{display:flex;gap:8px;align-items:center;margin-left:auto;padding-bottom:1px}
.btn{border:1px solid #cfd9cc;background:#fff;color:var(--ink);border-radius:10px;padding:8px 13px;font-size:13px;font-weight:600;white-space:nowrap;transition:background .15s,border-color .15s,transform .15s}
.btn:hover{background:#f5f8f1;border-color:#aebfab}
.btn:active{transform:translateY(1px)}
.btn.primary{background:var(--deep-2);border-color:var(--deep-2);color:#f3f8e8}
.btn.primary:hover{background:#1c4a39}
.btn.ghost{background:transparent}
.btn.small{padding:6px 10px;font-size:12px;border-radius:9px}
.error{padding:12px 15px;margin-bottom:16px;border:1px solid #e5b6aa;border-radius:12px;background:var(--red-soft);color:#792a1c;font-weight:600}
.empty{padding:44px 26px;text-align:center;margin-bottom:16px}
.empty h2{margin:0 0 8px;font-size:21px;letter-spacing:-.01em}
.empty p{margin:0 auto 16px;color:var(--muted);max-width:620px}
.empty code{font-family:var(--mono);font-size:12px;background:#edf1e9;border:1px solid #d6dfd1;border-radius:6px;padding:2px 6px}
.kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:16px}
.kpi{padding:17px 18px 16px;min-height:150px;display:flex;flex-direction:column;min-width:0;position:relative;overflow:hidden}
.kpi--cost{grid-column:span 2;background:radial-gradient(540px 220px at 103% -30%,rgba(185,228,90,.22),transparent 64%),var(--deep-2);border-color:#173b2e;color:#eff5e5}
.kpi--plugin{grid-column:span 4;min-height:0;display:grid;grid-template-columns:minmax(185px,.8fr) minmax(0,2.2fr);gap:20px;align-items:center;padding:15px 18px}
.kpi-label{font-size:12px;font-weight:650;letter-spacing:.04em;color:var(--muted);display:flex;align-items:center;justify-content:space-between;gap:8px}
.kpi--cost .kpi-label{color:#b9ccbf}
.kpi-value{font-size:clamp(27px,2.6vw,38px);font-weight:720;line-height:1.15;letter-spacing:-.045em;font-variant-numeric:tabular-nums;margin-top:9px;overflow-wrap:anywhere}
.kpi--cost .kpi-value{font-size:clamp(38px,4.2vw,57px);color:#eaf7c8;letter-spacing:-.055em;margin-top:8px}
.kpi-value .unit{font-size:12px;font-weight:650;letter-spacing:.06em;color:var(--muted);margin-left:5px;vertical-align:middle}
.kpi-sub{font-size:12px;color:var(--muted);margin-top:auto;padding-top:11px;overflow-wrap:anywhere}
.kpi--cost .kpi-sub{color:#c1d2c6;max-width:92%}
.kpi--waste{border-top:3px solid #dca44f;padding-top:15px}
.kpi--retry{border-top:3px solid #c98374;padding-top:15px}
.kpi--plugin .kpi-label{margin-bottom:0}
.kpi--plugin .kpi-value{font-size:19px;letter-spacing:-.015em;margin-top:2px}
.kpi--plugin .kpi-sub{margin-top:2px;padding-top:2px;font-size:12px}
.tag{display:inline-block;border-radius:999px;font-size:10px;line-height:1.4;font-weight:700;letter-spacing:.02em;padding:2px 7px;border:1px solid transparent;white-space:nowrap}
.tag.actionable{background:var(--green-soft);color:#0f5e46;border-color:#c5e2d4}
.tag.warning{background:var(--amber-soft);color:#86500d;border-color:#edd7b5}
.tag.info{background:var(--blue-soft);color:#285e7b;border-color:#c8deea}
.tag.retry{background:var(--red-soft);color:#8c3323;border-color:#efc9bf}
.tag.loop{background:#f3eaf8;color:#674484;border-color:#e1ccef}
.tag.est{background:var(--amber-soft);color:#86500d;border-color:#edd7b5}
.tag.neutral{background:#edf2e9;color:#465a4c;border-color:#d6e0d1}
.insight-grid{display:grid;grid-template-columns:minmax(0,1.12fr) minmax(0,.88fr);gap:16px;margin-bottom:16px;align-items:start}
.panel-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:12px}
.panel-head h2{margin:0;font-size:16px;letter-spacing:-.015em}
.panel-head .kicker{font-size:11px;color:var(--muted);letter-spacing:.03em;white-space:nowrap}
.findings{padding:18px 18px 8px}
.finding{padding:13px 0;border-top:1px solid #e4e9e0}
.finding:first-child{border-top:0;padding-top:2px}
.finding-top{display:flex;gap:9px;align-items:flex-start}
.finding-num{font-family:var(--mono);font-size:11px;color:#8b9b90;padding-top:3px;min-width:20px}
.finding-body{flex:1;min-width:0}
.finding-title{font-size:14px;font-weight:680;line-height:1.45;overflow-wrap:anywhere}
.finding-detail{color:#475b50;font-size:13px;margin-top:5px;overflow-wrap:anywhere}
.finding-save{margin-top:8px;border-left:3px solid #84ad39;background:var(--lime-soft);color:#2c4a18;border-radius:0 7px 7px 0;padding:6px 9px;font-size:12px;overflow-wrap:anywhere}
.finding-action{margin-top:7px;color:#4f6357;font-size:12px;overflow-wrap:anywhere}
.finding-action strong{color:#2d4337;font-weight:650}
.context{padding:18px}
.context h3{margin:17px 0 8px;font-size:13px;letter-spacing:-.005em}
.stackbar{display:flex;height:18px;background:#e9eee5;border-radius:999px;overflow:hidden;gap:2px;border:1px solid #dce5d7}
.seg{height:100%;min-width:0;transition:width .3s ease}
.seg-system{background:#214d3c}.seg-tools{background:#dfa23e}.seg-history{background:#52927a}.seg-memory{background:#7a6aa9}.seg-retrieved{background:#4b8dac}
.legend{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px 15px;margin-top:11px}
.legend-item{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12px;min-width:0}
.legend-name{display:flex;align-items:center;gap:6px;color:var(--muted);white-space:nowrap}
.legend-dot{width:8px;height:8px;border-radius:3px;flex:0 0 auto}
.legend-val{font-family:var(--mono);font-size:11.5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.context-note{font-size:12px;color:var(--muted);margin-top:10px}
.divider{height:1px;background:#e1e8dc;margin:14px 0 0}
.overhead-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 14px;margin:0}
.overhead-item{background:#f2f5ef;border:1px solid #e0e7dc;border-radius:9px;padding:8px 10px;min-width:0}
.overhead-item dt{font-size:10.5px;color:var(--muted);letter-spacing:.02em;overflow-wrap:anywhere}
.overhead-item dd{margin:2px 0 0;font-family:var(--mono);font-size:13px;font-weight:650;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.mode-note{margin-top:10px;font-size:12px;color:var(--muted);overflow-wrap:anywhere}
.mode-note strong{color:var(--ink)}
.tablecard{padding:16px 16px 14px;margin-bottom:16px}
.tabs{display:flex;gap:5px;flex-wrap:wrap;margin-bottom:11px}
.tab{border:1px solid transparent;background:transparent;color:var(--muted);padding:7px 13px;border-radius:9px;font-size:13px;font-weight:650}
.tab:hover{background:#eff3ec;color:var(--ink)}
.tab[aria-selected="true"]{background:var(--deep-2);color:#f1f7e6;border-color:var(--deep-2)}
.table-toolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:9px}
.table-caption{font-size:12px;color:var(--muted)}
.table-scroll{border:1px solid #dce3d8;border-radius:12px;overflow:auto;max-height:560px;background:#fff}
table.data{border-collapse:separate;border-spacing:0;width:100%;font-size:12.5px;min-width:760px}
.data thead th{position:sticky;top:0;z-index:1;background:#f0f4ec;color:#52645a;text-align:left;font-size:11px;letter-spacing:.035em;font-weight:680;padding:9px 11px;border-bottom:1px solid #d7e0d3;white-space:nowrap}
.data tbody td{padding:9px 11px;border-bottom:1px solid #e8ede4;vertical-align:top;white-space:nowrap}
.data tbody tr:last-child td{border-bottom:0}
.data tbody tr:hover td{background:#f7faf4}
.data .num{text-align:right;font-variant-numeric:tabular-nums;font-family:var(--mono);font-size:12px}
.data th.num{text-align:right}
.data .mono{font-family:var(--mono);font-size:11.5px}
.data .muted{color:var(--muted)}
.data .wrap{white-space:normal;min-width:200px;max-width:360px;overflow-wrap:anywhere}
.data .chips{display:flex;gap:4px;flex-wrap:wrap}
.data .cost{font-family:var(--mono);font-variant-numeric:tabular-nums;font-weight:650}
.notes{padding:17px 19px;margin-bottom:16px}
.notes h2{margin:0 0 9px;font-size:14px}
.notes ul{margin:0;padding-left:18px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px 28px;color:#53665b;font-size:12px}
.notes li{padding-left:2px}
.pagefoot{display:flex;justify-content:space-between;gap:15px;flex-wrap:wrap;color:#687a6f;font-size:11.5px;padding:3px 2px 0}
.pagefoot strong{color:#41584a}
body.is-loading #dashboard{opacity:.55;pointer-events:none}
#dashboard{transition:opacity .18s ease}
.spin{display:inline-block;width:11px;height:11px;border-radius:50%;border:2px solid rgba(255,255,255,.3);border-top-color:#f1f7e6;animation:sp 0.8s linear infinite;vertical-align:-1px;margin-right:5px}
@keyframes sp{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){*{scroll-behavior:auto !important;transition:none !important;animation:none !important}}
@media (max-width:1100px){
  .kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .kpi--plugin{grid-column:span 2;grid-template-columns:1fr;gap:3px}
  .insight-grid{grid-template-columns:1fr}
}
@media (max-width:700px){
  .topbar-inner{padding:16px 17px;gap:11px}
  .shell{padding:14px 13px 30px}
  .kpi-grid{grid-template-columns:1fr;gap:10px}
  .kpi--cost,.kpi--plugin{grid-column:span 1}
  .kpi{min-height:0}
  .kpi-label{flex-wrap:wrap}
  .filters{padding:12px}
  .filter-field{max-width:none;min-width:135px}
  .filter-actions{margin-left:0;width:100%}
  .filter-actions .btn{flex:1}
  .notes ul{grid-template-columns:1fr}
  .legend{grid-template-columns:1fr}
  .overhead-grid{grid-template-columns:1fr}
  .tablecard{padding:12px 10px}
  .panel-head{flex-wrap:wrap;gap:4px}
}
@media print{
  body{background:#fff}.topbar{background:#fff;color:#000;border-bottom:1px solid #bbb}.topbar-meta,.filters,.table-toolbar,.tabs,.pagefoot{display:none}.shell{padding:0;max-width:none}.card{box-shadow:none;break-inside:avoid}.kpi--cost{background:#fff;color:#000;border:1px solid #bbb}.kpi--cost .kpi-value{color:#000}.kpi--cost .kpi-sub,.kpi--cost .kpi-label{color:#333}
}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <span class="brandmark" aria-hidden="true">
        <svg viewBox="0 0 28 28" fill="none"><circle cx="12.2" cy="12.2" r="7.1" stroke="#10261e" stroke-width="2.2"/><path d="M17.6 17.6L24 24" stroke="#10261e" stroke-width="2.6" stroke-linecap="round"/><path d="M8.8 12.5l2.3 2.3 4.4-4.9" stroke="#10261e" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </span>
      <div>
        <div class="brand-title">AgentCost Lens</div>
        <span class="brand-sub">LOCAL TOKEN COST &amp; CONTEXT WASTE LENS</span>
      </div>
    </div>
    <div class="topbar-meta">
      <span class="pill local"><span class="dot"></span>仅本机 · 不上传</span>
      <span class="pill mode" id="mode-pill">规则模式</span>
      <span class="updated" id="updated">正在读取本地数据…</span>
    </div>
  </div>
</header>
<main class="shell">
  <form class="filters card" id="filter-form" autocomplete="off">
    <div class="filter-field"><label for="filter-session">会话 Session</label><select id="filter-session"><option value="">全部会话</option></select></div>
    <div class="filter-field"><label for="filter-task">任务 Task</label><select id="filter-task"><option value="">全部任务</option></select></div>
    <div class="filter-field"><label for="filter-model">模型 Model</label><select id="filter-model"><option value="">全部模型</option></select></div>
    <div class="filter-actions">
      <button class="btn ghost" type="button" id="reset-filters">重置</button>
      <button class="btn primary" type="submit" id="apply-filters">应用筛选</button>
    </div>
  </form>
  <div class="error" id="error" role="alert" hidden></div>
  <section class="empty card" id="empty" hidden>
    <h2 id="empty-title">还没有可展示的请求</h2>
    <p id="empty-text">运行 <code>agentcost demo</code> 导入示例会话，或用 <code>agentcost import-log</code> / <code>agentcost proxy</code> 开始采集。</p>
    <button class="btn primary" type="button" id="empty-reset" hidden>清除筛选</button>
  </section>
  <div id="dashboard">
    <section class="kpi-grid" aria-label="首屏核心指标">
      <article class="kpi kpi--cost card">
        <div class="kpi-label">估算费用 <span>ESTIMATED SPEND</span></div>
        <div class="kpi-value" id="kpi-cost">—</div>
        <div class="kpi-sub" id="kpi-cost-sub">—</div>
      </article>
      <article class="kpi card">
        <div class="kpi-label">缓存读取占比</div>
        <div class="kpi-value" id="kpi-cache">—</div>
        <div class="kpi-sub" id="kpi-cache-sub">—</div>
      </article>
      <article class="kpi card">
        <div class="kpi-label">缓存命中率</div>
        <div class="kpi-value" id="kpi-hit">—</div>
        <div class="kpi-sub" id="kpi-hit-sub">—</div>
      </article>
      <article class="kpi card">
        <div class="kpi-label">工具 Schema 占比</div>
        <div class="kpi-value" id="kpi-schema">—</div>
        <div class="kpi-sub" id="kpi-schema-sub">—</div>
      </article>
      <article class="kpi kpi--waste card">
        <div class="kpi-label">上下文浪费率</div>
        <div class="kpi-value" id="kpi-waste">—</div>
        <div class="kpi-sub" id="kpi-waste-sub">—</div>
      </article>
      <article class="kpi kpi--retry card">
        <div class="kpi-label">重试 / 循环成本</div>
        <div class="kpi-value" id="kpi-retry">—</div>
        <div class="kpi-sub" id="kpi-retry-sub">—</div>
      </article>
      <article class="kpi card">
        <div class="kpi-label">请求 / 平均延迟</div>
        <div class="kpi-value" id="kpi-requests">—</div>
        <div class="kpi-sub" id="kpi-requests-sub">—</div>
      </article>
      <article class="kpi kpi--plugin card">
        <div>
          <div class="kpi-label">插件自身开销 <span class="tag actionable">额外 API Token = 0</span></div>
          <div class="kpi-value" id="kpi-plugin-main">—</div>
          <div class="kpi-sub" id="kpi-plugin-sub">—</div>
        </div>
        <dl class="overhead-grid">
          <div class="overhead-item"><dt>plugin_overhead_tokens</dt><dd id="ov-tokens">0</dd></div>
          <div class="overhead-item"><dt>plugin_overhead_latency_ms</dt><dd id="ov-latency">0</dd></div>
          <div class="overhead-item"><dt>plugin_overhead_gpu_seconds</dt><dd id="ov-gpu">0</dd></div>
          <div class="overhead-item"><dt>plugin_storage_mb</dt><dd id="ov-storage">0</dd></div>
        </dl>
      </article>
    </section>

    <div class="insight-grid">
      <section class="card findings" aria-labelledby="findings-title">
        <div class="panel-head"><h2 id="findings-title">规则发现与可节省项</h2><span class="kicker">确定性规则 · 模型不参与统计</span></div>
        <div id="findings"></div>
      </section>
      <aside class="card context" aria-labelledby="context-title">
        <div class="panel-head"><h2 id="context-title">上下文构成</h2><span class="kicker">本地 tokenizer 估算</span></div>
        <div class="stackbar" id="context-bar" role="img" aria-label="上下文构成比例"></div>
        <div class="legend" id="context-legend"></div>
        <div class="context-note" id="context-note">—</div>
        <div class="divider"></div>
        <h3>自监控与降级护栏</h3>
        <dl class="overhead-grid">
          <div class="overhead-item"><dt>阻塞主流程的 hook 延迟</dt><dd id="ov-latency-2">0 ms</dd></div>
          <div class="overhead-item"><dt>队列丢弃事件</dt><dd id="ov-dropped">0</dd></div>
          <div class="overhead-item"><dt>本地增强推理秒数（GPU 代理）</dt><dd id="ov-gpu-2">0 s</dd></div>
          <div class="overhead-item"><dt>SQLite + WAL + SHM</dt><dd id="ov-storage-2">0 MB</dd></div>
        </dl>
        <div class="mode-note" id="mode-note">—</div>
      </aside>
    </div>

    <section class="card tablecard" aria-labelledby="detail-title">
      <div class="panel-head"><h2 id="detail-title">成本归因明细</h2><span class="kicker">按会话 / 任务 / 模型 / 工具 / 请求</span></div>
      <div class="tabs" role="tablist" aria-label="明细视图">
        <button class="tab" type="button" role="tab" id="tab-sessions" data-tab="sessions" aria-selected="true" aria-controls="table-wrap">按会话</button>
        <button class="tab" type="button" role="tab" id="tab-tasks" data-tab="tasks" aria-selected="false" aria-controls="table-wrap">按任务</button>
        <button class="tab" type="button" role="tab" id="tab-models" data-tab="models" aria-selected="false" aria-controls="table-wrap">按模型</button>
        <button class="tab" type="button" role="tab" id="tab-tools" data-tab="tools" aria-selected="false" aria-controls="table-wrap">按工具</button>
        <button class="tab" type="button" role="tab" id="tab-requests" data-tab="requests" aria-selected="false" aria-controls="table-wrap">请求明细</button>
      </div>
      <div class="table-toolbar">
        <span class="table-caption" id="table-caption">—</span>
        <button class="btn small" type="button" id="download-json">下载当前报告 JSON</button>
      </div>
      <div class="table-scroll" id="table-wrap" role="tabpanel" aria-labelledby="tab-sessions"></div>
    </section>

    <section class="card notes" aria-labelledby="notes-title">
      <h2 id="notes-title">口径与隐私</h2>
      <ul id="notes"></ul>
    </section>
  </div>
  <footer class="pagefoot">
    <span><strong>AgentCost Lens</strong> · 本地优先，默认只存元数据；不保存 prompt / response / 工具参数全文。</span>
    <span>无 CDN · 无遥测 · 无自动优化执行 · 估算费用不是供应商账单</span>
  </footer>
</main>
<script>
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = { meta: null, report: null, tab: "sessions", filters: { session_id: "", task_id: "", model: "" }, token: 0 };
  const $id = (x) => document.getElementById(x);
  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }
  function int(value) { return Math.round(Number(value || 0)).toLocaleString("en-US"); }
  function num(value, digits) { return Number(value || 0).toLocaleString("en-US", { minimumFractionDigits: digits || 0, maximumFractionDigits: digits || 0 }); }
  function ratio(value) { return value == null ? "—" : (Number(value) * 100).toFixed(1) + "%"; }
  function money(value, currency) {
    if (value == null) return "—";
    const n = Number(value);
    if (!isFinite(n)) return "—";
    const cur = String(currency || "USD").toUpperCase();
    const sign = n < 0 ? "-" : "";
    const a = Math.abs(n);
    if (cur !== "USD") return sign + a.toFixed(2) + " " + cur;
    if (a >= 1) return sign + "$" + a.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (a >= 0.01) return sign + "$" + a.toFixed(4);
    if (a >= 0.000001) return sign + "$" + a.toFixed(6);
    return sign + "$" + a.toFixed(8);
  }
  function ms(value) { return value == null ? "—" : Number(value).toLocaleString("en-US", { maximumFractionDigits: 1, minimumFractionDigits: 1 }) + " ms"; }
  function setText(id, text) { const node = $(id); if (node) node.textContent = text; }
  function safeSeverity(value) { return ["actionable", "warning", "info"].includes(value) ? value : "info"; }
  const SEV_LABEL = { actionable: "可节省 / 可行动", warning: "注意", info: "信息" };
  function showError(message) { const node = $("error"); node.textContent = message; node.hidden = false; }
  function hideError() { const node = $("error"); node.hidden = true; node.textContent = ""; }
  async function getJSON(url) {
    const response = await fetch(url, { cache: "no-store", headers: { "Accept": "application/json" } });
    let payload = null;
    try { payload = await response.json(); } catch (_err) { payload = null; }
    if (!response.ok) throw new Error((payload && payload.error) || ("请求失败（HTTP " + response.status + "）"));
    return payload;
  }
  function populateSelect(id, values, current, allLabel) {
    const select = $(id);
    select.replaceChildren();
    const all = document.createElement("option"); all.value = ""; all.textContent = allLabel || "全部";
    select.appendChild(all);
    (values || []).forEach((value) => {
      const option = document.createElement("option");
      option.value = String(value);
      option.textContent = String(value);
      select.appendChild(option);
    });
    select.value = (values || []).includes(current) ? current : "";
  }
  function syncSelects() {
    const meta = state.meta || { filters: {} };
    const f = meta.filters || {};
    populateSelect("filter-session", f.session_ids || [], state.filters.session_id, "全部会话");
    populateSelect("filter-task", f.task_ids || [], state.filters.task_id, "全部任务");
    populateSelect("filter-model", f.models || [], state.filters.model, "全部模型");
  }
  async function refreshMeta() {
    try { state.meta = await getJSON("/api/meta"); syncSelects(); }
    catch (err) { showError("无法读取本地元数据：" + err.message); }
  }
  async function loadReport() {
    const token = ++state.token;
    document.body.classList.add("is-loading");
    $("apply-filters").disabled = true;
    const params = new URLSearchParams();
    Object.keys(state.filters).forEach((key) => { if (state.filters[key]) params.set(key, state.filters[key]); });
    try {
      const report = await getJSON("/api/report" + (params.toString() ? "?" + params.toString() : ""));
      if (token !== state.token) return;
      state.report = report;
      hideError();
      render();
      await refreshMeta();
    } catch (err) {
      if (token === state.token) showError("无法读取本地报告：" + err.message);
    } finally {
      if (token === state.token) { document.body.classList.remove("is-loading"); $("apply-filters").disabled = false; }
    }
  }
  function renderMode(monitor) {
    const pill = $("mode-pill");
    let label = "规则模式";
    if (monitor.capture_enabled === false) label = "已暂停采集";
    else if (monitor.degraded) label = "已降级 · 纯规则";
    else if (Number(monitor.plugin_overhead_tokens || 0) > 0) label = "规则 + 本地增强";
    pill.textContent = label;
    pill.classList.toggle("is-warn", !!monitor.degraded || monitor.capture_enabled === false);
    setText("mode-note", monitor.capture_enabled === false
      ? "实时采集开关已关闭：代理与 hooks 仍正常转发 / 执行，但不再记录新的 LLM 请求，也不会调用本地小模型；当前显示历史数据。可在悬浮窗点击“采集”开关，或运行 agentcost switch on 恢复。"
      : monitor.degraded
        ? "已自动降级为纯规则模式：" + (monitor.degrade_reason || "超过护栏阈值") + "。采集与规则归因继续运行；可选本地增强已禁用。"
        : "规则模式正常。本地小模型增强默认关闭；仅在配置且阈值内按需/会话结束后运行，不参与任何统计。额外 API Token 始终为 0。");
  }
  function renderKpis(r) {
    const t = r.totals, m = r.self_monitor || {}, currency = r.currency || "USD";
    setText("kpi-cost", t.priced_requests ? money(t.estimated_cost, currency) : "—");
    setText("kpi-cost-sub", t.priced_requests
      ? "已定价 " + t.priced_requests + " / " + t.requests + " 个请求 · 未定价 " + t.unpriced_requests + " · 估算费用，不是账单"
      : "没有已定价请求；请在价格表 TOML 中配置模型单价（未知模型不会当作 $0）");
    setText("kpi-cache", ratio(t.cache_read_share));
    setText("kpi-cache-sub", int(t.cache_read_tokens) + " 缓存读取 Token · 占全部 Token（输入 + 输出）");
    setText("kpi-hit", ratio(t.cache_hit_rate));
    setText("kpi-hit-sub", "缓存读取 / 总输入 Token（input + cache_read + cache_write）");
    const contextAvailable = Number(t.context_total || 0) > 0 || Number(t.tool_schema_tokens || 0) > 0;
    setText("kpi-schema", contextAvailable ? ratio(t.tool_schema_token_share) : "—");
    setText("kpi-schema-sub", contextAvailable
      ? int(t.tool_schema_tokens) + " Token · 注入工具 schema 占输入 Token（本地 tokenizer 估算）"
      : "未采集上下文 · 仅统计真实 usage");
    setText("kpi-waste", contextAvailable ? ratio(t.context_waste_rate) : "—");
    setText("kpi-waste-sub", contextAvailable
      ? int(t.unused_tool_schema_tokens) + " Token 未调用 · 占已注入 Schema " + ratio(t.unused_schema_token_share)
      : "未采集工具 Schema · 不计算可节省上限");
    if (t.retry_loop_requests > 0 && t.priced_retry_loop_requests > 0) setText("kpi-retry", money(t.retry_loop_cost, currency));
    else setText("kpi-retry", t.retry_loop_requests > 0 ? int(t.retry_loop_requests) + " 个请求" : "0");
    setText("kpi-retry-sub", "重试 " + int(t.retry_requests) + " · 循环 " + int(t.loop_requests) + " · 占已定价费用 " + ratio(t.retry_loop_cost_share) + (t.priced_retry_loop_requests ? " · 上限提示" : ""));
    setText("kpi-requests", int(t.requests));
    setText("kpi-requests-sub", "实测 usage " + int(t.measured_usage_requests) + " · 估算 " + int(t.estimated_usage_requests) + " · 非 ok " + int(t.error_requests) + " · 平均延迟 " + ms(t.latency_ms_avg) + " · 本地算力 " + num(t.local_compute_seconds, 2) + " s");
    setText("kpi-plugin-main", m.capture_enabled === false ? "已暂停采集 · 历史数据" : (m.degraded ? "已降级 · 纯规则模式" : (Number(m.plugin_overhead_tokens || 0) > 0 ? "规则 + 可选本地增强" : "规则模式 · 本地增强默认关闭")));
    setText("kpi-plugin-sub", "队列丢弃 " + int(m.dropped_events) + " · hook 调用 " + int(m.hook_calls) + " · 采样 " + int(m.samples) + " 次快照 · 额外 API Token 结构上恒为 0");
    setText("ov-tokens", int(m.plugin_overhead_tokens) + " tok");
    setText("ov-latency", num(m.plugin_overhead_latency_ms, 3) + " ms");
    setText("ov-gpu", num(m.plugin_overhead_gpu_seconds, 3) + " s");
    setText("ov-storage", num(m.plugin_storage_mb, 3) + " MB");
    setText("ov-latency-2", num(m.plugin_overhead_latency_ms, 3) + " ms");
    setText("ov-dropped", int(m.dropped_events) + " 个事件");
    setText("ov-gpu-2", num(m.plugin_overhead_gpu_seconds, 3) + " s");
    setText("ov-storage-2", num(m.plugin_storage_mb, 3) + " MB");
  }
  function renderFindings(r) {
    const currency = r.currency || "USD";
    const list = r.findings || [];
    $("findings").innerHTML = list.map((f, index) => {
      const sev = safeSeverity(f.severity);
      let save = "";
      if (f.id === "unused_tool_schemas" && f.savings_tokens != null) {
        const totalCost = Number((r.totals || {}).estimated_cost || 0);
        const upperIsTheoretical = f.savings_cost_estimate != null && totalCost > 0 && f.savings_cost_estimate > totalCost;
        save = '<div class="finding-save"><strong>可节省口径：</strong>最多 ' + esc(int(f.savings_tokens)) + " Token" +
          (f.savings_cost_estimate != null
            ? " · " + (upperIsTheoretical ? "未计缓存理论上限 " : "按基础输入单价上限估算 ") + esc(money(f.savings_cost_estimate, currency))
            : " · 费用未知（模型未定价）") +
          (f.savings_cost_reference != null ? " · 按当前缓存结构参考 " + esc(money(f.savings_cost_reference, currency)) : "") +
          " · 未考虑缓存行为变化，不是账单承诺</div>";
      } else if (f.id === "retry_and_loops" && f.savings_cost_estimate != null) {
        save = '<div class="finding-save"><strong>命中费用口径：</strong>' + esc(money(f.savings_cost_estimate, currency)) + " · 被规则标记请求的估算费用（上限提示，并非全部可节省金额）</div>";
      }
      return '<article class="finding finding--' + sev + '">' +
        '<div class="finding-top"><span class="finding-num">' + String(index + 1).padStart(2, "0") + '</span><div class="finding-body">' +
        '<div class="finding-title"><span class="tag ' + sev + '">' + esc(SEV_LABEL[sev]) + "</span> " + esc(f.title) + "</div>" +
        '<div class="finding-detail">' + esc(f.detail) + "</div>" + save +
        '<div class="finding-action"><strong>建议</strong>　' + esc(f.recommendation) + "</div>" +
        "</div></div></article>";
    }).join("");
  }
  function renderContext(r) {
    const t = r.totals;
    const parts = [
      ["system", "System", "#214d3c", Number(t.context_system || 0)],
      ["tools", "Tools", "#dfa23e", Number(t.context_tools || 0)],
      ["history", "History", "#52927a", Number(t.context_history || 0)],
      ["memory", "Memory", "#7a6aa9", Number(t.context_memory || 0)],
      ["retrieved", "Retrieved", "#4b8dac", Number(t.context_retrieved || 0)]
    ];
    const total = parts.reduce((sum, p) => sum + p[3], 0);
    $("context-bar").innerHTML = parts.map((p) => {
      if (!p[3] || !total) return "";
      const width = (p[3] / total * 100).toFixed(3);
      return '<div class="seg seg-' + p[0] + '" style="width:' + width + '%" title="' + esc(p[1] + " " + int(p[3]) + " Token") + '"></div>';
    }).join("");
    $("context-legend").innerHTML = parts.map((p) =>
      '<div class="legend-item"><span class="legend-name"><i class="legend-dot" style="background:' + p[2] + '"></i>' + esc(p[1]) +
      '</span><span class="legend-val">' + esc(int(p[3])) + " · " + (total ? esc((p[3] / total * 100).toFixed(1)) + "%" : "—") + "</span></div>"
    ).join("");
    const coverage = t.context_coverage;
    const toolsOnlyContext = Number(t.context_total || 0) > 0 && Number(t.context_total) === Number(t.tool_schema_tokens || 0);
    setText("context-note", coverage == null
      ? "显式上下文覆盖：—（尚无输入 usage）"
      : toolsOnlyContext
        ? "仅工具 Schema（DSH usage 导入）覆盖总输入的 " + ratio(coverage) + "；系统提示、历史消息、memory、retrieved 未重建。"
        : "显式上下文覆盖总输入 Token 的 " + ratio(coverage) + "；未分解约 " + ratio(Math.max(0, 1 - coverage)) + "（可能来自估算偏差、包装层、工具消息或图片）");
  }
  function fmtRowCost(value, currency) { return value == null ? "—" : money(value, currency); }
  const TABLE_DEFS = {
    sessions: {
      caption: (r) => "按会话 · " + r.sessions.length + " 个会话",
      columns: [
        ["session", "session_id"], ["req", "#"], ["input", "输入"], ["output", "输出"], ["cache", "缓存读取"], ["hit", "缓存命中"], ["schema", "Schema Token"], ["unused", "未用 Schema"], ["loop", "重试/循环"], ["cost", "估算费用"]
      ],
      rows: (r) => r.sessions.map((x) => [esc(x.session_id), int(x.requests), int(x.input_tokens), int(x.output_tokens), int(x.cache_read_tokens), ratio(x.cache_hit_rate), int(x.tool_schema_tokens), int(x.unused_tool_schema_tokens), int(x.retry_loop_requests), x.priced_requests ? esc(fmtRowCost(x.estimated_cost, r.currency)) : "—"]),
      num: [1, 2, 3, 4, 5, 6, 7, 8, 9], mono: [0]
    },
    tasks: {
      caption: (r) => "按任务 · " + r.tasks.length + " 个任务",
      columns: [
        ["task", "task_id"], ["req", "#"], ["input", "输入"], ["output", "输出"], ["cache", "缓存读取"], ["hit", "缓存命中"], ["schema", "Schema Token"], ["unused", "未用 Schema"], ["loop", "重试/循环"], ["cost", "估算费用"]
      ],
      rows: (r) => r.tasks.map((x) => [esc(x.task_id), int(x.requests), int(x.input_tokens), int(x.output_tokens), int(x.cache_read_tokens), ratio(x.cache_hit_rate), int(x.tool_schema_tokens), int(x.unused_tool_schema_tokens), int(x.retry_loop_requests), x.priced_requests ? esc(fmtRowCost(x.estimated_cost, r.currency)) : "—"]),
      num: [1, 2, 3, 4, 5, 6, 7, 8, 9], mono: [0]
    },
    models: {
      caption: (r) => "按模型 · " + r.models.length + " 个模型",
      columns: [
        ["model", "model"], ["req", "#"], ["input", "输入"], ["output", "输出"], ["cache_rd", "缓存读取"], ["cache_wr", "缓存写入"], ["reason", "推理 Token"], ["unused", "未用 Schema"], ["priced", "定价覆盖"], ["cost", "估算费用"]
      ],
      rows: (r) => r.models.map((x) => [esc(x.model), int(x.requests), int(x.input_tokens), int(x.output_tokens), int(x.cache_read_tokens), int(x.cache_write_tokens), int(x.reasoning_tokens), int(x.unused_tool_schema_tokens), ratio(x.priced_coverage), x.priced_requests ? esc(fmtRowCost(x.estimated_cost, r.currency)) : "—"]),
      num: [1, 2, 3, 4, 5, 6, 7, 8, 9], mono: [0]
    },
    tools: {
      caption: (r) => "按工具 · 工具归因费用 = 请求费用在当次不同被调工具间均分；不等于边际成本，未用 Schema 可节省估算不可与它相加",
      columns: [
        ["tool", "tool"], ["inject", "注入"], ["called", "调用请求"], ["calls", "调用"], ["fail", "失败"], ["schema", "注入 Schema"], ["unused", "未用 Schema"], ["save", "未用费用上限估算"], ["alloc", "工具归因费用"], ["alloc_tok", "归因 Token"]
      ],
      rows: (r) => r.tools.map((x) => [esc(x.tool_name), int(x.injections), int(x.called_requests), int(x.calls), int(x.failed_calls), int(x.schema_tokens_injected), int(x.unused_schema_tokens), x.unused_schema_cost_estimate == null ? "未定价" : esc(fmtRowCost(x.unused_schema_cost_estimate, r.currency)), esc(fmtRowCost(x.allocated_cost, r.currency)), num(x.allocated_total_tokens, 1)]),
      num: [1, 2, 3, 4, 5, 6, 7, 8, 9], mono: [0]
    },
    requests: {
      caption: (r) => "最近请求 · 最多显示 100 条（共 " + r.requests.length + " 条；完整数据请下载 JSON）",
      columns: [
        ["time", "时间 (UTC)"], ["session", "会话"], ["task", "任务"], ["model", "模型"], ["in", "输入 Token"], ["out", "输出"], ["cache", "缓存读取"], ["cost", "估算费用"], ["flags", "标记"]
      ],
      rows: (r) => r.requests.slice(-100).reverse().map((x) => {
        const chips = [];
        if (x.is_retry) chips.push('<span class="tag retry">retry #' + esc(x.attempt) + "</span>");
        if (x.is_loop) chips.push('<span class="tag loop">loop</span>');
        if (x.is_estimated) chips.push('<span class="tag est">估算</span>');
        if (x.status !== "ok") chips.push('<span class="tag warning">' + esc(x.status) + "</span>");
        if (!chips.length) chips.push('<span class="tag neutral">ok</span>');
        return [
          '<span class="mono">' + esc(String(x.timestamp || "").replace("T", " ").slice(0, 19)) + "</span>",
          '<span title="' + esc(x.session_id) + '">' + esc(x.session_id) + "</span>",
          esc(x.task_id), esc(x.model), int(x.total_input_tokens), int(x.output_tokens), int(x.cache_read_tokens),
          '<span class="cost">' + (x.estimated_cost == null ? "—" : esc(money(x.estimated_cost, x.currency || r.currency))) + "</span>",
          '<span class="chips">' + chips.join("") + "</span>"
        ];
      }),
      num: [4, 5, 6, 7], mono: []
    }
  };
  function renderTable() {
    const r = state.report;
    if (!r) return;
    const def = TABLE_DEFS[state.tab] || TABLE_DEFS.sessions;
    const rows = def.rows(r);
    const head = "<tr>" + def.columns.map((col, i) => '<th scope="col"' + (def.num.includes(i) ? ' class="num"' : "") + ">" + esc(col[1]) + "</th>").join("") + "</tr>";
    const body = rows.length ? rows.map((row) => "<tr>" + row.map((cell, i) => '<td' + (def.num.includes(i) ? ' class="num"' : "") + (def.mono.includes(i) ? ' style="font-family:var(--mono);font-size:11.5px"' : "") + ">" + cell + "</td>").join("") + "</tr>").join("") : '<tr><td colspan="' + def.columns.length + '" style="padding:26px;text-align:center;color:var(--muted)">当前筛选下没有数据</td></tr>';
    $("table-wrap").innerHTML = '<table class="data"><thead>' + head + "</thead><tbody>" + body + "</tbody></table>";
    setText("table-caption", typeof def.caption === "function" ? def.caption(r) : "");
    document.querySelectorAll(".tab").forEach((button) => {
      const active = button.dataset.tab === state.tab;
      button.setAttribute("aria-selected", active ? "true" : "false");
      button.tabIndex = active ? 0 : -1;
    });
    $("table-wrap").setAttribute("aria-labelledby", "tab-" + state.tab);
  }
  function render() {
    const r = state.report;
    if (!r) return;
    const t = r.totals, monitor = r.self_monitor || {};
    const hasFilters = Object.values(state.filters).some(Boolean);
    $("updated").textContent = "更新于 " + new Date(r.generated_at).toLocaleString("zh-CN", { hour12: false });
    renderMode(monitor);
    document.title = "AgentCost Lens · " + (t.priced_requests ? money(t.estimated_cost, r.currency) : t.requests + " 请求");
    if (!t.requests) {
      $("dashboard").hidden = true;
      $("empty").hidden = false;
      $("empty-reset").hidden = !hasFilters;
      $("empty-title").textContent = hasFilters ? "当前筛选没有匹配请求" : "还没有可展示的请求";
      setText("empty-text", hasFilters ? "换一个会话、任务或模型，或者重置筛选回到全部记录。" : "运行 agentcost demo 导入示例会话，或用 agentcost import-log / agentcost proxy 开始采集。");
      return;
    }
    $("dashboard").hidden = false;
    $("empty").hidden = true;
    renderKpis(r);
    renderFindings(r);
    renderContext(r);
    renderTable();
    $("notes").innerHTML = (r.notes || []).map((note) => "<li>" + esc(note) + "</li>").join("");
  }
  function downloadReport() {
    if (!state.report) return;
    const blob = new Blob([JSON.stringify(state.report, null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "agentcost-lens-report.json";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  }
  function resetFilters() {
    state.filters = { session_id: "", task_id: "", model: "" };
    ["filter-session", "filter-task", "filter-model"].forEach((id) => { $(id).value = ""; });
    loadReport();
  }
  function init() {
    $("filter-form").addEventListener("submit", (event) => { event.preventDefault(); loadReport(); });
    [["filter-session", "session_id"], ["filter-task", "task_id"], ["filter-model", "model"]].forEach(([id, key]) => {
      $(id).addEventListener("change", (event) => { state.filters[key] = event.target.value; loadReport(); });
    });
    $("reset-filters").addEventListener("click", resetFilters);
    $("empty-reset").addEventListener("click", resetFilters);
    $("download-json").addEventListener("click", downloadReport);
    document.querySelectorAll(".tab").forEach((button) => {
      button.addEventListener("click", () => { state.tab = button.dataset.tab; renderTable(); });
      button.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
        event.preventDefault();
        const tabs = Array.from(document.querySelectorAll(".tab"));
        const index = (tabs.indexOf(button) + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        tabs[index].focus();
        tabs[index].click();
      });
    });
    refreshMeta().then(loadReport);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
</script>
</body>
</html>
'''


class _DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], owner: "DashboardServer"):
        super().__init__(address, handler)
        self.owner = owner


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AgentCostLensDashboard/0.1"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def log_error(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    @property
    def owner(self) -> "DashboardServer":
        return self.server.owner  # type: ignore[attr-defined]

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _json(self, status: int, payload: Mapping[str, Any]) -> None:
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            status = 500
            body = json.dumps({"error": "cannot serialize report"}).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._send(200, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/health":
            self._json(200, {"status": "ok", "service": "agentcost-lens-dashboard", "local_first": True})
            return
        if path == "/api/meta":
            owner = self.owner
            try:
                options = owner.db.get_filter_options()
                degrade = owner.db.get_degrade_state()
                self._json(
                    200,
                    {
                        "generated_at": now_iso(),
                        "db_name": owner.config.db_path.name,
                        "requests": owner.db.count_requests(),
                        "filters": options,
                        "degraded": bool(degrade.get("degraded")),
                        "capture_enabled": owner.db.is_capture_enabled(),
                        "prices_configured": bool(owner.price_table.patterns),
                    },
                )
            except Exception:
                self._json(500, {"error": "无法读取本地元数据"})
            return
        if path == "/api/report":
            params = parse_qs(parsed.query, keep_blank_values=True)

            def one(name: str) -> str | None:
                values = params.get(name) or []
                value = values[0].strip() if values else ""
                if len(value) > 200:
                    raise ValueError(f"{name} filter is too long")
                return value or None

            try:
                report = build_report(
                    self.owner.db,
                    session_id=one("session_id"),
                    task_id=one("task_id"),
                    model=one("model"),
                    price_table=self.owner.price_table,
                    tokenizer_name=get_tokenizer().name,
                )
                self._json(200, report)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except Exception:
                self._json(500, {"error": "无法生成本地报告，请检查数据库状态"})
            return
        self._json(404, {"error": "not found"})


class DashboardServer:
    """Loopback Dashboard server. It only reads the local Lens SQLite database."""

    def __init__(
        self,
        config: LensConfig,
        price_table: PriceTable | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        self.config = config
        self.db = Database(config.db_path)
        self.price_table = price_table or PriceTable(source="no-prices")
        bind_host = host or config.dashboard.host
        bind_port = config.dashboard.port if port is None else port
        self._httpd = _DashboardHTTPServer((bind_host, int(bind_port)), _DashboardHandler, self)
        self.host, self.port = self._httpd.server_address[0], int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None
        self._closed = False

    def start_background(self) -> "DashboardServer":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="agentcost-lens-dashboard",
            daemon=True,
        )
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        try:
            self._httpd.serve_forever(poll_interval=0.2)
        finally:
            self._closed = True
            self._httpd.server_close()

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(timeout=3.0)
        self._httpd.server_close()


def serve_dashboard(config: LensConfig, price_table: PriceTable | None = None) -> int:
    server = DashboardServer(config, price_table)
    print(f"AgentCost Lens Dashboard: http://{server.host}:{server.port}")
    print(f"  本地数据库: {config.db_path}（只读）")
    print("  仅提供内嵌静态页与本地报告 API；无 CDN、无遥测、无外部上传。Ctrl+C 停止。")
    if server.host not in {"127.0.0.1", "localhost", "::1"}:
        print("  警告: 当前绑定地址不是 loopback（由 --host 显式指定）；请确认网络访问边界。")
    import sys

    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard 已停止。")
    return 0

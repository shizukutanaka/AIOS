"""Zero-dependency, localhost-only Web UI dashboard for `aiosd`.

Served at `GET /` and `GET /ui` by `aictl/daemon/aiosd.py`.
- 100% self-contained HTML/CSS/JS: zero external CDN, font, or script requests
  (safe for air-gapped environments).
- Read-only observability dashboard over existing `/v1/*` JSON endpoints:
  `/v1/health`, `/v1/node`, `/v1/broker/engines`, `/v1/models`,
  `/v1/metering`, `/v1/metrics/slo`, and `/v1/audit`.
"""

from __future__ import annotations

from html import escape

from aictl import __version__ as VERSION


def render_dashboard_html(version: str = VERSION) -> str:
    """Return the self-contained HTML dashboard document."""
    ver = escape(version)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect width='16' height='16' rx='3' fill='%2338bdf8'/%3E%3C/svg%3E">
<title>AIOS Local Dashboard ({ver})</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8; --ok: #22c55e;
    --warn: #f59e0b; --err: #ef4444; --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5;
  }}
  header {{
    display: flex; justify-content: space-between; align-items: center;
    padding: 1rem 1.5rem; border-bottom: 1px solid var(--border);
    background: #0b1220;
  }}
  header h1 {{ margin: 0; font-size: 1.1rem; font-weight: 600; }}
  header .meta {{ display: flex; gap: 0.75rem; align-items: center; font-size: 0.85rem; color: var(--muted); }}
  button {{
    background: var(--card); color: var(--text); border: 1px solid var(--border);
    padding: 0.35rem 0.75rem; border-radius: 6px; cursor: pointer; font-size: 0.85rem;
  }}
  button:hover {{ border-color: var(--accent); }}
  main {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
    gap: 1rem; padding: 1.25rem 1.5rem; max-width: 1400px; margin: 0 auto;
  }}
  .card {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: 10px; padding: 1rem 1.15rem;
  }}
  .card h2 {{
    margin: 0 0 0.75rem; font-size: 0.9rem; text-transform: uppercase;
    letter-spacing: 0.05em; color: var(--accent);
  }}
  .kv {{ display: flex; justify-content: space-between; padding: 0.25rem 0; border-bottom: 1px solid #263449; font-size: 0.9rem; }}
  .kv:last-child {{ border-bottom: none; }}
  .k {{ color: var(--muted); }}
  .v {{ font-family: ui-monospace, SFMono-Regular, monospace; }}
  .badge {{ display: inline-block; padding: 0.1rem 0.45rem; border-radius: 999px; font-size: 0.75rem; font-weight: 600; }}
  .ok {{ background: rgba(34,197,94,0.18); color: var(--ok); }}
  .warn {{ background: rgba(245,158,11,0.18); color: var(--warn); }}
  .err {{ background: rgba(239,68,68,0.18); color: var(--err); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.82rem; }}
  th, td {{ text-align: left; padding: 0.35rem 0.4rem; border-bottom: 1px solid #263449; }}
  th {{ color: var(--muted); font-weight: 500; }}
  .wide {{ grid-column: 1 / -1; }}
  .muted {{ color: var(--muted); font-size: 0.85rem; }}
</style>
</head>
<body>
<header>
  <h1>AIOS Local Inference Dashboard <span class="muted">v{ver}</span></h1>
  <div class="meta">
    <span id="status-badge" class="badge warn">connecting…</span>
    <span id="updated-at"></span>
    <label><input type="checkbox" id="auto-refresh" checked> Auto (5s)</label>
    <button id="refresh-btn" type="button">Refresh</button>
  </div>
</header>
<main>
  <section class="card">
    <h2>System &amp; Health</h2>
    <div id="health-box" class="muted">Loading…</div>
  </section>
  <section class="card">
    <h2>Cost-Reduction Metrics</h2>
    <div id="cost-box" class="muted">Loading…</div>
  </section>
  <section class="card">
    <h2>Inference Engines</h2>
    <div id="engines-box" class="muted">Loading…</div>
  </section>
  <section class="card">
    <h2>SLO &amp; Models</h2>
    <div id="slo-box" class="muted">Loading…</div>
  </section>
  <section class="card wide">
    <h2>Recent Audit Events</h2>
    <div id="audit-box" class="muted">Loading…</div>
  </section>
</main>
<script>
(function() {{
  function esc(s) {{
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }}
  function kv(k, v) {{
    return '<div class="kv"><span class="k">' + esc(k) + '</span><span class="v">' + esc(v) + '</span></div>';
  }}
  async function getJson(url) {{
    const r = await fetch(url, {{ headers: {{ "Accept": "application/json" }} }});
    if (!r.ok) throw new Error(url + " -> " + r.status);
    return r.json();
  }}
  async function refresh() {{
    const badge = document.getElementById("status-badge");
    try {{
      const [health, metering, engines, models, slo, audit] = await Promise.all([
        getJson("/v1/health"),
        getJson("/v1/metering"),
        getJson("/v1/broker/engines").catch(() => ({{ engines: [] }})),
        getJson("/v1/models").catch(() => ({{ models: [] }})),
        getJson("/v1/metrics/slo").catch(() => ({{}})),
        getJson("/v1/audit").catch(() => ({{ events: [] }})),
      ]);
      badge.textContent = health.status === "ok" ? "healthy" : String(health.status || "unknown");
      badge.className = "badge " + (health.status === "ok" ? "ok" : "warn");
      document.getElementById("updated-at").textContent = "Updated " + new Date().toLocaleTimeString();

      document.getElementById("health-box").innerHTML =
        kv("Profile", health.profile || "unknown") +
        kv("Container runtime", health.container_runtime || "none") +
        kv("Initialized", health.initialized ? "yes" : "no") +
        kv("Uptime", Math.round(health.uptime_seconds || 0) + "s");

      const cr = (metering && metering.cost_reduction) || {{}};
      const levers = cr.levers || {{}};
      document.getElementById("cost-box").innerHTML =
        kv("Total saved (est.)", "$" + Number(cr.total_cost_saved_usd || 0).toFixed(4) + " (" + Number(cr.cost_reduction_pct || 0).toFixed(1) + "%)") +
        kv("Semantic cache", "$" + Number((levers.semantic_cache || {{}}).saved_usd || 0).toFixed(4)) +
        kv("Partial KV reuse", "$" + Number((levers.partial_kv_reuse || {{}}).saved_usd || 0).toFixed(4)) +
        kv("Cascade routing", "$" + Number((levers.cascade_routing || {{}}).saved_usd || 0).toFixed(4)) +
        kv("Local vs cloud", "$" + Number((levers.local_vs_cloud || {{}}).saved_usd || 0).toFixed(4)) +
        kv("Metered tokens", Number(metering.total_tokens || 0).toLocaleString());

      const engList = Array.isArray(engines.engines) ? engines.engines : [];
      document.getElementById("engines-box").innerHTML = engList.length === 0
        ? '<p class="muted">No engines discovered.</p>'
        : '<table><thead><tr><th>Engine</th><th>Status</th><th>Endpoint</th></tr></thead><tbody>' +
          engList.map(e => {{
            const isUp = Boolean(e.reachable || e.healthy);
            const label = e.status || (isUp ? 'up' : 'down');
            return '<tr><td>' + esc(e.engine || e.name) + '</td><td>' +
              '<span class="badge ' + (isUp ? 'ok' : 'err') + '">' + esc(label) + '</span></td><td>' +
              esc(e.endpoint || '') + '</td></tr>';
          }}).join('') + '</tbody></table>';

      const modelList = Array.isArray(models.models) ? models.models : [];
      const sloInfo = (slo && slo.slo) || slo || {{}};
      const sloOk = sloInfo.compliant !== false;
      const violCount = Array.isArray(sloInfo.violations) ? sloInfo.violations.length : 0;
      document.getElementById("slo-box").innerHTML =
        kv("Registered models", modelList.length) +
        kv("SLO compliant", sloOk ? "yes" : "no (" + violCount + " violations)") +
        kv("Metered entities", metering.total_entities || 0);

      const rawAudit = Array.isArray(audit.entries)
        ? audit.entries
        : (Array.isArray(audit.events) ? audit.events : []);
      const events = rawAudit.slice(-10).reverse();
      document.getElementById("audit-box").innerHTML = events.length === 0
        ? '<p class="muted">No audit events recorded yet.</p>'
        : '<table><thead><tr><th>Time</th><th>Event</th><th>Resource</th><th>Outcome</th></tr></thead><tbody>' +
          events.map(ev => '<tr><td>' + esc(ev.timestamp || '') + '</td><td>' + esc(ev.event || '') +
            '</td><td>' + esc(ev.resource || '') + '</td><td>' + esc(ev.outcome || '') + '</td></tr>').join('') +
          '</tbody></table>';
    }} catch (err) {{
      badge.textContent = "error";
      badge.className = "badge err";
    }}
  }}
  document.getElementById("refresh-btn").addEventListener("click", refresh);
  refresh();
  setInterval(() => {{
    if (document.getElementById("auto-refresh").checked) refresh();
  }}, 5000);
}})();
</script>
</body>
</html>
"""

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fmtT = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour12: false }) + "." + String(Math.floor((ts % 1) * 1000)).padStart(3, "0");
const fmtRun = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour12: false }) : "-";
let S = null, pendingPlan = null, pendingAction = "approve", layout = null;

function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), 4000); }

function getToken() { try { return sessionStorage.getItem("rl_approver_token") || ""; } catch { return ""; } }
function saveToken(t) { try { if (t) sessionStorage.setItem("rl_approver_token", t); else sessionStorage.removeItem("rl_approver_token"); } catch {} }

async function post(url, token) {
  const headers = token ? { "X-Approver-Token": token } : {};
  const r = await fetch(url, { method: "POST", headers });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || r.statusText);
  return j;
}

// ---- topology layout: layer = longest path from an entry service ----
function computeLayout(topo) {
  const { services, edges } = topo, depth = {};
  const callees = new Set(edges.map((e) => e[1]));
  const roots = services.filter((s) => !callees.has(s));
  const visit = (s, d) => { if ((depth[s] ?? -1) >= d) return; depth[s] = d; edges.filter((e) => e[0] === s).forEach((e) => visit(e[1], d + 1)); };
  roots.forEach((r) => visit(r, 0));
  services.forEach((s) => (depth[s] ??= 0));
  const layers = {};
  services.forEach((s) => (layers[depth[s]] ??= []).push(s));
  const pos = {}, nL = Object.keys(layers).length;
  Object.entries(layers).forEach(([d, arr]) => arr.forEach((s, i) => {
    pos[s] = { x: (520 / (arr.length + 1)) * (i + 1), y: 40 + d * (300 / Math.max(1, nL - 1)) };
  }));
  return pos;
}

function drawTopo() {
  const topo = S.topology; layout ??= computeLayout(topo);
  const inc = S.incident, blast = inc?.blast;
  let svg = `<defs><marker id="arr" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#5b6675"/></marker></defs>`;
  for (const [a, b] of topo.edges) {
    const p = layout[a], q = layout[b]; const dx = q.x - p.x, dy = q.y - p.y, L = Math.hypot(dx, dy);
    const k1 = 24 / L, k2 = 26 / L;
    const hot = blast && (b === inc.root || blast.affected_services.includes(b)) && (blast.affected_services.includes(a));
    svg += `<line x1="${p.x + dx * k1}" y1="${p.y + dy * k1}" x2="${q.x - dx * k2}" y2="${q.y - dy * k2}" stroke="${hot ? "#d29922" : "#3b4552"}" stroke-width="${hot ? 2.2 : 1.4}" marker-end="url(#arr)"/>`;
  }
  for (const s of topo.services) {
    const p = layout[s], h = S.health[s] || {};
    let col = "#3fb950";
    if (h.state === "learning" || h.state === "idle") col = "#4b5563";
    if (h.anomalous) col = "#d29922";
    if (inc && inc.root === s) col = "#f85149";
    const sub = h.state === "learning" ? "learning" : `${h.requests ?? 0} req · ${Math.round((h.err_rate || 0) * 100)}% err`;
    svg += `<g><rect x="${p.x - 52}" y="${p.y - 22}" width="104" height="44" rx="9" fill="#0f141b" stroke="${col}" stroke-width="${inc && inc.root === s ? 3 : 2}"/>
      <text x="${p.x}" y="${p.y - 3}" text-anchor="middle" fill="#e6edf3" font-size="13" font-weight="700">${esc(s)}</text>
      <text x="${p.x}" y="${p.y + 13}" text-anchor="middle" fill="#8b98a8" font-size="10">${esc(sub)}</text></g>`;
  }
  $("#topo").innerHTML = svg;
  const topoFile = topo.file || topo.source.split(/[\\/]/).slice(-1)[0];
  $("#topo-src").textContent = `parsed from ${topoFile}${topo.method ? ` (${topo.method})` : ""}`;
}

function drawTable() {
  const rows = S.topology.services.map((s) => {
    const h = S.health[s] || {}, v = S.services[s] || {};
    return `<tr><td><b>${esc(s)}</b></td><td>${esc(h.version || v.version)}</td><td class="num">${h.requests ?? 0}</td>
      <td class="num">${h.errors ?? 0} (${Math.round((h.err_rate || 0) * 100)}%)</td><td class="num">${Math.round(h.p95 || 0)}</td>
      <td><span class="state ${h.anomalous ? "anomalous" : esc(h.state)}">${h.anomalous ? esc(h.anomalies.join(", ")) : esc(h.state || "-")}</span></td></tr>`;
  });
  $("#svc-table tbody").innerHTML = rows.join("");
}

function drawScenarios() {
  const busy = !!S.incident || S.warming_up || !!S.resuming;
  $("#scenarios").innerHTML = Object.entries(S.scenarios).map(([k, v]) =>
    `<button class="scn" data-k="${esc(k)}" ${busy ? "disabled" : ""} title="${esc(v.description)}"><b>${esc(v.title)}</b><span>${esc(v.description)}</span></button>`).join("");
  document.querySelectorAll("button.scn").forEach((b) => (b.onclick = async () => {
    try { await post(`/api/break/${b.dataset.k}`); toast("Failure injected: " + b.querySelector("b").textContent); } catch (e) { toast(e.message); }
  }));
}

function openConfirm(action, planId, cmdText, impactText) {
  pendingAction = action;
  pendingPlan = planId;
  $("#confirm-cmd").textContent = cmdText;
  $("#confirm-impact").textContent = impactText;
  $("#confirm-token").value = getToken();
  $("#confirm-token-note").textContent = S.approval_protected === false ? "(optional — approval not protected)" : "(required)";
  $("#confirm").showModal();
}

function drawIncident() {
  const inc = S.incident;
  $("#no-incident").hidden = !!inc; $("#incident").hidden = !inc;
  if (!inc) {
    $("#watching").textContent = S.resuming ? "Resumed after a pause - re-learning normal behaviour…"
      : S.warming_up ? "Learning normal behaviour from the logs (about 15 s)…"
      : `Watching ${S.streams.length} live log streams. Break something with the demo controls.`;
    return;
  }
  $("#inc-root").textContent = inc.root;
  $("#inc-sub").textContent = `incident ${inc.id} · first anomaly ${fmtT(inc.onset)} · diagnosed ${fmtT(inc.diagnosed_at)} · ${inc.status}`;
  $("#k-ttd").textContent = inc.time_to_diagnosis_s != null ? inc.time_to_diagnosis_s.toFixed(1) + " s" : "-";
  $("#k-conf").textContent = Math.round(inc.confidence * 100) + "%";
  $("#k-users").textContent = inc.blast.users_affected;
  const l = inc.loudest;
  $("#inc-loud").innerHTML = l && !l.is_root
    ? `Loudest service is <b>${esc(l.service)}</b> (${l.errors} errors) — not the root cause: its failures come from its dependencies.`
    : "The root cause is also the loudest service.";
  $("#inc-evidence").innerHTML = inc.evidence.map((e) => `<li>${esc(e)}</li>`).join("");
  const aiBox = $("#inc-ai"), aiModel = $("#inc-ai-model"), aiText = $("#inc-ai-text");
  if (inc.ai_status === "loading" || (inc.ai_status === "ready" && inc.ai_summary)) {
    aiBox.hidden = false;
    aiModel.textContent = inc.ai_model ? `(generated by ${inc.ai_model})` : "";
    aiText.className = inc.ai_status === "loading" ? "muted" : "";
    aiText.textContent = inc.ai_status === "loading" ? "Generating summary…" : inc.ai_summary;
  } else {
    aiBox.hidden = true;
    aiModel.textContent = "";
    aiText.textContent = "";
  }
  const b = inc.blast;
  $("#inc-blast").innerHTML = `<div class="chips"><span class="r">${esc(inc.root)} (root)</span>${b.affected_services.map((s) => `<span class="a">${esc(s)}</span>`).join("")}${b.at_risk_services.map((s) => `<span class="k">${esc(s)} at risk</span>`).join("")}</div>
    <p class="muted">${b.users_affected} of ${b.users_active} active users hit errors · ${b.failed_requests} failed requests since the first anomaly</p>` +
    Object.entries(b.endpoints).map(([ep, v]) => `<div class="ep"><span>${esc(ep)}</span><div class="bar"><i style="width:${v.error_rate * 100}%"></i></div><span class="num">${Math.round(v.error_rate * 100)}% failing</span></div>`).join("");
  const top = Math.max(...inc.ranking.map((r) => r.score), 0.01);
  $("#inc-rank").innerHTML = inc.ranking.map((r) => `<div class="rank" title="own-fault ${r.self_ratio}, blamed by ${r.blamed_by.join(", ") || "none"}"><span>${esc(r.service)}</span><div class="bar"><i style="width:${(r.score / top) * 100}%"></i></div><span>${r.score.toFixed(2)}</span></div>`).join("");
  const pk = JSON.stringify([inc.id, inc.plan?.id, inc.status]);
  if (pk !== drawPlan._k) { drawPlan(inc); drawPlan._k = pk; }
  $("#inc-timeline").innerHTML = inc.timeline.slice().sort((a, b) => a.ts - b.ts).map((t) => `<li><time>${fmtT(t.ts)}</time>${esc(t.text)}</li>`).join("");
}

function drawPlan(inc) {
  const p = inc.plan;
  if (!p) { $("#inc-plan").innerHTML = `<p class="muted">Matching runbooks…</p>`; return; }
  const rb = (inc.runbooks || []).map((r) => {
    const f = r.file || (r.path ? r.path.split(/[\\/]/).pop() : `${r.id}.pdf`);
    return `<a class="link" href="/docs-files/runbooks/${esc(f)}" target="_blank">${esc(r.id)}</a> ${r.score}`;
  }).join(" · ");
  const fixing = inc.status !== "open";
  $("#inc-plan").innerHTML = `<div class="plan">
    <div><b>${esc(p.runbook || "No runbook")}</b> ${esc(p.runbook_title || "")} <span class="muted">· matches: ${rb}</span></div>
    ${p.command ? `<pre>${esc(p.command)}</pre>` : ""}
    <dl><dt>Steps</dt><dd><ol>${p.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol></dd>
    <dt>Changes</dt><dd>${esc(p.changes)}</dd><dt>Impact</dt><dd>${esc(p.impact)}</dd><dt>Verify</dt><dd>${esc(p.verify)}</dd></dl>
    ${p.warnings.map((w) => `<div class="warnbox">⚠ ${esc(w)}</div>`).join("")}
    <div class="btns">${fixing ? `<span class="muted">${inc.status === "fixing" ? "Fix running / waiting for recovery…" : ""}</span>` :
      `<button class="ghost" id="btn-dismiss">Dismiss as false alarm</button><button class="ghost" id="btn-reject">Reject</button>${p.automatable ? `<button class="primary" id="btn-approve">Review &amp; approve fix</button>` : ""}`}</div></div>`;
  if (!fixing) {
    $("#btn-dismiss").onclick = () => openConfirm(
      "dismiss", p.id, "Dismiss current incident as a false alarm",
      "Closes the incident without executing any remediation."
    );
    $("#btn-reject").onclick = async () => {
      try { toast((await post(`/api/plan/${p.id}/reject`, getToken())).message); }
      catch (e) { toast(e.message); }
    };
    const a = $("#btn-approve");
    if (a) a.onclick = () => openConfirm("approve", p.id, p.command, p.changes + " " + p.impact);
  }
}

function drawHistory() {
  $("#hist tbody").innerHTML = S.resolved.slice().reverse().map((i) => {
    const tag = i.status === "cleared without action" ? ' <span class="muted">(cleared without fix)</span>'
      : i.status === "dismissed" ? ' <span class="muted">(dismissed)</span>' : "";
    return `<tr><td>${esc(fmtRun(i.run_started_at))}</td><td>${esc(i.injected?.scenario || "-")}</td><td><b>${esc(i.root)}</b>${tag}</td>
    <td>${i.correct === undefined ? "-" : i.correct ? "✅" : "❌"}</td><td class="num">${i.time_to_diagnosis_s ?? "-"}</td>
    <td>${esc(i.plan?.command || "-")}</td><td class="num">${i.time_to_recovery_s ?? "-"}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="muted">none yet</td></tr>`;
}

function drawKB() {
  const topo = S.topology;
  const archFile = topo.file || topo.source.split(/[\\/]/).pop() || "architecture.pdf";
  const method = topo.method || "PDF vector";
  const warns = S.knowledge_warnings || topo.warnings || [];
  $("#kb").innerHTML = `${warns.map((w) => `<div class="warnbox">⚠ ${esc(w)}</div>`).join("")}
    <p><a class="link" href="/docs-files/${esc(archFile)}" target="_blank">${esc(archFile)}</a>
    <span class="muted">(${esc(method)})</span> → ${topo.edges.length} dependencies:
    ${topo.edges.map((e) => `<code>${esc(e[0])}→${esc(e[1])}</code>`).join(" ")}</p>
    <p>${S.runbooks.length} runbooks: ${S.runbooks.map((r) => {
      const f = r.file || `${r.id}.pdf`;
      const st = r.source_type || "pdf";
      return `<a class="link" href="/docs-files/runbooks/${esc(f)}" target="_blank">${esc(r.id)}</a> <span class="muted">[${esc(st)}] ${esc(r.title)}</span>`;
    }).join("<br>")}</p>`;
}

function render() {
  const st = $("#status"), inc = S.incident;
  if (S.resuming) { st.className = "pill warn"; st.textContent = "Resumed after a pause - re-learning normal behaviour"; }
  else if (S.warming_up) { st.className = "pill warn"; st.textContent = "Learning baseline"; }
  else if (!inc) { st.className = "pill ok"; st.textContent = "All systems normal"; }
  else if (inc.status === "fixing") { st.className = "pill warn"; st.textContent = "Fix in progress"; }
  else { st.className = "pill bad"; st.textContent = "Incident: " + inc.root; }
  $("#meta").textContent = `${S.streams.length} log streams · ${S.lines_ingested.toLocaleString()} lines ingested · up ${Math.round(S.uptime)} s`;
  $("#auth-warn").hidden = S.approval_protected !== false;
  drawTopo(); drawTable(); drawIncident(); drawHistory();
  const key = JSON.stringify([!!inc, S.warming_up, !!S.resuming]);
  if (drawScenarios._k !== key) { drawScenarios(); drawScenarios._k = key; }
  if (!drawKB._done) { drawKB(); drawKB._done = true; }
}

function onState(s) { S = s; render(); }

$("#btn-clear-hist").onclick = () => openConfirm(
  "clear", null, "Clear all stored resolved incidents and audit history",
  "Removes persisted history from the local database."
);
$("#confirm-no").onclick = () => $("#confirm").close();
$("#confirm-yes").onclick = async () => {
  const tok = $("#confirm-token").value.trim();
  saveToken(tok);
  $("#confirm").close();
  const url = pendingAction === "clear" ? "/api/history/clear"
    : pendingAction === "dismiss" ? "/api/incident/dismiss"
    : `/api/plan/${pendingPlan}/approve`;
  try { toast((await post(url, tok)).message); } catch (e) { toast(e.message); }
};

const es = new EventSource("/api/stream");
es.onmessage = (m) => onState(JSON.parse(m.data));
es.onerror = () => { $("#status").className = "pill bad"; $("#status").textContent = "disconnected"; };

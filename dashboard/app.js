const PIPELINE_NODES = [
  { key: "SCANNING CHAINS", label: "SCANNING CHAINS" },
  { key: "LIQUIDITY & FEE CHECK", label: "LIQUIDITY & FEE CHECK" },
  { key: "GROQ AI VALIDATING", label: "GROQ AI VALIDATING" },
  { key: "SENT TO TELEGRAM", label: "SENT TO TELEGRAM" },
  { key: "FINAL", label: "APPROVED / INVALIDATED" }
];

let apiBase = localStorage.getItem("slg_api_base") || (
  window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1"
    ? "http://127.0.0.1:8000" : ""
);
let currentStage = "SCANNING CHAINS";
let latestPendingId = null;
let pulseOffset = 0;

const apiBaseInput = document.getElementById("apiBaseInput");
const bgMediaInput = document.getElementById("bgMediaInput");
const hallBgImg = document.getElementById("hallBgImg");
const hallBgVideo = document.getElementById("hallBgVideo");
const canvas = document.getElementById("pipelineCanvas");
const ctx = canvas.getContext("2d");

apiBaseInput.value = apiBase;
const savedBg = localStorage.getItem("slg_bg_media") || "";
applyBackgroundMedia(savedBg || "duo_hall.mp4"); if (savedBg) bgMediaInput.value = savedBg;

function applyBackgroundMedia(url) {
  hallBgImg.classList.add("hidden");
  hallBgVideo.classList.add("hidden");
  if (!url) url = "duo_hall.mp4";
  if (/\.(mp4|webm|ogg)(\?.*)?$/i.test(url)) {
    hallBgVideo.src = url; hallBgVideo.classList.remove("hidden");
  } else {
    hallBgImg.src = url; hallBgImg.classList.remove("hidden");
  }
}

document.getElementById("saveApiBtn").addEventListener("click", () => {
  apiBase = apiBaseInput.value.trim().replace(/\/+$/, "");
  localStorage.setItem("slg_api_base", apiBase);
  syncAll();
});

document.getElementById("applyBgBtn").addEventListener("click", () => {
  const url = bgMediaInput.value.trim();
  localStorage.setItem("slg_bg_media", url);
  applyBackgroundMedia(url);
});

async function apiFetch(path, options = {}) {
  if (!apiBase) throw new Error("Backend URL not configured");
  const resp = await fetch(`${apiBase}${path}`, options);
  const data = await resp.json();
  if (!resp.ok && data.error) throw new Error(data.error);
  return data;
}

function fmtUsd(v) {
  return `$${Number(v || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}
function fmtCompact(v) {
  const n = Number(v || 0);
  if (n >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `$${(n / 1e3).toFixed(1)}k`;
  return `$${n.toFixed(0)}`;
}

async function syncAll() {
  const dot = document.getElementById("connDot");
  if (!apiBase) {
    dot.className = "pulse-dot offline";
    document.getElementById("hudStage").textContent = "SET RENDER BACKEND URL";
    document.getElementById("hudDetail").textContent = "Paste your Render API URL above and click Connect";
    return;
  }
  try {
    const [state, oppData, sigData] = await Promise.all([
      apiFetch("/api/engine-state"),
      apiFetch("/api/opportunities?limit=30"),
      apiFetch("/api/signals?limit=25")
    ]);
    dot.className = "pulse-dot online";
    currentStage = state.stage || "SCANNING CHAINS";
    document.getElementById("hudStage").textContent = currentStage;
    document.getElementById("hudDetail").textContent = state.stage_detail || "Live";
    document.getElementById("mChains").textContent = state.chains_online ?? 0;
    document.getElementById("mRoutes").textContent = state.routes_evaluated ?? 0;
    document.getElementById("mSignals").textContent = state.signals_emitted ?? 0;
    document.getElementById("mInvalid").textContent = state.signals_invalidated ?? 0;
    document.getElementById("mMinPct").textContent = `${state.min_net_profit_pct ?? 1}%`;
    document.getElementById("mSizeUsd").textContent = `$${state.investment_usd ?? 100}`;
    document.getElementById("syncStamp").textContent = `Last Sync: ${new Date().toLocaleTimeString()}`;
    renderOpportunities(oppData.opportunities || []);
    renderSignals(sigData.signals || []);
  } catch (err) {
    dot.className = "pulse-dot offline";
    document.getElementById("hudStage").textContent = "BACKEND OFFLINE";
    document.getElementById("hudDetail").textContent = err.message;
  }
}

function renderOpportunities(rows) {
  const tbody = document.getElementById("oppTableBody");
  document.getElementById("oppCountPill").textContent = `${rows.length} routes`;
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">No routes scanned yet. Click Trigger Live Scan.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map(r => {
    const nc = r.net_profit_pct >= 1 ? "tag-ok" : (r.net_profit_pct > 0 ? "tag-warn" : "tag-bad");
    const sc = r.verdict === "QUALIFIED" ? "tag-ok" : (r.verdict === "LIQUIDITY_REJECTED" ? "tag-bad" : "tag-warn");
    return `<tr>
      <td><strong>${r.pair}</strong></td>
      <td style="font-family:monospace;font-size:0.71rem;">${r.source_chain} (${r.source_dex}) &#8594; ${r.bridge_portal} &#8594; ${r.target_chain} (${r.target_dex})</td>
      <td>+${Number(r.gross_spread_pct).toFixed(2)}%</td>
      <td>${fmtUsd(r.total_fees_usd)}</td>
      <td><span class="tag ${nc}">${r.net_profit_usd >= 0 ? "+" : ""}${fmtUsd(r.net_profit_usd)} (${Number(r.net_profit_pct).toFixed(2)}%)</span></td>
      <td>${fmtCompact(r.source_liq_usd)} / ${fmtCompact(r.target_liq_usd)}</td>
      <td><span class="tag ${sc}">${r.verdict}</span></td>
    </tr>`;
  }).join("");
}

function renderSignals(signals) {
  const box = document.getElementById("signalsList");
  document.getElementById("sigCountPill").textContent = `${signals.length} signals`;
  const pending = signals.find(s => s.status === "PENDING_APPROVAL");
  latestPendingId = pending ? pending.id : null;
  document.getElementById("btnApprovePending").disabled = !latestPendingId;
  document.getElementById("btnRejectPending").disabled = !latestPendingId;

  if (!signals.length) {
    box.innerHTML = `<div class="empty-cell">No signals emitted yet (strict net profit &amp; liquidity filter active).</div>`;
    return;
  }
  box.innerHTML = signals.map(s => {
    const isP = s.status === "PENDING_APPROVAL";
    const st = s.status === "APPROVED" ? "tag-ok" : (isP ? "tag-warn" : "tag-bad");
    return `<div class="signal-card ${s.status === "INVALIDATED" ? "invalidated" : ""}">
      <div class="signal-top"><span>${s.id} &bull; ${s.pair} (${fmtUsd(s.investment_usd)})</span><span class="tag ${st}">${s.status}</span></div>
      <div class="signal-path">${s.route_path}</div>
      <div>Gross: <strong>+${Number(s.gross_spread_pct).toFixed(2)}%</strong> | Fees: <strong>-${fmtUsd(s.total_fees_usd)}</strong> | Net: <strong style="color:#10b981;">+${fmtUsd(s.net_profit_usd)} (+${Number(s.net_profit_pct).toFixed(2)}%)</strong></div>
      <div class="signal-groq">${s.groq_verdict}</div>
      ${s.invalidation_reason ? `<div style="color:#fda4af;">Reason: ${s.invalidation_reason}</div>` : ""}
      ${s.execution_note && !s.invalidation_reason ? `<div style="color:#94a3b8;">Note: ${s.execution_note}</div>` : ""}
      ${isP ? `<div class="signal-actions">
        <button class="btn btn-approve" onclick="handleSignalAction('${s.id}', 'approve')">&#9989; Approve</button>
        <button class="btn btn-reject" onclick="handleSignalAction('${s.id}', 'reject')">&#10060; Reject</button>
      </div>` : ""}
    </div>`;
  }).join("");
}

window.handleSignalAction = async (id, action) => {
  try { await apiFetch(`/api/signals/${id}/${action}`, { method: "POST" }); await syncAll(); }
  catch (e) { alert(`Action failed: ${e.message}`); }
};

document.getElementById("btnTriggerScan").addEventListener("click", async () => {
  const b = document.getElementById("btnTriggerScan");
  b.disabled = true; b.textContent = "Scanning...";
  try { await apiFetch("/api/scan", { method: "POST" }); await syncAll(); }
  catch (e) { alert(`Scan error: ${e.message}`); }
  finally { b.disabled = false; b.innerHTML = "&#9889; Trigger Live Scan"; }
});
document.getElementById("btnApprovePending").addEventListener("click", () => { if (latestPendingId) window.handleSignalAction(latestPendingId, "approve"); });
document.getElementById("btnRejectPending").addEventListener("click", () => { if (latestPendingId) window.handleSignalAction(latestPendingId, "reject"); });

document.getElementById("btnLiquidityStatus").addEventListener("click", async () => {
  const modal = document.getElementById("liqModal"), body = document.getElementById("liqModalBody");
  modal.classList.remove("hidden"); body.textContent = "Fetching live multi-chain RPC & liquidity diagnostics...";
  try {
    const data = await apiFetch("/api/liquidity-status");
    const chains = Object.values(data.rpc_chains || {}).map(c => `<div class="rpc-box">
      <strong>${c.chain}</strong><br/>Status: <span style="color:${c.status === "ONLINE" ? "#10b981" : "#f59e0b"}">${c.status}</span><br/>
      Latency: ${c.latency_ms !== null ? c.latency_ms + " ms" : "N/A"}<br/>
      Gas/Slot: ${c.gas_gwei != null ? c.gas_gwei + " gwei" : (c.slot || "N/A")}<br/>
      Wallet: ${c.wallet_native != null ? c.wallet_native + " " + (c.native_symbol || "") : "Read-Only"}
    </div>`).join("");
    const inv = (data.invalidations || []).map(i => `<li><code>${i.signal_id}</code> (${i.pair}): ${i.reason}</li>`).join("") || "<li>None recorded</li>";
    body.innerHTML = `<div><strong>EVM Wallet:</strong> <code>${data.evm_wallet}</code><br/><strong>SOL Wallet:</strong> <code>${data.sol_wallet}</code><br/><strong>Bybit USDT:</strong> ${data.bybit_usdt_balance !== null ? "$" + data.bybit_usdt_balance.toFixed(2) : "Not configured"}<br/><strong>Min Pool Gate:</strong> $${Number(data.min_pool_liquidity_usd).toLocaleString()}</div>
      <div class="rpc-grid">${chains}</div><div><strong>Recent Auto-Invalidations:</strong><ul style="padding-left:18px;margin-top:6px;">${inv}</ul></div>`;
  } catch (e) { body.textContent = `Error: ${e.message}`; }
});
document.getElementById("closeModalBtn").addEventListener("click", () => document.getElementById("liqModal").classList.add("hidden"));

function drawPipelineCanvas() {
  const rect = canvas.parentElement.getBoundingClientRect();
  canvas.width = rect.width; canvas.height = rect.height;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const w = canvas.width, h = canvas.height, y = h - 54;
  const padX = Math.max(36, w * 0.08), stepX = (w - padX * 2) / (PIPELINE_NODES.length - 1);
  let activeIdx = PIPELINE_NODES.findIndex(n => n.key === currentStage);
  if (activeIdx === -1) activeIdx = 4;
  const compact = w < 560;
  const shortLabels = ["SCAN", "LIQ & FEE", "GROQ AI", "TELEGRAM", "FINAL"];

  for (let i = 0; i < PIPELINE_NODES.length - 1; i++) {
    const x1 = padX + i * stepX, x2 = padX + (i + 1) * stepX;
    ctx.strokeStyle = i < activeIdx ? "rgba(16, 185, 129, 0.8)" : "rgba(56, 189, 248, 0.3)";
    ctx.lineWidth = 3; ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(x2, y); ctx.stroke();
    const px = x1 + (x2 - x1) * ((pulseOffset + i * 0.22) % 1);
    ctx.fillStyle = "#38bdf8"; ctx.beginPath(); ctx.arc(px, y, 4, 0, Math.PI * 2); ctx.fill();
  }
  PIPELINE_NODES.forEach((node, idx) => {
    const x = padX + idx * stepX, isAct = idx === activeIdx;
    const isInv = isAct && currentStage.includes("INVALIDATED"), isApp = isAct && currentStage.includes("APPROVED");
    const color = isInv ? "#f43f5e" : (isApp ? "#10b981" : (isAct ? "#38bdf8" : "#64748b"));
    ctx.fillStyle = "rgba(2, 6, 23, 0.9)"; ctx.strokeStyle = color; ctx.lineWidth = isAct ? 3.5 : 2;
    ctx.beginPath(); ctx.arc(x, y, isAct ? 15 : 10, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    if (isAct) {
      ctx.beginPath(); ctx.arc(x, y, 21 + Math.sin(pulseOffset * Math.PI * 2) * 3, 0, Math.PI * 2);
      ctx.strokeStyle = color + "66"; ctx.lineWidth = 2; ctx.stroke();
    }
    ctx.fillStyle = isAct ? "#ffffff" : "#cbd5e1";
    ctx.font = `${isAct ? "700" : "500"} ${compact ? "9.5px" : "11px"} Inter, sans-serif`;
    ctx.textAlign = "center";
    let lbl = compact ? shortLabels[idx] : node.label;
    if (idx === 4 && isInv) lbl = compact ? "INVALID" : "INVALIDATED / RETURNED";
    if (idx === 4 && isApp) lbl = compact ? "APPROVED" : "EXECUTING / APPROVED";
    ctx.fillText(lbl, x, y + 30);
  });
  pulseOffset = (pulseOffset + 0.012) % 1;
  requestAnimationFrame(drawPipelineCanvas);
}

drawPipelineCanvas();
syncAll();
setInterval(syncAll, 3000);

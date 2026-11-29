"use strict";

const MAX_TX = 10;
const el = {
  baseFee: document.getElementById("base-fee"),
  targetGas: document.getElementById("target-gas"),
  body: document.getElementById("tx-body"),
  addRow: document.getElementById("add-row"),
  counter: document.getElementById("row-counter"),
  plan: document.getElementById("plan"),
  reset: document.getElementById("reset"),
  error: document.getElementById("error"),
  result: document.getElementById("result"),
  resultBody: document.getElementById("result-body"),
  emptyState: document.getElementById("empty-state"),
  resultMeta: document.getElementById("result-meta"),
  sample: document.getElementById("sample-select"),
  loadSample: document.getElementById("load-sample"),
  footStatus: document.getElementById("foot-status"),
  trackingBody: document.getElementById("tracking-body"),
  trackingEmpty: document.getElementById("tracking-empty"),
  trackingError: document.getElementById("tracking-error"),
};

/* ---------- formatting ---------- */

function groupDigits(str) {
  const s = String(str);
  if (!/^-?\d+$/.test(s)) return s;
  return s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function big(str) {
  return groupDigits(str);
}

function weiToGwei(str) {
  // Best-effort display of an integer wei string in gwei (up to 9 decimals).
  if (!/^\d+$/.test(String(str))) return "";
  const s = String(str).padStart(10, "0");
  const whole = s.slice(0, -9);
  const frac = s.slice(-9).replace(/0+$/, "");
  return frac ? `${groupDigits(whole)}.${frac}` : groupDigits(whole);
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/* ---------- row management ---------- */

function addRow(data = {}) {
  if (el.body.children.length >= MAX_TX) return;
  const tr = document.createElement("tr");
  const fields = [
    { key: "sender", cls: "", type: "text", ph: "地址或别名" },
    { key: "nonce", cls: "num", type: "text", ph: "0" },
    { key: "gas", cls: "num", type: "text", ph: "21000" },
    { key: "feeCap", cls: "num", type: "text", ph: "wei/Gas" },
    { key: "deadline", cls: "num", type: "text", ph: "1-4" },
  ];
  const idxTd = document.createElement("td");
  idxTd.className = "col-idx";
  tr.appendChild(idxTd);

  for (const f of fields) {
    const td = document.createElement("td");
    if (f.cls) td.className = f.cls;
    const input = document.createElement("input");
    input.type = f.type;
    if (f.type === "text") input.inputMode = f.key === "sender" ? "text" : "numeric";
    input.autocomplete = "off";
    input.spellcheck = false;
    input.placeholder = f.ph;
    input.dataset.key = f.key;
    if (data[f.key] !== undefined) input.value = data[f.key];
    td.appendChild(input);
    tr.appendChild(td);
  }

  const delTd = document.createElement("td");
  delTd.className = "col-del";
  const del = document.createElement("button");
  del.type = "button";
  del.className = "row-del";
  del.title = "删除该行";
  del.textContent = "×";
  del.addEventListener("click", () => {
    tr.remove();
    renumber();
  });
  delTd.appendChild(del);
  tr.appendChild(delTd);

  tr.addEventListener("input", clearError);
  el.body.appendChild(tr);
  renumber();
}

function renumber() {
  const rows = [...el.body.children];
  rows.forEach((tr, i) => {
    tr.firstElementChild.textContent = `P${i + 1}`;
  });
  el.counter.textContent = `${rows.length} / ${MAX_TX}`;
  el.addRow.disabled = rows.length >= MAX_TX;
}

function readRows() {
  return [...el.body.children].map((tr) => {
    const get = (k) => tr.querySelector(`input[data-key="${k}"]`).value.trim();
    return {
      sender: get("sender"),
      nonce: get("nonce"),
      gas: get("gas"),
      fee_cap: get("feeCap"),
      deadline: get("deadline"),
    };
  });
}

/* ---------- samples ---------- */

function loadIntoForm(data) {
  el.baseFee.value = data.base_fee ?? "";
  el.targetGas.value = data.target_gas ?? "";
  el.body.innerHTML = "";
  const rows = Array.isArray(data.payments) ? data.payments : [];
  for (const p of rows) {
    addRow({
      sender: p.sender ?? "",
      nonce: p.nonce ?? "",
      gas: p.gas ?? "",
      feeCap: p.fee_cap ?? "",
      deadline: p.deadline ?? "",
    });
  }
  if (el.body.children.length === 0) addRow();
  clearError();
}

async function loadSample(file) {
  if (!file) return;
  try {
    const res = await fetch(`/api/samples/${encodeURIComponent(file)}`);
    if (!res.ok) throw new Error("样例载入失败");
    const data = await res.json();
    loadIntoForm(data);
    el.footStatus.textContent = `已载入样例 ${file}`;
  } catch (err) {
    showError(`无法载入样例：${err.message}`);
  }
}

/* ---------- error handling ---------- */

function showError(msg) {
  el.error.textContent = msg;
  el.error.hidden = false;
}

function clearError() {
  el.error.hidden = true;
  el.error.textContent = "";
}

/* ---------- plan ---------- */

async function runPlan() {
  clearError();
  const payments = readRows();
  if (payments.length === 0) {
    showError("至少需要一笔付款。");
    return;
  }
  const payload = {
    base_fee: el.baseFee.value.trim(),
    target_gas: el.targetGas.value.trim(),
    payments,
  };
  el.plan.disabled = true;
  const oldLabel = el.plan.textContent;
  el.plan.textContent = "计算中…";
  try {
    const res = await fetch("/api/plan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({ error: "服务器返回了无法解析的响应" }));
    if (!res.ok) {
      showError(data.error || `请求失败（HTTP ${res.status}）`);
      return;
    }
    renderResult(data);
    el.footStatus.textContent = `计算完成 · ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    showError(`网络错误：${err.message}`);
  } finally {
    el.plan.disabled = false;
    el.plan.textContent = oldLabel;
  }
}

/* ---------- rendering ---------- */

function renderResult(data) {
  el.emptyState.hidden = true;
  el.resultBody.hidden = false;
  el.resultMeta.textContent = "穷举最优";

  const blocks = data.blocks || [];
  const notOnTime = data.not_on_time || [];
  let totalGas = 0;
  for (const b of blocks) totalGas += Number(b.gas_used);

  let html = "";
  html += `
    <div class="summary-strip">
      <div class="big">${data.on_time_count}<small> / ${data.total_count}</small></div>
      <div class="sub">按期入块
        ${data.optimal ? '<span class="badge">已穷举验证最优</span>' : ""}
      </div>
      <div></div>
      <div class="sub">4 块合计 Gas <b style="color:#cfd9e8">${big(data.blocks.reduce((a, b) => a + Number(b.gas_used), 0))}</b>
        · 未按期 <b style="color:#f3c26b">${notOnTime.length}</b> 笔</div>
    </div>`;

  for (const b of blocks) {
    const used = Number(b.gas_used);
    const limit = Number(b.gas_limit);
    const pct = limit > 0 ? Math.min(100, (used / limit) * 100) : 0;
    const full = used >= limit ? " full" : "";
    const empty = (b.txs || []).length === 0;

    html += `<div class="block-card">
      <div class="block-head">
        <span class="block-id">块 <span class="n">${b.number}</span></span>
        <span class="block-fees">
          <span>基础费 <b>${big(b.base_fee)}</b> wei/Gas</span>
          <span>≈ <b>${weiToGwei(b.base_fee)}</b> gwei</span>
          <span>下块 <b>${big(b.base_fee_next)}</b></span>
        </span>
      </div>
      <div class="gas-bar">
        <div class="gas-track"><div class="gas-fill${full}" style="width:${pct}%"></div></div>
        <span class="gas-label">${big(b.gas_used)} / ${big(b.gas_limit)} Gas</span>
      </div>`;

    if (empty) {
      html += `<div class="block-empty">空块（无交易入块）</div>`;
    } else {
      b.txs.forEach((t, i) => {
        const status = t.on_time
          ? '<span class="tx-status ok">按期</span>'
          : '<span class="tx-status late">逾期</span>';
        html += `<div class="tx-line">
          <span class="tx-pos">${String(i + 1).padStart(2, "0")}</span>
          <span class="tx-tag">${escapeHtml(t.label)}</span>
          <span class="tx-desc">${escapeHtml(t.sender)} <span class="muted">· nonce ${escapeHtml(String(t.nonce))}</span></span>
          <span class="tx-gas">${big(t.gas)} Gas · cap ${big(t.fee_cap)}</span>
          <span class="tx-actions">${status}
            <button type="button" class="mini" data-act="track"
              data-sender="${escapeHtml(t.sender)}" data-nonce="${escapeHtml(String(t.nonce))}"
              data-gas="${escapeHtml(String(t.gas))}" data-fee-cap="${escapeHtml(String(t.fee_cap))}"
              data-deadline="${escapeHtml(String(t.deadline))}" data-label="${escapeHtml(t.label)}">纳入跟踪</button>
          </span>
        </div>`;
      });
    }
    html += `</div>`;
  }

  html += `<div class="late-section"><h3>未按期的付款</h3>`;
  if (notOnTime.length === 0) {
    html += `<div class="none-late">无：所有付款都在截止块前入块。</div>`;
  } else {
    for (const t of notOnTime) {
      const unplaced = t.status === "unplaced";
      html += `<div class="late-item${unplaced ? " unplaced" : ""}">
        <div class="head">
          <span><span class="label">${escapeHtml(t.label)}</span>
            · ${escapeHtml(t.sender)} · nonce ${escapeHtml(String(t.nonce))}</span>
          <span class="muted" style="color:var(--faint)">截止 块 ${escapeHtml(String(t.deadline))}
            <button type="button" class="mini" data-act="track"
              data-sender="${escapeHtml(t.sender)}" data-nonce="${escapeHtml(String(t.nonce))}"
              data-gas="${escapeHtml(String(t.gas))}" data-fee-cap="${escapeHtml(String(t.fee_cap))}"
              data-deadline="${escapeHtml(String(t.deadline))}" data-label="${escapeHtml(t.label)}">纳入跟踪</button>
          </span>
        </div>
        <div class="why">${escapeHtml(t.reason)}</div>
      </div>`;
    }
  }
  html += `</div>`;

  el.resultBody.innerHTML = html;
}

/* ---------- wiring ---------- */

el.addRow.addEventListener("click", () => addRow());
el.plan.addEventListener("click", runPlan);
el.loadSample.addEventListener("click", () => loadSample(el.sample.value));
el.reset.addEventListener("click", () => {
  el.baseFee.value = "";
  el.targetGas.value = "";
  el.body.innerHTML = "";
  addRow();
  clearError();
  el.emptyState.hidden = false;
  el.resultBody.hidden = true;
  el.resultBody.innerHTML = "";
  el.resultMeta.textContent = "";
  el.footStatus.textContent = "离线页面，无外部资源";
});

// Keyboard: Cmd/Ctrl+Enter submits.
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
    e.preventDefault();
    runPlan();
  }
});

// Start with an empty form; the operator can load a sample with one click.
addRow();

/* ==========================================================================
 * 补发跟踪（tracker）：登记哈希/回执、开补发单、模拟广播
 * ========================================================================== */

const TX_TYPE_LABEL = { original: "原交易", replacement: "替代交易", reissue: "补发交易" };
const ORDER_STATUS_LABEL = { pending: "待发", broadcast: "已广播", withdrawn: "已撤回" };
const RECEIPT_LABEL = { success: "成功", failure: "失败" };

function showTrackError(msg) {
  el.trackingError.textContent = msg;
  el.trackingError.hidden = false;
}
function clearTrackError() {
  el.trackingError.hidden = true;
  el.trackingError.textContent = "";
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({ error: "服务器返回了无法解析的响应" }));
  if (!res.ok) throw new Error(data.error || `请求失败（HTTP ${res.status}）`);
  return data;
}

async function refreshTracking() {
  try {
    const data = await api("/api/tracking");
    renderTracking(data.payments || []);
  } catch (err) {
    showTrackError(`加载跟踪状态失败：${err.message}`);
  }
}

function renderTracking(payments) {
  el.trackingEmpty.hidden = payments.length > 0;
  if (payments.length === 0) {
    el.trackingBody.innerHTML = "";
    return;
  }
  el.trackingBody.innerHTML = payments.map(renderPaymentCard).join("");
}

function renderPaymentCard(p) {
  const risks = (p.duplicate_risks || [])
    .map((r) => `<div class="risk-line">⚠ ${escapeHtml(r.message)}</div>`)
    .join("");
  const txRows = p.transactions
    .map(
      (t) => `<tr>
        <td class="mono">${escapeHtml(t.tx_hash)}</td>
        <td class="mono num">${escapeHtml(t.nonce)}</td>
        <td>${escapeHtml(TX_TYPE_LABEL[t.tx_type] || t.tx_type)}</td>
      </tr>`
    )
    .join("");
  const rcptRows = p.receipts
    .map(
      (r) => `<tr>
        <td class="mono num">${escapeHtml(r.nonce)}</td>
        <td class="mono">${escapeHtml(r.tx_hash)}</td>
        <td><span class="rcpt ${r.status}">${RECEIPT_LABEL[r.status] || r.status}</span></td>
        <td><button type="button" class="mini danger" data-act="clear-receipt"
          data-pid="${p.id}" data-nonce="${escapeHtml(r.nonce)}">清除回执</button></td>
      </tr>`
    )
    .join("");
  const orderRows = p.orders
    .map(
      (o) => `<tr>
        <td class="mono num">#${o.id}</td>
        <td class="mono num">${escapeHtml(o.nonce)}</td>
        <td><span class="order ${o.status}">${ORDER_STATUS_LABEL[o.status] || o.status}</span></td>
        <td class="mono">${o.tx_hash ? escapeHtml(o.tx_hash) : "—"}</td>
        <td>${
          o.status === "pending"
            ? `<button type="button" class="mini" data-act="broadcast" data-oid="${o.id}">填哈希模拟广播</button>`
            : o.withdraw_reason
              ? `<span class="muted">${escapeHtml(o.withdraw_reason)}</span>`
              : "—"
        }</td>
      </tr>`
    )
    .join("");

  const eligibleHint = p.all_broadcast_failed
    ? '<span class="badge ok">全部已广播 nonce 均失败：可开补发单</span>'
    : p.broadcast_nonces.length === 0
      ? '<span class="badge dim">尚无已广播 nonce</span>'
      : '<span class="badge warn">存在未失败的已广播 nonce</span>';

  return `<div class="track-card" data-pid="${p.id}">
    <div class="track-head">
      <div><b>${escapeHtml(p.label)}</b>
        <span class="muted">· ${escapeHtml(p.sender)} · 原 nonce <span class="mono">${escapeHtml(p.nonce)}</span>
        · Gas ${big(p.gas)} · cap ${big(p.fee_cap)} · 截止块 ${escapeHtml(String(p.deadline))}</span></div>
      ${eligibleHint}
    </div>
    ${risks}
    <div class="track-grid">
      <div class="track-col">
        <h4>交易哈希（已广播 nonce：${p.broadcast_nonces.map(escapeHtml).join(", ") || "无"}）</h4>
        <table class="mini-table">
          <thead><tr><th>哈希</th><th class="num">nonce</th><th>类型</th></tr></thead>
          <tbody>${txRows || '<tr><td colspan="3" class="muted">尚未登记</td></tr>'}</tbody>
        </table>
        <div class="inline-form">
          <input type="text" data-field="tx-hash" placeholder="交易哈希 0x…">
          <input type="text" class="w80" data-field="tx-nonce" placeholder="nonce" value="${escapeHtml(p.nonce)}">
          <select data-field="tx-type">
            <option value="original">原交易</option>
            <option value="replacement" selected>替代交易</option>
          </select>
          <button type="button" class="mini" data-act="register-tx" data-pid="${p.id}">登记哈希</button>
        </div>
      </div>
      <div class="track-col">
        <h4>链上回执（每 nonce 一条，可更正/清除）</h4>
        <table class="mini-table">
          <thead><tr><th class="num">nonce</th><th>回执哈希</th><th>状态</th><th></th></tr></thead>
          <tbody>${rcptRows || '<tr><td colspan="4" class="muted">尚无回执</td></tr>'}</tbody>
        </table>
        <div class="inline-form">
          <input type="text" data-field="rcpt-hash" placeholder="已登记的交易哈希">
          <select data-field="rcpt-status">
            <option value="success">成功</option>
            <option value="failure" selected>失败</option>
          </select>
          <button type="button" class="mini" data-act="set-receipt" data-pid="${p.id}">登记/更正回执</button>
        </div>
      </div>
    </div>
    <div class="track-col">
      <h4>补发单（同一付款同时仅一张待发单）</h4>
      <table class="mini-table">
        <thead><tr><th class="num">单号</th><th class="num">nonce</th><th>状态</th><th>广播哈希</th><th>操作</th></tr></thead>
        <tbody>${orderRows || '<tr><td colspan="5" class="muted">尚无补发单</td></tr>'}</tbody>
      </table>
      <div class="inline-form">
        <input type="text" class="w80" data-field="order-nonce" placeholder="新 nonce" value="${escapeHtml(p.suggested_fresh_nonce)}">
        <button type="button" class="mini primary" data-act="open-order" data-pid="${p.id}"
          ${p.has_pending_order ? "disabled" : ""}>开补发单</button>
        <span class="muted small">只能使用未广播过的 nonce</span>
      </div>
    </div>
  </div>`;
}

function cardInputs(pid, field) {
  const card = el.trackingBody.querySelector(`.track-card[data-pid="${pid}"]`);
  return card ? card.querySelector(`[data-field="${field}"]`) : null;
}

async function handleTrackAction(act, btn) {
  clearTrackError();
  try {
    if (act === "track") {
      await api("/api/tracking/payments", {
        method: "POST",
        body: JSON.stringify({
          label: btn.dataset.label,
          sender: btn.dataset.sender,
          nonce: btn.dataset.nonce,
          gas: btn.dataset.gas,
          fee_cap: btn.dataset.feeCap,
          deadline: Number(btn.dataset.deadline),
        }),
      });
      el.footStatus.textContent = `已纳入跟踪：${btn.dataset.sender} nonce ${btn.dataset.nonce}`;
    } else if (act === "register-tx") {
      const pid = btn.dataset.pid;
      await api(`/api/tracking/payments/${pid}/transactions`, {
        method: "POST",
        body: JSON.stringify({
          tx_hash: cardInputs(pid, "tx-hash").value.trim(),
          nonce: cardInputs(pid, "tx-nonce").value.trim(),
          tx_type: cardInputs(pid, "tx-type").value,
        }),
      });
    } else if (act === "set-receipt") {
      const pid = btn.dataset.pid;
      const data = await api(`/api/tracking/payments/${pid}/receipts`, {
        method: "POST",
        body: JSON.stringify({
          tx_hash: cardInputs(pid, "rcpt-hash").value.trim(),
          status: cardInputs(pid, "rcpt-status").value,
        }),
      });
      if (data.withdrawn_order_ids && data.withdrawn_order_ids.length) {
        showTrackError(`回执更正使条件不成立，待发单 #${data.withdrawn_order_ids.join(", #")} 已自动撤回。`);
      }
    } else if (act === "clear-receipt") {
      const { pid, nonce } = btn.dataset;
      const data = await api(`/api/tracking/payments/${pid}/receipts/${nonce}`, { method: "DELETE" });
      if (data.withdrawn_order_ids && data.withdrawn_order_ids.length) {
        showTrackError(`清除回执后条件不成立，待发单 #${data.withdrawn_order_ids.join(", #")} 已自动撤回。`);
      }
    } else if (act === "open-order") {
      const pid = btn.dataset.pid;
      await api(`/api/tracking/payments/${pid}/orders`, {
        method: "POST",
        body: JSON.stringify({ nonce: cardInputs(pid, "order-nonce").value.trim() }),
      });
    } else if (act === "broadcast") {
      const oid = btn.dataset.oid;
      const hash = window.prompt("填写补发交易哈希以模拟广播（广播前会按当前回执再核对）：", "0x");
      if (hash === null) return;
      await api(`/api/tracking/orders/${oid}/broadcast`, {
        method: "POST",
        body: JSON.stringify({ tx_hash: hash.trim() }),
      });
      el.footStatus.textContent = `补发单 #${oid} 已模拟广播`;
    }
    await refreshTracking();
  } catch (err) {
    showTrackError(err.message);
  }
}

// 试排结果区与跟踪区的按钮统一用事件代理。
document.addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  handleTrackAction(btn.dataset.act, btn);
});

refreshTracking();

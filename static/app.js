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
          ${status}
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
          <span class="muted" style="color:var(--faint)">截止 块 ${escapeHtml(String(t.deadline))}</span>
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

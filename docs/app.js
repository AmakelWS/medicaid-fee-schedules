"use strict";

const app = document.getElementById("app");
const SAFE_SCHEDULE_PATH_RE = /^fee-schedules\/[a-z0-9_-]+\.json$/i;
const MAIN_SITE_URL = "https://siloclaim.com";
const MAIN_SITE_LABEL = "SiloClaim.com";

function renderBrandBar() {
  return `
    <nav class="brand-bar" aria-label="Brand navigation">
      <a class="brand-link" href="./">
        <img class="brand-logo" src="./logo.png" alt="SiloClaim logo" width="32" height="32">
        <span class="brand-name">SiloClaim</span>
      </a>
      <a class="site-link" href="${escapeHtml(MAIN_SITE_URL)}" target="_blank" rel="noopener noreferrer">
        ${escapeHtml(MAIN_SITE_LABEL)} ↗
      </a>
    </nav>
  `;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeHttpsUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function safeSchedulePath(raw) {
  if (typeof raw !== "string") return null;
  return SAFE_SCHEDULE_PATH_RE.test(raw) ? raw : null;
}

function formatDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function formatRate(val) {
  return "$" + Number(val).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

function renderModifiers(modifiers) {
  if (!modifiers) return '<span class="muted">—</span>';
  return String(modifiers)
    .split(/\s+/)
    .filter(Boolean)
    .map((m) => `<span class="mono mod-badge">${escapeHtml(m)}</span>`)
    .join("");
}

async function loadJson(path) {
  const resp = await fetch(path, { credentials: "omit" });
  if (!resp.ok) {
    throw new Error(`Failed to load ${path} (HTTP ${resp.status})`);
  }
  return resp.json();
}

async function renderIndex() {
  document.title = "SiloClaim — Medicaid Fee Schedules";
  const index = await loadJson("./index.json");
  const states = index && typeof index.states === "object" && index.states
    ? Object.values(index.states)
    : [];

  const cardsHtml = states.length
    ? states
        .map((s) => {
          const safePath = safeSchedulePath(s.path);
          const safeSource = safeHttpsUrl(s.sourceUrl);
          return `
            <article class="card">
              <div class="card-top">
                <span class="state-pill">${escapeHtml(s.state)}</span>
                <span class="rate-count">${Number(s.rateCount).toLocaleString()} rate entries</span>
              </div>
              <h2 class="card-program">${escapeHtml(s.program)}</h2>
              <div class="card-meta">
                <div><strong>Source file:</strong> ${escapeHtml(s.sourceFile)}</div>
                <div><strong>Last updated:</strong> ${escapeHtml(formatDateTime(s.updatedAt || s.lastUpdated))}</div>
              </div>
              <div class="card-actions">
                <a class="btn btn-primary" href="?state=${encodeURIComponent(String(s.state ?? ""))}">Search Rates</a>
                ${safePath ? `<a class="btn" href="./${escapeHtml(safePath)}" target="_blank" rel="noopener noreferrer">Raw JSON</a>` : ""}
                ${safeSource ? `<a class="btn" href="${escapeHtml(safeSource)}" target="_blank" rel="noopener noreferrer">Official Source ↗</a>` : ""}
              </div>
            </article>
          `;
        })
        .join("")
    : `<div class="empty-state">No states configured yet.</div>`;

  app.innerHTML = `
    ${renderBrandBar()}
    <header>
      <div class="title-row">
        <h1>Medicaid Fee Schedules</h1>
        <a class="btn" href="./index.json" target="_blank" rel="noopener noreferrer">Raw index.json</a>
      </div>
      <p class="subtitle">
        Automated, normalized state Medicaid waiver fee schedules. Browse and search below, or consume the static JSON directly.
      </p>
    </header>
    <section class="state-grid">${cardsHtml}</section>
    <footer>
      <span>Index updated: ${escapeHtml(formatDateTime(index.updatedAt))}</span>
      <span>Read-only public rate data · Zero PHI</span>
    </footer>
  `;
}

async function renderState(stateCode) {
  const index = await loadJson("./index.json");
  const key = String(stateCode).toUpperCase();
  const statesMap = index && typeof index.states === "object" && index.states ? index.states : {};
  const entry = Object.hasOwn(statesMap, key) ? statesMap[key] : null;
  if (!entry) {
    app.innerHTML = `
      ${renderBrandBar()}
      <a class="back-link" href="./">← Back to all states</a>
      <div class="error-state">State "${escapeHtml(stateCode)}" was not found in index.json.</div>
    `;
    return;
  }

  const safePath = safeSchedulePath(entry.path);
  if (!safePath) {
    throw new Error("Invalid fee schedule path in index.json.");
  }

  const schedule = await loadJson(`./${safePath}`);
  document.title = `${schedule.state} ${schedule.program} — SiloClaim`;

  const safeSource = safeHttpsUrl(schedule.sourceUrl);
  const allRates = Array.isArray(schedule.rates) ? schedule.rates : [];
  const currentCount = allRates.filter((r) => !r.effectiveEnd).length;
  const units = Array.from(new Set(allRates.map((r) => r.unitType).filter(Boolean))).sort();

  const params = new URLSearchParams(window.location.search);
  let query = params.get("q") || "";
  let mode = params.get("period") === "all" ? "all" : "current";
  let selectedUnit = "";
  let sortField = "code";
  let sortDir = 1;

  app.innerHTML = `
    ${renderBrandBar()}
    <header>
      <a class="back-link" href="./">← Back to all states</a>
      <div class="title-row">
        <h1>${escapeHtml(schedule.state)} — ${escapeHtml(schedule.program)}</h1>
        <div class="header-links header-links-flush">
          <a class="btn" href="./${escapeHtml(safePath)}" target="_blank" rel="noopener noreferrer">Raw JSON</a>
          ${safeSource ? `<a class="btn" href="${escapeHtml(safeSource)}" target="_blank" rel="noopener noreferrer">Official Source ↗</a>` : ""}
        </div>
      </div>
      <div class="meta-strip">
        <span><strong>Source file:</strong> ${escapeHtml(schedule.sourceFile)}</span>
        <span><strong>Updated:</strong> ${escapeHtml(formatDateTime(schedule.updatedAt))}</span>
        ${schedule.contentHash ? `<span><strong>Hash:</strong> <code class="mono">${escapeHtml(String(schedule.contentHash).slice(0, 12))}</code></span>` : ""}
      </div>
    </header>

    <div class="controls">
      <input
        id="searchInput"
        class="search-input"
        type="search"
        placeholder="Search by code (e.g. T2021), modifier (e.g. U4 GT), or description…"
        value="${escapeHtml(query)}"
        autocomplete="off"
      >
      <select id="unitSelect" class="select-input" aria-label="Filter by billable unit">
        <option value="">All units</option>
        ${units.map((u) => `<option value="${escapeHtml(u)}">${escapeHtml(u)}</option>`).join("")}
      </select>
      <div class="segmented" role="group" aria-label="Effective period filter">
        <button id="btnCurrent" type="button" class="${mode === "current" ? "active" : ""}">
          Current (${currentCount})
        </button>
        <button id="btnAll" type="button" class="${mode === "all" ? "active" : ""}">
          All (${allRates.length})
        </button>
      </div>
    </div>

    <div class="result-count" id="resultCount"></div>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th class="sortable" data-sort="code">Code</th>
            <th>Modifiers</th>
            <th class="sortable" data-sort="description">Description</th>
            <th class="sortable text-right" data-sort="rate">Rate</th>
            <th>Unit</th>
            <th class="sortable" data-sort="effectiveStart">Effective Dates</th>
          </tr>
        </thead>
        <tbody id="ratesBody"></tbody>
      </table>
    </div>

    <footer>
      <a href="./">← Back to all states</a>
      <span>JSON endpoint: <a href="./${escapeHtml(safePath)}">${escapeHtml(safePath)}</a></span>
    </footer>
  `;

  const searchInput = document.getElementById("searchInput");
  const unitSelect = document.getElementById("unitSelect");
  const btnCurrent = document.getElementById("btnCurrent");
  const btnAll = document.getElementById("btnAll");
  const resultCount = document.getElementById("resultCount");
  const ratesBody = document.getElementById("ratesBody");

  function syncUrl() {
    const next = new URLSearchParams();
    next.set("state", schedule.state);
    if (query.trim()) next.set("q", query.trim());
    if (mode === "all") next.set("period", "all");
    history.replaceState(null, "", `?${next.toString()}`);
  }

  function renderRows() {
    const tokens = query.trim().toLowerCase().split(/\s+/).filter(Boolean);

    const filtered = allRates.filter((r) => {
      if (mode === "current" && r.effectiveEnd) return false;
      if (selectedUnit && r.unitType !== selectedUnit) return false;
      if (tokens.length) {
        const haystack = `${r.code} ${r.modifiers} ${r.description} ${r.unitType}`.toLowerCase();
        if (!tokens.every((t) => haystack.includes(t))) return false;
      }
      return true;
    });

    filtered.sort((a, b) => {
      let cmp = 0;
      if (sortField === "rate") {
        cmp = a.rate - b.rate;
      } else {
        cmp = String(a[sortField] || "").localeCompare(String(b[sortField] || ""));
      }
      if (cmp === 0) {
        cmp = String(a.code || "").localeCompare(String(b.code || ""))
          || String(a.modifiers || "").localeCompare(String(b.modifiers || ""))
          || String(a.effectiveStart || "").localeCompare(String(b.effectiveStart || ""));
      }
      return cmp * sortDir;
    });

    resultCount.textContent = `Showing ${filtered.length.toLocaleString()} of ${allRates.length.toLocaleString()} rate entries`;

    if (!filtered.length) {
      ratesBody.innerHTML = `<tr><td colspan="6" class="empty-state">No matching rates found.</td></tr>`;
      return;
    }

    ratesBody.innerHTML = filtered
      .map((r) => {
        const effText = r.effectiveEnd
          ? `${escapeHtml(r.effectiveStart)} – ${escapeHtml(r.effectiveEnd)}`
          : `${escapeHtml(r.effectiveStart)} <span class="current-tag">Current</span>`;
        return `
          <tr>
            <td class="nowrap"><span class="mono code-badge">${escapeHtml(r.code)}</span></td>
            <td class="nowrap">${renderModifiers(r.modifiers)}</td>
            <td>${escapeHtml(r.description)}</td>
            <td class="rate-cell">${formatRate(r.rate)}</td>
            <td class="nowrap">${r.unitType ? escapeHtml(r.unitType) : '<span class="muted">—</span>'}</td>
            <td class="nowrap">${effText}</td>
          </tr>
        `;
      })
      .join("");
  }

  searchInput.addEventListener("input", () => {
    query = searchInput.value;
    syncUrl();
    renderRows();
  });

  unitSelect.addEventListener("change", () => {
    selectedUnit = unitSelect.value;
    renderRows();
  });

  btnCurrent.addEventListener("click", () => {
    mode = "current";
    btnCurrent.classList.add("active");
    btnAll.classList.remove("active");
    syncUrl();
    renderRows();
  });

  btnAll.addEventListener("click", () => {
    mode = "all";
    btnAll.classList.add("active");
    btnCurrent.classList.remove("active");
    syncUrl();
    renderRows();
  });

  document.querySelectorAll("th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const field = th.dataset.sort;
      if (sortField === field) {
        sortDir *= -1;
      } else {
        sortField = field;
        sortDir = 1;
      }
      renderRows();
    });
  });

  renderRows();
  searchInput.focus();
}

async function init() {
  try {
    const params = new URLSearchParams(window.location.search);
    const state = params.get("state");
    if (state) {
      await renderState(state);
    } else {
      await renderIndex();
    }
  } catch (err) {
    app.innerHTML = `<div class="error-state">${escapeHtml(err && err.message ? err.message : String(err))}</div>`;
  }
}

init();

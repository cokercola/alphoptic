/**
 * Shared site header for Alphoptic. Injects the topbar + explainer strip
 * into any element with id="site-header". Edit the HTML in HEADER_HTML
 * below and every page picks up the change automatically.
 *
 * Usage in each page's <body>, right after the opening <body> tag:
 *   <div id="site-header"></div>
 *   <script src="/assets/header.js"></script>
 *
 * Remove any old inline <header class="topbar">...</header> and
 * <div class="explainer-strip">...</div> markup from the page — this
 * script replaces both.
 */
const HEADER_HTML = `
<header class="topbar">
  <a href="/index.html" class="brand" style="text-decoration:none;">
    <img src="/assets/logo.png" alt="Alphoptic" class="logo-mark">
    <span><span class="brand-alph">ALPH</span><span class="brand-optic">OPTIC</span></span>
  </a>
  <div class="search-wrap" id="site-search">
    <input class="search" id="site-search-input" type="search" autocomplete="off" spellcheck="false"
           placeholder="Search bills, lawmakers, companies…"
           aria-label="Search bills, lawmakers and companies"
           role="combobox" aria-expanded="false" aria-controls="site-search-results" aria-autocomplete="list">
    <div class="search-results" id="site-search-results" role="listbox" hidden></div>
  </div>
  <div id="donate-widget"></div>
  <div class="updated" id="updated-at"></div>
</header>
<div class="explainer-strip">
  <p>Alphoptic tracks bills in Congress, estimates their industry and company impact, and flags legislative signals — AI-assisted estimates, not predictions. Alphoptic is early-stage and actively growing. Tips help cover data costs and fund new features (more bills, lawmaker profiles, and deeper analysis) as they're built.</p>
</div>
`;

function initHeader() {
  const mount = document.getElementById("site-header");
  if (!mount) return;
  mount.innerHTML = HEADER_HTML;

  // Render the donate widget now that #donate-widget exists in the DOM.
  if (typeof renderDonateWidget === "function") {
    renderDonateWidget("donate-widget");
  }
  // Each page sets the "Updated" label from its own data via
  // setUpdatedAt() (site.js). If a page called it before this header
  // existed, apply that value now.
  if (window._alphUpdatedAt !== undefined && typeof setUpdatedAt === "function") {
    setUpdatedAt(window._alphUpdatedAt.iso, window._alphUpdatedAt.label);
  }
  initSiteSearch();
}

/* ------------------------------------------------------------------ */
/* Site search                                                         */
/*                                                                     */
/* Runs entirely in the browser. Nothing is downloaded until the box   */
/* is focused; then three small files load once and are cached:        */
/*   bills-lookup.json   ~400KB gz  {bill_id: [title, stage, date]}    */
/*   lawmakers-index.json ~20KB gz                                      */
/*   company-search.json  ~15KB gz  [ticker, name, bill_count]          */
/* ------------------------------------------------------------------ */

const SEARCH_STAGE_LABEL = {
  introduced: "Introduced / referred",
  committee: "Committee action",
  passed_one_chamber: "Passed one chamber",
  passed_both: "Passed both chambers",
  became_law: "Became law",
  failed_vetoed: "Failed / vetoed",
};
const SEARCH_MAX_PER_GROUP = { bill: 6, lawmaker: 4, company: 4 };
let _searchIndexPromise = null;

function loadSearchIndex() {
  if (_searchIndexPromise) return _searchIndexPromise;
  const get = (url) => fetch(url).then(r => (r.ok ? r.json() : null)).catch(() => null);
  _searchIndexPromise = Promise.all([
    get("/data/bills-lookup.json"),
    get("/data/lawmakers-index.json"),
    get("/data/company-search.json"),
  ]).then(([bills, lawmakers, companies]) => {
    const billRows = Object.entries((bills && bills.bills) || {}).map(([id, v]) => ({
      id,
      title: (v && v[0]) || "",
      stage: (v && v[1]) || "",
      date: (v && v[2]) || "",
      hay: (id + " " + ((v && v[0]) || "")).toLowerCase(),
    }));
    const lawmakerRows = ((lawmakers && lawmakers.lawmakers) || []).map(l => ({
      ...l,
      hay: `${l.name || ""} ${l.state || ""} ${l.state_code || ""}`.toLowerCase(),
    }));
    const companyRows = ((companies && companies.companies) || []).map(([ticker, name, count]) => ({
      ticker, name, count,
      hay: `${ticker} ${name || ""}`.toLowerCase(),
    }));
    return { billRows, lawmakerRows, companyRows };
  });
  return _searchIndexPromise;
}

// "H.R. 5744", "hr 5744", "S.Res.12" -> "HR5744", "HR5744", "SRES12"
function normalizeBillId(q) {
  const compact = q.toUpperCase().replace(/[\s.\-]/g, "");
  return /^(HR|S|HRES|SRES|HJRES|SJRES|HCONRES|SCONRES)\d+$/.test(compact) ? compact : null;
}

function escapeHTML(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function runSearch(index, rawQuery) {
  const q = rawQuery.trim().toLowerCase();
  if (q.length < 2) return [];
  const tokens = q.split(/\s+/).filter(Boolean);
  const allTokens = (hay) => tokens.every(t => hay.includes(t));
  const results = [];

  // Bills: exact ID first, then ID prefix, then title matches.
  const billId = normalizeBillId(rawQuery);
  const bills = [];
  if (billId) {
    index.billRows.forEach(b => {
      if (b.id === billId) bills.push({ b, score: 0 });
      else if (b.id.startsWith(billId)) bills.push({ b, score: 1 + b.id.length });
    });
  } else {
    index.billRows.forEach(b => {
      if (allTokens(b.hay)) {
        const titleLower = b.title.toLowerCase();
        const score = (titleLower.startsWith(q) ? 0 : titleLower.includes(q) ? 1 : 2);
        bills.push({ b, score, date: b.date });
      }
    });
  }
  bills
    .sort((x, y) => x.score - y.score || String(y.b.date).localeCompare(String(x.b.date)))
    .slice(0, SEARCH_MAX_PER_GROUP.bill)
    .forEach(({ b }) => results.push({
      kind: "bill",
      href: `/bills/detail.html?id=${encodeURIComponent(b.id)}`,
      primary: `${b.id} — ${b.title}`,
      secondary: [SEARCH_STAGE_LABEL[b.stage] || b.stage.replace(/_/g, " "), b.date].filter(Boolean).join(" · "),
    }));

  if (!billId) {
    index.lawmakerRows
      .filter(l => allTokens(l.hay))
      .sort((a, b) => (b.sponsored_count || 0) - (a.sponsored_count || 0))
      .slice(0, SEARCH_MAX_PER_GROUP.lawmaker)
      .forEach(l => results.push({
        kind: "lawmaker",
        href: `/lawmakers/index.html?id=${encodeURIComponent(l.bioguide_id)}`,
        primary: l.name,
        secondary: `${l.party_code || ""}-${l.state_code || ""}${l.district ? "-" + l.district : ""} · ${l.chamber || ""}`,
      }));

    const qUpper = rawQuery.trim().toUpperCase();
    index.companyRows
      .filter(c => c.ticker === qUpper || allTokens(c.hay))
      .sort((a, b) => (b.ticker === qUpper) - (a.ticker === qUpper) || b.count - a.count)
      .slice(0, SEARCH_MAX_PER_GROUP.company)
      .forEach(c => results.push({
        kind: "company",
        href: `/companies/index.html?ticker=${encodeURIComponent(c.ticker)}`,
        primary: `${c.ticker} — ${c.name}`,
        secondary: `${c.count} bill${c.count === 1 ? "" : "s"}`,
        exact: c.ticker === qUpper,
      }));
  }
  // An exact ticker match ("UNH") is almost certainly what was meant:
  // show the Companies group first in that case.
  if (results.some(r => r.kind === "company" && r.exact)) {
    const order = { company: 0, bill: 1, lawmaker: 2 };
    results.sort((a, b) => order[a.kind] - order[b.kind]);
  }
  return results;
}

function initSiteSearch() {
  const input = document.getElementById("site-search-input");
  const box = document.getElementById("site-search-results");
  if (!input || !box) return;

  let active = -1;
  let current = [];
  let debounce = null;
  const KIND_LABEL = { bill: "Bills", lawmaker: "Lawmakers", company: "Companies" };

  const close = () => {
    box.hidden = true;
    input.setAttribute("aria-expanded", "false");
    active = -1;
  };

  const highlight = () => {
    box.querySelectorAll(".search-item").forEach((el, i) => {
      el.classList.toggle("active", i === active);
      el.setAttribute("aria-selected", i === active ? "true" : "false");
    });
  };

  const render = (results, query) => {
    current = results;
    active = -1;
    if (!query || query.trim().length < 2) { close(); return; }
    if (!results.length) {
      box.innerHTML = `<div class="search-empty">No matches for “${escapeHTML(query.trim())}”</div>`;
    } else {
      let lastKind = null;
      box.innerHTML = results.map((r, i) => {
        const head = r.kind !== lastKind ? `<div class="search-group">${KIND_LABEL[r.kind]}</div>` : "";
        lastKind = r.kind;
        return `${head}<a class="search-item" role="option" id="search-opt-${i}" href="${r.href}">
          <span class="search-primary">${escapeHTML(r.primary)}</span>
          <span class="search-secondary">${escapeHTML(r.secondary)}</span>
        </a>`;
      }).join("");
    }
    box.hidden = false;
    input.setAttribute("aria-expanded", "true");
  };

  const search = () => {
    const query = input.value;
    if (query.trim().length < 2) { close(); return; }
    loadSearchIndex().then(index => {
      if (input.value !== query) return; // a newer keystroke won
      render(runSearch(index, query), query);
    });
  };

  input.addEventListener("focus", () => { loadSearchIndex(); if (input.value.trim().length >= 2) search(); });
  input.addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(search, 120); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" && current.length) {
      e.preventDefault(); active = (active + 1) % current.length; highlight();
    } else if (e.key === "ArrowUp" && current.length) {
      e.preventDefault(); active = (active - 1 + current.length) % current.length; highlight();
    } else if (e.key === "Enter") {
      const pick = current[active >= 0 ? active : 0];
      if (pick) { e.preventDefault(); window.location.href = pick.href; }
    } else if (e.key === "Escape") {
      close(); input.blur();
    }
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#site-search")) close();
  });
  // "/" focuses search from anywhere (unless already typing in a field).
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
      e.preventDefault(); input.focus();
    }
  });
}

document.addEventListener("DOMContentLoaded", initHeader);

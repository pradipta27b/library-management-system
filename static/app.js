/* Athena LMS - Frontend Controller */

const state = {
  user: null,
  rules: {
    max_active_loans: 3,
    loan_period_days: 14,
    max_renewals: 1,
    fine_per_day: 10,
    suspension_threshold: 100,
    currency_symbol: "₹",
  },
  activeView: "catalog",
  catalog: {
    q: "",
    category: "all",
    shelf: "all",
    availability: "all",
    sort: "title_asc",
    include_archived: false,
    page: 1,
    per_page: 9,
    books: [],
  },
  analytics: null,
  members: [],
  allBooksForIssue: [],
};

const VIEW_META = {
  catalog: {
    title: "OPAC Catalog",
    subtitle: "Search titles, check shelf availability, and borrow or join hold queues.",
  },
  bookshelf: {
    title: "My Bookshelf",
    subtitle: "Manage active loans, live due countdowns, hold positions, and fine balance.",
  },
  analytics: {
    title: "Analytics & Reports",
    subtitle: "Library KPIs, circulation charts, audit logs, and one-click CSV exports.",
  },
  circulation: {
    title: "Circulation Desk",
    subtitle: "Issue copies, process returns with automatic fine assessment, and oversee holds.",
  },
  fines: {
    title: "Fines & Members",
    subtitle: "Collect or waive overdue penalties and monitor member standing.",
  },
};

function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtCurrency(amount) {
  const sym = state.rules.currency_symbol || "₹";
  return `${sym}${Number(amount || 0).toFixed(2)}`;
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso.endsWith("Z") ? iso : `${iso}Z`);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}

function fmtDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso.endsWith("Z") ? iso : `${iso}Z`);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function showToast(message, type = "info") {
  const container = document.getElementById("toast-container");
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => {
    toast.remove();
  }, 4200);
}

async function api(url, options = {}) {
  const opts = {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  };
  const res = await fetch(url, opts);
  const contentType = res.headers.get("content-type") || "";
  const data = contentType.includes("application/json") ? await res.json() : {};
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

// ---------------------------------------------------------------------------
// Auth & Shell State
// ---------------------------------------------------------------------------

async function checkSession() {
  try {
    const data = await api("/api/auth/me");
    if (data.rules) state.rules = data.rules;
    if (data.authenticated && data.user) {
      enterApp(data.user);
    } else {
      showAuth();
    }
  } catch (err) {
    showAuth();
    showToast(err.message, "error");
  }
}

function showAuth() {
  state.user = null;
  document.getElementById("auth-screen").classList.remove("hidden");
  document.getElementById("app-shell").classList.add("hidden");
}

function enterApp(user) {
  state.user = user;
  document.getElementById("auth-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");
  updateUserHeader(user);

  const isAdmin = user.role === "admin";
  document.querySelectorAll(".admin-only").forEach((el) => {
    el.classList.toggle("hidden", !isAdmin);
  });

  // Default landing view: Analytics for Admin, Catalog for Member
  const defaultView = isAdmin ? "analytics" : "catalog";
  switchView(defaultView);
}

function updateUserHeader(user) {
  state.user = user;
  const isAdmin = user.role === "admin";
  document.getElementById("sidebar-role-label").textContent = isAdmin ? "Librarian Admin" : "Member Portal";
  document.getElementById("user-avatar").textContent = (user.name || "U").charAt(0).toUpperCase();
  document.getElementById("user-name").textContent = user.name;
  document.getElementById("user-code").textContent = `${user.member_code} • ${user.role.toUpperCase()}`;

  const quotaPill = document.getElementById("topbar-quota-pill");
  quotaPill.textContent = `Loans: ${user.active_loans_count} / ${state.rules.max_active_loans}`;

  const finePill = document.getElementById("topbar-fine-pill");
  finePill.textContent = `Fines: ${fmtCurrency(user.unpaid_fines)}`;
  finePill.classList.toggle("danger", user.is_suspended || user.unpaid_fines > state.rules.suspension_threshold);

  const statusMini = document.getElementById("user-status-banner");
  if (user.is_suspended) {
    statusMini.textContent = `Suspended: Fines exceed ${fmtCurrency(state.rules.suspension_threshold)}`;
    statusMini.classList.remove("hidden");
  } else {
    statusMini.classList.add("hidden");
  }

  const readyBadge = document.getElementById("nav-ready-badge");
  if (user.ready_holds_count > 0) {
    readyBadge.textContent = `${user.ready_holds_count} Ready`;
    readyBadge.classList.remove("hidden");
  } else {
    readyBadge.classList.add("hidden");
  }
}

async function refreshCurrentUser() {
  const data = await api("/api/auth/me");
  if (data.user) updateUserHeader(data.user);
}

function switchView(viewName) {
  if (["analytics", "circulation", "fines"].includes(viewName) && state.user?.role !== "admin") {
    viewName = "catalog";
  }
  state.activeView = viewName;

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view-section").forEach((sec) => {
    sec.classList.toggle("hidden", sec.id !== `view-${viewName}`);
  });

  const meta = VIEW_META[viewName] || VIEW_META.catalog;
  document.getElementById("view-title").textContent = meta.title;
  document.getElementById("view-subtitle").textContent = meta.subtitle;

  document.getElementById("sidebar").classList.remove("open");

  if (viewName === "catalog") loadCatalog();
  if (viewName === "bookshelf") loadBookshelf();
  if (viewName === "analytics") loadAnalytics();
  if (viewName === "circulation") loadCirculationDesk();
  if (viewName === "fines") loadFinesAndMembers();
}

// ---------------------------------------------------------------------------
// Catalog & Inventory
// ---------------------------------------------------------------------------

async function loadCatalog() {
  const c = state.catalog;
  const params = new URLSearchParams({
    q: c.q,
    category: c.category,
    shelf: c.shelf,
    availability: c.availability,
    sort: c.sort,
    page: String(c.page),
    per_page: String(c.per_page),
    include_archived: c.include_archived ? "1" : "0",
  });

  try {
    const data = await api(`/api/books?${params.toString()}`);
    c.books = data.books;
    populateCatalogFilters(data.filters);
    renderCatalog(data.books, data.pagination);
  } catch (err) {
    showToast(err.message, "error");
  }
}

function populateCatalogFilters(filters) {
  const catSelect = document.getElementById("filter-category");
  const curCat = state.catalog.category;
  catSelect.innerHTML = `<option value="all">All Categories</option>` +
    filters.categories.map((cat) => `<option value="${esc(cat)}">${esc(cat)}</option>`).join("");
  catSelect.value = filters.categories.includes(curCat) ? curCat : "all";

  const shelfSelect = document.getElementById("filter-shelf");
  const curShelf = state.catalog.shelf;
  shelfSelect.innerHTML = `<option value="all">All Shelves</option>` +
    filters.shelf_prefixes.map((s) => `<option value="${esc(s)}">Section ${esc(s)}</option>`).join("");
  shelfSelect.value = filters.shelf_prefixes.includes(curShelf) ? curShelf : "all";
}

function renderCatalog(books, pagination) {
  const summary = document.getElementById("catalog-summary");
  summary.textContent = `Showing ${books.length} of ${pagination.total} catalog titles (Page ${pagination.page} of ${pagination.total_pages})`;

  const grid = document.getElementById("books-grid");
  if (!books.length) {
    grid.innerHTML = `<div class="card empty-state">No books match your search criteria. Try clearing filters.</div>`;
  } else {
    const isAdmin = state.user?.role === "admin";
    grid.innerHTML = books.map((b) => {
      const avail = b.effective_available;
      let statusPill = `<span class="pill pill-success">${avail} / ${b.total_copies} Available</span>`;
      if (b.is_archived) {
        statusPill = `<span class="pill pill-neutral">Archived</span>`;
      } else if (avail === 0 && b.ready_holds_count > 0) {
        statusPill = `<span class="pill pill-warning">Reserved for Hold Queue</span>`;
      } else if (avail === 0) {
        statusPill = `<span class="pill pill-danger">Checked Out (${b.waiting_holds_count} in queue)</span>`;
      }

      let primaryBtn = "";
      if (!b.is_archived) {
        if (b.user_has_loan) {
          primaryBtn = `<button type="button" class="btn btn-secondary btn-sm" disabled>Currently Borrowed</button>`;
        } else if (b.user_hold && b.user_hold.status === "ready") {
          primaryBtn = `<button type="button" class="btn btn-success btn-sm" data-action="borrow" data-id="${b.id}">Hold Ready — Borrow Now</button>`;
        } else if (b.user_hold && b.user_hold.status === "waiting") {
          primaryBtn = `<button type="button" class="btn btn-warning btn-sm" data-action="cancel-hold" data-res-id="${b.user_hold.reservation_id}">In Hold Queue (#${b.user_hold.position}) &times;</button>`;
        } else if (avail > 0) {
          primaryBtn = `<button type="button" class="btn btn-primary btn-sm" data-action="borrow" data-id="${b.id}">Borrow Book</button>`;
        } else {
          primaryBtn = `<button type="button" class="btn btn-accent btn-sm" data-action="hold" data-id="${b.id}">Place Hold</button>`;
        }
      }

      const adminControls = isAdmin
        ? `
          <button type="button" class="btn btn-secondary btn-sm" data-action="issue-modal" data-id="${b.id}">Issue</button>
          <button type="button" class="btn btn-ghost btn-sm" data-action="edit-book" data-id="${b.id}">Edit</button>
          <button type="button" class="btn btn-ghost btn-sm" data-action="delete-book" data-id="${b.id}">Archive/Del</button>
        `
        : "";

      return `
        <article class="book-card ${b.is_archived ? "archived" : ""}">
          <div class="book-card-top">
            <span class="pill pill-accent">${esc(b.category)}</span>
            <span class="shelf-badge">${esc(b.shelf_code)}</span>
          </div>
          <div>
            <h4 class="book-title">${esc(b.title)}</h4>
            <div class="book-author">by ${esc(b.author)} ${b.publication_year ? `(${b.publication_year})` : ""}</div>
          </div>
          <p class="book-desc">${esc(b.description || "No description provided.")}</p>
          <div class="book-meta-row">
            <span class="mono">ISBN ${esc(b.isbn)}</span>
            ${statusPill}
          </div>
          <div class="book-actions">
            ${primaryBtn}
            <button type="button" class="btn btn-ghost btn-sm" data-action="tag" data-id="${b.id}">ISBN Tag</button>
            ${adminControls}
          </div>
        </article>
      `;
    }).join("");
  }

  const pag = document.getElementById("catalog-pagination");
  pag.innerHTML = `
    <button type="button" class="btn btn-secondary btn-sm" id="pag-prev" ${pagination.page <= 1 ? "disabled" : ""}>&larr; Previous</button>
    <span class="muted-label">Page ${pagination.page} of ${pagination.total_pages}</span>
    <button type="button" class="btn btn-secondary btn-sm" id="pag-next" ${pagination.page >= pagination.total_pages ? "disabled" : ""}>Next &rarr;</button>
  `;
  document.getElementById("pag-prev").onclick = () => {
    if (state.catalog.page > 1) {
      state.catalog.page -= 1;
      loadCatalog();
    }
  };
  document.getElementById("pag-next").onclick = () => {
    if (state.catalog.page < pagination.total_pages) {
      state.catalog.page += 1;
      loadCatalog();
    }
  };
}

function openBookModal(book = null) {
  document.getElementById("book-form-error").classList.add("hidden");
  document.getElementById("book-modal-title").textContent = book ? "Edit Book Details" : "Add New Book";
  document.getElementById("book-id").value = book ? book.id : "";
  document.getElementById("book-title").value = book ? book.title : "";
  document.getElementById("book-author").value = book ? book.author : "";
  document.getElementById("book-isbn").value = book ? book.isbn : "";
  document.getElementById("book-category").value = book ? book.category : "";
  document.getElementById("book-shelf").value = book ? book.shelf_code : "";
  document.getElementById("book-copies").value = book ? book.total_copies : 2;
  document.getElementById("book-year").value = book?.publication_year || "";
  document.getElementById("book-publisher").value = book?.publisher || "";
  document.getElementById("book-desc").value = book?.description || "";
  document.getElementById("book-modal").classList.remove("hidden");
}

function openTagModal(book) {
  document.getElementById("tag-shelf").textContent = book.shelf_code;
  document.getElementById("tag-title").textContent = book.title;
  document.getElementById("tag-author").textContent = book.author;
  document.getElementById("tag-isbn").textContent = `ISBN: ${book.isbn}`;

  // Generate clean deterministic SVG barcode pattern from ISBN digits
  const digits = book.isbn.replace(/[^0-9]/g, "") || "9780000000000";
  let bars = "";
  let x = 4;
  for (let i = 0; i < digits.length; i++) {
    const val = parseInt(digits[i], 10);
    const w1 = (val % 3) + 1.5;
    const gap = ((val + i) % 2) + 1.5;
    const w2 = ((val * 2) % 3) + 1;
    bars += `<rect x="${x}" y="0" width="${w1}" height="44" fill="#0f172a"/>`;
    x += w1 + gap;
    bars += `<rect x="${x}" y="0" width="${w2}" height="44" fill="#0f172a"/>`;
    x += w2 + 2;
  }
  document.getElementById("tag-barcode").innerHTML = `<svg width="${x + 4}" height="44" viewBox="0 0 ${x + 4} 44" aria-hidden="true">${bars}</svg>`;
  document.getElementById("copy-tag-btn").dataset.copyText = `${book.shelf_code} | ${book.title} — ${book.author} | ISBN ${book.isbn}`;
  document.getElementById("tag-modal").classList.remove("hidden");
}

// ---------------------------------------------------------------------------
// Member Self-Service Portal ("My Bookshelf")
// ---------------------------------------------------------------------------

async function loadBookshelf() {
  try {
    const data = await api("/api/member/dashboard");
    updateUserHeader(data.profile);

    const suspAlert = document.getElementById("member-suspension-alert");
    if (data.profile.is_suspended) {
      suspAlert.textContent = `Borrowing Suspended: Your unpaid fine balance (${fmtCurrency(data.profile.unpaid_fines)}) exceeds the ${fmtCurrency(data.rules.suspension_threshold)} limit. Please settle fines with a librarian.`;
      suspAlert.classList.remove("hidden");
    } else {
      suspAlert.classList.add("hidden");
    }

    const readyHolds = data.holds.filter((h) => h.status === "ready");
    const readyAlert = document.getElementById("member-ready-alert");
    if (readyHolds.length) {
      readyAlert.textContent = `Hold Ready for Pickup: ${readyHolds.map((h) => `"${h.book_title}"`).join(", ")} — borrow directly below before your reservation window expires.`;
      readyAlert.classList.remove("hidden");
    } else {
      readyAlert.classList.add("hidden");
    }

    document.getElementById("member-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Active Loans</div>
        <div class="kpi-value">${data.active_loans.length} / ${data.rules.max_active_loans}</div>
        <div class="kpi-sub">${data.active_loans.filter((l) => l.status === "overdue").length} overdue item(s)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Active Holds</div>
        <div class="kpi-value">${data.holds.length}</div>
        <div class="kpi-sub">${readyHolds.length} ready for pickup</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Unpaid Fine Balance</div>
        <div class="kpi-value">${fmtCurrency(data.profile.unpaid_fines)}</div>
        <div class="kpi-sub">Suspension cap: ${fmtCurrency(data.rules.suspension_threshold)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Returned History</div>
        <div class="kpi-value">${data.history.length}</div>
        <div class="kpi-sub">Completed loans</div>
      </div>
    `;

    const activeEl = document.getElementById("member-active-loans");
    if (!data.active_loans.length) {
      activeEl.innerHTML = `<div class="empty-state">No active loans. Visit the OPAC Catalog to borrow a book.</div>`;
    } else {
      activeEl.innerHTML = `<div class="stack-list">${data.active_loans.map((l) => {
        let countdownBadge = `<span class="pill pill-success">${l.days_remaining}d remaining</span>`;
        if (l.overdue_days > 0) {
          countdownBadge = `<span class="pill pill-danger">Overdue ${l.overdue_days}d (${fmtCurrency(l.estimated_fine)} est.)</span>`;
        } else if (l.days_remaining <= 3) {
          countdownBadge = `<span class="pill pill-warning">Due in ${l.days_remaining}d</span>`;
        }
        return `
          <div class="stack-item">
            <div>
              <div class="stack-title">${esc(l.book_title)}</div>
              <div class="stack-sub">Due ${fmtDate(l.due_at)} &bull; Shelf <span class="mono">${esc(l.book_shelf)}</span> &bull; Renewals: ${l.renew_count}/${l.max_renewals}</div>
            </div>
            <div class="stack-actions">
              ${countdownBadge}
              <button type="button" class="btn btn-secondary btn-sm" data-shelf-action="renew" data-loan-id="${l.id}" ${l.can_renew ? "" : `disabled title="${esc(l.renew_blocked_reason || "Cannot renew")}"`}>Renew</button>
              <button type="button" class="btn btn-primary btn-sm" data-shelf-action="return" data-loan-id="${l.id}">Return</button>
            </div>
          </div>
        `;
      }).join("")}</div>`;
    }

    const holdsEl = document.getElementById("member-holds");
    if (!data.holds.length) {
      holdsEl.innerHTML = `<div class="empty-state">You have no active holds.</div>`;
    } else {
      holdsEl.innerHTML = `<div class="stack-list">${data.holds.map((h) => `
        <div class="stack-item">
          <div>
            <div class="stack-title">${esc(h.book_title)}</div>
            <div class="stack-sub">${h.status === "ready" ? `Ready until ${fmtDateTime(h.expires_at)}` : `Requested ${fmtDate(h.created_at)} • Shelf ${esc(h.book_shelf)}`}</div>
          </div>
          <div class="stack-actions">
            ${h.status === "ready"
              ? `<span class="pill pill-success">Ready for Pickup</span>
                 <button type="button" class="btn btn-success btn-sm" data-shelf-action="borrow-hold" data-book-id="${h.book_id}">Borrow Now</button>`
              : `<span class="pill pill-warning">Queue #${h.queue_position}</span>`}
            <button type="button" class="btn btn-ghost btn-sm" data-shelf-action="cancel-hold" data-res-id="${h.id}">Cancel</button>
          </div>
        </div>
      `).join("")}</div>`;
    }

    const finesEl = document.getElementById("member-fines");
    if (!data.fines.length) {
      finesEl.innerHTML = `<div class="empty-state">Clean record! No overdue fines assessed.</div>`;
    } else {
      finesEl.innerHTML = `<div class="stack-list">${data.fines.map((f) => `
        <div class="stack-item">
          <div>
            <div class="stack-title">${esc(f.book_title)}</div>
            <div class="stack-sub">${esc(f.reason)} &bull; ${fmtDate(f.created_at)}</div>
          </div>
          <div class="stack-actions">
            <span class="mono">${fmtCurrency(f.remaining_amount)} due / ${fmtCurrency(f.amount)}</span>
            <span class="pill ${f.status === "paid" || f.status === "waived" ? "pill-success" : "pill-danger"}">${esc(f.status.toUpperCase())}</span>
          </div>
        </div>
      `).join("")}</div>`;
    }

    const histEl = document.getElementById("member-history");
    if (!data.history.length) {
      histEl.innerHTML = `<div class="empty-state">No returned loans yet.</div>`;
    } else {
      histEl.innerHTML = `<div class="stack-list">${data.history.map((h) => `
        <div class="stack-item">
          <div>
            <div class="stack-title">${esc(h.book_title)}</div>
            <div class="stack-sub">Issued ${fmtDate(h.issued_at)} &bull; Returned ${fmtDate(h.returned_at)}</div>
          </div>
          <span class="pill pill-neutral">Returned</span>
        </div>
      `).join("")}</div>`;
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

// ---------------------------------------------------------------------------
// Admin Analytics & Audit Logs
// ---------------------------------------------------------------------------

async function loadAnalytics() {
  try {
    const data = await api("/api/analytics");
    state.analytics = data;
    const k = data.kpis;

    document.getElementById("admin-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Catalog Inventory</div>
        <div class="kpi-value">${k.total_titles} <span style="font-size:0.95rem;font-weight:500;color:var(--text-muted)">titles</span></div>
        <div class="kpi-sub">${k.available_copies} of ${k.total_copies} copies on shelf</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Open Circulation</div>
        <div class="kpi-value">${k.open_loans}</div>
        <div class="kpi-sub">${k.overdue_loans} overdue &bull; ${k.active_holds} active holds</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Fines Ledger</div>
        <div class="kpi-value">${fmtCurrency(k.pending_fines)}</div>
        <div class="kpi-sub">Pending &bull; ${fmtCurrency(k.collected_fines)} collected</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Member Standing</div>
        <div class="kpi-value">${k.total_members}</div>
        <div class="kpi-sub">${k.suspended_members} suspended (&gt; ${fmtCurrency(state.rules.suspension_threshold)})</div>
      </div>
    `;

    const catChart = document.getElementById("category-chart");
    const maxCat = Math.max(1, ...data.top_categories.map((c) => c.count));
    if (!data.top_categories.length) {
      catChart.innerHTML = `<div class="empty-state">No circulation data recorded yet.</div>`;
    } else {
      catChart.innerHTML = data.top_categories.map((c) => `
        <div class="bar-row">
          <div class="bar-row-head">
            <span>${esc(c.category)}</span>
            <strong>${c.count} loans</strong>
          </div>
          <div class="bar-track">
            <div class="bar-fill" style="width: ${Math.round((c.count / maxCat) * 100)}%"></div>
          </div>
        </div>
      `).join("");
    }

    drawCirculationChart(data.monthly_circulation);

    const auditBody = document.getElementById("audit-log-body");
    auditBody.innerHTML = data.audit_logs.map((a) => `
      <tr>
        <td class="mono">${esc(fmtDateTime(a.created_at))}</td>
        <td>${esc(a.actor_name)}</td>
        <td><span class="pill pill-accent">${esc(a.action)}</span></td>
        <td>${esc(a.details)}</td>
      </tr>
    `).join("");
  } catch (err) {
    showToast(err.message, "error");
  }
}

function drawCirculationChart(series) {
  const canvas = document.getElementById("circulation-canvas");
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const width = canvas.parentElement.clientWidth || 480;
  const height = 220;
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;

  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, height);

  const pad = { top: 24, right: 16, bottom: 32, left: 32 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const maxVal = Math.max(4, ...series.flatMap((d) => [d.issued, d.returned]));

  ctx.strokeStyle = "#e2e8f0";
  ctx.lineWidth = 1;
  ctx.font = "11px Inter, sans-serif";
  ctx.fillStyle = "#64748b";

  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (plotH * i) / 4;
    const val = Math.round(maxVal * (1 - i / 4));
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(width - pad.right, y);
    ctx.stroke();
    ctx.fillText(String(val), 4, y + 4);
  }

  const groupW = plotW / Math.max(1, series.length);
  const barW = Math.min(18, groupW * 0.28);

  series.forEach((d, idx) => {
    const cx = pad.left + idx * groupW + groupW / 2;
    const issuedH = (d.issued / maxVal) * plotH;
    const retH = (d.returned / maxVal) * plotH;

    ctx.fillStyle = "#4f46e5";
    ctx.fillRect(cx - barW - 2, pad.top + plotH - issuedH, barW, issuedH);

    ctx.fillStyle = "#0ea5e9";
    ctx.fillRect(cx + 2, pad.top + plotH - retH, barW, retH);

    ctx.fillStyle = "#475569";
    ctx.textAlign = "center";
    ctx.fillText(d.month.slice(2), cx, height - 10);
  });

  // Legend
  ctx.textAlign = "left";
  ctx.fillStyle = "#4f46e5";
  ctx.fillRect(pad.left, 6, 10, 10);
  ctx.fillStyle = "#334155";
  ctx.fillText("Issued", pad.left + 14, 15);
  ctx.fillStyle = "#0ea5e9";
  ctx.fillRect(pad.left + 68, 6, 10, 10);
  ctx.fillStyle = "#334155";
  ctx.fillText("Returned", pad.left + 82, 15);
}

// ---------------------------------------------------------------------------
// Admin Circulation Desk
// ---------------------------------------------------------------------------

async function loadCirculationDesk(preselectBookId = null) {
  try {
    const [membersRes, booksRes, loansRes, holdsRes] = await Promise.all([
      api("/api/members"),
      api("/api/books?per_page=50"),
      api(`/api/loans?status=${encodeURIComponent(document.getElementById("loans-status-filter").value)}&q=${encodeURIComponent(document.getElementById("loans-search").value.trim())}`),
      api("/api/reservations"),
    ]);

    state.members = membersRes.members;
    state.allBooksForIssue = booksRes.books;

    const memberSel = document.getElementById("issue-member-select");
    memberSel.innerHTML = membersRes.members
      .filter((m) => m.role === "member")
      .map((m) => `<option value="${m.id}">${esc(m.name)} (${esc(m.member_code)})${m.is_suspended ? " [SUSPENDED]" : ""}</option>`)
      .join("");

    const bookSel = document.getElementById("issue-book-select");
    bookSel.innerHTML = booksRes.books
      .filter((b) => !b.is_archived)
      .map((b) => `<option value="${b.id}">${esc(b.title)} — ${b.effective_available} avail (${esc(b.shelf_code)})</option>`)
      .join("");
    if (preselectBookId) bookSel.value = String(preselectBookId);

    const loansBody = document.getElementById("circulation-loans-body");
    if (!loansRes.loans.length) {
      loansBody.innerHTML = `<tr><td colspan="6" class="empty-state">No loans match the selected filter.</td></tr>`;
    } else {
      loansBody.innerHTML = loansRes.loans.map((l) => {
        const badge = l.status === "overdue"
          ? `<span class="pill pill-danger">Overdue ${l.overdue_days}d &bull; ${fmtCurrency(l.accrued_fine)}</span>`
          : l.status === "active"
            ? `<span class="pill pill-success">Active (${l.days_remaining}d left)</span>`
            : `<span class="pill pill-neutral">Returned ${fmtDate(l.returned_at)}</span>`;
        return `
          <tr>
            <td>
              <strong>${esc(l.book_title)}</strong>
              <div class="muted-label mono">${esc(l.book_isbn)} &bull; ${esc(l.book_shelf)}</div>
            </td>
            <td>
              ${esc(l.member_name)}
              <div class="muted-label mono">${esc(l.member_code)}</div>
            </td>
            <td>${fmtDate(l.due_at)}</td>
            <td>${badge}</td>
            <td class="mono">${l.renew_count}/${l.max_renewals}</td>
            <td>
              ${l.status !== "returned" ? `
                <button type="button" class="btn btn-primary btn-sm" data-circ-action="return" data-loan-id="${l.id}">Return</button>
                <button type="button" class="btn btn-secondary btn-sm" data-circ-action="renew" data-loan-id="${l.id}" ${l.status === "overdue" || l.renew_count >= l.max_renewals || l.has_holds_blocking_renew ? "disabled" : ""}>Renew</button>
              ` : "—"}
            </td>
          </tr>
        `;
      }).join("");
    }

    const holdsBody = document.getElementById("admin-holds-body");
    const activeHolds = holdsRes.reservations.filter((r) => ["waiting", "ready"].includes(r.status));
    if (!activeHolds.length) {
      holdsBody.innerHTML = `<tr><td colspan="5" class="empty-state">No active hold requests in the queue.</td></tr>`;
    } else {
      holdsBody.innerHTML = activeHolds.map((r) => `
        <tr>
          <td><strong>${esc(r.book_title)}</strong><div class="muted-label mono">${esc(r.book_shelf)}</div></td>
          <td>${esc(r.member_name)}<div class="muted-label mono">${esc(r.member_code)}</div></td>
          <td>${r.status === "ready" ? `<span class="pill pill-success">Ready for Pickup</span>` : `<span class="pill pill-warning">Waiting #${r.queue_position}</span>`}</td>
          <td>${fmtDateTime(r.created_at)}</td>
          <td>
            ${r.status === "ready" ? `<button type="button" class="btn btn-success btn-sm" data-circ-action="issue-ready" data-book-id="${r.book_id}" data-user-id="${r.user_id}">Fulfill Issue</button>` : ""}
            <button type="button" class="btn btn-ghost btn-sm" data-circ-action="cancel-hold" data-res-id="${r.id}">Cancel</button>
          </td>
        </tr>
      `).join("");
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

// ---------------------------------------------------------------------------
// Admin Fines & Members
// ---------------------------------------------------------------------------

async function loadFinesAndMembers() {
  try {
    const status = document.getElementById("fines-status-filter").value;
    const [finesRes, membersRes] = await Promise.all([
      api(`/api/fines?status=${encodeURIComponent(status)}`),
      api("/api/members"),
    ]);

    const finesBody = document.getElementById("admin-fines-body");
    if (!finesRes.fines.length) {
      finesBody.innerHTML = `<tr><td colspan="6" class="empty-state">No fine records match this filter.</td></tr>`;
    } else {
      finesBody.innerHTML = finesRes.fines.map((f) => {
        const pillClass = f.status === "paid" || f.status === "waived" ? "pill-success" : "pill-danger";
        const actionable = f.status === "unpaid" || f.status === "partial";
        return `
          <tr>
            <td><strong>${esc(f.member_name)}</strong><div class="muted-label mono">${esc(f.member_code)}</div></td>
            <td><strong>${esc(f.book_title)}</strong><div class="muted-label">${esc(f.reason)}</div></td>
            <td class="mono">${fmtCurrency(f.amount)}</td>
            <td class="mono">${fmtCurrency(f.remaining_amount)}</td>
            <td><span class="pill ${pillClass}">${esc(f.status.toUpperCase())}</span></td>
            <td>
              ${actionable ? `
                <button type="button" class="btn btn-success btn-sm" data-fine-action="pay" data-fine-id="${f.id}">Mark Paid</button>
                <button type="button" class="btn btn-ghost btn-sm" data-fine-action="waive" data-fine-id="${f.id}">Waive</button>
              ` : `Resolved ${fmtDate(f.resolved_at)}`}
            </td>
          </tr>
        `;
      }).join("");
    }

    const membersBody = document.getElementById("admin-members-body");
    membersBody.innerHTML = membersRes.members.map((m) => `
      <tr>
        <td><strong>${esc(m.name)}</strong><div class="muted-label">${esc(m.email)}</div></td>
        <td><span class="mono">${esc(m.member_code)}</span><div class="muted-label">${esc(m.department)}</div></td>
        <td>${m.active_loans} / ${state.rules.max_active_loans}</td>
        <td>${m.overdue_loans > 0 ? `<span class="pill pill-danger">${m.overdue_loans}</span>` : "0"}</td>
        <td class="mono">${fmtCurrency(m.unpaid_fines)}</td>
        <td>
          ${m.role === "admin"
            ? `<span class="pill pill-accent">Staff Admin</span>`
            : m.is_suspended
              ? `<span class="pill pill-danger">Suspended</span>`
              : `<span class="pill pill-success">Good Standing</span>`}
        </td>
      </tr>
    `).join("");
  } catch (err) {
    showToast(err.message, "error");
  }
}

// ---------------------------------------------------------------------------
// Event Wiring
// ---------------------------------------------------------------------------

document.addEventListener("DOMContentLoaded", () => {
  // Auth tabs
  document.querySelectorAll(".auth-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const target = tab.dataset.authTab;
      document.querySelectorAll(".auth-tab").forEach((t) => t.classList.toggle("active", t === tab));
      document.getElementById("login-form").classList.toggle("hidden", target !== "login");
      document.getElementById("register-form").classList.toggle("hidden", target !== "register");
    });
  });

  // Login form
  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("login-error");
    errEl.classList.add("hidden");
    try {
      const data = await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          email: document.getElementById("login-email").value.trim(),
          password: document.getElementById("login-password").value,
        }),
      });
      state.rules = data.rules || state.rules;
      enterApp(data.user);
      showToast(`Welcome back, ${data.user.name}!`, "success");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  // Register form
  document.getElementById("register-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("register-error");
    errEl.classList.add("hidden");
    try {
      const data = await api("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({
          name: document.getElementById("reg-name").value.trim(),
          email: document.getElementById("reg-email").value.trim(),
          department: document.getElementById("reg-dept").value.trim(),
          password: document.getElementById("reg-password").value,
        }),
      });
      state.rules = data.rules || state.rules;
      enterApp(data.user);
      showToast("Account created and signed in!", "success");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  // One-Click Demo Logins
  document.getElementById("demo-admin-btn").addEventListener("click", async () => {
    try {
      const data = await api("/api/auth/demo", { method: "POST", body: JSON.stringify({ role: "admin" }) });
      state.rules = data.rules || state.rules;
      enterApp(data.user);
      showToast("Signed in as Librarian Admin (Demo Mode)", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("demo-member-btn").addEventListener("click", async () => {
    try {
      const data = await api("/api/auth/demo", { method: "POST", body: JSON.stringify({ role: "member" }) });
      state.rules = data.rules || state.rules;
      enterApp(data.user);
      showToast("Signed in as Student Member (Demo Mode)", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Logout
  document.getElementById("logout-btn").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" });
    showAuth();
    showToast("Signed out.");
  });

  // Navigation
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.getElementById("mobile-menu-btn").addEventListener("click", () => {
    document.getElementById("sidebar").classList.add("open");
  });
  document.getElementById("mobile-close-btn").addEventListener("click", () => {
    document.getElementById("sidebar").classList.remove("open");
  });

  // Catalog Search & Filters
  let searchTimer = null;
  document.getElementById("catalog-search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.catalog.q = e.target.value.trim();
      state.catalog.page = 1;
      loadCatalog();
    }, 220);
  });

  ["filter-category", "filter-shelf", "filter-availability", "filter-sort"].forEach((id) => {
    document.getElementById(id).addEventListener("change", (e) => {
      const key = id.replace("filter-", "");
      state.catalog[key] = e.target.value;
      state.catalog.page = 1;
      loadCatalog();
    });
  });

  document.getElementById("filter-archived").addEventListener("change", (e) => {
    state.catalog.include_archived = e.target.checked;
    state.catalog.page = 1;
    loadCatalog();
  });

  document.getElementById("add-book-btn").addEventListener("click", () => openBookModal(null));

  // Catalog Card Actions
  document.getElementById("books-grid").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const bookId = Number(btn.dataset.id);
    const book = state.catalog.books.find((b) => b.id === bookId);

    try {
      if (action === "borrow") {
        const res = await api("/api/loans/issue", { method: "POST", body: JSON.stringify({ book_id: bookId }) });
        showToast(res.message, "success");
        await refreshCurrentUser();
        await loadCatalog();
      } else if (action === "hold") {
        const res = await api("/api/reservations", { method: "POST", body: JSON.stringify({ book_id: bookId }) });
        showToast(res.message, "success");
        await refreshCurrentUser();
        await loadCatalog();
      } else if (action === "cancel-hold") {
        const resId = Number(btn.dataset.resId);
        const res = await api(`/api/reservations/${resId}`, { method: "DELETE" });
        showToast(res.message, "info");
        await refreshCurrentUser();
        await loadCatalog();
      } else if (action === "tag" && book) {
        openTagModal(book);
      } else if (action === "edit-book" && book) {
        openBookModal(book);
      } else if (action === "issue-modal") {
        switchView("circulation");
        setTimeout(() => loadCirculationDesk(bookId), 50);
      } else if (action === "delete-book" && book) {
        const res = await api(`/api/books/${bookId}`, { method: "DELETE" });
        showToast(res.message, "success");
        await loadCatalog();
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Save Book Form
  document.getElementById("book-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("book-form-error");
    errEl.classList.add("hidden");
    const id = document.getElementById("book-id").value;
    const payload = {
      title: document.getElementById("book-title").value.trim(),
      author: document.getElementById("book-author").value.trim(),
      isbn: document.getElementById("book-isbn").value.trim(),
      category: document.getElementById("book-category").value.trim(),
      shelf_code: document.getElementById("book-shelf").value.trim(),
      total_copies: Number(document.getElementById("book-copies").value),
      publication_year: document.getElementById("book-year").value.trim() || null,
      publisher: document.getElementById("book-publisher").value.trim(),
      description: document.getElementById("book-desc").value.trim(),
    };

    try {
      const res = id
        ? await api(`/api/books/${id}`, { method: "PUT", body: JSON.stringify(payload) })
        : await api("/api/books", { method: "POST", body: JSON.stringify(payload) });
      document.getElementById("book-modal").classList.add("hidden");
      showToast(res.message, "success");
      loadCatalog();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  // Member Bookshelf Actions
  document.getElementById("view-bookshelf").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-shelf-action]");
    if (!btn) return;
    const action = btn.dataset.shelfAction;
    try {
      if (action === "renew") {
        const res = await api(`/api/loans/${btn.dataset.loanId}/renew`, { method: "POST" });
        showToast(res.message, "success");
      } else if (action === "return") {
        const res = await api(`/api/loans/${btn.dataset.loanId}/return`, { method: "POST" });
        showToast(res.message, res.fine_created ? "info" : "success");
      } else if (action === "borrow-hold") {
        const res = await api("/api/loans/issue", { method: "POST", body: JSON.stringify({ book_id: Number(btn.dataset.bookId) }) });
        showToast(res.message, "success");
      } else if (action === "cancel-hold") {
        const res = await api(`/api/reservations/${btn.dataset.resId}`, { method: "DELETE" });
        showToast(res.message, "info");
      }
      await refreshCurrentUser();
      await loadBookshelf();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Admin Analytics Refresh
  document.getElementById("refresh-analytics-btn").addEventListener("click", loadAnalytics);

  // Admin Issue Loan Form
  document.getElementById("issue-loan-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/loans/issue", {
        method: "POST",
        body: JSON.stringify({
          user_id: Number(document.getElementById("issue-member-select").value),
          book_id: Number(document.getElementById("issue-book-select").value),
          notes: document.getElementById("issue-notes").value.trim(),
        }),
      });
      document.getElementById("issue-notes").value = "";
      showToast(res.message, "success");
      await refreshCurrentUser();
      await loadCirculationDesk();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Circulation Desk Filters & Table Actions
  document.getElementById("loans-status-filter").addEventListener("change", () => loadCirculationDesk());
  let loanSearchTimer = null;
  document.getElementById("loans-search").addEventListener("input", () => {
    clearTimeout(loanSearchTimer);
    loanSearchTimer = setTimeout(() => loadCirculationDesk(), 220);
  });

  document.getElementById("view-circulation").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-circ-action]");
    if (!btn) return;
    const action = btn.dataset.circAction;
    try {
      if (action === "return") {
        const res = await api(`/api/loans/${btn.dataset.loanId}/return`, { method: "POST" });
        showToast(res.message, "success");
        if (res.assigned_hold) {
          showToast(`Hold Queue Auto-Assigned: ${res.assigned_hold.user_name} notified for pickup.`, "info");
        }
      } else if (action === "renew") {
        const res = await api(`/api/loans/${btn.dataset.loanId}/renew`, { method: "POST" });
        showToast(res.message, "success");
      } else if (action === "issue-ready") {
        const res = await api("/api/loans/issue", {
          method: "POST",
          body: JSON.stringify({ book_id: Number(btn.dataset.bookId), user_id: Number(btn.dataset.userId) }),
        });
        showToast(res.message, "success");
      } else if (action === "cancel-hold") {
        const res = await api(`/api/reservations/${btn.dataset.resId}`, { method: "DELETE" });
        showToast(res.message, "info");
      }
      await loadCirculationDesk();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Fines & Members Actions
  document.getElementById("fines-status-filter").addEventListener("change", loadFinesAndMembers);
  document.getElementById("view-fines").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-fine-action]");
    if (!btn) return;
    const action = btn.dataset.fineAction;
    const fineId = btn.dataset.fineId;
    try {
      const res = await api(`/api/fines/${fineId}/${action}`, { method: "POST", body: JSON.stringify({}) });
      showToast(res.message, "success");
      await loadFinesAndMembers();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Modal Close & Tag Actions
  document.querySelectorAll("[data-close-modal]").forEach((el) => {
    el.addEventListener("click", () => {
      document.getElementById(el.dataset.closeModal).classList.add("hidden");
    });
  });

  document.getElementById("copy-tag-btn").addEventListener("click", async (e) => {
    const text = e.currentTarget.dataset.copyText || "";
    try {
      await navigator.clipboard.writeText(text);
      showToast("Shelf & ISBN tag copied to clipboard.", "success");
    } catch {
      showToast(text, "info");
    }
  });

  document.getElementById("print-tag-btn").addEventListener("click", () => window.print());

  window.addEventListener("resize", () => {
    if (state.activeView === "analytics" && state.analytics) {
      drawCirculationChart(state.analytics.monthly_circulation);
    }
  });

  checkSession();
});

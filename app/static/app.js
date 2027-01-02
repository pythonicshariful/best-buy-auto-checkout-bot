let token = sessionStorage.getItem("api_token") || "";
let tokenPrompted = false;

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function request(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { "X-API-Token": token } : {}),
      ...(options.headers || {}),
    },
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !options._retried && !tokenPrompted) {
    tokenPrompted = true;
    const entered = prompt("API token required (BOT_API_TOKEN):");
    if (entered) {
      token = entered;
      sessionStorage.setItem("api_token", token);
      return request(path, { ...options, _retried: true });
    }
  }
  if (!res.ok) throw new Error(data.detail || `${path} -> ${res.status}`);
  return data;
}

const getJSON = path => request(path);
const postJSON = (path, body) =>
  request(path, { method: "POST", body: JSON.stringify(body) });
const deleteJSON = path => request(path, { method: "DELETE" });

function deleteBtn(kind, id, label) {
  return `<button type="button" class="delete" data-delete="${kind}" ` +
         `data-id="${id}" data-label="${esc(label)}" title="Delete">✕ Delete</button>`;
}

function loginBtn(account) {
  return `<button type="button" class="test-login" ` +
         `data-test-login="${account.id}" ` +
         `data-label="${esc(account.email)}">Test login</button>`;
}

function card(label, value) {
  return `<div class="card"><div class="value">${esc(value)}</div>` +
         `<div class="label">${esc(label)}</div></div>`;
}

function setMsg(id, text, ok = true) {
  const el = document.getElementById(id);
  el.textContent = text;
  el.className = "msg " + (ok ? "ok" : "err");
}

const selectSignatures = {};
function fillSelect(id, items, label) {
  const signature = items.map(i => i.id).join(",");
  if (selectSignatures[id] === signature) return;
  selectSignatures[id] = signature;
  const select = document.getElementById(id);
  const current = select.value;
  select.innerHTML = items.length
    ? items.map(i => `<option value="${i.id}">${esc(label(i))}</option>`).join("")
    : `<option value="">— none yet —</option>`;
  if (items.some(i => String(i.id) === current)) select.value = current;
}

let batchGroupSignature = "";
function fillBatchGroups(accounts) {
  const active = accounts.filter(a => a.status === "active");
  const counts = {};
  for (const a of active) counts[a.group_name] = (counts[a.group_name] || 0) + 1;
  const signature = JSON.stringify(counts);
  if (signature === batchGroupSignature) return;
  batchGroupSignature = signature;
  const select = document.getElementById("batch-group");
  const current = select.value;
  select.innerHTML =
    `<option value="">All active accounts (${active.length})</option>` +
    Object.keys(counts).sort().map(g =>
      `<option value="${esc(g)}">${esc(g)} (${counts[g]} active)</option>`
    ).join("");
  if ([...select.options].some(o => o.value === current)) select.value = current;
}

let lastBatchId = null;
async function refreshBatchStatus() {
  if (!lastBatchId) return;
  try {
    const s = await getJSON(`/api/batches/${lastBatchId}`);
    const states = Object.entries(s.tasks_by_state || {})
      .map(([state, n]) => `${state}: ${n}`).join(" · ") || "no tasks";
    const tabs = s.tab_pool
      ? ` — tabs open: ${s.tab_pool.open_tabs}/${s.tab_pool.max_tabs}` +
        (s.tab_pool.waiting ? ` (${s.tab_pool.waiting} waiting)` : "")
      : "";
    document.getElementById("batch-status").textContent =
      `Batch #${s.id} — ${s.status}, dry-run: ${s.dry_run ? "yes" : "no"} — ${states}${tabs}`;
  } catch (err) { /* batch may have been deleted with its product */ }
}

async function refresh() {
  try {
    const [health, stats, tasks, events, accounts, products, logs] =
      await Promise.all([
        getJSON("/health"), getJSON("/api/stats"),
        getJSON("/api/tasks"), getJSON("/api/events"),
        getJSON("/api/accounts"), getJSON("/api/products"),
        getJSON("/api/logs").catch(() => ({lines: []})),
      ]);
    document.getElementById("mode").textContent =
      (health.dry_run_default ? "DRY-RUN default" : "LIVE default") +
      ` · concurrency ${health.concurrency} · v${health.version}`;
    document.getElementById("key-warning").hidden =
      health.secrets_encryption !== false;
    document.getElementById("stats").innerHTML =
      card("Accounts", stats.accounts) + card("Proxies", stats.proxies) +
      card("Products", stats.products) + card("Tasks", stats.tasks) +
      card("Running", stats.running_tasks) + card("Orders", stats.orders);

    document.getElementById("accounts").innerHTML = accounts.length
      ? accounts.map(a => `<tr><td>${a.id}</td>` +
          `<td>${a.site === "pcrichard" ? "P.C. Richard" : "Best Buy"}</td>` +
          `<td>${esc(a.email)}</td>` +
          `<td>${esc(a.group_name)}</td><td>${esc(a.status)}</td>` +
          `<td>${esc(a.session_status)}</td>` +
          `<td>${a.has_password ? "password ✓" : "no password"} / ` +
          `${a.has_imap ? "IMAP ✓" : "no IMAP"} / ${a.has_paypal ? "PayPal ✓" : "no PayPal"} / ${a.has_cvv ? "CVV ✓" : "no CVV"}</td>` +
          `<td class="actions">${loginBtn(a)} ` +
          `<button type="button" data-test-otp="${a.id}">Test OTP</button> ` +
          `<button type="button" data-edit-account="${a.id}" ` +
          `data-email="${esc(a.email)}" title="Edit account">✎ Edit</button> ` +
          `${deleteBtn("accounts", a.id, `account ${a.email}`)}</td></tr>`).join("")
      : `<tr><td colspan="8">No accounts yet</td></tr>`;

    document.getElementById("products").innerHTML = products.length
      ? products.map(p => `<tr><td>${p.id}</td>` +
          `<td>${p.site === "pcrichard" ? "P.C. Richard" : "Best Buy"}</td>` +
          `<td><a href="${esc(p.url)}" target="_blank" rel="noreferrer">` +
          `${esc(p.title || p.url)}</a></td><td>${esc(p.sku || "—")}</td>` +
          `<td>${p.max_price ?? "—"}</td><td>${p.quantity}</td>` +
          `<td>${deleteBtn("products", p.id, `product ${p.title || p.url}`)}</td></tr>`).join("")
      : `<tr><td colspan="7">No products yet</td></tr>`;

    fillSelect("task-product", products,
               p => `#${p.id} [${p.site === "pcrichard" ? "P.C. Richard" : "Best Buy"}] ${p.title || p.url}`);
    fillSelect("batch-product", products,
               p => `#${p.id} [${p.site === "pcrichard" ? "P.C. Richard" : "Best Buy"}] ${p.title || p.url}`);
    fillSelect("task-account", accounts, a => `#${a.id} ${a.email}`);
    fillSelect("session-account", accounts, a => `#${a.id} ${a.email}`);
    fillBatchGroups(accounts);

    document.getElementById("tasks").innerHTML = tasks.length
      ? tasks.map(t => `<tr><td>${t.id}</td>` +
          `<td>${t.site === "pcrichard" ? "P.C. Richard" : "Best Buy"}</td>` +
          `<td>${t.product_id}</td>` +
          `<td>${t.account_id}</td><td>${esc(t.state)}</td>` +
          `<td>${t.dry_run ? "yes" : "no"}</td>` +
          `<td>${esc(t.created_at)}</td>` +
          `<td class="actions">` +
          (t.state === "CREATED"
            ? `<button type="button" class="run-task" data-run-task="${t.id}" ` +
              `data-dry-run="${t.dry_run ? "1" : "0"}">` +
              `${t.dry_run ? "Run dry-run" : "Run LIVE"}</button> `
            : "") +
          `${deleteBtn("tasks", t.id,
              `task #${t.id} (${t.state}, product ${t.product_id}, ` +
              `account ${t.account_id})`)}</td></tr>`).join("")
      : `<tr><td colspan="8">No tasks yet</td></tr>`;
    document.getElementById("events").textContent = events.length
      ? events.slice(0, 30).map(e =>
          `${e.ts}  task ${e.task_id ?? "-"}  ${e.state ?? ""}  ${e.message}`
        ).join("\n")
      : "—";
    const logEl = document.getElementById("server-log");
    if (logEl) logEl.textContent =
      (logs.lines || []).slice(-60).join("\n") || "—";
  } catch (err) {
    document.getElementById("mode").textContent = "API error: " + err.message;
  }
}

function onSubmit(formId, msgId, handler) {
  document.getElementById(formId).addEventListener("submit", async ev => {
    ev.preventDefault();
    const form = ev.target;
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      setMsg(msgId, await handler(new FormData(form)));
      form.reset();
      const group = form.querySelector("[name=group_name]");
      if (group) group.value = "default";
      const qty = form.querySelector("[name=quantity]");
      if (qty) qty.value = "1";
      const dry = form.querySelector("[name=dry_run]");
      if (dry) dry.checked = true;
      await refresh();
    } catch (err) {
      setMsg(msgId, "Error: " + err.message, false);
    } finally {
      btn.disabled = false;
    }
  });
}

onSubmit("account-form", "account-msg", async fd => {
  const body = {
    site: fd.get("site") || "bestbuy",
    email: fd.get("email").trim(),
    group_name: fd.get("group_name").trim() || "default",
  };
  const password = fd.get("password");
  if (password) body.password = password;
  const imapUser = (fd.get("imap_username") || "").trim();
  if (imapUser) body.imap_username = imapUser;
  const imapPass = fd.get("imap_app_password");
  if (imapPass) {
    body.imap_host = "imap.gmail.com";
    body.imap_app_password = imapPass;
  }
  const res = await postJSON("/api/accounts", body);
  return `Account #${res.id} added: ${res.email}`;
});

onSubmit("account-import-form", "account-import-msg", async fd => {
  const res = await postJSON("/api/accounts/import", { text: fd.get("text") });
  let text = `Imported: ${res.created} created, ${res.updated} updated`;
  if (res.errors.length) text += `, ${res.errors.length} error(s): ` +
    res.errors.slice(0, 3).join("; ");
  return text;
});

onSubmit("product-form", "product-msg", async fd => {
  const maxPrice = fd.get("max_price");
  const res = await postJSON("/api/products", {
    site: fd.get("site") || "bestbuy",
    url: fd.get("url").trim(),
    title: fd.get("title").trim() || null,
    sku: fd.get("sku").trim() || null,
    max_price: maxPrice ? Number(maxPrice) : null,
    quantity: Number(fd.get("quantity")) || 1,
  });
  return `Product #${res.id} added`;
});

onSubmit("proxy-import-form", "proxy-import-msg", async fd => {
  const res = await postJSON("/api/proxies/import", { text: fd.get("text") });
  let text = `Imported ${res.imported} proxy(ies)`;
  if (res.errors.length) text += `, ${res.errors.length} bad line(s) skipped`;
  return text;
});

onSubmit("session-import-form", "session-import-msg", async fd => {
  const accountId = fd.get("account_id");
  const res = await postJSON(
    `/api/accounts/${accountId}/import-session`, { text: fd.get("text") });
  let text = res.message;
  if (res.expired) text += ` (${res.expired} already expired)`;
  return text;
});

let liveCreateArmed = false;
onSubmit("task-form", "task-msg", async fd => {
  const dryRun = fd.get("dry_run") === "on";
  if (!dryRun && !liveCreateArmed) {
    liveCreateArmed = true;
    setTimeout(() => { liveCreateArmed = false; }, 6000);
    throw new Error("LIVE task: click Create task again within " +
                    "6 seconds to confirm real purchase");
  }
  liveCreateArmed = false;
  const res = await postJSON("/api/tasks", {
    product_id: Number(fd.get("product_id")),
    account_id: Number(fd.get("account_id")),
    dry_run: dryRun,
    payment_method: fd.get("payment_method") || "card",
  });
  return `Task #${res.id} created (${res.state}, dry-run: ${res.dry_run ? "yes" : "no"})`;
});

onSubmit("batch-form", "batch-msg", async fd => {
  const dryRun = fd.get("dry_run") === "on";
  const group = fd.get("group_name") || null;
  if (!dryRun && !confirm(
      "Dry-run is OFF. This batch is a REAL purchase run for every " +
      "account in the group. Continue?")) {
    throw new Error("cancelled");
  }
  const preset = fd.get("tab_preset");
  const tabCount = preset === "custom"
    ? Math.max(1, Math.min(20, Number(fd.get("tab_count_custom")) || 10))
    : Number(preset);
  const res = await postJSON("/api/batches", {
    product_id: Number(fd.get("product_id")),
    group_name: group,
    dry_run: dryRun,
    tab_count: tabCount,
    start: true,
  });
  lastBatchId = res.batch_id;
  await refreshBatchStatus();
  let text = `Batch #${res.batch_id} started: ${res.tasks} task(s), ` +
             `dry-run: ${res.dry_run ? "yes" : "no"}`;
  const skipped = res.skipped_duplicate_accounts || [];
  if (skipped.length) {
    text += `, ${skipped.length} account(s) skipped ` +
            "(already ordered this product)";
  }
  return text + " — watch the Tasks table below.";
});

// Delegated: rows are re-rendered by refresh() every few seconds.
const loginTestsRunning = new Set();
document.addEventListener("click", ev => {
  const btn = ev.target.closest("[data-edit-account]");
  if (!btn) return;
  // Inline form, no prompt(): dialogs auto-dismiss in some
  // browsers, making Edit look broken (live 2026-12-21).
  const form = document.getElementById("edit-account-form");
  form.hidden = false;
  form.elements.id.value = btn.dataset.editAccount;
  form.elements.email.value = btn.dataset.email;
  form.elements.password.value = "";
  form.elements.imap_username.value = "";
  form.elements.imap_app_password.value = "";
  form.elements.paypal_email.value = "";
  form.elements.paypal_password.value = "";
  form.elements.card_cvv.value = "";
  document.getElementById("edit-account-title").textContent =
    `Edit account #${btn.dataset.editAccount}`;
  form.scrollIntoView({ behavior: "smooth", block: "center" });
  form.elements.email.focus();
});
document.getElementById("edit-account-cancel")
  .addEventListener("click", () => {
    document.getElementById("edit-account-form").hidden = true;
  });
document.getElementById("edit-account-form")
  .addEventListener("submit", async ev => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    const body = { email: fd.get("email").trim() };
    if (fd.get("password")) body.password = fd.get("password");
    const imapUser = (fd.get("imap_username") || "").trim();
    if (imapUser) body.imap_username = imapUser;
    const ppEmail = (fd.get("paypal_email") || "").trim();
    if (ppEmail) body.paypal_email = ppEmail;
    const ppPass = fd.get("paypal_password");
    if (ppPass) body.paypal_password = ppPass;
    const cvv = (fd.get("card_cvv") || "").trim();
    if (cvv) body.card_cvv = cvv;
    if (fd.get("imap_app_password")) {
      body.imap_host = "imap.gmail.com";
      body.imap_app_password = fd.get("imap_app_password");
      if (!body.imap_username) body.imap_username = body.email;
    }
    try {
      await request(`/api/accounts/${fd.get("id")}`,
                    { method: "PATCH", body: JSON.stringify(body) });
      setMsg("edit-account-msg", "Account saved.");
      ev.target.hidden = true;
      refresh();
    } catch (e) {
      setMsg("edit-account-msg", "Save failed: " + e.message, false);
    }
  });

document.addEventListener("click", async ev => {
  const btn = ev.target.closest("[data-test-login]");
  if (!btn) return;
  const id = btn.dataset.testLogin;
  if (loginTestsRunning.has(id)) return;
  // No confirm() here: automated browsers auto-dismiss dialogs, which
  // silently cancelled the test. The click itself is the consent; the
  // check only signs in once and buys nothing.
  loginTestsRunning.add(id);
  btn.disabled = true;
  btn.textContent = "Testing…";
  setMsg("account-msg",
         `Testing login for ${btn.dataset.label}… this can take up to ` +
         "a minute.");
  try {
    const res = await postJSON(`/api/accounts/${id}/test-login`, {});
    setMsg("account-msg",
           `Login test (${res.status}): ${res.message}`, res.ok);
    await refresh();
  } catch (err) {
    setMsg("account-msg", "Login test error: " + err.message, false);
  } finally {
    loginTestsRunning.delete(id);
  }
});

document.addEventListener("click", async ev => {
  const btn = ev.target.closest("[data-test-otp]");
  if (!btn) return;
  btn.disabled = true; btn.textContent = "Testing OTP…";
  try {
    const res = await postJSON(
      `/api/accounts/${btn.dataset.testOtp}/test-otp`, {});
    const last = (res.mails || []).slice(-1)[0];
    setMsg("account-msg", last
      ? `OTP test: newest mail ${last.date} extracted=${last.extracted} candidates=${(last.candidates||[]).join(",")}`
      : "OTP test: no Best Buy mail found", !!last);
    await refresh();
  } catch (err) {
    setMsg("account-msg", "OTP test error: " + err.message, false);
  } finally { btn.disabled = false; btn.textContent = "Test OTP"; }
});

const deleteMsgIds = { accounts: "account-msg", products: "product-msg",
                       tasks: "task-msg" };
document.addEventListener("click", async ev => {
  const btn = ev.target.closest("[data-run-task]");
  if (!btn) return;
  const id = btn.dataset.runTask;
  const dryRun = btn.dataset.dryRun === "1";
  if (!dryRun && btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "Sure? Click again (LIVE)";
    setTimeout(() => { btn.dataset.armed = ""; refresh(); }, 6000);
    return;
  }
  btn.disabled = true;
  btn.textContent = "Starting…";
  try {
    const res = await postJSON(`/api/tasks/${id}/run`, {});
    setMsg("task-msg", res.message + " — watch the Tasks table and " +
           "Recent events below.");
    await refresh();
  } catch (err) {
    setMsg("task-msg", "Run error: " + err.message, false);
    btn.disabled = false;
  }
});
document.addEventListener("click", async ev => {
  const btn = ev.target.closest("[data-delete]");
  if (!btn) return;
  const { delete: kind, id, label } = btn.dataset;
  // No confirm(): dialogs get auto-dismissed in some
  // browsers, making Delete look broken (live 2026-12-21).
  // First click arms, second click deletes.
  if (btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "Sure? Click again";
    setTimeout(() => { btn.dataset.armed = "";
                       btn.textContent = "✕ Delete"; }, 4000);
    return;
  }
  btn.disabled = true;
  try {
    const res = await deleteJSON(`/api/${kind}/${id}`);
    setMsg(deleteMsgIds[kind], res.message || "Deleted");
    await refresh();
  } catch (err) {
    alert("Error: " + err.message);
    btn.disabled = false;
  }
});

document.getElementById("kill").addEventListener("click", async () => {
  if (!confirm("Stop all running tasks?")) return;
  await postJSON("/api/kill-switch", {});
  refresh();
});

// Guest checkout test card: one click, dry-run locked ON (no live
// toggle exists here on purpose). Uses harmless test details; the
// bot stops before Place order and never types the card.
let guestTestRunning = false;
let guestTestLive = false;
let guestLiveArmed = false;
document.getElementById("guest-live-btn")
  .addEventListener("click", () => { guestTestLive = true; });
document.getElementById("guest-test-btn")
  .addEventListener("click", () => { guestTestLive = false; });
document.getElementById("guest-test-form")
  .addEventListener("submit", async ev => {
    ev.preventDefault();
    if (guestTestRunning) return;
    const live = guestTestLive;
    // No native confirm(): automation auto-cancels it. Arm on
    // first click, start on second within 10s.
    if (live && !guestLiveArmed) {
      guestLiveArmed = true;
      const liveBtn = document.getElementById("guest-live-btn");
      liveBtn.textContent =
        "Sure? Click again to run the LIVE test";
      setMsg("guest-test-msg",
             "LIVE test: test card, Place order will be clicked, " +
             "payment will be declined. Click again if sure.");
      setTimeout(() => {
        guestLiveArmed = false;
        liveBtn.textContent = "Run guest LIVE test (test card)";
      }, 10000);
      return;
    }
    guestLiveArmed = false;
    const product = document.getElementById("guest-test-product")
      .value.trim();
    const fulfillment =
      document.getElementById("guest-test-fulfillment").value;
    const site = document.getElementById("guest-test-site").value;
    const btn = document.getElementById("guest-test-btn");
    const logEl = document.getElementById("guest-test-log");
    const lines = [];
    const showLog = () => {
      logEl.hidden = false;
      logEl.textContent = lines.join("\n");
      logEl.scrollTop = logEl.scrollHeight;
    };
    const body = {
      site,
      quantity: 1,
      fulfillment,
      checkout_mode: "guest",
      dry_run: !live,
      // Dry-run: no price cap, any product can be walked.
      // Live test card run: $30 guard so a wrong/expensive
      // product can never be ordered by mistake.
      max_price: live ? 30 : null,
      guest: {
        email: "test@example.com",
        first_name: "Test",
        last_name: "Buyer",
        phone: "2125550100",
        address_line1: "123 Main Street",
        city: "Buffalo",
        state: "NY",
        zip: "14201",
        card_number: "4242424242424242",
        card_expiry: "12/30",
        card_cvv: "123",
      },
    };
    if (/^https?:\/\//i.test(product)) {
      body.product_url = product;
    } else if (site === "bestbuy" && /^\d+$/.test(product)) {
      body.sku = product;
    } else if (site === "pcrichard" &&
               /^[A-Za-z0-9][A-Za-z0-9._/-]{1,63}$/.test(product)) {
      body.sku = product;
    } else {
      setMsg("guest-test-msg",
             site === "pcrichard"
               ? "Enter a P.C. Richard product link or model number (e.g. HADSKABAH)."
               : "Enter a product link or SKU number (e.g. 1498843).",
             false);
      return;
    }
    if (fulfillment === "pickup") {
      body.pickup_zip = site === "pcrichard" ? "10001" : "14201";
    }

    guestTestRunning = true;
    btn.disabled = true;
    btn.textContent = "Test running…";
    lines.length = 0;
    lines.push("Guest test starting…");
    lines.push("A Chrome window may open — please do not close it.");
    showLog();
    setMsg("guest-test-msg", "Test running, please wait…");
    try {
      if (document.getElementById("guest-clear-cookies").checked) {
        await postJSON("/api/guest/clear-cookies", {});
        lines.push("Guest cookies will be cleared before the test.");
      }
      const created = await postJSON("/api/checkout", body);
      const taskId = created.task_id;
      if (!taskId) throw new Error("no task id returned");
      (created.warnings || []).forEach(w => lines.push("warning: " + w));
      lines.push(`Task #${taskId} created, log incoming…`);
      showLog();
      const seen = new Set();
      const deadline = Date.now() + 5 * 60 * 1000;
      let status = null;
      while (Date.now() < deadline) {
        status = await getJSON(`/api/checkout/${taskId}`);
        for (const e of status.events || []) {
          if (seen.has(e.id)) continue;
          seen.add(e.id);
          if (e.message) lines.push(`[${e.state || ""}] ${e.message}`);
        }
        showLog();
        const state = (status.task || {}).state || "";
        if (["SUCCESS", "FAILED", "NEEDS_MANUAL", "CANCELLED"]
            .includes(state)) break;
        await new Promise(r => setTimeout(r, 2000));
      }
      const state = ((status || {}).task || {}).state || "UNKNOWN";
      const messages = ((status || {}).events || [])
        .map(e => e.message || "").join(" ");
      const order = (status || {}).order;
      let pass = false;
      let verdict;
      if (order) {
        verdict = "BLOCKED — an order record was created; check the " +
                  "dashboard now. A dry-run must not order.";
      } else if (state === "CANCELLED" &&
                 messages.includes("dry-run complete")) {
        pass = true;
        verdict = "PASS — Test succeeded! The bot reached checkout and " +
                  "stopped before Place order. No order was placed, " +
                  "no payment taken. (orders=0)";
      } else if (state === "NEEDS_MANUAL") {
        verdict = "BLOCKED — The bot got stuck (captcha or a field it " +
                  "could not find). Send a screenshot of the log above.";
      } else if (state === "FAILED") {
        verdict = "BLOCKED — The test failed. Send a screenshot of " +
                  "the log above for support.";
      } else {
        verdict = `BLOCKED — Test stopped in state ${state} or timed ` +
                  "out. Send a screenshot of the log.";
      }
      lines.push("");
      lines.push(verdict);
      showLog();
      setMsg("guest-test-msg", verdict, pass);
      await refresh();
    } catch (err) {
      lines.push("Error: " + err.message);
      showLog();
      setMsg("guest-test-msg",
             "BLOCKED — " + err.message +
             " (send a screenshot of the log)", false);
    } finally {
      guestTestRunning = false;
      btn.disabled = false;
      btn.textContent = "Run guest dry-run test";
    }
  });

document.getElementById("guest-test-site")
  .addEventListener("change", ev => {
    const input = document.getElementById("guest-test-product");
    if (ev.target.value === "pcrichard") {
      input.placeholder =
        "HADSKABAH or https://www.pcrichard.com/...";
      if (input.value === "1498843") input.value = "";
    } else {
      input.placeholder =
        "1498843 or https://www.bestbuy.com/...";
      if (!input.value) input.value = "1498843";
    }
  });

refresh();
setInterval(() => { refresh(); refreshBatchStatus(); }, 3000);

document.getElementById("launch-chrome").addEventListener("click", async () => {
  try {
    const data = await postJSON("/api/chrome/launch", {});
    alert(data.message || "Chrome launched.");
  } catch (err) {
    alert("Chrome launch failed: " + err.message);
  }
});

async function refreshProfiles() {
  try {
    const [profiles, proxies, limit] = await Promise.all([
      getJSON("/api/chrome-profiles"), getJSON("/api/proxies"),
      getJSON("/api/settings/max-open-profiles"),
    ]);
    const limitInput = document.getElementById("max-open-profiles");
    if (document.activeElement !== limitInput) {
      limitInput.value = limit.max_open_profiles;
    }
    const proxySelect = document.getElementById("profile-proxy");
    const currentProxy = proxySelect.value;
    proxySelect.innerHTML = '<option value="">— no proxy —</option>' +
      proxies.map(px =>
        `<option value="${px.id}">#${px.id} ${esc(px.host)}:${px.port}` +
        (px.username ? ` (${esc(px.username)})` : "") + "</option>"
      ).join("");
    if ([...proxySelect.options].some(o => o.value === currentProxy)) {
      proxySelect.value = currentProxy;
    }
    const proxyLabel = id => {
      const px = proxies.find(x => x.id === id);
      return px ? `${px.host}:${px.port}` : `#${id}`;
    };
    document.getElementById("profiles").innerHTML = profiles.length
      ? "<ul>" + profiles.map(p =>
          `<li><strong>${esc(p.name)}</strong> (port ${p.port}` +
          (p.account_id ? `, account #${p.account_id}` : "") +
          (p.proxy_id ? `, proxy ${esc(proxyLabel(p.proxy_id))}` : ", no proxy") +
          `, captcha: ${esc(p.captcha_solver || "none")}` +
          (p.has_captcha_key ? " (key saved)" : "") + ") " +
          `<button type="button" data-launch-profile="${p.id}">Launch</button> ` +
          `<button type="button" data-clear-cookies="${p.id}">Clear cookies</button> ` +
          `<button type="button" data-delete-profile="${p.id}">Delete</button></li>`
        ).join("") + "</ul>"
      : "<p>No profiles yet.</p>";
  } catch (err) { /* dashboard still loading */ }
}
document.getElementById("max-open-form").addEventListener("submit", async e => {
  e.preventDefault();
  const value = Number(new FormData(e.target).get("max_open_profiles"));
  try {
    const data = await request("/api/settings/max-open-profiles", {
      method: "PUT", body: JSON.stringify({ max_open_profiles: value }),
    });
    document.getElementById("max-open-msg").textContent =
      `Limit saved: max ${data.max_open_profiles} profile(s) open at once.`;
  } catch (err) {
    document.getElementById("max-open-msg").textContent = err.message;
  }
});
document.getElementById("profile-form").addEventListener("submit", async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = {
    name: fd.get("name"),
    captcha_solver: fd.get("captcha_solver") || "none",
  };
  const accountId = fd.get("account_id");
  if (accountId) body.account_id = Number(accountId);
  const proxyId = fd.get("proxy_id");
  if (proxyId) body.proxy_id = Number(proxyId);
  const apiKey = fd.get("captcha_api_key");
  if (apiKey) body.captcha_api_key = apiKey;
  try {
    await postJSON("/api/chrome-profiles", body);
    e.target.reset();
    document.getElementById("profile-msg").textContent = "Profile added.";
    refreshProfiles();
  } catch (err) {
    document.getElementById("profile-msg").textContent = err.message;
  }
});
document.getElementById("profiles").addEventListener("click", async e => {
  const launchId = e.target.dataset.launchProfile;
  const deleteId = e.target.dataset.deleteProfile;
  const clearId = e.target.dataset.clearCookies;
  try {
    if (launchId) {
      const data = await postJSON(`/api/chrome-profiles/${launchId}/launch`, {});
      alert(data.message || "Chrome launched.");
    } else if (clearId) {
      if (e.target.dataset.armed !== "1") {
        e.target.dataset.armed = "1";
        e.target.textContent = "Sure? Click again";
        setTimeout(() => refreshProfiles(), 4000);
        return;
      }
      const data = await postJSON(
        `/api/chrome-profiles/${clearId}/clear-cookies`, {});
      alert(data.message || "Cookies cleared.");
    } else if (deleteId) {
      await deleteJSON(`/api/chrome-profiles/${deleteId}`);
      refreshProfiles();
    }
  } catch (err) { alert(err.message); }
});
refreshProfiles();
setInterval(refreshProfiles, 5000);

document.getElementById("batch-tab-preset").addEventListener("change", ev => {
  document.getElementById("batch-tab-custom-wrap").hidden =
    ev.target.value !== "custom";
});

document.getElementById("clear-logs")?.addEventListener("click", async ev => {
  const btn = ev.currentTarget;
  if (btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "Sure? Click again";
    setTimeout(() => { btn.dataset.armed = "";
      btn.textContent = "Clear old logs"; }, 4000);
    return;
  }
  await deleteJSON("/api/logs");
  btn.dataset.armed = "";
  btn.textContent = "Clear old logs";
  await refresh();
});

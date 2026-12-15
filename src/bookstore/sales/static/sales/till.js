// The till: one sale at a time, driven through /api/v1 with the clerk's session. Every value from the API is
// inserted as text (textContent), never as HTML. The open sale's id is kept in sessionStorage so a reload
// picks it up again.
"use strict";

(() => {
  const root = document.getElementById("till");
  if (!root) return;
  const canRefund = root.dataset.canRefund === "true";
  const KEY = "bookstore.till.order";
  const $ = (id) => document.getElementById(id);
  let order = null;

  function cookie(name) {
    const hit = document.cookie.split("; ").find((c) => c.startsWith(name + "="));
    return hit ? decodeURIComponent(hit.split("=").slice(1).join("=")) : "";
  }

  async function api(method, path, body) {
    const headers = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET") headers["X-CSRFToken"] = cookie("csrftoken");
    const resp = await fetch("/api/v1" + path, { method, headers, credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body) });
    const data = resp.status === 204 ? null : await resp.json().catch(() => null);
    if (!resp.ok) {
      const err = new Error((data && data.error && data.error.message) || `the request failed (${resp.status})`);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  const money = (cents) => (cents < 0 ? "-" : "") + (Math.abs(cents || 0) / 100).toFixed(2);

  function say(text, kind) {
    const el = $("status");
    el.textContent = text || "";
    el.className = "status" + (kind ? " " + kind : "");
  }

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }

  function render() {
    const lines = order ? order.lines.filter((l) => l.active) : [];
    $("ticket-number").textContent = order ? order.number : "";
    const body = $("lines").querySelector("tbody");
    body.replaceChildren();
    for (const line of lines) {
      const tr = el("tr");
      tr.append(el("td", line.title), el("td", line.sku, "mono"), el("td", line.condition.replace("_", " ")), el("td", money(line.price_cents), "num"));
      const cell = el("td");
      if (order.status === "open") {
        const remove = el("button", "Remove", "small ghost");
        remove.type = "button";
        remove.setAttribute("aria-label", "Remove " + line.title);
        remove.addEventListener("click", () => run(async () => { order = await api("DELETE", `/orders/${order.id}/lines/${line.id}`); }));
        cell.append(remove);
      }
      tr.append(cell);
      body.append(tr);
    }
    $("empty").hidden = lines.length > 0;
    const t = order || { subtotal_cents: 0, discount_cents: 0, tax_cents: 0, total_cents: 0, paid_cents: 0, due_cents: 0 };
    $("t-subtotal").textContent = money(t.subtotal_cents);
    $("t-discount").textContent = money(-t.discount_cents);
    $("t-tax").textContent = money(t.tax_cents);
    $("t-total").textContent = money(t.total_cents);
    $("t-paid").textContent = money(t.paid_cents);
    $("t-due").textContent = money(t.due_cents);
    $("complete").disabled = !(order && order.status === "open" && lines.length && t.due_cents === 0);
    $("cancel").disabled = !(order && order.status === "open");
  }

  async function run(work) {
    say("");
    try {
      await work();
      if (order) sessionStorage.setItem(KEY, String(order.id));
    } catch (err) {
      say(err.message, "error");
    }
    render();
  }

  async function ensureOrder() {
    if (!order || order.status !== "open") {
      order = await api("POST", "/orders", { channel: "store" });
      $("receipt").replaceChildren();
      $("change").textContent = "";
    }
    return order;
  }

  async function addCode(code) {
    const found = (await api("GET", "/till/lookup?code=" + encodeURIComponent(code))).items;
    const list = $("choices");
    list.replaceChildren();
    const sellable = found.filter((c) => c.status === "in_stock" || (c.status === "reserved" && !c.hold_order_id));
    if (!sellable.length) {
      say(found.length ? "That copy is not for sale: " + found[0].status.replace("_", " ") + "." : "Nothing on the shelf with that code.", "error");
      return;
    }
    if (sellable.length === 1) {
      await ensureOrder();
      order = await api("POST", `/orders/${order.id}/lines`, { ref: sellable[0].sku });
      return;
    }
    say("Several copies: pick one.");
    for (const copy of sellable) {
      const item = el("li");
      const pick = el("button", `${copy.sku} · ${copy.condition.replace("_", " ")} · ${money(copy.price_cents)}${copy.location ? " · " + copy.location : ""}`, "ghost");
      pick.type = "button";
      pick.addEventListener("click", () => run(async () => {
        await ensureOrder();
        order = await api("POST", `/orders/${order.id}/lines`, { ref: copy.sku });
        list.replaceChildren();
      }));
      item.append(pick);
      list.append(item);
    }
  }

  function methodChanged() {
    const method = document.querySelector('input[name="method"]:checked').value;
    $("amount-label").textContent = method === "cash" ? "Cash handed over" : "Amount (empty: what is due)";
  }

  $("scan-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $("scan");
    const code = input.value.trim();
    input.value = "";
    if (code) run(() => addCode(code)).then(() => input.focus());
  });

  $("discount-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const raw = $("discount").value.trim();
    if (!order || !raw) return;
    const body = raw.endsWith("%") ? { percent: raw.slice(0, -1).trim() } : { amount: raw };
    run(async () => { order = await api("POST", `/orders/${order.id}/discount`, body); $("discount").value = ""; });
  });

  for (const radio of document.querySelectorAll('input[name="method"]')) radio.addEventListener("change", methodChanged);

  $("pay-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!order) return;
    const method = document.querySelector('input[name="method"]:checked').value;
    const amount = $("amount").value.trim();
    const body = { method, reference: $("reference").value.trim() || null };
    if (method === "cash") body.tendered = amount || null;
    else body.amount = amount || null;
    run(async () => {
      order = await api("POST", `/orders/${order.id}/payments`, body);
      const last = order.payments[order.payments.length - 1];
      $("change").textContent = last && last.change_cents ? "Change: " + money(last.change_cents) : "";
      $("amount").value = "";
      $("reference").value = "";
    });
  });

  $("complete").addEventListener("click", () => run(async () => {
    order = await api("POST", `/orders/${order.id}/complete`);
    sessionStorage.removeItem(KEY);
    const link = el("a", "Print the receipt for " + order.number);
    link.href = `/staff/till/receipt/${order.id}/`;
    link.target = "_blank";
    link.rel = "noopener";
    $("receipt").replaceChildren(link);
    say("Sale complete.", "ok");
  }));

  $("cancel").addEventListener("click", () => run(async () => {
    order = await api("POST", `/orders/${order.id}/cancel`, { reason: "cancelled at the till" });
    sessionStorage.removeItem(KEY);
    say("Sale cancelled; its books are back on the shelf.", "ok");
    order = null;
  }));

  $("new-sale").addEventListener("click", () => {
    if (order && order.status === "open" && order.lines.some((l) => l.active)) {
      say("Finish or cancel this sale first.", "error");
      return;
    }
    run(async () => { order = null; sessionStorage.removeItem(KEY); $("receipt").replaceChildren(); $("change").textContent = ""; });
  });

  const returns = $("return-form");
  if (returns && canRefund) {
    returns.addEventListener("submit", (event) => {
      event.preventDefault();
      const sku = $("return-sku").value.trim();
      if (!sku) return;
      run(async () => {
        const copy = await api("POST", `/copies/${encodeURIComponent(sku)}/return`, { restock: $("restock").checked, reason: "returned at the till" });
        $("return-sku").value = "";
        say(`${copy.sku} refunded; it is ${copy.status.replace("_", " ")}.`, "ok");
      });
    });
  }

  methodChanged();
  const saved = sessionStorage.getItem(KEY);
  if (saved) {
    run(async () => {
      order = await api("GET", "/orders/" + encodeURIComponent(saved));
      if (order.status !== "open") { order = null; sessionStorage.removeItem(KEY); }
    });
  } else {
    render();
  }
})();

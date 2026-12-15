// 1984 Bookstore staff workbench: plain DOM, no build step. Every value from the API is inserted as text.
// The brand's voice lives only around the controls (docs/brand.md): a plain sentence first, then the wink.
// The page is served at /staff/ to signed-in staff; the API takes the session cookie, and every change
// carries the CSRF token from the csrftoken cookie the page sets.
"use strict";

const API = "/api/v1";
const $ = (sel) => document.querySelector(sel);

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else if (key === "style") Object.assign(el.style, value); // CSSOM, which the CSP allows
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

const money = (cents) => (cents === null || cents === undefined ? "—"
  : `$${(cents / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);

function cookie(name) {
  for (const part of document.cookie.split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key === name) return decodeURIComponent(rest.join("="));
  }
  return "";
}

// Django refuses a change made with the session unless it carries the CSRF token.
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
function request(path, init = {}) {
  const method = (init.method || "GET").toUpperCase();
  const headers = { Accept: "application/json", ...(init.headers || {}) };
  if (!SAFE_METHODS.has(method)) headers["X-CSRFToken"] = cookie("csrftoken");
  return fetch(API + path, { ...init, method, headers, credentials: "same-origin" });
}

// A session that has ended sends the person to sign in again, and back here after.
function signInAgain() {
  const next = location.pathname + location.hash;
  location.assign(`${document.body.dataset.login}?next=${encodeURIComponent(next)}`);
}

async function answer(response) {
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401) signInAgain();
    const err = data.error || {};
    const detail = (err.details || []).map((d) => `${d.field}: ${d.message}`).join("; ");
    const error = new Error(err.message ? err.message + (detail ? ` (${detail})` : "") : `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

async function api(path, options = {}) {
  const { json, ...init } = options;
  if (json !== undefined) {
    init.method = init.method || "POST";
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(json);
  }
  return answer(await request(path, init));
}

// A file (a barcode photo, an ocrmd export) as multipart form data.
async function upload(path, form) {
  return answer(await request(path, { method: "POST", body: form }));
}

let toastTimer;
function toast(message, bad = false) {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast" + (bad ? " bad" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.hidden = true), 4000);
}

async function guarded(fn) {
  try {
    return await fn();
  } catch (error) {
    toast(error.message, true);
    return undefined;
  }
}

// The brand's aside after a plain message: set in the typewriter face, never the only words that say what happened.
const wink = (text) => h("span", { class: "wink" }, text);
const MEMORY_HOLE = "Not every record is back from the memory hole yet.";

// -- navigation ----------------------------------------------------------------------------------
const views = ["search", "browse", "ask", "book", "scan", "review", "stock", "insights", "missing"];
function show(view, { push = true, param = "" } = {}) {
  const previous = views.find((name) => !$(`#view-${name}`).hidden);
  if (previous === "browse" && view !== "browse") browse.scroll = window.scrollY;   // come back to the same place
  for (const name of views) $(`#view-${name}`).hidden = name !== view;
  if (view !== previous && view !== "browse") window.scrollTo(0, 0);
  for (const button of document.querySelectorAll("nav button")) {
    if (button.dataset.view === view) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (push) history.pushState({ view, param }, "", `#${view}${param ? "/" + param : ""}`);
  if (view === "review") loadReview();
  if (view === "browse") loadBrowse(param);
  if (view === "ask") $("#question").focus();
  if (view === "stock") loadStock();
  if (view === "insights") loadInsights();
  if (view === "scan") $("#code").focus();
}
for (const button of document.querySelectorAll("nav button")) button.addEventListener("click", () => show(button.dataset.view));
window.addEventListener("popstate", () => route(false));
$(".skip").addEventListener("click", (event) => { event.preventDefault(); $("#main").focus(); });

function route(push) {
  const [view, param] = (location.hash.slice(1) || "search").split("/");
  if (view === "book" && param) openBook(param, push);
  else if (view === "missing" || (view && !views.includes(view))) showMissing(`There is no "${view}" page.`, "This page has been vaporized.");
  else show(view || "search", { push, param });
}

function showMissing(what, aside) {
  $("#missing-what").textContent = what;
  $("#missing-wink").textContent = aside;
  show("missing", { push: false });
}

// -- search --------------------------------------------------------------------------------------
let nextCursor = null;
async function runSearch(append = false) {
  if ($("#mode").value === "meaning") return runSemantic();
  if ($("#mode").value === "inside") return runInside(append);
  const params = new URLSearchParams({ q: $("#q").value, limit: "24" });
  if ($("#in-stock").checked) params.set("in_stock", "true");
  if (append && nextCursor) params.set("cursor", nextCursor);
  const data = await guarded(() => api(`/search?${params}`));
  if (!data) return;
  nextCursor = data.next_cursor;
  if (!append) $("#results").replaceChildren();
  $("#search-meta").textContent = `${data.total} book${data.total === 1 ? "" : "s"}` + (data.fuzzy ? " — closest spellings (nothing matched exactly)" : "");
  if (!data.total) $("#search-meta").replaceChildren("No books match. ", wink(MEMORY_HOLE));
  for (const item of data.items) $("#results").append(bookCard(item));
  $("#more").hidden = !nextCursor;
}
$("#search-form").addEventListener("submit", (event) => { event.preventDefault(); runSearch(); });
$("#mode").addEventListener("change", () => { if ($("#q").value.trim()) runSearch(); });

async function runSemantic() {
  const q = $("#q").value.trim();
  $("#more").hidden = true;
  if (q.length < 2) { $("#search-meta").textContent = "Describe what you are looking for."; return; }
  const data = await guarded(() => api(`/search/semantic?${new URLSearchParams({ q, limit: "24" })}`));
  if (!data) return;
  $("#results").replaceChildren(...data.items.map(bookCard));
  $("#search-meta").textContent = `${data.items.length} closest by meaning (${data.model})`;
}

// Matched words arrive between U+0002 and U+0003; they become <mark> elements, the rest stays text.
function snippet(text) {
  return String(text || "").split("\u0002").flatMap((part, i) => {
    if (i === 0) return [part];
    const [hit, ...rest] = part.split("\u0003");
    return [h("mark", {}, hit), rest.join("")];
  });
}

const pageName = (p) => (p.page_label ? `p. ${p.page_label}` : `page ${p.sequence}`);

function insideHit(hit, { showBook = true } = {}) {
  return h("li", { class: "card wide hit" },
    h("div", {},
      showBook ? h("h3", {}, h("a", { href: `#book/${hit.book_id}`, onclick: (e) => { e.preventDefault(); openBook(hit.book_id); } }, hit.title)) : null,
      h("div", { class: "meta" }, [pageName(hit), hit.chapter, hit.role === "copyright" ? "copyright page" : null].filter(Boolean).join(" · "),
        " ", h("button", { type: "button", class: "ghost small", onclick: () => openReader(hit.book_id, { start: hit.sequence }) }, "Read")),
      h("p", { class: "snippet" }, hit.snippet !== undefined ? snippet(hit.snippet) : hit.excerpt)));
}

let insideCursor = null;
async function runInside(append = false) {
  const q = $("#q").value.trim();
  if (q.length < 2) { $("#search-meta").textContent = "Words to find inside the books."; return; }
  const params = new URLSearchParams({ q, limit: "24" });
  if (append && insideCursor) params.set("cursor", insideCursor);
  const data = await guarded(() => api(`/search/inside?${params}`));
  if (!data) return;
  insideCursor = data.next_cursor;
  if (!append) $("#results").replaceChildren();
  $("#search-meta").textContent = `${data.total} page${data.total === 1 ? "" : "s"} inside the books`;
  for (const hit of data.items) $("#results").append(insideHit(hit));
  $("#more").hidden = !insideCursor;
}

$("#ask-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = $("#question").value.trim();
  if (question.length < 3) return;
  $("#answer").replaceChildren(h("p", { class: "meta" }, "Thinking… ", wink("Consulting the Records Department.")));
  const data = await guarded(() => api("/ask", { json: { question } }));
  if (!data) { $("#answer").replaceChildren(); return; }
  // replaceChildren, unlike h(), neither skips null nor flattens arrays: it would print them as text
  $("#answer").replaceChildren(...[
    h("div", { class: "card wide" }, h("p", { class: "answer" }, data.answer),
      h("div", { class: "meta" }, `${data.model} · read ${data.retrieved} book${data.retrieved === 1 ? "" : "s"}, cited ${data.books.length}`)),
    data.books.length ? h("ul", { class: "cards" }, data.books.map(bookCard)) : null,
    (data.passages || []).length ? [h("h3", {}, "From the pages it read"), h("ul", { class: "cards" }, data.passages.map((p) => insideHit(p)))] : null,
  ].flat().filter(Boolean));
});

// A filter as search text: prefix:"value" (quotes inside a value would end it early, so they go).
const filter = (prefix, value) => `${prefix}:"${String(value).replaceAll('"', "")}"`;
function searchFor(text) {
  $("#q").value = text;
  show("search");
  runSearch();
}
const chip = (label, text, count) => h("button", { type: "button", class: "chip", onclick: () => searchFor(text) },
  label, count !== undefined ? h("span", { class: "count" }, String(count)) : null);
$("#more").addEventListener("click", () => runSearch(true));

function cover(url, title) {
  return url ? h("img", { class: "cover", src: url, alt: "", loading: "lazy", title }) : h("div", { class: "cover", "aria-hidden": "true" });
}

// A market value ("≈ $7.06"): none for a value borrowed from similar books. "?" when the confidence is low, as on an unconfirmed ISBN.
const marketValue = (item) => (item.value_cents && item.value_basis !== "similar"
  ? `≈ ${money(item.value_cents)}${item.value_confidence === "low" ? "?" : ""}` : "");
// The total: the shop's base price plus the estimated value (the market's, or one from similar books).
const totalPrice = (item) => (item.total_cents !== null && item.total_cents !== undefined
  ? `${money(item.total_cents)}${item.value_confidence === "low" ? "?" : ""}` : "");
function valuePill(item) {
  const text = totalPrice(item);
  const from = item.value_basis === "similar" ? "estimated from similar books" : "from the market's used prices";
  return text ? h("span", { class: "pill value",
    title: `Total: base price ${money(item.base_cents)} + estimated value ${money(item.value_cents)} (${from}, ${item.value_confidence} confidence)` }, text) : null;
}

// Signs of rarity, as a pill: "rare" or "scarce" (signs, not an appraisal).
function rarityPill(level, score) {
  return level ? h("span", { class: `pill rarity ${level}`, title: `Signs of rarity (score ${score ?? "?"} of 100): see the book's page` }, level) : null;
}

function bookCard(item) {
  return h("li", { class: "card" },
    cover(item.cover_url, item.title),
    h("div", {},
      h("h3", {}, h("a", { href: `#book/${item.id}`, onclick: (e) => { e.preventDefault(); openBook(item.id); } }, item.title)),
      h("div", { class: "meta" }, [item.authors.join(", "), item.published_year].filter(Boolean).join(" · ")),
      h("div", {},
        item.in_stock ? h("span", { class: "pill ok" }, `${item.in_stock} in stock${item.price_from !== null ? " from " + money(item.price_from) : ""}`)
          : item.cards ? null : h("span", { class: "pill" }, "none in stock"),
        item.cards ? h("span", { class: "pill" }, "inventory card") : null,
        valuePill(item), rarityPill(item.rarity, item.rarity_score),
        !item.isbn13 && item.edition_isbn ? h("span", { class: "pill" }, `ISBN ${item.edition_isbn}?`) : null,
        item.verified ? null : h("span", { class: "pill warn" }, "unverified"),
        item.locations.map((loc) => h("span", { class: "pill" }, loc)))));
}

// -- one book ------------------------------------------------------------------------------------
async function openBook(id, push = true) {
  let missing = false;
  const book = await guarded(() => api(`/books/${id}`).catch((error) => {
    if (error.status !== 404) throw error;
    missing = true;
    return null;
  }));
  if (missing) {
    if (push) history.pushState({ view: "book", param: String(id) }, "", `#book/${id}`);
    showMissing(`There is no book ${id} in the catalog.`, "This record has been vaporized, or was never made.");
    return;
  }
  if (!book) return;
  const view = $("#view-book");
  const likely = book.editions.find((e) => e.confirmed) || book.editions.find((e) => e.probable);
  const workId = (book.work_key || "").startsWith("openlibrary:/works/") ? book.work_key.split("/").pop() : null;
  const facts = [
    ["By", book.authors.length ? book.authors.map((a, i) => [i ? ", " : "", h("a", { href: "#search", onclick: (e) => { e.preventDefault(); searchFor(filter("author", a)); } }, a)]) : null],
    ["ISBN", book.isbn13 || (likely ? `${likely.isbn13} — probable edition (not confirmed)` : null)],
    ["Published", [book.publisher, book.published_year].filter(Boolean).join(", ")],
    ["Binding", book.binding], ["Pages", book.pages],
    ["Total", book.value ? `${money(book.value.total_cents)} = base price ${money(book.value.base_cents)} + ≈ ${money(book.value.value_cents)} estimated value of a used copy (${book.value.confidence} confidence)` : null],
    ["Rarity", book.rarity && book.rarity.level ? [rarityPill(book.rarity.level, book.rarity.score), ` score ${book.rarity.score} of 100: see Market value`] : null],
    ["Tags", book.tags.length ? book.tags.map((t) => chip(t, filter("tag", t))) : null],
    ["Collections", book.collections.length ? book.collections.map((c) => chip(c, filter("collection", c))) : null],
    ["Source", `${book.source}${book.verified ? " (verified)" : " (unverified)"}`],
    ["Open Library", workId ? h("a", { href: `https://openlibrary.org/works/${workId}`, target: "_blank", rel: "noopener noreferrer" }, workId) : null],
  ].filter(([, v]) => v !== null && v !== undefined && v !== "");
  const receive = h("form", { class: "row", onsubmit: async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    const done = await guarded(() => api(`/books/${book.id}/copies`, { json: { quantity: Number(f.qty.value), price: f.price.value || null, condition: f.cond.value, location: f.loc.value || null } }));
    if (done) { toast(`Received ${done.items.map((c) => c.sku).join(", ")}`); openBook(book.id, false); }
  } },
    h("label", {}, "Copies", h("input", { name: "qty", type: "number", min: "1", max: "500", value: "1" })),
    h("label", {}, "Price", h("input", { name: "price", inputmode: "decimal",
      placeholder: book.value ? (book.value.total_cents / 100).toFixed(2) : "3.50",
      title: book.value ? "The placeholder is the total: the base price plus the estimated value" : null })),
    h("label", {}, "Condition", h("select", { name: "cond" }, ["new", "fine", "very_good", "good", "fair", "poor"].map((c) => h("option", c === "good" ? { selected: true } : {}, c)))),
    h("label", {}, "Shelf", h("input", { name: "loc", list: "location-list" })),
    h("button", { type: "submit" }, "Receive"));
  const tagForm = h("form", { class: "row", onsubmit: async (e) => {
    e.preventDefault();
    const tags = e.target.elements.tags.value.split(",").map((t) => t.trim()).filter(Boolean);
    if (tags.length && await guarded(() => api(`/books/${book.id}/tags`, { json: { tags } }))) openBook(book.id, false);
  } }, h("label", {}, "Add tags", h("input", { name: "tags", placeholder: "signed, first edition" })), h("button", { type: "submit", class: "ghost" }, "Tag"));
  const coverUrl = book.cover_url || (likely && likely.cover_url);
  view.replaceChildren(...[
    h("button", { type: "button", class: "ghost small", onclick: () => history.back() }, "← Back"),
    h("div", { class: "card wide book-head" },
      coverUrl ? h("img", { class: "cover big", src: coverUrl.replace("-M.jpg", "-L.jpg"), alt: `Cover of ${book.title}` }) : h("div", { class: "cover big", "aria-hidden": "true" }),
      h("div", {},
        h("h2", {}, book.title + (book.subtitle ? `: ${book.subtitle}` : "")),
        h("dl", { class: "facts" }, facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
        book.description ? h("p", { class: "description" }, book.description) : null,
        book.subjects.length ? h("div", { class: "chips", "aria-label": "Subjects" }, book.subjects.slice(0, 24).map((s) => chip(s, filter("subject", s)))) : null)),
    book.cards.length ? [h("h3", {}, book.cards.length > 1 ? "Inventory cards" : "Inventory card"), book.cards.map(cardPanel)] : null,
    book.editions.length ? [h("h3", {}, "Editions the evidence points to"), editionTable(book)] : null,
    h("h3", {}, "Market value"),
    h("div", { id: "market" }, h("p", { class: "meta" }, "…")),
    h("h3", {}, "Inside the book"),
    h("div", { id: "inside" }, h("p", { class: "meta" }, "…")),
    h("h3", {}, "Related in the shop"),
    h("ul", { class: "cards", id: "related" }, h("li", { class: "meta" }, "…")),
    h("h3", {}, "Copies"),
    copyTable(book.copies, () => openBook(book.id, false)),
    h("h3", {}, "Receive copies"), receive,
    h("h3", {}, "Organize"), tagForm].flat(Infinity).filter(Boolean));
  show("book", { push, param: String(book.id) });
  await Promise.all([loadMarket(book), loadInside(book)]);
  const related = await api(`/books/${book.id}/related?limit=8`).catch(() => null);
  const list = $("#related");
  if (list) list.replaceChildren(...(related && related.items.length
    ? related.items.map((r) => { const card = bookCard(r); card.append(h("div", { class: "meta why" }, r.reasons.join(" · "))); return card; })
    : [h("li", { class: "meta" }, "Nothing close yet.")]));
}

// -- market value (open-market prices, kept by ISBN) ----------------------------------------------
const BASIS = { edition: "its edition", work: "other editions of the work", title: "eBay listings found by its title", similar: "similar books, since no used copy of it or its editions is on offer" };
const RELATION = { confirmed: "its edition", probable: "probable edition", edition: "another ranked edition", work: "same work", title: "title search" };

async function loadMarket(book) {
  const box = $("#market");
  if (!box) return;
  const data = await api(`/books/${book.id}/market`).catch(() => null);
  if (!data) { box.replaceChildren(h("p", { class: "meta" }, "The market prices could not be read.")); return; }
  const check = h("button", { type: "button", class: "ghost small", onclick: async () => {
    check.disabled = true;
    check.textContent = "Asking…";
    const done = await guarded(() => api(`/books/${book.id}/market`, { method: "POST" }));
    if (done) { toast(`Asked ${done.asked}: ${done.found} with a price`); openBook(book.id, false); }
    else { check.disabled = false; check.textContent = "Check prices now"; }
  } }, "Check prices now");
  const v = data.value;
  const card = data.card ? h("p", { class: "meta" }, `On the shop's inventory card: list price ${money(data.card.list_price_cents)}${data.card.received ? `, first received ${data.card.received}` : ""}.`) : null;
  const head = v
    ? h("div", { class: "card wide" }, h("div", {},
        h("p", { class: "value-figure" }, h("b", {}, money(v.total_cents)), " total", " ",
          h("span", { class: `pill ${v.confidence === "high" ? "ok" : v.confidence === "low" ? "warn" : ""}` }, `${v.confidence} confidence`)),
        h("p", {}, `Base price ${money(v.base_cents)} + estimated value ≈ ${money(v.value_cents)}`,
          v.low_cents !== v.high_cents ? ` (${money(v.low_cents)} – ${money(v.high_cents)})` : "", "."),
        h("p", {}, `The estimated value is the retail value of a used copy, from ${BASIS[v.basis]}.`),
        h("p", { class: "meta" }, v.explanation), card, h("div", { class: "row" }, check)))
    : h("div", {}, h("p", { class: "meta" }, "No value yet: the market has not been asked about the catalog (bookstore market collect)."), card, check);
  const rows = data.quotes.map((q) => h("tr", {},
    h("td", {}, q.url ? h("a", { href: q.url, target: "_blank", rel: "noopener noreferrer" }, q.source_name) : q.source_name),
    h("td", {}, q.isbn13 || q.query || ""),
    h("td", {}, RELATION[q.relation] + (q.edition ? ` · ${[q.edition.publisher, q.edition.year, q.edition.format].filter(Boolean).join(", ")}` : "")),
    h("td", { class: "num" }, q.used_cents ? `${money(q.used_cents)}${q.used_offers ? ` ×${q.used_offers}` : ""}` : "—"),
    h("td", { class: "num" }, q.new_cents ? `${money(q.new_cents)}${q.new_offers ? ` ×${q.new_offers}` : ""}` : "—"),
    h("td", { class: "num" }, q.market_cents ? money(q.market_cents) : "—"),
    h("td", {}, (q.fetched_at || "").slice(0, 10))));
  const table = rows.length ? h("div", { class: "table-wrap" }, h("table", { class: "market" },
    h("thead", {}, h("tr", {}, ["Source", "ISBN or search", "Is", "Used", "New", "Market", "Asked"].map((t, i) => h("th", i >= 3 && i <= 5 ? { class: "num" } : {}, t)))),
    h("tbody", {}, rows))) : null;
  const r = data.rarity;
  const signs = r && r.level ? h("div", { class: "card wide rarity-card" }, h("div", {},   // only a book that reads rare or scarce
    h("p", {}, h("b", {}, `Reads ${r.level}`), ` (score ${r.score} of 100)`, r.asking_cents ? ` · a seller asks ${money(r.asking_cents)}` : ""),
    h("ul", { class: "plain signs" }, r.signals.map((s) => h("li", {}, `+${s.points} ${s.text}`))),
    h("p", { class: "meta" }, "Signs from the market, Open Library and the card, not an appraisal: a rare-looking book is one to check by hand before pricing."))) : null;
  box.replaceChildren(...[head, signs, table].filter(Boolean));
}

// -- inside the book (pages scanned with ocrmd) ---------------------------------------------------
async function loadInside(book) {
  const box = $("#inside");
  const data = await api(`/books/${book.id}/text`).catch(() => null);
  if (!box || !data) return;
  const upload = h("form", { class: "row", onsubmit: async (e) => {
    e.preventDefault();
    const file = e.target.elements.export.files[0];
    if (!file) return;
    const form = new FormData();
    form.append("export", file);
    const done = await guarded(() => upload(`/books/${book.id}/text`, form));
    if (done) { toast(`Attached ${done.pages} pages, ${done.chapters} chapters`); openBook(book.id, false); }
  } },
    h("label", { class: "file" }, "ocrmd export (.json or .jsonl)", h("input", { name: "export", type: "file", accept: ".json,.jsonl,application/json" })),
    h("button", { type: "submit", class: "ghost" }, "Attach pages"));
  if (!data.documents.length) {
    box.replaceChildren(h("p", { class: "meta" }, "No pages scanned from inside this book yet. Scan it with ocrmd, then attach its export here (or bookstore text import)."), upload);
    return;
  }
  const parts = [];
  for (const doc of data.documents) {
    const f = doc.facts || {};
    const facts = [
      ["Printed ISBN", (f.isbns || []).map((e) => e.isbn13 + (e.qualifier ? ` (${e.qualifier})` : "")).join(", ")],
      ["Unchecked ISBN", (f.unchecked_isbns || []).map((e) => e.isbn13).join(", ")],
      ["Copyright", (f.copyright_years || []).join(", ")],
      ["Edition", (f.editions || []).join("; ")],
      ["Printing", f.printing], ["LCCN", f.lccn], ["Printed in", f.printed_in],
      ["Pages read", Object.entries(doc.statuses).map(([s, n]) => `${n} ${s}`).join(", ")],
    ].filter(([, v]) => v !== null && v !== undefined && v !== "");
    parts.push(h("div", { class: "card wide" },
      h("div", {},
        h("div", { class: "meta" }, `${doc.pages} pages scanned with ocrmd · ${doc.document}`),
        h("dl", { class: "facts" }, facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))])),
        h("div", { class: "table-wrap" }, h("table", { class: "chapters" },
          h("thead", {}, h("tr", {}, h("th", {}, "Chapter"), h("th", {}, "Pages"), h("th", { class: "num" }, "Words"), h("th", {}, ""))),
          h("tbody", {}, doc.chapters.map((c) => h("tr", {},
            h("td", {}, c.title),
            h("td", {}, c.first_label && c.last_label ? `p. ${c.first_label}–${c.last_label}` : `scans ${c.first_sequence}–${c.last_sequence}`),
            h("td", { class: "num" }, String(c.words)),
            h("td", {}, h("button", { type: "button", class: "ghost small", onclick: () => openReader(book.id, { chapter: c.ordinal, text: doc.text_id }) }, "Read"))))))))));
  }
  const find = h("form", { class: "row", role: "search", onsubmit: async (e) => {
    e.preventDefault();
    const q = e.target.elements.q.value.trim();
    if (q.length < 2) return;
    const found = await guarded(() => api(`/search/inside?${new URLSearchParams({ q, book: book.id, limit: "30" })}`));
    if (found) $("#inside-hits").replaceChildren(...(found.items.length ? found.items.map((x) => insideHit(x, { showBook: false })) : [h("li", { class: "meta" }, "No page has all those words.")]));
  } }, h("label", { class: "grow" }, "Find inside this book", h("input", { name: "q", type: "search" })), h("button", { type: "submit", class: "ghost" }, "Find"));
  box.replaceChildren(...parts, find, h("ul", { class: "cards", id: "inside-hits" }), h("div", { id: "reader" }), upload);
}

async function openReader(bookId, { start = null, chapter = null, text = null } = {}) {
  const params = new URLSearchParams({ limit: "20" });
  if (start !== null) params.set("start", start);
  if (chapter !== null) params.set("chapter", chapter);
  if (text !== null) params.set("text", text);
  const data = await guarded(() => api(`/books/${bookId}/pages?${params}`));
  if (!data) return;
  let reader = $("#reader");
  if (!reader) { await openBook(bookId); reader = $("#reader"); }
  if (!reader) return;
  reader.replaceChildren(h("div", { class: "card wide reader" }, h("div", {},
    data.items.map((p) => h("article", { class: "page" },
      h("div", { class: "meta" }, [pageName(p), p.chapter, p.status, p.unresolved ? `${p.unresolved} unresolved` : null].filter(Boolean).join(" · ")),
      h("p", { class: "pagetext" }, p.text))),
    data.more_from !== null ? h("button", { type: "button", class: "ghost", onclick: () => openReader(bookId, { start: data.more_from, text: data.text_id }) }, "Next pages") : null)));
  reader.scrollIntoView({ block: "start" });
}

function cardPanel(c) {
  const f = c.card;
  const source = f.source_as_written === "ditto" ? `${f.source || ""} (ditto)` : f.source;
  const facts = [["Publisher", f.publisher], ["Source", source], ["List price", f.list_price], ["Discount", f.discount], ["Cost", f.cost],
    ["Binding", f.binding], ["Section", f.section], ["Code", f.code], ["Crossed out", (f.struck_out || []).join("; ")],
    ["Also written", (f.other_text || []).join("; ")]].filter(([, v]) => v);
  const d = c.digitized || {};
  const sure = d.status === "ok" ? h("span", { class: "pill ok" }, `read with ${Math.round((d.confidence || 0) * 100)}% confidence`)
    : d.status === "review" ? h("span", { class: "pill warn" }, "reading needs a check") : null;
  const table = (head, rows) => rows.length ? h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, head.map((t) => h("th", {}, t)))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map((v) => h("td", {}, v === null || v === undefined ? "—" : String(v)))))))) : null;
  return h("div", { class: "card wide card-panel" },
    c.image ? h("a", { href: c.image, target: "_blank", rel: "noopener", title: "Open the card image" },
      h("img", { class: "card-image", src: c.image, alt: `Inventory card for this book (page ${c.page} of the scans)`, loading: "lazy" })) : null,
    h("div", {},
      h("div", { class: "meta" }, `Page ${c.page} of the card scans `, sure),
      h("dl", { class: "facts" }, facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
      table(["Received", "Copies"], (f.received || []).map((r) => [r.date, r.quantity_as_written ?? r.quantity])),
      table(["Stock count", "Sold", "On hand"], (f.inventory || []).map((r) => [r.date, r.sold, r.on_hand])),
      (d.flags || []).length ? h("ul", { class: "plain meta" }, d.flags.map((x) => h("li", {}, "⚠ " + x))) : null,
      (d.notes || []).length ? h("ul", { class: "plain meta" }, d.notes.map((x) => h("li", {}, x))) : null));
}

function editionTable(book) {
  const confirm = (e) => h("button", { type: "button", class: "small", onclick: async () => {
    const done = await guarded(() => api(`/books/${book.id}/editions/${e.edition_id}/confirm`, { method: "POST" }));
    if (done) { toast(`ISBN ${e.isbn13 || "(none)"} is now this book's edition`); openBook(book.id, false); }
  } }, "This is the edition");
  return h("div", { class: "table-wrap" }, h("table", { class: "editions" },
    h("thead", {}, h("tr", {}, ["", "ISBN", "Publisher", "Year", "Format", "Series", "Why", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, book.editions.map((e) => h("tr", {},
      h("td", {}, h("span", { class: `pill ${e.confirmed ? "ok" : e.probable ? "ok" : e.score >= 0.5 ? "warn" : ""}` },
        e.confirmed ? "confirmed" : e.probable ? "probable" : "possible"), h("div", { class: "meta" }, e.score.toFixed(2))),
      h("td", {}, e.isbn13 || "—", e.isbn10 ? h("div", { class: "meta" }, e.isbn10) : null),
      h("td", {}, e.publisher || "—"), h("td", {}, e.published_year || "—"), h("td", {}, e.physical_format || "—"),
      h("td", {}, e.series || "—"),
      h("td", {}, h("ul", { class: "evidence" }, e.evidence.map((x) => h("li", {}, x)))),
      h("td", {}, e.confirmed ? null : confirm(e)))))));
}

// -- browse: the whole catalog, filtered, sorted, grouped -----------------------------------------
// The state lives in the address (#browse/sort=year&group=decade&tag=brit), so Back, reload and a
// shared link all land on the same list. The list is the search API's; the filters, its facets.
const BROWSE_DEFAULTS = { q: "", sort: "title", order: "", group: "", view: "grid" };
const BROWSE_FILTERS = ["tag", "author", "subject", "publisher", "collection", "binding", "year_from", "year_to",
  "value_from", "value_to", "in_stock", "cover", "priced", "rarity"];
const DESCENDING_SORTS = new Set(["value", "added", "relevance", "rarity"]);   // as the API: largest or newest first
const BROWSE_PAGE = "100";
const browse = { state: { ...BROWSE_DEFAULTS }, key: null, seq: 0, cursor: null, pending: null, items: [], groups: null,
  total: 0, books: 0, fuzzy: false, scroll: 0, rendered: null, containers: new Map(), heads: new Map(), table: null };
const gkey = (value) => (value === null || value === undefined ? "\u0000none" : String(value));
const order = (st) => st.order || (DESCENDING_SORTS.has(st.sort) ? "desc" : "asc");

function browseState(param) {
  const state = { ...BROWSE_DEFAULTS };
  for (const [k, v] of new URLSearchParams(param || "")) if (k in BROWSE_DEFAULTS || BROWSE_FILTERS.includes(k)) state[k] = v;
  return state;
}
function browseParams(st, { list = true, ...extra } = {}) {   // what the API is asked; the view is the page's own
  const p = new URLSearchParams();
  for (const k of ["q", ...(list ? ["sort", "order", "group"] : []), ...BROWSE_FILTERS]) if (st[k]) p.set(k, st[k]);
  for (const [k, v] of Object.entries(extra)) p.set(k, v);
  return p;
}
function browseAddress(st) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(st)) if (v && v !== BROWSE_DEFAULTS[k]) p.set(k, v);
  const param = p.toString();
  return `#browse${param ? "/" + param : ""}`;
}

async function loadBrowse(param) {
  if (param) browse.state = browseState(param);
  history.replaceState({ view: "browse" }, "", browseAddress(browse.state));
  syncBrowseControls();
  if (browseParams(browse.state).toString() === browse.key) {   // the same list: keep it, and the reader's place in it
    if (browse.rendered !== browse.state.view) renderBrowseList();
    requestAnimationFrame(() => window.scrollTo(0, browse.scroll));
    return;
  }
  await refreshBrowse();
}

function changeBrowse(changes, { refetch = true } = {}) {
  Object.assign(browse.state, changes);
  history.replaceState({ view: "browse" }, "", browseAddress(browse.state));
  syncBrowseControls();
  if (!refetch) { renderBrowseList(); return; }
  if (window.scrollY > $("#view-browse").offsetTop) window.scrollTo(0, 0);
  refreshBrowse();
}

function syncBrowseControls() {
  const st = browse.state;
  if (document.activeElement !== $("#bq")) $("#bq").value = st.q;
  $("#bsort").value = st.sort;
  $("#bgroup").value = st.group;
  const dir = order(st);
  $("#border").textContent = dir === "desc" ? "↓" : "↑";
  $("#border").disabled = st.sort === "relevance";
  $("#border").setAttribute("aria-label", `Sort direction: ${dir === "desc" ? "descending" : "ascending"}`);
  for (const b of document.querySelectorAll("[data-bview]")) b.setAttribute("aria-pressed", String(b.dataset.bview === st.view));
}

async function refreshBrowse() {
  const seq = ++browse.seq;   // a later change supersedes a request still on its way
  const st = browse.state;
  browse.key = browseParams(st).toString();
  $("#bmeta").textContent = "Loading…";
  const [list, facets] = await Promise.all([
    guarded(() => api(`/search?${browseParams(st, { limit: BROWSE_PAGE })}`)),
    api(`/browse?${browseParams(st, { list: false, limit: "60" })}`).catch(() => null),
  ]);
  if (seq !== browse.seq) return;
  if (!list) { browse.key = null; $("#bmeta").textContent = ""; return; }
  Object.assign(browse, { items: list.items, cursor: list.next_cursor, groups: list.groups, total: list.total, books: list.books,
    fuzzy: list.fuzzy, pending: null });
  renderBrowseList();
  renderJump();
  renderActiveFilters();
  if (facets) renderFacets(facets);
}

function moreBrowse() {   // the next page; callers share one request in flight
  if (!browse.cursor) return Promise.resolve();
  if (!browse.pending) {
    const seq = browse.seq;
    browse.pending = api(`/search?${browseParams(browse.state, { limit: BROWSE_PAGE, cursor: browse.cursor })}`)
      .then((list) => {
        if (seq !== browse.seq) return;
        browse.cursor = list.next_cursor;
        browse.items.push(...list.items);
        appendBrowse(list.items);
        renderBrowseMeta();
      })
      .catch((error) => { toast(error.message, true); browse.cursor = null; })
      .finally(() => { browse.pending = null; });
  }
  return browse.pending;
}

function renderBrowseMeta() {
  const n = (x) => x.toLocaleString("en-US");
  const st = browse.state;
  const listings = browse.total !== browse.books
    ? ` (${n(browse.total)} listings: a book appears under each of its ${st.group === "author" ? "authors" : "sections"})` : "";
  const groups = browse.groups && browse.groups.length > 1 ? ` in ${n(browse.groups.length)} groups` : "";
  $("#bmeta").textContent = browse.fuzzy ? `${n(browse.books)} closest spellings (nothing matched exactly)`
    : `${n(browse.books)} book${browse.books === 1 ? "" : "s"}${groups}${listings}` + (browse.cursor ? ` · showing ${n(browse.items.length)}` : "");
  $("#bmore").hidden = !browse.cursor;
}

const LIST_COLUMNS = [["title", "Title"], ["author", "Author"], ["year", "Year", "num"], ["publisher", "Publisher"],
  [null, "Binding"], [null, "Sections"], ["value", "Value", "num"], [null, "Total", "num"], [null, "Stock", "num"]];
function listHead([sort, label, cls]) {
  if (!sort) return h("th", { class: cls, scope: "col" }, label);
  const active = browse.state.sort === sort;
  const dir = order(browse.state);
  return h("th", { class: cls, scope: "col", "aria-sort": active ? (dir === "desc" ? "descending" : "ascending") : null },
    h("button", { type: "button", class: "sort", onclick: () => changeBrowse({ sort, order: active ? (dir === "desc" ? "asc" : "desc") : "" }) },
      label, active ? (dir === "desc" ? " ↓" : " ↑") : ""));
}

function renderBrowseList() {
  const box = $("#blist");
  browse.rendered = browse.state.view;
  browse.containers = new Map();
  browse.heads = new Map();
  browse.table = null;
  box.replaceChildren();
  if (!browse.items.length) box.append(h("p", { class: "meta" }, "No books match these filters. ", wink(MEMORY_HOLE)));
  else if (browse.state.view === "list") {
    browse.table = h("table", { class: "blist" }, h("thead", {}, h("tr", {}, LIST_COLUMNS.map(listHead))));
    box.append(h("div", { class: "table-wrap" }, browse.table));
  }
  appendBrowse(browse.items);
  renderBrowseMeta();
}

// Items arrive in group order, so each group's container is made once, when its first item comes.
function container(item) {
  const grouped = Boolean(browse.state.group) && !browse.fuzzy;
  const key = grouped ? gkey(item.group) : "";
  let el = browse.containers.get(key);
  if (el) return el;
  const known = grouped && (browse.groups || []).find((g) => gkey(g.value) === key);
  const count = known ? h("span", { class: "count" }, known.books.toLocaleString("en-US")) : null;
  if (browse.state.view === "list") {
    el = h("tbody", {});
    if (grouped) {
      const head = h("th", { colspan: String(LIST_COLUMNS.length), scope: "colgroup" }, item.group_label, count);
      el.append(h("tr", { class: "group-row" }, head));
      browse.heads.set(key, head);
    }
    browse.table.append(el);
  } else {
    el = h("ul", { class: "tiles" });
    if (grouped) {
      const head = h("h3", { class: "group-head" }, item.group_label, count);
      browse.heads.set(key, head);
      $("#blist").append(h("section", { class: "bgroup" }, head, el));
    } else $("#blist").append(el);
  }
  browse.containers.set(key, el);
  return el;
}

function appendBrowse(items) {
  for (const item of items) container(item).append(browse.state.view === "list" ? bookRow(item) : tile(item));
}

const openLink = (item, ...children) => h("a", { href: `#book/${item.id}`, onclick: (e) => { e.preventDefault(); openBook(item.id); } }, ...children);

function tile(item) {
  return h("li", { class: "tile" },
    openLink(item,
      item.cover_url ? h("img", { class: "tile-cover", src: item.cover_url, alt: "", loading: "lazy" })
        : h("span", { class: "tile-cover blank", "aria-hidden": "true" }, item.title),
      h("span", { class: "tile-title" }, item.title)),
    h("span", { class: "meta tile-meta" }, [item.authors[0], item.published_year].filter(Boolean).join(" · ")),
    h("span", {}, valuePill(item), rarityPill(item.rarity, item.rarity_score),
      item.in_stock ? h("span", { class: "pill ok" }, `${item.in_stock} in stock`) : null));
}

function bookRow(item) {
  return h("tr", {},
    h("td", {}, openLink(item, item.title)),
    h("td", {}, item.authors.join(", ")),
    h("td", { class: "num" }, item.published_year ?? ""),
    h("td", {}, item.publisher || ""),
    h("td", {}, item.binding || ""),
    h("td", {}, item.tags.join(", ")),
    h("td", { class: "num" }, marketValue(item), " ", rarityPill(item.rarity, item.rarity_score)),
    h("td", { class: "num" }, totalPrice(item)),
    h("td", { class: "num" }, item.in_stock || ""));
}

function renderJump() {
  const box = $("#bjump");
  const groups = (browse.state.group && browse.groups) || [];
  box.hidden = groups.length < 2;
  if (box.hidden) { box.replaceChildren(); return; }
  if (groups.length <= 40) {
    box.replaceChildren(...groups.map((g) => h("button", { type: "button", class: "chip", onclick: () => jumpTo(g.value) },
      g.label, h("span", { class: "count" }, g.books.toLocaleString("en-US")))));
  } else {
    box.replaceChildren(h("label", {}, `Jump to one of ${groups.length.toLocaleString("en-US")} groups`,
      h("select", { onchange: (e) => { if (e.target.value !== "") jumpTo(groups[Number(e.target.value)].value); } },
        h("option", { value: "" }, "…"), groups.map((g, i) => h("option", { value: String(i) }, `${g.label} (${g.books})`)))));
  }
}

async function jumpTo(value) {   // load pages until the group is on the page, then go to it
  const key = gkey(value);
  const seq = browse.seq;
  while (!browse.heads.has(key) && browse.cursor && seq === browse.seq) await moreBrowse();
  const head = browse.heads.get(key);
  if (head) head.scrollIntoView({ block: "start" });
}

// -- the filters: facets counted among the books the other filters leave
const FILTER_NAMES = { tag: "Section", author: "Author", subject: "Subject", publisher: "Publisher", collection: "Collection", binding: "Binding" };
function activeFilters(st) {
  const out = Object.entries(FILTER_NAMES).filter(([k]) => st[k]).map(([k, name]) => ({ label: `${name}: ${st[k]}`, clear: { [k]: "" } }));
  if (st.year_from || st.year_to) {
    const from = Number(st.year_from), to = Number(st.year_to);
    const decade = st.year_from && st.year_to && from % 10 === 0 && to === from + 9;
    out.push({ label: decade ? `${from}s` : `Published ${st.year_from || "…"}–${st.year_to || "…"}`, clear: { year_from: "", year_to: "" } });
  }
  if (st.value_from || st.value_to) {
    const from = st.value_from ? money(Number(st.value_from)) : null, to = st.value_to ? money(Number(st.value_to)) : null;
    out.push({ label: `Value ${from && to ? `${from}–${to}` : from ? `${from} and up` : `up to ${to}`}`, clear: { value_from: "", value_to: "" } });
  }
  if (st.in_stock) out.push({ label: "In stock", clear: { in_stock: "" } });
  if (st.cover) out.push({ label: st.cover === "true" ? "With a cover" : "Without a cover", clear: { cover: "" } });
  if (st.priced) out.push({ label: st.priced === "true" ? "Priced by the market" : "Not priced by the market", clear: { priced: "" } });
  if (st.rarity) out.push({ label: st.rarity === "rare" ? "Reads rare" : "Reads rare or scarce", clear: { rarity: "" } });
  return out;
}

function renderActiveFilters() {
  const active = activeFilters(browse.state);
  const clearAll = Object.fromEntries(BROWSE_FILTERS.map((k) => [k, ""]));
  $("#bactive").replaceChildren(...active.map((f) => h("button", { type: "button", class: "chip on", "aria-label": `Remove filter ${f.label}`,
    onclick: () => changeBrowse(f.clear) }, f.label, h("span", { class: "x", "aria-hidden": "true" }, "×"))),
  ...(active.length > 1 ? [h("button", { type: "button", class: "ghost small", onclick: () => changeBrowse(clearAll) }, "Clear all")] : []));
}

function renderFacets(f) {
  const st = browse.state;
  const pick = (changes, active) => () => changeBrowse(active ? Object.fromEntries(Object.keys(changes).map((k) => [k, ""])) : changes);
  const one = (name, entries, label = (v) => v) => entries.map((e) => {
    const value = String(e.value), active = st[name] === value;
    return { label: label(e.value), count: e.books, active, apply: pick({ [name]: value }, active) };
  });
  const flag = (label, count, name, value) => (count || st[name] === value   // a choice that would empty the list is no choice
    ? { label, count, active: st[name] === value, apply: pick({ [name]: value }, st[name] === value) } : null);
  const show = f.show;
  const blocks = [
    ["Show", [
      flag("In stock", show.in_stock, "in_stock", "true"),
      flag("With a cover", show.with_cover, "cover", "true"), flag("Without a cover", show.without_cover, "cover", "false"),
      flag("Priced by the market", show.priced, "priced", "true"), flag("Not priced by the market", show.unpriced, "priced", "false"),
      flag("Reads rare", show.rare, "rarity", "rare"), flag("Reads rare or scarce", show.scarce, "rarity", "scarce"),
    ].filter(Boolean)],
    ["Shelf section", one("tag", f.sections)],
    ["Binding", one("binding", f.bindings, (v) => (v === "unknown" ? "Unknown" : v))],
    ["Market value", f.values.map((v) => {
      const changes = { value_from: String(v.value_from), value_to: v.value_to === null ? "" : String(v.value_to) };
      const active = st.value_from === changes.value_from && (st.value_to || "") === changes.value_to;
      return { label: v.label, count: v.books, active, apply: pick(changes, active) };
    })],
    ["First published", f.decades.map((d) => {
      const changes = { year_from: String(d.value), year_to: String(d.value + 9) };
      const active = st.year_from === changes.year_from && st.year_to === changes.year_to;
      return { label: `${d.value}s`, count: d.books, active, apply: pick(changes, active) };
    }).reverse()],
    ["Subject", one("subject", f.subjects)],
    ["Author", one("author", f.authors)],
    ["Publisher", one("publisher", f.publishers)],
    ["Collection", one("collection", f.collections.filter((c) => c.books))],
  ];
  $("#bfacets").replaceChildren(...blocks.filter(([, entries]) => entries.length).map(([title, entries]) => facetBlock(title, entries)));
}

function facetBlock(title, entries) {
  const MAX = 8;
  const list = h("ul", { class: `fvals${entries.length > MAX ? " clip" : ""}` }, entries.map((e) =>
    h("li", {}, h("button", { type: "button", class: "fv", "aria-pressed": String(e.active), onclick: e.apply, title: String(e.label) },
      h("span", { class: "fl" }, e.label), h("span", { class: "count" }, Number(e.count).toLocaleString("en-US"))))));
  const more = entries.length > MAX ? h("button", { type: "button", class: "ghost small fmore", onclick: (ev) => {
    const clipped = list.classList.toggle("clip");
    ev.target.textContent = clipped ? `Show all ${entries.length}` : "Show fewer";
  } }, `Show all ${entries.length}`) : null;
  return h("section", { class: "facet" }, h("h3", {}, title), list, more);
}

// -- the controls
let browseTyping;
$("#bq").addEventListener("input", () => {
  clearTimeout(browseTyping);
  browseTyping = setTimeout(() => changeBrowse({ q: $("#bq").value.trim() }), 300);
});
$("#browse-form").addEventListener("submit", (e) => { e.preventDefault(); clearTimeout(browseTyping); changeBrowse({ q: $("#bq").value.trim() }); });
$("#bsort").addEventListener("change", () => changeBrowse({ sort: $("#bsort").value, order: "" }));
$("#border").addEventListener("click", () => changeBrowse({ order: order(browse.state) === "desc" ? "asc" : "desc" }));
$("#bgroup").addEventListener("change", () => changeBrowse({ group: $("#bgroup").value }));
for (const b of document.querySelectorAll("[data-bview]")) b.addEventListener("click", () => changeBrowse({ view: b.dataset.bview }, { refetch: false }));
$("#bmore").addEventListener("click", () => moreBrowse());
new IntersectionObserver((entries) => {
  if (entries.some((e) => e.isIntersecting) && !$("#view-browse").hidden) moreBrowse();
}, { rootMargin: "900px 0px" }).observe($("#bsentinel"));
if (window.matchMedia("(max-width: 50rem)").matches) $("#bfilters").open = false;

function copyTable(copies, refresh) {
  if (!copies.length) return h("p", { class: "meta" }, "No copies yet. ", wink("This one is still in the memory hole."));
  const act = (label, fn) => h("button", { type: "button", class: "ghost small", onclick: async () => { if (await guarded(fn)) refresh(); } }, label);
  return h("div", { class: "table-wrap" }, h("table", { class: "copies" },
    h("thead", {}, h("tr", {}, ["SKU", "Condition", "Price", "Shelf", "Status", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, copies.map((c) => h("tr", {},
      h("td", {}, c.sku), h("td", {}, c.condition), h("td", { class: "num" }, money(c.price_cents)), h("td", {}, c.location || "—"), h("td", {}, c.status),
      h("td", {},
        c.status === "in_stock" || c.status === "reserved" ? act("Sell", () => {
          const price = prompt(`Sale price for ${c.sku}`, c.price_cents !== null ? (c.price_cents / 100).toFixed(2) : "");
          return price === null ? Promise.resolve(undefined) : api(`/copies/${c.sku}/sell`, { json: { price: price || null } });
        }) : null,
        c.status === "in_stock" || c.status === "reserved" ? act("Move", () => {
          const loc = prompt(`Shelf for ${c.sku}`, c.location || "");
          return loc === null ? Promise.resolve(undefined) : api(`/copies/${c.sku}`, { method: "PATCH", json: { location: loc } });
        }) : null,
        c.status === "sold" ? act("Return", () => api(`/copies/${c.sku}/return`, { method: "POST" })) : null))))));
}

// -- scan ----------------------------------------------------------------------------------------
function scanEntry(scan) {
  const what = scan.parsed.isbn || scan.parsed.title || "";
  const pill = { accepted: "ok", review: "warn", rejected: "bad" }[scan.status] || "";
  return h("li", {}, h("span", { class: `pill ${pill}` }, scan.status), " ", what, " ",
    scan.book_id ? h("a", { href: `#book/${scan.book_id}`, onclick: (e) => { e.preventDefault(); openBook(scan.book_id); } }, "open book") : null,
    scan.status === "review" ? h("a", { href: "#review", onclick: (e) => { e.preventDefault(); show("review"); } }, " review it") : null,
    scan.note && scan.status !== "accepted" ? h("div", { class: "meta" }, scan.note) : null);
}

$("#scan-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const code = $("#code").value.trim();
  if (!code) return;
  const body = { code, receive: Number($("#receive").value || 0), price: $("#price").value || null, condition: $("#condition").value, location: $("#location").value || null };
  const scan = await guarded(() => api("/scans", { json: body }));
  if (scan) { $("#scan-log").prepend(scanEntry(scan)); refreshReviewCount(); }
  $("#code").value = "";
  $("#code").focus();
});

$("#photo").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  const form = new FormData();
  form.append("image", file);
  form.append("receive", $("#receive").value || "0");
  if ($("#price").value) form.append("price", $("#price").value);
  form.append("condition", $("#condition").value);
  if ($("#location").value) form.append("location", $("#location").value);
  const data = await guarded(() => upload("/scans/image", form));
  event.target.value = "";
  if (!data) return;
  if (!data.isbns.length) toast("No ISBN barcode found in that photo.", true);
  for (const scan of data.items) $("#scan-log").prepend(scanEntry(scan));
  refreshReviewCount();
});

// -- review --------------------------------------------------------------------------------------
async function loadReview() {
  const data = await guarded(() => api("/scans?status=review&limit=50"));
  if (!data) return;
  const list = $("#review-list");
  list.replaceChildren();
  if (!data.items.length) list.append(h("li", { class: "meta" }, "Nothing to review. ", wink("Every record has been rectified.")));
  for (const scan of data.items) list.append(reviewCard(scan));
  refreshReviewCount();
}

function reviewCard(scan) {
  const p = scan.parsed;
  const done = async (fn) => { if (await guarded(fn)) loadReview(); };
  const seen = [p.isbn, p.title, (p.authors || []).join(", ")].filter(Boolean).join(" / ");
  return h("li", { class: "card wide" },
    h("h4", {}, `Scan ${scan.id} · ${scan.source}`),
    h("div", {}, h("b", {}, "Scanned: "), seen || "(nothing legible)"),
    scan.raw && scan.raw.text ? h("div", { class: "meta record" }, "Card: " + scan.raw.text.split("\n").filter(Boolean).join(" / ")) : null,
    scan.source === "card" && scan.raw && scan.raw.card ? h("div", { class: "meta record" }, "Card: " + [scan.raw.card.publisher, scan.raw.card.list_price,
      scan.raw.card.binding, scan.raw.card.section, (scan.raw.card.received || []).map((r) => r.date).join(", ")].filter(Boolean).join(" · ")) : null,
    scan.source === "card" && scan.raw && scan.raw.image ? h("a", { href: `${API}/scans/${scan.id}/image`, target: "_blank", rel: "noopener" },
      h("img", { class: "card-image review", src: `${API}/scans/${scan.id}/image`, alt: `Inventory card, page ${scan.raw.page}`, loading: "lazy" })) : null,
    scan.note ? h("div", { class: "meta" }, scan.note) : null,
    h("ul", { class: "cands" }, (scan.candidates || []).map((c, i) => h("li", {},
      h("span", {}, h("span", { class: `pill ${c.score >= 0.8 ? "ok" : c.score >= 0.5 ? "warn" : "bad"}` }, c.score.toFixed(2)), " ",
        h("b", {}, c.title), " — ", (c.authors || []).join(", "), c.year ? ` (${c.year})` : ""),
      h("button", { type: "button", class: "small", onclick: () => done(() => api(`/scans/${scan.id}/accept`, { json: { candidate: i } })) }, "This one")))),
    h("div", { class: "row" },
      p.title ? h("button", { type: "button", class: "ghost small", onclick: () => done(() => api(`/scans/${scan.id}/accept`, { json: {} })) }, "Catalog as scanned") : null,
      h("button", { type: "button", class: "ghost small", onclick: () => done(() => api(`/scans/${scan.id}/retry`, { method: "POST" })) }, "Match again"),
      h("button", { type: "button", class: "ghost small", onclick: () => done(() => api(`/scans/${scan.id}/reject`, { json: {} })) }, "Set aside")));
}

async function refreshReviewCount() {
  const summary = await api("/analytics/summary").catch(() => null);
  if (!summary) return;
  const badge = $("#review-count");
  badge.textContent = String(summary.scans.review);
  badge.hidden = !summary.scans.review;
}

// -- stock ---------------------------------------------------------------------------------------
async function loadStock() {
  const params = new URLSearchParams({ limit: "200" });
  if ($("#stock-status").value) params.set("status", $("#stock-status").value);
  if ($("#stock-location").value) params.set("location", $("#stock-location").value);
  const [copies, shelves] = await Promise.all([guarded(() => api(`/copies?${params}`)), guarded(() => api("/locations"))]);
  if (copies) {
    const table = copyTable(copies.items.map((c) => ({ ...c })), loadStock);
    const rows = table.querySelector ? table.querySelector("tbody") : null;
    $("#stock-table tbody").replaceChildren(...(rows ? rows.children : []));
    for (const row of $("#stock-table tbody").children) {
      const sku = row.children[0].textContent;
      const copy = copies.items.find((c) => c.sku === sku);
      row.children[0].after(h("td", {}, h("a", { href: `#book/${copy.book_id}`, onclick: (e) => { e.preventDefault(); openBook(copy.book_id); } }, copy.title)));
    }
  }
  if (shelves) {
    $("#shelves").replaceChildren(...shelves.items.map((l) => h("li", { style: { paddingLeft: `${l.depth * 1.2}rem` } }, `${l.name} (${l.in_stock})`)));
    $("#location-list").replaceChildren(...shelves.items.map((l) => h("option", { value: l.path })));
  }
}
$("#stock-form").addEventListener("submit", (event) => { event.preventDefault(); loadStock(); });

// -- insights ------------------------------------------------------------------------------------
function bars(container, rows, label, value, format = String) {
  const max = Math.max(1, ...rows.map(value));
  container.replaceChildren(...(rows.length ? rows.map((r) => h("div", { class: "bar" }, h("span", {}, label(r)),
    h("i", { style: { width: `${(100 * value(r)) / max}%` } }), h("span", {}, format(value(r))))) : [h("p", { class: "meta" }, "No data yet.")]));
}

async function loadInsights() {
  const [summary, aging, sales, worth] = await Promise.all([api("/analytics/summary"), api("/analytics/aging"), api("/analytics/sales?period=month&limit=12"),
    api("/market?limit=15")].map((p) => guarded(() => p)));
  if (summary) {
    const k = (n, t) => h("div", { class: "kpi" }, h("b", {}, typeof n === "number" ? n.toLocaleString("en-US") : n), h("span", {}, t));
    $("#kpis").replaceChildren(
      k(summary.books, "books catalogued"), k(summary.copies.in_stock, "copies in stock"), k(money(summary.stock_value.retail_cents), "stock at retail"),
      k(summary.sales.units, "copies sold"), k(money(summary.sales.revenue_cents), "revenue"), k(summary.scans.review, "scans to review"),
      k(money(summary.market.total_cents), `total, one copy of each book: estimated value + ${money(summary.market.base_cents)} base price each`),
      k(money(summary.market.value_cents), "estimated value, one copy of each book"), k(summary.market.priced_by_market, "books priced by the market"));
    $("#quality").replaceChildren(...Object.entries(summary.quality).map(([key, n]) => h("li", {}, h("span", { class: `pill ${n ? "warn" : "ok"}` }, n), " ", key.replaceAll("_", " "))));
  }
  if (worth) $("#rarest").replaceChildren(...(worth.rare.length
    ? worth.rare.map((b) => h("li", {}, h("a", { href: `#book/${b.book_id}`, onclick: (e) => { e.preventDefault(); openBook(b.book_id); } }, b.title),
        " ", rarityPill(b.level, b.score), h("span", { class: "meta" }, ` ${b.signals.map((s) => s.text).join("; ")}`)))
    : [h("li", { class: "meta" }, "Nothing reads rare yet (bookstore market value).")]));
  if (worth) $("#valuable").replaceChildren(...(worth.top.length
    ? worth.top.map((b) => h("li", {}, h("a", { href: `#book/${b.book_id}`, onclick: (e) => { e.preventDefault(); openBook(b.book_id); } }, b.title),
        ` — ${money(b.total_cents)} `, h("span", { class: "meta" }, `(≈ ${money(b.value_cents)} + ${money(b.base_cents)} base; ${b.basis}, ${b.confidence})`)))
    : [h("li", { class: "meta" }, "Nothing priced by the market yet (bookstore market collect).")]));
  if (aging) bars($("#aging"), aging.items, (r) => r.bucket, (r) => r.copies);
  if (sales) bars($("#sales"), sales.items, (r) => r.period, (r) => r.revenue_cents, money);
  loadBreakdown();
}

async function loadBreakdown() {
  const data = await guarded(() => api(`/analytics/breakdown?by=${encodeURIComponent($("#by").value)}&limit=25`));
  if (!data) return;
  $("#by-table tbody").replaceChildren(...data.items.map((r) => h("tr", {}, h("td", {}, r.key), h("td", { class: "num" }, r.titles),
    h("td", { class: "num" }, r.in_stock), h("td", { class: "num" }, money(r.retail_cents)), h("td", { class: "num" }, r.sold),
    h("td", { class: "num" }, money(r.value_cents)), h("td", { class: "num" }, money(r.total_cents)))));
}
$("#by").addEventListener("change", loadBreakdown);

// -- start ---------------------------------------------------------------------------------------
route(false);
runSearch();
refreshReviewCount();

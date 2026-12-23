// Comfort only: every page and every form also works without this file. No framework, no build step.
"use strict";
(() => {
const $ = (s, root = document) => root.querySelector(s), $$ = (s, root = document) => [...root.querySelectorAll(s)];
const make = (tag, props = {}, ...children) => { const e = Object.assign(document.createElement(tag), props); e.append(...children); return e; };
const store = { get(k) { try { return localStorage.getItem(k); } catch { return null; } }, set(k, v) { try { localStorage.setItem(k, v); } catch { /* blocked */ } } };
let ids = 0;

async function getJson(url, signal) {
  const r = await fetch(url, { signal, headers: { Accept: "application/json" } });
  if (r.status === 401) return { items: [], error: "You are logged out. Load the page again." };
  if (!r.ok) throw new Error(r.status);
  return r.json();
}

// ---- Combobox (ARIA pattern: editable combobox with a list) ----

class Combo {
  constructor(input) {
    this.input = input; this.kind = input.dataset.suggest; this.items = []; this.at = -1;
    this.list = make("ul", { className: "options", id: "options-" + ++ids, hidden: true });
    this.list.setAttribute("role", "listbox"); this.list.setAttribute("aria-label", "Suggestions");
    const label = input.closest("label"); if (label) input.setAttribute("aria-label", label.firstChild.textContent.trim());   // without the text of the list
    const box = make("span", { className: "combo" });
    input.replaceWith(box); box.append(input, this.list);
    for (const [k, v] of Object.entries({ role: "combobox", "aria-expanded": "false", "aria-autocomplete": "list", "aria-controls": this.list.id })) input.setAttribute(k, v);
    input.addEventListener("input", () => { this.follow(); this.later(); });
    input.addEventListener("click", () => { if (this.list.hidden) this.load(); });
    input.addEventListener("focus", () => { if (this.kind !== "search" && !input.value) this.later(); });
    input.addEventListener("blur", () => this.close());
    input.addEventListener("keydown", e => this.key(e));
    this.list.addEventListener("mousedown", e => { e.preventDefault(); const o = e.target.closest("[role=option]"); if (o) this.choose(+o.dataset.i); });
  }
  sibling(name) { return this.input.form.elements[name]; }
  parents() { return (this.input.dataset.with || "").split(",").filter(Boolean); }
  follow() {   // another database: the table, column or partition below it is no longer right
    if (this.input.dataset.multi !== undefined) return;
    for (const c of $$("[data-with]", this.input.form)) if (c.dataset.with.split(",").includes(this.input.name) && c.value && c !== this.input) c.value = "";
  }
  typed() { return this.input.dataset.multi !== undefined ? this.input.value.split(",").pop().trim() : this.input.value.trim(); }
  later() { clearTimeout(this.timer); this.timer = setTimeout(() => this.load(), 180); }
  async load() {
    clearTimeout(this.timer);
    if (this.kind === "search" && !this.typed()) return this.close();
    this.request?.abort(); this.request = new AbortController();
    const q = new URLSearchParams({ kind: this.kind, q: this.typed() });
    for (const p of this.parents()) q.set(p, this.sibling(p)?.value || "");
    let r;
    try { r = await getJson(this.kind === "search" ? "/search?" + new URLSearchParams({ json: 1, q: this.typed() }) : "/suggest?" + q, this.request.signal); }
    catch (e) { if (e.name === "AbortError") return; r = { items: [], error: "No suggestions: the console did not answer." }; }
    if (document.activeElement !== this.input) return;
    this.items = r.items; this.show(r.error);
  }
  show(error) {
    this.at = -1; this.list.replaceChildren(); let group = "";
    this.items.forEach((x, i) => {
      if (x.group && x.group !== group) { group = x.group; const g = make("li", { className: "group", textContent: group }); g.setAttribute("role", "presentation"); this.list.append(g); }
      const o = make("li", { id: this.list.id + "-" + i }, make("span", { textContent: x.value ?? x.text }));
      if (x.note) o.append(make("small", { textContent: x.note }));
      o.setAttribute("role", "option"); o.setAttribute("aria-selected", "false"); o.dataset.i = i; this.list.append(o);
    });
    if (!this.items.length) { const o = make("li", { className: "group", textContent: error || "No match. You can still type the name." }); o.setAttribute("role", "presentation"); this.list.append(o); }
    this.list.hidden = false; this.input.setAttribute("aria-expanded", "true");
  }
  close() { clearTimeout(this.timer); this.request?.abort(); this.list.hidden = true; this.at = -1; this.input.setAttribute("aria-expanded", "false"); this.input.removeAttribute("aria-activedescendant"); }
  move(to) {
    const all = $$("[role=option]", this.list); if (!all.length) return;
    this.at = (to + all.length) % all.length;
    all.forEach((o, i) => o.setAttribute("aria-selected", String(i === this.at)));
    all[this.at].scrollIntoView({ block: "nearest" }); this.input.setAttribute("aria-activedescendant", all[this.at].id);
  }
  choose(i) {
    const x = this.items[i]; if (!x) return;
    if (x.url) { location.href = x.url; return this.close(); }
    if (this.input.dataset.multi !== undefined) this.input.value = [...this.input.value.split(",").slice(0, -1).map(s => s.trim()), x.value].join(", ") + ", ";
    else {
      const changed = this.input.value !== x.value; this.input.value = x.value; if (changed) this.follow();
      const db = x.database && this.parents().includes("database") && this.sibling("database"); if (db && !db.value) db.value = x.database;
    }
    this.close(); this.input.dispatchEvent(new Event("change", { bubbles: true }));
  }
  key(e) {
    const open = !this.list.hidden;
    if (e.key === "ArrowDown") { e.preventDefault(); open ? this.move(this.at + 1) : this.load(); }
    else if (e.key === "ArrowUp" && open) { e.preventDefault(); this.move(this.at < 0 ? -1 : this.at - 1); }
    else if (e.key === "Enter" && open && this.at >= 0) { e.preventDefault(); this.choose(this.at); }
    else if (e.key === "Escape" && open) { e.preventDefault(); this.close(); }
    else if (e.key === "Tab" && open && this.at >= 0) this.choose(this.at);
  }
}

// ---- Tables: sort, filter, copy ----

const views = {};   // what the person chose per table, kept while the page refreshes itself

function tools(table) {
  const body = table.tBodies[0], rows = [...body.rows], key = table.closest("section")?.id || "t", view = views[key] ??= { sort: -1, down: false, text: "" };
  const value = (r, i) => { const c = r.cells[i]; return c.dataset.v !== undefined ? +c.dataset.v : c.textContent.trim(); };
  const heads = [...table.tHead.rows[0].cells];
  const draw = () => {
    const words = view.text.toLowerCase().split(/\s+/).filter(Boolean); let list = rows;
    if (view.sort >= 0) list = [...rows].sort((a, b) => { const x = value(a, view.sort), y = value(b, view.sort);
      if (x === "" || y === "") return x === y ? 0 : x === "" ? 1 : -1;      // empty cells stay at the end
      return (typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), "en", { numeric: true })) * (view.down ? -1 : 1); });
    let n = 0; for (const r of list) { const t = r.textContent.toLowerCase(); r.hidden = !words.every(w => t.includes(w)); n += !r.hidden; }
    body.append(...list);
    heads.forEach((h, i) => { if (i === view.sort) h.setAttribute("aria-sort", view.down ? "descending" : "ascending"); else h.removeAttribute("aria-sort"); });
    if (info) info.textContent = words.length ? `${n} of ${rows.length} rows` : "";
  };
  if (rows.length > 1) heads.forEach((h, i) => {
    if (h.dataset.fixed !== undefined) return;
    const b = make("button", { type: "button", className: "sort", textContent: h.textContent }); h.replaceChildren(b);
    b.addEventListener("click", () => { const number = rows.some(r => r.cells[i].dataset.v !== undefined); if (view.sort === i) view.down = !view.down; else { view.sort = i; view.down = number; } draw(); });
  });
  const bar = make("div", { className: "tools" }); let info;
  if (rows.length > 8) {
    const f = make("input", { type: "search", placeholder: "Filter these rows", value: view.text }); f.setAttribute("aria-label", "Filter the loaded rows"); f.dataset.keep = key;
    info = make("small"); info.setAttribute("role", "status"); f.addEventListener("input", () => { view.text = f.value; draw(); }); bar.append(f, info);
  }
  const fixed = heads.findIndex(h => h.dataset.fixed !== undefined), last = fixed < 0 ? heads.length : fixed;
  bar.append(copyButton("Copy table", () => [table.tHead.rows[0], ...[...body.rows].filter(r => !r.hidden)].map(r => [...r.cells].slice(0, last).map(c => c.textContent.trim().replace(/\s+/g, " ")).join("\t")).join("\n")));
  (table.closest(".scroll") || table).before(bar);
  if (view.sort >= heads.length) view.sort = -1;
  if (view.sort >= 0 || view.text) draw();
}

function copyButton(label, text) {
  const b = make("button", { type: "button", className: "quiet small copy", textContent: label });
  b.addEventListener("click", async () => {
    let ok = true;
    try { await navigator.clipboard.writeText(text()); }
    catch { const t = make("textarea", { value: text(), className: "hide" }); document.body.append(t); t.select(); ok = document.execCommand("copy"); t.remove(); b.focus(); }   // plain HTTP has no clipboard API
    b.textContent = ok ? "Copied" : "Copy failed"; setTimeout(() => { b.textContent = label; }, 1500);
  });
  return b;
}

// ---- Charts: values at the pointer ----

const clock = (t, long) => new Date(t * 1000).toISOString().slice(long ? 5 : 11, 16).replace("T", " ");

function chart(plot) {
  const d = JSON.parse(plot.dataset.points), tip = make("div", { className: "tip", hidden: true }), svg = $("svg", plot), long = d.t.at(-1) - d.t[0] > 86400;
  const mark = document.createElementNS("http://www.w3.org/2000/svg", "line"); mark.setAttribute("class", "mark"); mark.setAttribute("y1", 10); mark.setAttribute("y2", 148); svg.append(mark); plot.append(tip);
  plot.addEventListener("pointermove", e => {
    const box = svg.getBoundingClientRect(), x = (e.clientX - box.left) / box.width * d.w;
    let i = 0; d.x.forEach((v, n) => { if (Math.abs(v - x) < Math.abs(d.x[i] - x)) i = n; });
    mark.setAttribute("x1", d.x[i]); mark.setAttribute("x2", d.x[i]); mark.classList.add("on");
    tip.replaceChildren(make("strong", { textContent: clock(d.t[i], long) + " UTC" }), ...Object.entries(d.s).map(([name, v], n) => make("div", {}, make("i", { className: "key k" + Math.min(n + 1, 8) }), `${name}: ${v[i] ?? "no data"}`)));
    tip.hidden = false; tip.classList.toggle("left", d.x[i] > d.w / 2);
  });
  plot.addEventListener("pointerleave", () => { tip.hidden = true; mark.classList.remove("on"); });
}

// ---- SQL page ----

function sqlEditor(form) {
  const area = $("textarea", form), wrap = $(".editor", form), list = make("ul", { className: "options", id: "sql-options", hidden: true }), cache = new Map(); let words, items = [], at = 0, timer, turn = 0, moved = false;
  list.setAttribute("role", "listbox"); list.setAttribute("aria-label", "Suggestions"); wrap.append(list);
  area.setAttribute("aria-controls", list.id); area.setAttribute("aria-autocomplete", "list");
  const get = url => { if (!cache.has(url)) { cache.set(url, getJson(url).catch(() => { cache.delete(url); return { items: [] }; })); if (cache.size > 100) cache.delete(cache.keys().next().value); } return cache.get(url); };
  const close = () => { list.hidden = true; moved = false; clearTimeout(timer); turn++; area.removeAttribute("aria-activedescendant"); };
  const mark = () => $$("li", list).forEach((o, i) => { o.setAttribute("aria-selected", String(i === at)); if (i === at) { o.scrollIntoView({ block: "nearest" }); area.setAttribute("aria-activedescendant", o.id); } });
  async function suggest(asked) {
    const mine = ++turn, before = area.value.slice(0, area.selectionStart), word = /[\w.]*$/.exec(before)[0], text = area.value;
    if (!word && !asked || /'[^'\n]*$/.test(before.replace(/'[^']*'/g, ""))) return close();
    words ??= getJson("/suggest/sql").catch(() => ({ keywords: [], functions: [] }));
    const dot = word.lastIndexOf("."), left = word.slice(0, Math.max(dot, 0)), part = word.slice(dot + 1), low = part.toLowerCase(), found = [];
    const add = (list, note) => list.forEach(v => found.push(typeof v === "string" ? { value: v, note } : { value: v.value, note: v.note || note }));
    const used = [...text.matchAll(/\b(?:FROM|JOIN|INTO|TABLE)\s+(?:([\w]+)\.)?(\w+)(?:\s+(?:AS\s+)?(\w+))?/gi)].slice(0, 5).map(m => ({ database: m[1] || "default", table: m[2], alias: m[3] }));
    const table = /\b(FROM|JOIN|INTO|TABLE|DESCRIBE|DESC)\s+[\w.]*$/i.test(before);
    const columns = async u => add((await get("/suggest?" + new URLSearchParams({ kind: "columns", database: u.database, table: u.table, q: low.slice(0, 1) }))).items || [], "column");
    if (table) { if (left) add((await get("/suggest?" + new URLSearchParams({ kind: "tables", database: left, q: low }))).items || [], "table"); else add((await get("/suggest?kind=databases")).items || [], "database"); }
    else if (left) { for (const u of used.filter(u => [u.alias, u.table].includes(left))) await columns(u); }
    else { for (const u of used) await columns(u); const w = await words; if (low) { add(w.keywords || [], "keyword"); add(w.functions || [], "function"); } }
    if (mine !== turn) return;
    const seen = new Set();
    items = found.filter(x => x.value.toLowerCase().includes(low) && x.value !== part && !seen.has(x.value) && seen.add(x.value)).map((x, i) => [x, x.value.toLowerCase().startsWith(low) ? 0 : 1, i]).sort((a, b) => a[1] - b[1] || a[2] - b[2]).slice(0, 12).map(x => x[0]);
    if (!items.length) return close();
    list.replaceChildren(...items.map((x, i) => { const o = make("li", { id: "sql-option-" + i }, make("span", { textContent: x.value }), make("small", { textContent: x.note || "" })); o.setAttribute("role", "option"); o.dataset.i = i; return o; }));
    list.dataset.length = part.length; at = 0; moved = false; list.hidden = false; mark();
    area.dataset.said = items.length;
  }
  function accept(i) {
    const n = +list.dataset.length, end = area.selectionStart, x = items[i], call = x.note === "function" ? "(" : "";
    area.setRangeText(x.value + call, end - n, end, "end"); close(); area.focus();
  }
  area.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => suggest(false), 160); });
  area.addEventListener("blur", close); area.addEventListener("click", close);
  list.addEventListener("mousedown", e => { e.preventDefault(); const o = e.target.closest("li"); if (o) accept(+o.dataset.i); });
  area.addEventListener("keydown", e => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); close(); const b = $("button:not([type=button])", form); if (b && !form.classList.contains("busy")) form.requestSubmit(b); }
    else if (e.key === " " && e.ctrlKey) { e.preventDefault(); suggest(true); }
    else if (!list.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp")) { e.preventDefault(); at = (at + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length; moved = true; mark(); }
    else if (!list.hidden && (e.key === "Tab" && !e.shiftKey || e.key === "Enter" && moved)) { e.preventDefault(); accept(at); }
    else if (!list.hidden && e.key === "Escape") { e.preventDefault(); close(); }
  });
  const box = $("#running"), stop = $("button", box);
  form.addEventListener("submit", e => {
    if (e.submitter?.dataset.download !== undefined || e.submitter?.getAttribute("formaction") === "/sql/write") return;
    const start = Date.now(); box.hidden = false; $("span", box).textContent = "Running";
    form.ticking = setInterval(() => { $("span", box).textContent = `Running for ${Math.round((Date.now() - start) / 1000)} s`; }, 1000);
  });
  stop.addEventListener("click", async () => {
    stop.disabled = true; $("span", box).textContent = "Stopping"; clearInterval(form.ticking);
    const r = await fetch("/sql/cancel", { method: "POST", body: new URLSearchParams({ csrf: form.elements.csrf.value, run: form.dataset.run }) }).catch(() => ({ ok: false }));
    if (!r.ok) { $("span", box).textContent = "It could not be stopped. It may be finished already"; stop.disabled = false; }
  });
}

// ---- Automatic refresh: one request per page, only while somebody looks ----

function autoRefresh() {
  const box = $(".fresh"), select = $("#auto"); if (!select) return;
  const note = $("#auto-state"), key = "console-auto"; let timer, active = Date.now(), wait = 0;
  const say = t => { note.textContent = t; };
  const plan = () => { clearTimeout(timer); const s = +select.value; if (s) timer = setTimeout(run, Math.max(s, wait) * 1000); };
  const busy = () => document.hidden || !!document.activeElement?.closest("#live input, #live select, #live textarea") || !!$("#live details.custom[open]") || !getSelection().isCollapsed || !$$("#live .tip").every(t => t.hidden);
  async function run() {
    if (Date.now() - active > 15 * 60000) { select.value = "0"; return say("Stopped after 15 minutes without activity"); }
    if (busy()) { timer = setTimeout(run, 5000); return; }
    try {
      const u = new URL(location.href); u.searchParams.set("refresh", "1"); u.hash = "";
      const r = await fetch(u);
      if (r.status === 401) { select.value = "0"; return say("You are logged out"); }
      if (!r.ok) throw new Error(r.status);
      const page = new DOMParser().parseFromString(await r.text(), "text/html"), fresh = $("#live", page);
      if (!fresh) throw new Error("no content");
      if (busy()) return plan();
      const scrolls = Object.fromEntries($$("#live section[id] .scroll").map(s => [s.closest("section").id, [s.scrollLeft, s.scrollTop]]));
      $("#live").replaceWith(fresh); $("#asof").textContent = $("#asof", page)?.textContent || ""; enhance(fresh);
      for (const [id, [x, y]] of Object.entries(scrolls)) $(`#${CSS.escape(id)} .scroll`, fresh)?.scrollTo(x, y);
      wait = 0; say("");
    } catch { wait = Math.min(wait ? wait * 2 : 60, 900); say(`No answer. Next try in ${Math.round(Math.max(wait, +select.value) / 60)} min`); }
    plan();
  }
  for (const e of ["pointerdown", "keydown", "wheel"]) addEventListener(e, () => { active = Date.now(); }, { passive: true });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { active = Date.now(); plan(); } else clearTimeout(timer); });
  const saved = store.get(key); if ([...select.options].some(o => o.value === saved)) select.value = saved;
  select.addEventListener("change", () => { store.set(key, select.value); wait = 0; active = Date.now(); say(""); plan(); });
  if (box) plan();
}

// ---- Start ----

function enhance(root) {
  $$("input[data-suggest]", root).forEach(i => new Combo(i));
  $$("table[data-tools]", root).forEach(tools);
  $$("pre[data-copy]", root).forEach(p => p.before(make("div", { className: "tools" }, copyButton("Copy", () => p.textContent))));
  $$(".plot", root).forEach(chart);
  $$("time[data-t]", root).forEach(t => { t.textContent = clock(+t.dataset.t, true) + " UTC"; });
  $$("fieldset[data-filter]", root).forEach(f => {
    const labels = $$("label", f); if (labels.length < 8) return;
    const i = make("input", { type: "search", placeholder: "Filter" }); i.setAttribute("aria-label", "Filter the list");
    i.addEventListener("input", () => labels.forEach(l => { l.hidden = !l.textContent.toLowerCase().includes(i.value.toLowerCase()) && !$("input", l).checked; }));
    $("legend", f).after(i);
  });
  $$("form.sql", root).forEach(sqlEditor);
}

document.addEventListener("submit", e => {      // no double click on a button, and a visible sign that something happens
  const b = e.submitter, form = e.target; if (e.defaultPrevented || !b) return;
  if (form.classList.contains("busy")) return e.preventDefault();
  if (b.dataset.download !== undefined) return;
  form.classList.add("busy"); b.setAttribute("aria-busy", "true");
});
addEventListener("pageshow", e => { if (e.persisted) $$("form.busy").forEach(f => { f.classList.remove("busy"); clearInterval(f.ticking); $$("[aria-busy]", f).forEach(b => b.removeAttribute("aria-busy")); const r = $("#running", f); if (r) r.hidden = true; }); });
document.addEventListener("keydown", e => {
  if (e.key.toLowerCase() === "k" && (e.ctrlKey || e.metaKey) && $("#find")) { e.preventDefault(); $("#find").focus(); $("#find").select(); }
});
const theme = $("#theme");
if (theme) {
  const names = ["auto", "light", "dark"], show = t => { theme.textContent = "Theme: " + t; if (t === "auto") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t; };
  let now = names.includes(store.get("console-theme")) ? store.get("console-theme") : "auto"; show(now);
  theme.addEventListener("click", () => { now = names[(names.indexOf(now) + 1) % 3]; store.set("console-theme", now); show(now); });
}
enhance(document); autoRefresh();
$$(".side [aria-current], .tabs [aria-current]").forEach(a => { const box = a.closest("nav > ul, nav"); box.scrollLeft = a.offsetLeft - box.clientWidth / 2; });
})();

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../static/js/list-filter.js", import.meta.url), "utf8");

function fixture() {
  const handlers = {};
  const pending = new Map();
  let nextId = 0;
  let submissions = 0;
  const status = { textContent: "" };
  const retry = { hidden: true };
  const nodes = {
    "[data-list-filter-status]": status,
    "[data-list-filter-retry]": retry,
  };
  const form = {
    matches: (selector) => selector === "form[data-list-filter]",
    requestSubmit: () => { submissions++; },
    querySelector: (selector) => nodes[selector] || null,
    querySelectorAll: () => form.controls || [],
    setAttribute() {}, removeAttribute() {},
  };
  const target = (selector) => ({
    matches: (selectors) => selectors.split(", ").includes(selector),
    closest: () => form,
  });
  vm.runInNewContext(source, {
    document: {
      addEventListener: (name, handler) => { handlers[name] = handler; },
      querySelectorAll: () => [form],
    },
    window: { location: { search: "?q=Linux&weekday=1&weekday=3" } },
    URLSearchParams,
    setTimeout: (fn) => { const id = ++nextId; pending.set(id, fn); return id; },
    clearTimeout: (id) => pending.delete(id),
  });
  return { handlers, pending, form, target, status, retry, nodes, get submissions() { return submissions; } };
}

test("search waits until composition ends and only submits the latest input", () => {
  const f = fixture();
  const field = f.target(".list-filter-search");
  f.handlers.input({ target: field });
  f.handlers.compositionstart({ target: field });
  f.handlers.input({ target: field, isComposing: true });
  assert.equal(f.pending.size, 0);
  f.handlers.compositionend({ target: field });
  f.handlers.input({ target: field });
  assert.equal(f.pending.size, 1);
  [...f.pending.values()][0]();
  assert.equal(f.submissions, 1);
});

test("history restoration synchronizes fields and clears transient status", () => {
  const f = fixture();
  const search = { name: "q", value: "old", type: "search" };
  const selected = { name: "weekday", value: "3", type: "checkbox", checked: false };
  const unselected = { name: "weekday", value: "2", type: "checkbox", checked: true };
  f.form.controls = [search, selected, unselected];
  f.status.textContent = "正在筛选…";
  f.retry.hidden = false;
  f.handlers["htmx:historyRestore"]();
  assert.equal(search.value, "Linux");
  assert.equal(selected.checked, true);
  assert.equal(unselected.checked, false);
  assert.equal(f.status.textContent, "");
  assert.equal(f.retry.hidden, true);
});

test("only applying a valid date draft updates the submitted dates", () => {
  const f = fixture();
  const error = { hidden: true };
  const start = { value: "2026-11-30", reportValidity: () => true };
  const end = {
    value: "2026-11-01", reportValidity: () => true,
    setAttribute() {}, removeAttribute() {}, focus() {},
  };
  const range = {
    open: true,
    querySelector: (selector) => ({
      '[data-date-draft="date_from"]': start,
      '[data-date-draft="date_to"]': end,
      "[data-list-filter-date-error]": error,
      summary: { focus() {} },
    })[selector],
  };
  f.nodes["[data-list-filter-date-range]"] = range;
  f.form.elements = {
    date_from: { value: "2026-10-01" },
    date_to: { value: "2026-10-31" },
  };
  const apply = {
    closest: () => f.form,
    hasAttribute: (attribute) => attribute === "data-list-filter-apply-date",
  };
  const clickApply = () => f.handlers.click({ target: { closest: () => apply }, preventDefault() {} });
  f.handlers.change({ target: f.target("[data-date-draft]") });
  assert.equal(f.submissions, 0);
  f.handlers.submit({ target: f.form });
  assert.equal(f.form.elements.date_from.value, "2026-10-01");
  clickApply();
  assert.equal(error.hidden, false);
  assert.equal(f.submissions, 0);
  end.value = "2026-11-30";
  clickApply();
  assert.equal(error.hidden, true);
  assert.equal(f.form.elements.date_to.value, end.value);
  assert.equal(f.form.elements.date_from.value, start.value);
  assert.equal(f.submissions, 1);
  assert.equal(range.open, false);
});

test("select and date changes submit immediately, while stale requests cannot hide an error", () => {
  const f = fixture();
  f.handlers.change({ target: f.target(".list-filter-select") });
  f.handlers.change({ target: f.target(".list-filter-date") });
  assert.equal(f.submissions, 2);
  const old = {}, current = {};
  f.handlers["htmx:beforeRequest"]({ detail: { elt: f.form, xhr: old } });
  f.handlers["htmx:beforeRequest"]({ detail: { elt: f.form, xhr: current } });
  f.handlers["htmx:afterRequest"]({ detail: { elt: f.form, xhr: old, failed: false } });
  assert.equal(f.status.textContent, "正在筛选…");
  f.handlers["htmx:afterRequest"]({ detail: { elt: f.form, xhr: current, failed: true } });
  assert.equal(f.retry.hidden, false);
  assert.match(f.status.textContent, /失败/);
});

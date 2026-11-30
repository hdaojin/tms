import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(
  new URL("../static/js/training-plan-people.js", import.meta.url),
  "utf8",
);

class Element {
  constructor(dataset = {}) {
    this.dataset = dataset;
    this.children = [];
    this.events = {};
    this.hidden = false;
  }
  addEventListener(name, handler) {
    this.events[name] = handler;
  }
  click() {
    return this.events.click?.();
  }
  append(...children) {
    this.children.push(...children);
  }
  prepend(child) {
    this.children.unshift(child);
  }
  replaceChildren(...children) {
    this.children = children;
  }
  setAttribute(name, value) {
    this[name] = value;
  }
  querySelectorAll(selector) {
    if (selector === "[data-person-id]")
      return this.children.filter((node) => node.dataset?.personId);
    if (selector === "[data-result-id]")
      return this.children.filter((node) => node.dataset?.resultId);
    return [];
  }
  showModal() {
    this.open = true;
  }
  close() {
    this.open = false;
  }
  focus() {}
}

function fixture(readyState = "loading", results = [{ id: 2, label: "乙" }]) {
  const events = {},
    requests = [];
  const selected = new Element();
  selected.children = [
    new Element({
      personId: "1",
      personLabel: "甲",
      unavailable: "false",
    }),
  ];
  const elements = Object.fromEntries(
    [
      "selected",
      "dialog",
      "query",
      "results",
      "staged",
      "status",
      "more",
      "open",
      "cancel",
      "confirm",
    ].map((name) => [
      `[data-plan-${name}]`,
      name === "selected" ? selected : new Element(),
    ]),
  );
  const root = new Element({
    fieldName: "responsible_coaches",
    searchUrl: "/training/plans/staff-search/?plan=3&role=responsible_coaches",
  });
  root.querySelector = (selector) => elements[selector];
  const form = new Element();
  root.closest = () => form;
  const document = {
    readyState,
    querySelectorAll: (selector) =>
      selector === "[data-plan-people]" ? [root] : [],
    addEventListener: (name, handler) => {
      events[name] = handler;
    },
    createElement: () => new Element(),
    createTextNode: (text) => ({ text }),
  };
  vm.runInNewContext(source, {
    document,
    URL,
    window: { location: { origin: "https://tms.example" } },
    setTimeout: (callback) => {
      callback();
      return 1;
    },
    clearTimeout: () => {},
    fetch: async (url) => {
      requests.push(url);
      return {
        ok: true,
        json: async () => ({
          results,
          has_more: false,
        }),
      };
    },
  });
  events.DOMContentLoaded?.();
  return { elements, requests, form };
}

test("弹窗取消保留原选择，确认后才应用新选择，搜索保留计划和职责", async () => {
  const f = fixture(),
    e = f.elements;
  e["[data-plan-open]"].click();
  e["[data-plan-query]"].value = "乙";
  e["[data-plan-query]"].events.input();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(f.requests[0].searchParams.get("plan"), "3");
  assert.equal(f.requests[0].searchParams.get("role"), "responsible_coaches");
  assert.equal(f.requests[0].searchParams.get("q"), "乙");
  assert.equal(f.requests[0].searchParams.get("page"), "1");
  e["[data-plan-results]"].children[0].click();
  e["[data-plan-cancel]"].click();
  assert.deepEqual(
    e["[data-plan-selected]"].children.map((item) => item.dataset.personId),
    ["1"],
  );
  e["[data-plan-open]"].click();
  e["[data-plan-query]"].value = "乙";
  e["[data-plan-query]"].events.input();
  await new Promise((resolve) => setImmediate(resolve));
  e["[data-plan-results]"].children[0].click();
  e["[data-plan-confirm]"].click();
  assert.deepEqual(
    e["[data-plan-selected]"].children.map((item) => item.dataset.personId),
    ["1", "2"],
  );
});

test("页面加载完成后执行脚本也能打开添加弹窗", () => {
  const { elements: e } = fixture("complete");
  e["[data-plan-open]"].click();
  assert.equal(e["[data-plan-dialog]"].open, true);
  e["[data-plan-cancel]"].click();
  assert.equal(e["[data-plan-dialog]"].open, false);
});

test("清空选择后不显示占位人员", () => {
  const { elements: e } = fixture();
  e["[data-plan-open]"].click();
  e["[data-plan-staged]"].children[0].children.at(-1).click();
  e["[data-plan-confirm]"].click();
  assert.equal(e["[data-plan-selected]"].children.length, 0);
});

test("重置表单恢复初始人员名单并关闭弹窗", () => {
  const { elements: e, form } = fixture();
  e["[data-plan-open]"].click();
  e["[data-plan-staged]"].children[0].children.at(-1).click();
  e["[data-plan-confirm]"].click();
  e["[data-plan-open]"].click();
  form.events.reset();
  assert.deepEqual(
    e["[data-plan-selected]"].children.map((item) => item.dataset.personId),
    ["1"],
  );
  assert.equal(e["[data-plan-dialog]"].open, false);
});

test("同名区分备注无效的候选人不可选", async () => {
  const { elements: e } = fixture("loading", [
    { id: 2, label: "乙", invalid: true },
    { id: 3, label: "乙（教练）" },
  ]);
  e["[data-plan-open]"].click();
  e["[data-plan-query]"].value = "乙";
  e["[data-plan-query]"].events.input();
  await new Promise((resolve) => setImmediate(resolve));

  const [invalid, eligible] = e["[data-plan-results]"].children;
  assert.equal(invalid.disabled, true);
  assert.match(invalid.textContent, /同名备注未填写或重复/);
  assert.equal(eligible.disabled, false);
});

test("日期名单实时统计预选、手动勾选、批量选择及换日后的选手人数", () => {
  const code = readFileSync(
    new URL("../static/js/training-participation-roster.js", import.meta.url),
    "utf8",
  );
  const events = {};
  const first = { checked: true };
  const second = { checked: false };
  const blocked = { checked: false, disabled: true };
  const empty = { checked: true };
  let candidates = [first, second, blocked];
  let status = { hidden: true, textContent: "" };
  const form = {
    querySelectorAll(selector) {
      if (selector === "[data-roster-select]") return buttons;
      const eligible = candidates.filter((candidate) => !candidate.disabled);
      if (selector === 'input[name="users"]:checked:not(:disabled)') {
        return eligible.filter((candidate) => candidate.checked);
      }
      assert.equal(selector, 'input[name="users"]:not(:disabled)');
      return eligible;
    },
    querySelector(selector) {
      return selector === "#participation-roster-count" ? status : empty;
    },
  };
  const button = {
    hidden: true,
    dataset: { rosterSelect: "all" },
    closest: () => form,
  };
  let buttons = [button];
  const click = (target) => events.click({ target: { closest: () => target } });
  const change = (candidate, checked) => {
    candidate.checked = checked;
    events.change({ target: { name: "users", checked, closest: () => form } });
  };
  vm.runInNewContext(code, {
    document: {
      querySelectorAll: () => [form],
      addEventListener: (name, handler) => {
        events[name] = handler;
      },
      body: {
        addEventListener: (name, handler) => {
          events[name] = handler;
        },
      },
    },
  });
  assert.equal(button.hidden, false);
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, "已选择 1 位选手");
  change(first, false);
  assert.equal(status.textContent, "已选择 0 位选手");
  change(second, true);
  assert.equal(status.textContent, "已选择 1 位选手");
  empty.checked = true;
  click(button);
  assert.deepEqual(
    [first.checked, second.checked, blocked.checked, empty.checked],
    [true, true, false, false],
  );
  assert.equal(status.textContent, "已选择 2 位选手");
  const clear = {
    hidden: true,
    dataset: { rosterSelect: "none" },
    closest: () => form,
  };
  const next = { checked: true };
  candidates = [next];
  status = { hidden: true, textContent: "" };
  buttons = [clear];
  events["htmx:afterSwap"]();
  assert.equal(clear.hidden, false);
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, "已选择 1 位选手");
  click(clear);
  assert.deepEqual([next.checked, empty.checked], [false, false]);
  assert.equal(status.textContent, "已选择 0 位选手");
});

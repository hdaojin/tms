(() => {
  const timers = new WeakMap();
  const requests = new WeakMap();
  const composing = new WeakSet();

  function formFor(target) {
    return target.closest?.("form[data-list-filter]");
  }

  function submit(form, delay = 0) {
    clearTimeout(timers.get(form));
    const run = () => form.requestSubmit();
    if (delay) timers.set(form, setTimeout(run, delay));
    else run();
  }

  function prepareDateRange(form, params) {
    const range = form.querySelector("[data-list-filter-date-range]");
    if (!range) return;
    for (const input of range.querySelectorAll("[data-date-draft]")) {
      input.removeAttribute("name");
      input.setAttribute("form", "");
      const applied = form.elements.namedItem(input.dataset.dateDraft);
      applied.disabled = false;
      if (params) input.value = applied.value = params.get(applied.name) || "";
    }
    range.querySelector("[data-list-filter-apply-date]").type = "button";
    range.querySelector("[data-list-filter-date-error]").hidden = true;
    range.querySelector('[data-date-draft="date_to"]').removeAttribute("aria-invalid");
  }

  function applyDateRange(form, action) {
    const range = form.querySelector("[data-list-filter-date-range]");
    const start = range.querySelector('[data-date-draft="date_from"]');
    const end = range.querySelector('[data-date-draft="date_to"]');
    if (!action.hasAttribute("data-list-filter-apply-date")) {
      start.value = action.dataset.dateFrom || "";
      end.value = action.dataset.dateTo || "";
    }
    const error = range.querySelector("[data-list-filter-date-error]");
    const inverted = Boolean(start.value && end.value && start.value > end.value);
    error.hidden = !inverted;
    if (inverted) {
      end.setAttribute("aria-invalid", "true");
      end.focus();
      return;
    }
    if (!start.reportValidity() || !end.reportValidity()) return;
    end.removeAttribute("aria-invalid");
    form.elements.date_from.value = start.value;
    form.elements.date_to.value = end.value;
    range.open = false;
    range.querySelector("summary").focus();
    submit(form);
  }

  document.addEventListener("compositionstart", (event) => {
    if (event.target.matches?.(".list-filter-search")) {
      composing.add(event.target);
      const form = formFor(event.target);
      if (form) clearTimeout(timers.get(form));
    }
  });
  document.addEventListener("compositionend", (event) => {
    const form = formFor(event.target);
    if (!form || !event.target.matches(".list-filter-search")) return;
    composing.delete(event.target);
    submit(form, 400);
  });
  document.addEventListener("input", (event) => {
    const form = formFor(event.target);
    if (form && event.target.matches(".list-filter-search") && !event.isComposing && !composing.has(event.target)) {
      submit(form, 400);
    }
  });
  document.addEventListener("change", (event) => {
    const form = formFor(event.target);
    if (form && event.target.matches(".list-filter-select, .list-filter-date")) submit(form);
  });
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches?.("form[data-list-filter]")) return;
    clearTimeout(timers.get(form));
  });
  document.addEventListener("click", (event) => {
    const action = event.target.closest?.(
      "[data-list-filter-retry], [data-list-filter-preset], [data-list-filter-apply-date]",
    );
    if (!action || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const form = formFor(action);
    if (!form) return;
    event.preventDefault();
    if (action.hasAttribute("data-list-filter-retry")) submit(form);
    else applyDateRange(form, action);
  });
  document.addEventListener("htmx:beforeRequest", (event) => {
    const form = event.detail.elt;
    if (!form?.matches?.("form[data-list-filter]")) return;
    requests.set(form, event.detail.xhr);
    form.querySelector("[data-list-filter-status]").textContent = "正在筛选…";
    form.querySelector("[data-list-filter-retry]").hidden = true;
    form.setAttribute("aria-busy", "true");
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    const form = event.detail.elt;
    if (!form?.matches?.("form[data-list-filter]") || requests.get(form) !== event.detail.xhr) return;
    form.removeAttribute("aria-busy");
    form.querySelector("[data-list-filter-status]").textContent = event.detail.failed ? "筛选失败，请重试。" : "";
    form.querySelector("[data-list-filter-retry]").hidden = !event.detail.failed;
  });
  document.addEventListener("htmx:historyRestore", () => {
    const params = new URLSearchParams(window.location.search);
    document.querySelectorAll("form[data-list-filter]").forEach((form) => {
      form.querySelectorAll(".list-filter-search, .list-filter-select, .list-filter-date").forEach((control) => {
        if (control.type === "checkbox") control.checked = params.getAll(control.name).includes(control.value);
        else control.value = params.get(control.name) || "";
      });
      form.removeAttribute("aria-busy");
      form.querySelector("[data-list-filter-status]").textContent = "";
      form.querySelector("[data-list-filter-retry]").hidden = true;
      prepareDateRange(form, params);
    });
  });
  document.querySelectorAll("form[data-list-filter]").forEach((form) => prepareDateRange(form));
})();

(() => {
  function updateCount(form) {
    const status = form.querySelector("#participation-roster-count");
    if (!status) return;
    const count = form.querySelectorAll('input[name="users"]:checked:not(:disabled)').length;
    const message = `已选择 ${count} 位选手`;
    status.hidden = false;
    if (status.textContent !== message) status.textContent = message;
  }

  function initializeRosters() {
    for (const form of document.querySelectorAll("[data-participation-roster]")) {
      for (const button of form.querySelectorAll("[data-roster-select]")) {
        button.hidden = false;
      }
      updateCount(form);
    }
  }

  initializeRosters();
  document.body.addEventListener("htmx:afterSwap", initializeRosters);
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-roster-select]");
    const form = button?.closest("[data-participation-roster]");
    if (!form) return;
    for (const box of form.querySelectorAll('input[name="users"]:not(:disabled)')) {
      box.checked = button.dataset.rosterSelect === "all";
    }
    form.querySelector('input[name="empty"]').checked = false;
    updateCount(form);
  });
  document.addEventListener("change", event => {
    const form = event.target.closest("[data-participation-roster]");
    if (!form || event.target.name !== "users") return;
    if (event.target.checked) {
      form.querySelector('input[name="empty"]').checked = false;
    }
    updateCount(form);
  });
})();

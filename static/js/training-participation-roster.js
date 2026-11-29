(() => {
  function enableButtons() {
    for (const button of document.querySelectorAll("[data-participation-roster] [data-roster-select]")) {
      button.hidden = false;
    }
  }

  enableButtons();
  document.body.addEventListener("htmx:afterSwap", enableButtons);
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-roster-select]");
    const form = button?.closest("[data-participation-roster]");
    if (!form) return;
    for (const box of form.querySelectorAll('input[name="users"]:not(:disabled)')) {
      box.checked = button.dataset.rosterSelect === "all";
    }
    form.querySelector('input[name="empty"]').checked = false;
  });
  document.addEventListener("change", event => {
    const form = event.target.closest("[data-participation-roster]");
    if (form && event.target.name === "users" && event.target.checked) {
      form.querySelector('input[name="empty"]').checked = false;
    }
  });
})();

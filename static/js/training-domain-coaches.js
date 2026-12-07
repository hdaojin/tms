(() => {
  const initialized = new WeakSet();
  const domainSelector = '[data-domain-coach-defaults]';

  function updateSummary(domain, resetDisclosure = false) {
    const adjustment = domain.closest('[data-cell-form]')?.querySelector('[data-coach-adjustment]');
    if (!adjustment) return;
    const fullRoster = adjustment.querySelector('input[name="coaches_all"]');
    const selected = [...adjustment.querySelectorAll('input[name="coaches"]:checked')];
    const labels = selected.map(input => input.closest('label').querySelector('[data-coach-label]').textContent);
    const canPick = !['rest', 'unused'].includes(domain.value);
    adjustment.hidden = !canPick;
    adjustment.querySelector('[data-coach-summary]').textContent =
      '负责教练 · ' + (fullRoster.checked ? '全体' : labels.join('、') || '未选择');
    if (resetDisclosure) adjustment.open = canPick && Boolean(domain.value) && !fullRoster.checked && !selected.length;
  }

  function initialize() {
    for (const domain of document.querySelectorAll(domainSelector)) {
      if (initialized.has(domain)) continue;
      initialized.add(domain);
      updateSummary(domain, true);
    }
  }

  document.addEventListener('change', event => {
    const field = event.target;
    const domain = field.matches(domainSelector) ? field : field.form?.querySelector(domainSelector);
    if (!domain) return;
    if (field === domain) {
      const ids = new Set(JSON.parse(domain.dataset.domainCoachDefaults)[domain.value] || []);
      const coachName = domain.name.replace(/domain_choice$/, 'coaches');
      const fullRoster = domain.form.elements.namedItem(domain.name.replace(/domain_choice$/, 'coaches_all'));
      if (fullRoster) fullRoster.checked = false;
      const coaches = domain.form.elements.namedItem(coachName);
      if (coaches instanceof HTMLSelectElement) {
        for (const option of coaches.options) option.selected = ids.has(option.value);
      } else {
        for (const input of domain.form.querySelectorAll('input[name="coaches"]')) {
          input.checked = ids.has(input.value);
        }
      }
    }
    updateSummary(domain, field === domain);
  }, true);

  initialize();
  document.addEventListener('htmx:afterSettle', initialize);
})();

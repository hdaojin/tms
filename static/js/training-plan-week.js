(() => {
  const workspace = document.querySelector('[data-plan-workspace]');
  if (!workspace) return;

  let editor;
  let opener;
  let pending;
  let savedCellId;
  const foldedWeeks = new Set();
  const batch = workspace.querySelector('[data-plan-batch]');
  const taskDialog = document.getElementById('plan-task-dialog');
  let batchDirty = false;

  function applyDomainColors() {
    for (const mark of workspace.querySelectorAll('[data-domain-color]')) {
      mark.style.borderLeftColor = mark.dataset.domainColor;
    }
  }

  applyDomainColors();

  function setWeekExpanded(button, expanded) {
    button.setAttribute('aria-expanded', String(expanded));
    document.getElementById(button.getAttribute('aria-controls')).hidden = !expanded;
    button.querySelector('span').classList.toggle('rotate-[-90deg]', !expanded);
  }

  function mayDiscard() {
    const form = editor?.querySelector('[data-cell-form][data-dirty]');
    if (!form) return true;
    const notice = form.querySelector('[data-discard-notice]');
    notice.hidden = false;
    notice.querySelector('[data-cell-keep]').focus();
    return false;
  }

  function closeEditor(restoreFocus = false) {
    editor?.replaceChildren();
    editor = null;
    if (restoreFocus) opener?.focus();
  }

  workspace.addEventListener('submit', event => {
    if (!event.target.matches('[data-cell-form]') && (pending || !mayDiscard())) {
      event.preventDefault();
    } else if (!event.target.matches('[data-cell-form]')) {
      closeEditor();
    }
  });

  function setupChoiceFields(form) {
    const config = [
      ['duty_all', 'duty_coaches'],
      ['coaches_all', 'coaches'],
    ];
    for (const [checkbox, field] of config) {
      const choices = form.querySelector(`[data-people-field="${field}"]`);
      if (!choices) continue;
      const all = form.elements.namedItem(checkbox);
      const domain = form.elements.namedItem('domain_choice');
      const allowsCoaches = !['rest', 'unused'].includes(domain?.value);
      all.disabled = !allowsCoaches;
      choices.hidden = choices.disabled = all.checked || !allowsCoaches;
      all.closest('label').hidden = !allowsCoaches;
    }
  }

  for (const eventName of ['input', 'change']) {
    workspace.addEventListener(eventName, event => {
      const form = event.target.closest('[data-cell-form]');
      if (!form) return;
      form.dataset.dirty = '1';
      if (form.matches('[data-batch-cell]')) batchDirty = true;
      if (eventName === 'change') setupChoiceFields(form);
    });
  }

  workspace.addEventListener('click', event => {
    const week = event.target.closest('[data-toggle-plan-week]');
    if (week) {
      if (!mayDiscard()) return;
      if (editor) closeEditor();
      const id = week.getAttribute('aria-controls');
      const expanded = foldedWeeks.has(id);
      if (expanded) foldedWeeks.delete(id);
      else foldedWeeks.add(id);
      setWeekExpanded(week, expanded);
      return;
    }
    const choice = event.target.closest('[data-cell-keep], [data-cell-discard]');
    if (choice) {
      if (choice.matches('[data-cell-discard]')) closeEditor(true);
      else {
        choice.closest('[data-discard-notice]').hidden = true;
        editor?.querySelector('[data-editor-heading]')?.focus();
      }
      return;
    }
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (batchDirty && !link.matches('[data-confirm-batch-discard]')) {
      event.preventDefault();
      const guard = document.getElementById('plan-batch-discard');
      guard.querySelector('[data-confirm-batch-discard]').href = link.href;
      if (!guard.open) guard.showModal();
      return;
    }
    if (link.matches('[data-cell-cancel]')) {
      event.preventDefault();
      if (!pending && mayDiscard()) closeEditor(true);
    } else if (!link.matches('[data-cell-link], [data-cell-reload]') && (pending || !mayDiscard())) {
      event.preventDefault();
    } else if (!link.matches('[data-cell-link], [data-cell-reload], [data-plan-details]')) {
      closeEditor();
    }
  }, true);

  workspace.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !event.defaultPrevented && !pending && event.target.closest('[data-cell-form]:not([data-batch-cell])')) {
      event.preventDefault();
      if (mayDiscard()) closeEditor(true);
    }
  });

  window.addEventListener('beforeunload', event => {
    if (batchDirty || editor?.querySelector('[data-cell-form][data-dirty]')) event.preventDefault();
  });

  workspace.addEventListener('htmx:beforeRequest', event => {
    const { elt, target, xhr } = event.detail;
    if (!target?.matches('[data-cell-editor]')) return;
    if (pending || (!elt.matches('[data-cell-form]') && !mayDiscard())) {
      event.preventDefault();
      return;
    }
    if (elt.matches('[data-cell-link]')) {
      closeEditor();
      opener = elt;
    }
    pending = xhr;
    savedCellId = elt.matches('[data-cell-form]') ? target.id : null;
  });

  document.addEventListener('htmx:afterRequest', event => {
    if (event.detail.xhr === pending) pending = null;
  });

  workspace.addEventListener('htmx:afterSwap', event => {
    const { target } = event.detail;
    if (target?.id === 'plan-task-editor') {
      if (!taskDialog.open) taskDialog.showModal();
      closeEditor();
      return;
    }
    if (!target?.matches('[data-cell-editor]')) return;
    editor = target;
    const form = editor.querySelector('[data-cell-form]');
    if (!form) return;
    setupChoiceFields(form);
    const alert = form.querySelector('[role="alert"]');
    if (alert) form.dataset.dirty = '1';
    const field = form.querySelector('[name="title"], [name="domain_choice"], [name="duty_all"]');
    (alert || field || form.querySelector('[data-editor-heading]'))?.focus();
  });

  document.addEventListener('planTaskSaved', () => {
    taskDialog.close();
    const grid = document.getElementById('plan-week');
    const url = new URL(grid.dataset.weekUrl, location.href);
    url.searchParams.set('fragment', 'plan-grid');
    window.htmx.ajax('GET', url.pathname + url.search, {target: grid, swap: 'outerHTML'}).then(() => {
      applyDomainColors();
      for (const button of workspace.querySelectorAll('[data-toggle-plan-week]')) {
        setWeekExpanded(button, !foldedWeeks.has(button.getAttribute('aria-controls')));
      }
      const status = workspace.querySelector('#plan-week [role="status"]');
      status.textContent = '任务操作已处理。';
      status.classList.remove('sr-only');
    });
  });

  document.addEventListener('planCellSaved', () => {
    editor = null;
    const grid = document.getElementById('plan-week');
    if (!grid) return;
    applyDomainColors();
    const position = new URL(grid.dataset.weekUrl, location.href);
    history.replaceState(history.state, '', position);
    for (const link of workspace.querySelectorAll('[data-plan-section]')) {
      const destination = new URL(position);
      destination.searchParams.set('section', link.dataset.planSection);
      link.href = destination;
    }
    for (const button of workspace.querySelectorAll('[data-toggle-plan-week]')) {
      setWeekExpanded(button, !foldedWeeks.has(button.getAttribute('aria-controls')));
    }
    const cell = document.getElementById(savedCellId);
    const links = cell?.parentElement.querySelectorAll('[data-cell-link]');
    if (links?.length && opener) {
      const index = [...links].findIndex(link => new URL(link.href).pathname === new URL(opener.href).pathname);
      (links[index] || links[0]).focus();
    } else {
      workspace.querySelector('[data-batch-mode]')?.focus();
    }
  });

  const dateAnchor = document.getElementById(location.hash.slice(1));
  if (dateAnchor?.matches('[data-week-day]')) dateAnchor.scrollIntoView();

  if (!batch) return;
  const forms = [...workspace.querySelectorAll('[data-batch-cell]')];
  for (const form of forms) setupChoiceFields(form);
  const readFields = form => [...new FormData(form)];
  const originals = new Map(forms.map(form => [form, JSON.stringify(readFields(form))]));
  const preview = document.getElementById('plan-batch-preview');
  const confirm = preview.querySelector('[data-batch-confirm]');
  const confirmErrors = preview.querySelector('[data-batch-confirm-errors]');
  const errors = batch.querySelector('[data-batch-errors]');
  const previewButton = document.getElementById('plan-batch-save');
  let token;

  function writeErrors(target, messages) {
    target.replaceChildren(...messages.map(message => {
      const text = document.createElement('p');
      text.textContent = message;
      return text;
    }));
  }

  async function send(data) {
    const response = await fetch(batch.action, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': batch.elements.csrfmiddlewaretoken.value},
      body: JSON.stringify(data),
    });
    if (!response.headers.get('Content-Type')?.includes('application/json')) {
      throw new Error(response.status === 403 ? '当前没有权限保存这些修改。' : '提交失败，请稍后重试。');
    }
    return response.json();
  }

  for (const eventName of ['input', 'change']) {
    batch.addEventListener(eventName, () => { batchDirty = true; });
  }

  batch.addEventListener('submit', async event => {
    event.preventDefault();
    const items = forms.flatMap(form => {
      const fields = readFields(form);
      return JSON.stringify(fields) === originals.get(form) ? [] : [
        {kind: form.dataset.kind, id: Number(form.dataset.target), fields},
      ];
    });
    writeErrors(errors, []);
    if (!items.length) {
      writeErrors(errors, ['没有需要保存的修改。']);
      return;
    }
    previewButton.disabled = true;
    try {
      const data = await send({
        position: batch.dataset.position, items, reason: batch.elements.reason.value,
        consultation: batch.elements.consultation_confirmed.checked,
      });
      if (data.errors) {
        writeErrors(errors, data.errors);
        return;
      }
      token = data.token;
      confirmErrors.textContent = '';
      const approvals = data.rows.filter(row => row.approval).length;
      preview.querySelector('[data-batch-summary]').textContent =
        `共 ${data.rows.length} 项，${data.rows.length - approvals} 项直接保存，${approvals} 项提交审批。`;
      const rows = data.rows.map(row => {
        const item = document.createElement('details');
        const summary = document.createElement('summary');
        summary.className = 'cursor-pointer text-sm font-medium';
        summary.textContent = row.label + (row.approval ? ' · 提交审批' : ' · 直接保存');
        const content = document.createElement('pre');
        content.className = 'my-1 whitespace-pre-wrap wrap-anywhere text-xs';
        content.textContent = row.diff;
        item.append(summary, content);
        return item;
      });
      preview.querySelector('[data-batch-rows]').replaceChildren(...rows);
      preview.showModal();
    } catch (error) {
      writeErrors(errors, [error.message]);
    } finally {
      previewButton.disabled = false;
    }
  });

  confirm.addEventListener('click', async () => {
    confirm.disabled = true;
    try {
      const data = await send({token});
      if (data.saved) {
        batchDirty = false;
        const url = new URL(location.href);
        url.searchParams.delete('editing');
        location.assign(url);
      } else {
        writeErrors(confirmErrors, data.errors || ['保存失败，请重新预览。']);
      }
    } catch (error) {
      writeErrors(confirmErrors, [error.message]);
    } finally {
      confirm.disabled = false;
    }
  });

  document.querySelector('[data-confirm-batch-discard]').addEventListener('click', event => {
    event.preventDefault();
    batchDirty = false;
    location.assign(event.currentTarget.href);
  });
})();

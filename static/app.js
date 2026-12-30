document.addEventListener('click', (event) => {
  const openButton = event.target.closest('[data-dialog-open]');
  if (openButton) {
    const dialog = document.getElementById(openButton.dataset.dialogOpen);
    if (dialog && !dialog.open) {
      dialog.showModal();
    }
  }

  const closeButton = event.target.closest('[data-dialog-close]');
  if (closeButton) {
    closeButton.closest('dialog').close();
  }

  const passwordButton = event.target.closest('[data-password-toggle]');
  if (passwordButton) {
    const input = document.getElementById(passwordButton.getAttribute('aria-controls'));
    const revealed = input.type === 'password';
    input.type = revealed ? 'text' : 'password';
    passwordButton.textContent = revealed ? 'Скрыть' : 'Показать';
    passwordButton.setAttribute('aria-label', revealed ? 'Скрыть значение' : 'Показать значение');
  }
});

document.querySelectorAll('form[data-confirm]').forEach((form) => {
  form.addEventListener('submit', (event) => {
    if (!window.confirm(form.dataset.confirm)) {
      event.preventDefault();
    }
  });
});

document.querySelectorAll('[data-filter-list]').forEach((list) => {
  const query = list.querySelector('[data-filter-query]');
  const select = list.querySelector('[data-filter-select]');
  const items = [...list.querySelectorAll('[data-filter-item]')];
  const count = list.querySelector('[data-filter-count]');
  const empty = list.querySelector('[data-filter-empty]');

  if (!query || !select) return;

  function filterItems() {
    const search = query.value.trim().toLocaleLowerCase('ru');
    const status = select.value;
    let visible = 0;

    for (const item of items) {
      const haystack = (item.dataset.searchText || item.textContent).toLocaleLowerCase('ru');
      const statuses = item.dataset.filterStatus.split(' ');
      const matches = haystack.includes(search) && (!status || statuses.includes(status));
      item.hidden = !matches;
      if (matches) visible += 1;
    }

    count.textContent = `Показано ${visible} из ${items.length}`;
    empty.hidden = visible !== 0;
  }

  query.addEventListener('input', filterItems);
  select.addEventListener('change', filterItems);
  filterItems();
});

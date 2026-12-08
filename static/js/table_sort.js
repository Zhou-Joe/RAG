(() => {
  window.KBTableSort = function (th, label, active, desc, onSort) {
    th.setAttribute('aria-sort', active ? (desc ? 'descending' : 'ascending') : 'none');
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'kb-sort-button'; button.textContent = label;
    button.addEventListener('click', onSort); th.replaceChildren(button);
  };
})();

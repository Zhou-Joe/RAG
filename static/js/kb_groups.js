(() => {
  const dialog = document.getElementById('kbGroupDialog');
  if (!dialog) return;
  const form = dialog.querySelector('form'), boxes = () => [...form.querySelectorAll('[name=libraries]')];
  const search = form.querySelector('[type=search]'), remove = form.querySelector('[data-delete-group]');
  for (const button of document.querySelectorAll('[data-group-open]')) button.addEventListener('click', () => {
    const edit = button.dataset.groupOpen === 'edit';
    form.action = edit ? form.dataset.edit : form.dataset.new;
    form.elements.namedItem('name').value = edit ? form.dataset.name : '';
    search.value = ''; remove.hidden = !edit;
    boxes().forEach(box => { box.checked = edit && box.hasAttribute('data-member'); box.closest('label').hidden = false; });
    dialog.showModal(); form.elements.namedItem('name').focus();
  });
  search.addEventListener('input', () => {
    const query = search.value.trim().toLocaleLowerCase();
    boxes().forEach(box => { const label=box.closest('label'); label.hidden = !label.textContent.toLocaleLowerCase().includes(query); });
  });
  form.addEventListener('formdata', event => {
    const data=event.formData;
    data.set('library_ids',JSON.stringify(data.getAll('libraries'))); data.delete('libraries');
  });
  remove.addEventListener('click', () => dialog.querySelector('[data-group-delete-form]')?.requestSubmit());
  form.querySelector('[data-close-group]').addEventListener('click', () => dialog.close());
})();

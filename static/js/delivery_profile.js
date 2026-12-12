(() => {
  const form = document.querySelector('#teams-workflows form');
  if (!form) return;
  // Confirm the mapping for each new email endpoint, even when the old one supported it.
  const mapping = form.elements.html_attachments_supported;
  form.elements.email_workflow_url.addEventListener('input', event => {
    mapping.checked = !event.target.value.trim() && mapping.defaultChecked;
  });
})();

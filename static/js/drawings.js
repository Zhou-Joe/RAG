(() => {
  const root = document.querySelector('[data-drawing]');
  if (!root) return;
  const img = root.querySelector('[data-sheet]');
  const box = root.querySelector('[data-box]');
  const crop = root.querySelector('[data-crop]');
  const status = root.querySelector('[data-status]');
  const buttons = Array.from(root.querySelectorAll('[data-locate]'));
  const opts = {signal: window.FosLibrary?.signal};
  function show(button, scroll = false) {
    for (const el of buttons) el.setAttribute('aria-pressed', String(el === button));
    box.hidden = crop.hidden = true;
    const [x, y, right, bottom] = button.dataset.locate.split(',').map(Number);
    if (img.naturalWidth && right > x && bottom > y) {
      const w = right - x, h = bottom - y;
      Object.assign(box.style, {left:x/10+'%', top:y/10+'%', width:w/10+'%', height:h/10+'%'});
      const sx = img.naturalWidth/1000, sy = img.naturalHeight/1000;
      crop.width = Math.max(1, Math.round(w*sx));
      crop.height = Math.max(1, Math.round(h*sy));
      crop.getContext('2d').drawImage(img,x*sx,y*sy,w*sx,h*sy,0,0,crop.width,crop.height);
      box.hidden = crop.hidden = false;
      status.textContent = button.dataset.estimate === 'yes' ? 'AI · Approximate region' : 'Source region · Check against original';
    } else {
      status.textContent = 'Full sheet · No region available';
    }
    if (scroll && matchMedia('(max-width:900px)').matches) {
      img.closest('figure').scrollIntoView({block:'nearest'});
    }
  }
  function selectHash() {
    const row = document.getElementById(location.hash.slice(1));
    if (!row || !root.contains(row) || !row.matches('.dwg-row')) return false;
    row.closest('details').open = true;
    show(row.querySelector('[data-locate]'));
    row.scrollIntoView({block:'center'});
    return true;
  }
  for (const button of buttons) button.addEventListener('click', () => show(button, true), opts);
  window.addEventListener('hashchange', selectHash, opts);
  function ready() {
    img.parentElement.style.width = Math.round(innerHeight*.47*img.naturalWidth/img.naturalHeight)+'px';
    const selected = root.querySelector('[data-locate][aria-pressed=true]');
    if (selected) show(selected);
    else if (!selectHash() && buttons.length) show(buttons[0]);
  }
  if (img.complete && img.naturalWidth) ready();
  else img.addEventListener('load', ready, opts);
})();

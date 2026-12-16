(() => {
  const tidy = document.getElementById('tidy');
  const main = document.querySelector('main');
  if (!tidy || !main) return;

  const overlay = document.createElement('div');
  overlay.id = 'tower';
  overlay.hidden = true;
  main.appendChild(overlay);

  const btn = document.createElement('button');
  btn.id = 'towerToggle';
  btn.setAttribute('aria-expanded', 'false');
  btn.type = 'button';
  btn.textContent = 'Tower';
  tidy.after(btn);

  let cleanup = null;

  const close = () => {
    cleanup?.();
    cleanup = null;
    btn.textContent = 'Tower';
    btn.setAttribute('aria-expanded', 'false');
    overlay.replaceChildren();
    overlay.hidden = true;
  };

  btn.addEventListener('click', () => {
    if (typeof S === 'undefined' || !S.csrf) {
      if (typeof toast === 'function') toast('Not ready');
      return;
    }
    if (cleanup) return close();
    btn.textContent = 'Back to Board';
    btn.setAttribute('aria-expanded', 'true');
    overlay.replaceChildren();
    overlay.hidden = false;
    cleanup = mountTower(overlay, null, (text, kind) => toast(text, kind === 'bad' ? 'err' : kind));
  });

  document.addEventListener('keydown', (e) => {
    if (overlay.hidden) return;
    if (e.key === 'Delete' || e.key === 'Backspace') e.stopPropagation();
    if (e.key !== 'Escape') return;
    e.stopPropagation();
    if (document.querySelector('dialog[open]')) return;
    close();
  });
})();

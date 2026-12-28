// Dashboard STORAGE card: how full the disk is, and old downloaded data the Admin can clear.
(() => {
  const gb = (n) => `${(n / 1e9).toFixed(1)} GB`;
  const mb = (n) => `${Math.round(n / 1e6)} MB`;

  async function render(root) {
    if (!root || !window.BobApp) return;
    const s = await window.BobApp.api('/api/admin/storage');
    const full = s.used / s.total >= 0.8;
    root.innerHTML = `<div class="detail-panel"><h3>STORAGE</h3>
      <p>${gb(s.used)} of ${gb(s.total)} used ${full ? '<span class="pill">over 80%</span>' : ''}</p>
      <div class="pkg-row"><span>Downloaded data older than ${s.days} days: <b>${mb(s.old_data)}</b></span>
        <button id="storage-clear" ${s.old_data ? '' : 'disabled'}>CLEAR</button></div>
      <p class="admin-note" data-note>Plugins download it again when they need it. The wiki, decisions and chat history are never cleared.</p></div>`;
    root.querySelector('#storage-clear').onclick = async () => {
      if (!confirm(`Clear ${mb(s.old_data)} of downloaded data older than ${s.days} days?`)) return;
      const note = root.querySelector('[data-note]');
      note.textContent = 'Clearing…';
      try {
        const r = await window.BobApp.api('/api/admin/storage/clear', { method: 'POST' });
        await render(root);
        root.querySelector('[data-note]').textContent = `Cleared ${mb(r.freed)}.`;
      } catch (x) { note.textContent = x.message; note.className = 'error'; }
    };
  }

  window.BobStorage = { render };
})();

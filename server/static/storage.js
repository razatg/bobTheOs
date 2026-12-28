// Dashboard STORAGE card: how full the disk is, and old downloaded data the Admin can clear.
(() => {
  const gb = (n) => `${(n / 1e9).toFixed(1)} GB`;
  const mb = (n) => `${Math.round(n / 1e6)} MB`;

  async function render(root, days) {
    if (!root || !window.BobApp) return;
    const s = await window.BobApp.api(`/api/admin/storage${days ? `?days=${days}` : ''}`);
    const full = s.used / s.total >= 0.8;
    const options = s.choices.map((d) => `<option value="${d}" ${d === s.days ? 'selected' : ''}>${d} days</option>`).join('');
    root.innerHTML = `<div class="detail-panel"><h3>STORAGE</h3>
      <p>${gb(s.used)} of ${gb(s.total)} used ${full ? '<span class="pill">over 80%</span>' : ''}</p>
      <div class="pkg-row"><label>Downloaded data older than <select id="storage-days">${options}</select></label>
        <b style="white-space:nowrap">${mb(s.old_data)}</b>
        <button id="storage-clear" ${s.old_data ? '' : 'disabled'}>CLEAR</button></div>
      <p class="admin-note" data-note>Plugins download it again when they need it. The wiki, decisions and chat history are never cleared.</p></div>`;
    root.querySelector('#storage-days').onchange = (e) => render(root, Number(e.target.value)).catch(() => {});
    root.querySelector('#storage-clear').onclick = async () => {
      if (!confirm(`Clear ${mb(s.old_data)} of downloaded data older than ${s.days} days?`)) return;
      const note = root.querySelector('[data-note]');
      note.textContent = 'Clearing…';
      try {
        const r = await window.BobApp.api('/api/admin/storage/clear', { method: 'POST', body: JSON.stringify({ days: s.days }) });
        await render(root, s.days);
        root.querySelector('[data-note]').textContent = `Cleared ${mb(r.freed)}.`;
      } catch (x) { note.textContent = x.message; note.className = 'error'; }
    };
  }

  window.BobStorage = { render };
})();

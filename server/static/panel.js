// Bob's right panel: a client dropdown (users can belong to several clients) and the packages in use
// for the current client, each with the resources this user may open.
(() => {
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const api = (...args) => window.BobApp.api(...args);

  async function renderClients() {
    const target = document.getElementById('agent-client');
    const { current, clients } = await api('/api/clients');
    if (!target || clients.length < 2) return; // one client: keep the plain name
    target.innerHTML = `<select id="client-switcher" aria-label="Client">${clients.map((c) =>
      `<option value="${esc(c.id)}" ${c.id === current ? 'selected' : ''}>${esc(c.name)}</option>`).join('')}</select>`;
    target.querySelector('select').onchange = async (e) => {
      if (window.BobApp.busy) { e.target.value = current; return; }
      await api('/api/clients/current', { method: 'POST', body: JSON.stringify({ client_id: e.target.value }) });
      window.location.assign(window.location.pathname); // start fresh in the other client
    };
  }

  async function renderPackages() {
    const target = document.getElementById('agent-packages');
    if (!target) return;
    const packages = await api('/api/packages');
    const why = { everyone: 'ready to use', not_live: 'not live yet — ask your Admin', no_resource: 'no data added yet — ask your Admin',
                  no_access: 'no access yet — ask your Admin' };
    target.innerHTML = packages.length ? `<ul class="panel-packages">${packages.map((p) => `<li title="${esc(p.use_when)}">
        <b>${esc(p.name)}</b><small>${p.resources.length ? p.resources.map((r) => esc(r.name)).join(' · ') : esc(why[p.state] || '')}</small></li>`).join('')}</ul>`
      : 'None yet — ask your Admin';
  }

  async function render() {
    if (!window.BobApp || window.BobApp.currentUser?.role === 'admin') return;
    await Promise.all([renderClients(), renderPackages()]);
  }

  window.BobPanel = { render };
})();

// Brains: which agent harness runs conversations. Dashboard: Claude sign-in token and default model.
// Client overview: that client's brain and model. app.js (a module) exposes helpers as window.BobApp.
(() => {
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const api = (...args) => window.BobApp.api(...args);
  const note = (root, text, bad) => { const n = root.querySelector('[data-note]'); if (n) { n.textContent = text; n.className = bad ? 'error' : 'admin-note'; } };

  async function renderGlobal(root) {
    if (!root || !window.BobApp) return;
    const { brains } = await api('/api/admin/brains');
    const codex = brains.find((b) => b.name === 'codex'); const claude = brains.find((b) => b.name === 'claude');
    root.innerHTML = `<div class="detail-panel"><h3>BRAINS</h3>
      <p class="admin-note">The agent that runs conversations. Each client picks one on its overview.</p>
      <p>Codex: <span class="pill ${codex.ready ? 'live' : ''}">${codex.ready ? 'signed in' : 'not signed in'}</span> <small>${esc(codex.how)}</small></p>
      <p>Claude: <span class="pill ${claude.ready ? 'live' : ''}">${claude.ready ? 'token saved' : 'no token'}</span> <small>${esc(claude.how)}</small></p>
      <div class="pkg-row"><label>Claude token <input id="brain-claude-token" type="password" placeholder="${claude.ready ? 'Saved · leave blank to keep' : 'sk-ant-oat01-…'}" size="34"></label>
        <label>Default Claude model <input id="brain-claude-model" value="${esc(claude.default_model)}" size="18"></label>
        <button id="brain-claude-save">SAVE</button>${claude.ready ? '<button id="brain-claude-test">TEST CLAUDE</button>' : ''}</div><p data-note class="admin-note"></p></div>`;
    root.querySelector('#brain-claude-save').onclick = async () => {
      try {
        await api('/api/admin/brains/claude', { method: 'PUT', body: JSON.stringify({
          token: root.querySelector('#brain-claude-token').value, model: root.querySelector('#brain-claude-model').value }) });
        await renderGlobal(root); note(root, 'Saved.');
      } catch (x) { note(root, x.message, true); }
    };
    const test = root.querySelector('#brain-claude-test');
    if (test) test.onclick = async () => {
      note(root, 'Asking Claude…');
      try { const r = await api('/api/admin/brains/claude/test', { method: 'POST' }); note(root, r.message, !r.ok); }
      catch (x) { note(root, x.message, true); }
    };
  }

  async function renderClient(root, clientId) {
    if (!root || !window.BobApp || !clientId) return;
    const d = await api(`/api/admin/clients/${clientId}/brain`);
    const label = (name) => d.brains.find((b) => b.name === name).label;
    root.innerHTML = `<div class="detail-panel"><h3>BRAIN</h3>
      <p class="admin-note">New and existing threads move to this brain on their next message, carrying a summary of the conversation.</p>
      <div class="pkg-row"><label>Brain <select id="client-brain-pick">${d.brains.map((b) => `<option value="${b.name}" ${b.name === d.brain ? 'selected' : ''}>${esc(b.label)}</option>`).join('')}</select></label>
        <label><span id="client-brain-model-label"></span> <input id="client-brain-model" size="18"></label>
        <label><input id="client-brain-plan" type="checkbox" ${d.plan_required ? 'checked' : ''}> Plan first</label>
        <button id="client-brain-save">SAVE</button></div>
      <p class="admin-note">Leave the model blank for the brain's default. Each brain keeps its own model.</p>
      <p class="admin-note">Plan first: plugin commands wait for the turn's plan (bob_eval). Off: they run, and the agent is reminded to send one.</p>
      ${d.claude_ready ? '' : '<p class="admin-note">Claude needs a token first (dashboard → BRAINS).</p>'}<p data-note class="admin-note"></p></div>`;
    const pick = root.querySelector('#client-brain-pick');
    const model = root.querySelector('#client-brain-model');
    const show = () => {
      root.querySelector('#client-brain-model-label').textContent = `${label(pick.value)} model`;
      model.value = d.models[pick.value].model;
      model.placeholder = d.models[pick.value].default;
    };
    pick.onchange = show;
    show();
    root.querySelector('#client-brain-save').onclick = async () => {
      try {
        await api(`/api/admin/clients/${clientId}/brain`, { method: 'PUT', body: JSON.stringify({
          brain: pick.value, model: model.value, plan_required: root.querySelector('#client-brain-plan').checked }) });
        await renderClient(root, clientId); note(root, 'Saved.');
      } catch (x) { note(root, x.message, true); }
    };
  }

  window.BobBrains = { renderGlobal, renderClient };
})();

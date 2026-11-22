// Threads: the chat view's thread picker and NEW CHAT. app.js (a module) exposes its helpers as window.BobApp.
(() => {
  const bar = document.getElementById('thread-bar');
  if (!bar) return;
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const when = (iso) => {
    const d = new Date(iso); const mins = Math.round((Date.now() - d) / 60000);
    if (mins < 60) return `${Math.max(mins, 1)}m ago`;
    if (mins < 1440) return `${Math.round(mins / 60)}h ago`;
    return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  };

  const app = () => window.BobApp;

  async function render() {
    if (!app()) return;
    if (app().currentUser?.role === 'admin') { bar.hidden = true; return; }
    let threads = [];
    try { threads = await app().api('/api/conversations'); } catch (_) { return; }
    const conversation = app().conversation;
    const current = threads.find((t) => t.id === conversation);
    bar.querySelector('#thread-current').textContent = current ? current.title : 'New conversation';
    const list = bar.querySelector('#thread-list');
    list.innerHTML = threads.map((t) => `<li><button type="button" data-thread="${esc(t.id)}" class="${t.id === conversation ? 'current' : ''}">
        <span class="thread-title">${esc(t.title)}</span>
        <small>${t.kind === 'scheduled' ? 'SCHEDULED · ' : ''}${esc(t.focus_name || '')} · ${esc(when(t.last_activity_at))}</small></button></li>`).join('')
      || '<li class="empty">No threads yet.</li>';
    list.querySelectorAll('[data-thread]').forEach((b) => { b.onclick = () => open(b.dataset.thread); });
  }

  async function open(id) {
    if (app().busy) return; // finish or stop the running job first
    bar.querySelector('details').open = false;
    await app().load(id);
    await app().setupAgentPanel();
    await app().loadArtifacts();
    await app().resumeActiveJob();
  }

  bar.querySelector('#new-chat').onclick = async () => {
    const thread = await app().api('/api/conversations', { method: 'POST',
      body: JSON.stringify({ resource_id: app().selectedAccountId || null }) });
    await open(thread.id);
  };

  window.BobThreads = { render, open };
})();

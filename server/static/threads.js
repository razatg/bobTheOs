// Threads: the left sidebar (a drawer on phones), NEW CHAT, and the phone drawers for threads and
// Bob's panel. app.js (a module) exposes its helpers as window.BobApp.
(() => {
  const list = document.getElementById('thread-list');
  if (!list) return;
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const app = () => window.BobApp;
  const backdrop = document.getElementById('drawer-backdrop');
  const when = (iso) => {
    const d = new Date(iso); const mins = Math.round((Date.now() - d) / 60000);
    if (mins < 60) return `${Math.max(mins, 1)}m ago`;
    if (mins < 1440) return `${Math.round(mins / 60)}h ago`;
    return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  };

  function drawer(name) { // name: 'threads' | 'info' | null
    document.body.classList.toggle('threads-open', name === 'threads');
    document.body.classList.toggle('info-open', name === 'info');
    if (backdrop) backdrop.hidden = !name;
  }

  async function render() {
    if (!app() || app().currentUser?.role === 'admin') return;
    let threads = [];
    try { threads = await app().api('/api/conversations'); } catch (_) { return; }
    const conversation = app().conversation;
    const current = threads.find((t) => t.id === conversation);
    document.getElementById('thread-current').textContent = current ? current.title : 'New conversation';
    list.innerHTML = threads.map((t) => `<li><button type="button" data-thread="${esc(t.id)}" class="${t.id === conversation ? 'current' : ''}">
        <span class="thread-title">${esc(t.title)}</span>
        <small>${t.kind === 'scheduled' ? 'SCHEDULED · ' : ''}${esc(t.focus_name || '')} · ${esc(when(t.last_activity_at))}</small></button></li>`).join('')
      || '<li class="empty">No threads yet.</li>';
    list.querySelectorAll('[data-thread]').forEach((b) => { b.onclick = () => open(b.dataset.thread); });
  }

  async function open(id) {
    if (app().busy) return; // finish or stop the running job first
    drawer(null);
    await app().load(id);
    await app().setupAgentPanel();
    await app().loadArtifacts();
    await app().resumeActiveJob();
  }

  document.getElementById('new-chat').onclick = async () => {
    const thread = await app().api('/api/conversations', { method: 'POST',
      body: JSON.stringify({ resource_id: app().selectedAccountId || null }) });
    await open(thread.id);
    window.BobPanel?.nextQuestions().catch(() => {});
  };
  document.getElementById('open-threads').onclick = () => drawer('threads');
  document.getElementById('open-info').onclick = () => drawer('info');
  if (backdrop) backdrop.onclick = () => drawer(null);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') drawer(null); });

  window.BobThreads = { render, open, drawer };
})();

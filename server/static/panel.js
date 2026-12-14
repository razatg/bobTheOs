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
    // Only the plugins this person can use now: switched on, live, with data or none needed, and given to them.
    const packages = (await api('/api/packages')).filter((p) => p.state === 'ready' || p.state === 'everyone');
    // One line, comma separated; hovering shows what each is for and its data.
    const hover = (p) => [p.use_when, p.resources.map((r) => r.name).join(' · ')].filter(Boolean).join(' — ');
    // A plugin that needs this user's own sign-in (e.g. Google Ads) shows it as a link that starts the sign-in.
    const signIn = (p, i) => (p.sign_in ? ` <a href="#" class="panel-sign-in" data-sign-in="${i}">(${esc(p.sign_in.label)})</a>` : '');
    target.innerHTML = packages.length ? `<span class="panel-packages">${packages.map((p, i) =>
        `<span class="panel-plugin" tabindex="0" title="${esc(hover(p))}">${esc(p.label || p.name)}</span>${signIn(p, i)}`).join(', ')}</span>`
      : 'None yet — ask your Admin';
    target.querySelectorAll('[data-sign-in]').forEach((link) => {
      link.onclick = async (e) => {
        e.preventDefault();
        const id = window.BobApp.conversation;
        const back = encodeURIComponent(id ? `/?conversation=${id}` : '/');
        const { start } = packages[Number(link.dataset.signIn)].sign_in;
        const reply = await api(`${start}${start.includes('?') ? '&' : '?'}return_path=${back}`, { method: 'POST' });
        window.location.assign(reply.authorization_url);
      };
    });
  }

  // Use Bob from your own AI (server.door): the address and the line for each app, once the Admin switched it on.
  async function renderConnect() {
    const target = document.getElementById('agent-connect'), label = document.getElementById('agent-connect-label');
    if (!target) return;
    const info = await api('/api/connect').catch(() => null);
    if (!info || !info.available) return;
    target.hidden = label.hidden = false;
    if (!info.enabled) { target.textContent = 'Not switched on for this client — ask your Admin'; return; }
    const line = (text) => `<code class="panel-connect-line">${esc(text)}</code>`;
    target.innerHTML = `<p>Add Bob to your Claude or Codex:</p>
      <p>Claude Desktop: Settings → Connectors → Add custom connector → name ${line('bob-growth-os')}, address ${line(info.url)}</p>
      <p>Claude Code: ${line(`claude mcp add --transport http bob-growth-os ${info.url}`)}</p>
      <p>Codex: ${line(`codex mcp add bob-growth-os --url ${info.url}`)}</p>`;
  }

  // Suggested questions under the chat box: the plugins' own questions (their tests/questions.yaml, or what the
  // Admin set on the plugin's page), for the plugins this person can use. One per plugin, up to three; in a chat
  // about one account its plugin comes first; each new chat moves every plugin on to its next question.
  const TURN_KEY = () => `bob-question-turn:${window.BobApp.currentUser?.id || ''}`;
  const short = (text) => (text.length > 60 ? `${text.slice(0, 57).trimEnd()}…` : text);

  async function renderQuestions() {
    const bank = document.getElementById('question-bank');
    if (!bank || !window.BobApp?.currentUser) return;
    const usable = (await api('/api/packages')).filter((p) => (p.state === 'ready' || p.state === 'everyone') && p.questions?.length);
    const focus = usable.find((p) => p.resources.some((r) => r.id === window.BobApp.selectedAccountId));
    const turn = Number(localStorage.getItem(TURN_KEY()) || 0);
    const others = usable.filter((p) => p !== focus);
    const start = others.length ? turn % others.length : 0;
    const ordered = [...(focus ? [focus] : []), ...others.slice(start), ...others.slice(0, start)].slice(0, 3);
    const picks = ordered.map((p) => p.questions[turn % p.questions.length]);
    bank.innerHTML = picks.map((q) => `<button type="button" class="question-chip" data-question="${esc(q)}" title="${esc(q)}">${esc(short(q))}</button>`).join('');
    bank.querySelectorAll('.question-chip').forEach((button) => button.addEventListener('click', () => {
      const prompt = document.getElementById('prompt');
      if (!prompt || prompt.disabled) return;
      prompt.value = button.dataset.question || '';
      prompt.focus();
      prompt.setSelectionRange(prompt.value.length, prompt.value.length);
    }));
  }

  function nextQuestions() {   // a new chat: every plugin moves on to its next question
    localStorage.setItem(TURN_KEY(), String(Number(localStorage.getItem(TURN_KEY()) || 0) + 1));
    return renderQuestions();
  }

  async function render() {
    if (!window.BobApp) return;
    renderConnect().catch(() => {});
    renderQuestions().catch(() => {});
    if (window.BobApp.currentUser?.role === 'admin') return;
    await Promise.all([renderClients(), renderPackages()]);
  }

  window.BobPanel = { render, renderQuestions, nextQuestions };
})();

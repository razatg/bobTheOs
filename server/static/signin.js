// Sign-in methods (server/signin.py). Sign-in screen: SIGN IN WITH GOOGLE, and CONTINUE WITH GOOGLE for an invite to
// a Google client. Dashboard: the Google sign-in app keys. Client overview and ADD CLIENT: password or Google.
(() => {
  const $ = (q) => document.querySelector(q);
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const api = (...args) => window.BobApp.api(...args);
  const note = (root, text, bad) => { const n = root.querySelector('[data-note]'); if (n) { n.textContent = text; n.className = bad ? 'error' : 'admin-note'; } };
  const ERRORS = {
    google: 'GOOGLE SIGN-IN DID NOT COMPLETE. TRY AGAIN.',
    not_set_up: 'GOOGLE SIGN-IN IS NOT SET UP YET. ASK YOUR ADMIN.',
    no_account: "THERE'S NO BOB ACCOUNT FOR THIS GOOGLE ACCOUNT. JOIN WITH AN INVITE CODE FIRST.",
    password_account: 'THIS EMAIL HAS A BOB PASSWORD ACCOUNT: SIGN IN WITH EMAIL AND PASSWORD.',
    password_client: 'THIS INVITE IS FOR A PASSWORD WORKSPACE: JOIN WITH EMAIL AND PASSWORD.',
    domain: 'THIS WORKSPACE ONLY ACCEPTS GOOGLE ACCOUNTS FROM ITS COMPANY DOMAIN.',
    invite: 'THAT INVITE CODE IS NOT VALID ANY MORE. ASK YOUR ADMIN FOR A NEW ONE.',
    suspended: 'THIS ACCOUNT IS SUSPENDED.',
    no_client: "YOU'RE NOT IN ANY WORKSPACE ANY MORE. ASK YOUR ADMIN.",
  };
  const message = (text) => { const m = $('#auth-message'); if (m) m.textContent = text; };

  async function goToGoogle(invite) {
    try {
      const r = await fetch('/auth/google/start', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ invite: invite || '' }) });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(body.detail || 'Google sign-in is not available');
      window.location.assign(body.url);
    } catch (x) { message(String(x.message).toUpperCase()); }
  }

  // The sign-in card shows one view at a time. Before anyone signs in Bob can't know their client, so returning
  // people pick Google (or a password, behind a link); an invite code is entered first and decides the method.
  let googleReady = false;
  const startView = () => (googleReady ? 'choose' : 'password');
  function show(view, text) {
    if (view === 'start') view = startView();
    document.querySelectorAll('[data-auth-view]').forEach((el) => { el.hidden = el.dataset.authView !== view; });
    document.querySelectorAll('[data-google-only]').forEach((el) => { el.hidden = !googleReady; });
    $('#auth-title').textContent = view === 'code' ? 'JOIN A WORKSPACE' : view.startsWith('join') ? $('#auth-title').textContent : 'SIGN IN';
    message(text ?? (view === 'code' ? 'ENTER THE INVITE CODE YOUR ADMIN SENT YOU' : 'ACCESS YOUR BOB WORKSPACE'));
    const first = document.querySelector(`[data-auth-view="${view}"] input`);
    if (first && !window.matchMedia('(pointer: coarse)').matches) first.focus();   // no keyboard pop-up on phones
  }

  async function checkInvite(event) {
    event.preventDefault();
    const code = $('#invite-code').value.trim();
    const button = $('#invite-check-form button.primary-button');
    button.disabled = true;
    try {
      const r = await fetch('/auth/invite/check', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }) });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(body.detail || 'That invite code is not valid');
      $('#auth-title').textContent = `JOIN ${body.client_name}`.toUpperCase();
      if (body.sign_in === 'google') {
        show('join-google', `${body.client_name} signs in with Google${body.domain ? ` (${body.domain} accounts)` : ''}.`.toUpperCase());
      } else {
        show('join-password', `Create your Bob account for ${body.client_name}.`.toUpperCase());
      }
    } catch (x) { message(String(x.message).toUpperCase()); }
    finally { button.disabled = false; }
  }

  async function mountSignInScreen() {
    const params = new URLSearchParams(window.location.search);
    const error = params.get('sign_in_error');
    if (error || params.has('signed_in')) {
      params.delete('sign_in_error'); params.delete('signed_in');
      history.replaceState(null, '', window.location.pathname + (params.toString() ? `?${params}` : ''));
    }
    document.querySelectorAll('[data-auth-go]').forEach((el) => { el.onclick = () => show(el.dataset.authGo); });
    $('#invite-check-form')?.addEventListener('submit', checkInvite);
    $('#google-sign-in')?.addEventListener('click', () => goToGoogle(''));
    $('#google-invite')?.addEventListener('click', () => goToGoogle($('#invite-code').value.trim()));
    $('#open-auth')?.addEventListener('click', () => show('start'));
    let session = {};
    try { session = await (await fetch('/auth/session')).json(); } catch { return; }
    if (session.authenticated) return;
    googleReady = Boolean(session.google_sign_in);
    show(['invite', 'domain', 'password_client'].includes(error) ? 'code' : 'start', error ? (ERRORS[error] || ERRORS.google) : undefined);
    if (error) $('#auth-modal').hidden = false;
  }

  async function renderGlobal(root) {
    if (!root || !window.BobApp) return;
    const d = await api('/api/admin/sign-in');
    root.innerHTML = `<div class="detail-panel"><h3>GOOGLE SIGN-IN</h3>
      <p class="admin-note">For clients that sign in with Google. In Google Cloud, create an OAuth client of type
        <em>Web application</em> and add this authorised redirect URI: <code>${esc(d.redirect_uri)}</code>.
        Bob asks Google only for the person's email; Google Ads access stays a separate step.</p>
      <p>Status: <span class="pill ${d.google_ready ? 'live' : ''}">${d.google_ready ? 'ready' : 'not set up'}</span></p>
      <div class="pkg-row"><label>Client ID <input id="sign-in-client-id" value="${esc(d.client_id)}" placeholder="….apps.googleusercontent.com" size="38"></label>
        <label>Client secret <input id="sign-in-client-secret" type="password" placeholder="${d.google_ready ? 'Saved · leave blank to keep' : 'GOCSPX-…'}" size="24"></label>
        <button id="sign-in-save">SAVE</button></div><p data-note class="admin-note"></p></div>`;
    root.querySelector('#sign-in-save').onclick = async () => {
      try {
        await api('/api/admin/sign-in/google', { method: 'PUT', body: JSON.stringify({
          client_id: root.querySelector('#sign-in-client-id').value, client_secret: root.querySelector('#sign-in-client-secret').value }) });
        await renderGlobal(root); note(root, 'Saved.');
      } catch (x) { note(root, x.message, true); }
    };
  }

  // Client overview: a panel after the BRAIN panel.
  async function renderClient(anchor, clientId) {
    if (!anchor || !window.BobApp || !clientId) return;
    const [d, keys] = await Promise.all([api(`/api/admin/clients/${clientId}`), api('/api/admin/sign-in')]);
    const c = d.client;
    let root = document.getElementById('client-sign-in');
    if (!root) { root = document.createElement('div'); root.id = 'client-sign-in'; anchor.after(root); }
    root.innerHTML = `<div class="detail-panel"><h3>SIGN-IN</h3>
      <p class="admin-note">How people sign in to this client. Each person's account is one or the other, set when they join;
        the method changes only when no one would be locked out.</p>
      <div class="pkg-row"><label>Sign in with <select id="client-sign-in-pick">
          <option value="password" ${c.sign_in !== 'google' ? 'selected' : ''}>Password</option>
          <option value="google" ${c.sign_in === 'google' ? 'selected' : ''}>Google</option></select></label>
        <label>Company email domain <input id="client-sign-in-domain" value="${esc(c.sign_in_domain)}" placeholder="optional, e.g. yourco.com" size="22"></label>
        <button id="client-sign-in-save">SAVE</button></div>
      ${keys.google_ready ? '' : '<p class="admin-note">Google needs its sign-in keys first (dashboard → GOOGLE SIGN-IN).</p>'}
      <p data-note class="admin-note"></p></div>`;
    root.querySelector('#client-sign-in-save').onclick = async () => {
      try {
        await api(`/api/admin/clients/${clientId}`, { method: 'PATCH', body: JSON.stringify({
          name: c.display_name, slug: c.slug, codex_model: c.codex_model || '', scheduling_timezone: c.scheduling_timezone,
          sign_in: root.querySelector('#client-sign-in-pick').value, sign_in_domain: root.querySelector('#client-sign-in-domain').value }) });
        await renderClient(anchor, clientId); note(root, 'Saved.');
      } catch (x) { note(root, x.message, true); }
    };
  }

  // ADD CLIENT: choose the method up front, so the first user gets the right kind of account.
  function mountClientModal() {
    const modal = $('#client-modal'); const form = $('#new-client-form');
    if (!modal || !form) return;
    const sync = () => {
      const identifier = $('#new-client-identifier');
      const adding = identifier && !identifier.disabled;
      let box = $('#new-client-sign-in-box');
      if (!box && identifier) {
        box = document.createElement('div'); box.id = 'new-client-sign-in-box';
        box.innerHTML = `<label>Sign in with<select id="new-client-sign-in"><option value="password">Password</option><option value="google">Google</option></select>
          <small>Google: people sign in with their Google account, no Bob password. Change it later on the client's overview.</small></label>
          <label>Company email domain<input id="new-client-domain" placeholder="optional, e.g. yourco.com"></label>`;
        identifier.closest('label').before(box);
        box.querySelector('#new-client-sign-in').onchange = sync;
      }
      if (!box) return;
      box.hidden = !adding;
      const google = adding && $('#new-client-sign-in').value === 'google';
      $('#new-client-domain').closest('label').hidden = !google;
      const password = $('#new-client-password')?.closest('label');
      if (password) password.hidden = google;
    };
    new MutationObserver(sync).observe(modal, { attributes: true, attributeFilter: ['hidden'] });
    sync();
  }

  mountSignInScreen();
  mountClientModal();
  window.BobSignIn = { renderGlobal, renderClient };
})();

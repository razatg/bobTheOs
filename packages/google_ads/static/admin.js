// Google Ads package admin: app settings (per environment), this client's manager account,
// users' Google sign-in, and Google Ads accounts (resources) with their settings and goals.
// Loaded by the PACKAGES screen; receives helpers from it so it holds no session logic.
(() => {
  window.BobPackageAdmin = window.BobPackageAdmin || {};
  const GOALS = [['installs', 'Installs'], ['in_app_conversions', 'In-app conversions']];
  const NUMBERS = [
    ['cac_ceiling', 'CAC ceiling'], ['bid_budget_change_pct', 'Usual change %'], ['bid_budget_cooldown_days', 'Wait days'],
    ['creative_lookback_days', 'Creative lookback days'], ['creative_min_impressions', 'Creative min impressions'],
  ];

  window.BobPackageAdmin['google-ads'] = async (root, { clientId, call, esc, status }) => {
    const base = `/api/admin/clients/${clientId}/packages/google-ads`;
    const [data, settings] = await Promise.all([call(base), call('/api/admin/settings')]);
    const app = data.app, mcc = data.manager_account;
    const settingsRow = (a) => `<select data-field="primary_goal">${GOALS.map(([v, l]) => `<option value="${v}" ${a.primary_goal === v ? 'selected' : ''}>${l}</option>`).join('')}</select>
      <input data-field="currency" value="${esc(a.currency || '')}" placeholder="Currency (INR)" size="6">
      ${NUMBERS.map(([k, l]) => `<label>${l}<input data-field="${k}" type="number" step="any" value="${esc(a[k])}" style="width:7em"></label>`).join('')}`;
    const accountRows = data.accounts.map((a) => `<tr data-account="${esc(a.id)}">
      <td><input data-field="account_name" value="${esc(a.account_name)}"><br><input data-field="customer_id" value="${esc(a.customer_id)}" size="12">
        <label><input type="checkbox" data-field="is_active" ${a.is_active ? 'checked' : ''}> ACTIVE</label></td>
      <td>${settingsRow(a)}</td>
      <td><button data-save-account>SAVE</button> <button data-goals>GOALS</button></td></tr>
      <tr data-goals-for="${esc(a.id)}" hidden><td colspan="3"><textarea class="short">${esc(JSON.stringify(a.goals, null, 2))}</textarea><button data-save-goals="${esc(a.id)}">SAVE GOALS</button></td></tr>`).join('');
    const users = data.users.map((u) => `<tr><td>${esc(u.email_or_identifier)}</td><td>${esc(u.google_status.replaceAll('_', ' ').toUpperCase())}</td>
      <td>${u.google_status === 'connected' ? `<button data-reauth="${esc(u.id)}">REQUIRE REAUTH</button>` : ''}</td></tr>`).join('');
    root.innerHTML = `
      <section><h3>GOOGLE ADS APP <span class="pill ${app.configured ? 'live' : ''}">${app.configured ? 'configured' : 'not configured'}</span></h3>
        <p class="admin-note">Bob's Google OAuth app and developer token, once for this environment (${esc(app.environment)}). Every client uses them.</p>
        <div class="pkg-row"><label>OAuth client ID <input id="ga-client-id" value="${esc(app.oauth_client_id)}" size="40"></label></div>
        <div class="pkg-row"><label>OAuth client secret <input id="ga-client-secret" type="password" placeholder="${app.has_oauth_client_secret ? 'Configured · leave blank to keep' : 'Required'}"></label>
          <label>Developer token <input id="ga-developer-token" type="password" placeholder="${app.has_developer_token ? 'Configured · leave blank to keep' : 'Required'}"></label></div>
        <div class="pkg-row"><button id="ga-save-app">SAVE APP SETTINGS</button><button id="ga-test-app">TEST APPLICATION</button></div>
        <div id="ga-test-results" class="admin-note"></div>
        <p>Redirect URI to register in Google Cloud: <code>${esc(app.redirect_uri)}</code></p>
        <div class="pkg-row"><label>Bob base URL (all packages) <input id="ga-base-url" value="${esc(settings.base_url)}" size="40"></label><button id="ga-save-base">SAVE BASE URL</button></div></section>
      <section><h3>THIS CLIENT'S MANAGER ACCOUNT</h3>
        <div class="pkg-row"><label>MCC name <input id="ga-mcc-name" value="${esc(mcc.mcc_name)}"></label><label>MCC ID <input id="ga-mcc-id" value="${esc(mcc.mcc_id)}" placeholder="123-456-7890"></label><button id="ga-save-mcc">SAVE</button></div></section>
      <section><h3>THIS CLIENT'S GOOGLE SIGN-INS</h3><p class="admin-note">Each user signs in with their own Google account from chat ("Set me up").</p>
        ${users ? `<table><tr><th>User</th><th>Google</th><th></th></tr>${users}</table>` : '<p class="admin-note">No users yet.</p>'}</section>
      <section><h3>THIS CLIENT'S GOOGLE ADS ACCOUNTS</h3><p class="admin-note">Each account is a resource. Give users access under CLIENTS → USERS & ACCESS or below in RESOURCES & ACCESS.</p>
        ${accountRows ? `<table><tr><th>Account</th><th>Settings</th><th></th></tr>${accountRows}</table>` : '<p class="admin-note">No accounts yet.</p>'}
        <h4>ADD AN ACCOUNT</h4><div class="pkg-row" data-new-account><input data-field="account_name" placeholder="Account name"><input data-field="customer_id" placeholder="123-456-7890">${settingsRow({ primary_goal: 'in_app_conversions', cac_ceiling: 200, bid_budget_change_pct: 10, bid_budget_cooldown_days: 14, creative_lookback_days: 15, creative_min_impressions: 50000 })}<button id="ga-add-account">+ ADD ACCOUNT</button></div></section>`;

    const values = (scope) => Object.fromEntries([...scope.querySelectorAll('[data-field]')].map((el) => {
      const key = el.dataset.field;
      if (el.type === 'checkbox') return [key, el.checked];
      if (el.type === 'number') return [key, Number(el.value)];
      return [key, el.value];
    }));
    const act = async (done, fn) => { try { await fn(); status(done); await window.BobPackageAdmin['google-ads'](root, { clientId, call, esc, status }); } catch (x) { status(x.message, true); } };
    root.querySelector('#ga-save-app').onclick = () => act('App settings saved.', () => call('/api/admin/packages/google-ads/app', { method: 'PUT', json: {
      client_id: root.querySelector('#ga-client-id').value, client_secret: root.querySelector('#ga-client-secret').value,
      developer_token: root.querySelector('#ga-developer-token').value } }));
    root.querySelector('#ga-test-app').onclick = async () => {
      try { const r = await call('/api/admin/packages/google-ads/app/test', { method: 'POST' });
        root.querySelector('#ga-test-results').innerHTML = `<strong>${esc(r.status.replaceAll('_', ' ').toUpperCase())}</strong> ${esc(r.message)}` + r.checks.map((c) => `<div>${c.ok ? '✓' : '✗'} ${esc(c.name)}</div>`).join('');
      } catch (x) { status(x.message, true); }
    };
    root.querySelector('#ga-save-base').onclick = () => act('Base URL saved.', () => call('/api/admin/settings', { method: 'PUT', json: { base_url: root.querySelector('#ga-base-url').value } }));
    root.querySelector('#ga-save-mcc').onclick = () => act('Manager account saved.', () => call(`${base}/manager-account`, { method: 'PUT', json: {
      mcc_name: root.querySelector('#ga-mcc-name').value, mcc_id: root.querySelector('#ga-mcc-id').value } }));
    root.querySelectorAll('[data-reauth]').forEach((b) => { b.onclick = () => act('Re-authorisation required.', () => call(`${base}/users/${b.dataset.reauth}/reauth`, { method: 'POST' })); });
    root.querySelectorAll('[data-save-account]').forEach((b) => {
      const row = b.closest('[data-account]');
      b.onclick = () => act('Account saved.', () => call(`${base}/accounts/${row.dataset.account}`, { method: 'PATCH', json: values(row) }));
    });
    root.querySelectorAll('[data-goals]').forEach((b) => {
      const id = b.closest('[data-account]').dataset.account;
      b.onclick = () => { const row = root.querySelector(`[data-goals-for="${id}"]`); row.hidden = !row.hidden; };
    });
    root.querySelectorAll('[data-save-goals]').forEach((b) => {
      b.onclick = () => act('Goals saved.', () => {
        let goals;
        try { goals = JSON.parse(b.previousElementSibling.value); } catch (_) { throw new Error('Goals must be valid JSON'); }
        return call(`${base}/accounts/${b.dataset.saveGoals}/goals`, { method: 'PUT', json: goals });
      });
    });
    root.querySelector('#ga-add-account').onclick = () => act('Account added. Give users access to it under USERS & ACCESS.',
      () => call(`${base}/accounts`, { method: 'POST', json: values(root.querySelector('[data-new-account]')) }));
  };
})();

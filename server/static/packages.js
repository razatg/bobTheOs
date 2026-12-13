// Packages in the admin.
//   PLUGINS screen (global): one row per plugin. Plugins arrive through chat (Plugin Builder: a zip or a
//     GitHub link); here the Admin reviews one, works through its SETUP NEEDED list, approves it (an
//     update replaces what was live) or deletes it. Built-in plugins show their global settings.
//   Client page → PACKAGES tab (window.BobPackages.renderClientPackages): switch packages on for the
//     client and set them up for it (Google Ads manager account and accounts; an uploaded package's
//     resources and their data). Access per user is on the client's USERS & ACCESS tab.
(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  let token = null, selectedPackage = null;

  async function csrfToken() {
    if (!token) token = (await (await fetch('/auth/session', { credentials: 'same-origin' })).json()).csrf;
    return token;
  }
  async function call(path, opts = {}) {
    const headers = { 'X-CSRF-Token': await csrfToken(), ...(opts.headers || {}) };
    if (opts.json !== undefined) { headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(opts.json); }
    const response = await fetch(path, { credentials: 'same-origin', method: opts.method || 'GET', headers, body: opts.body });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `request failed (${response.status})`);
    return data;
  }
  const upload = (path, file) => call(`${path}?filename=${encodeURIComponent(file.name)}`, { method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' } });
  // A plugin's shown name (the Admin's RENAME), with its id in grey when they differ.
  const shown = (p) => `${esc(p.label || p.name)}${p.label && p.label !== p.name ? ` <small class="admin-note">${esc(p.name)}</small>` : ''}`;
  const statusIn = (id) => (msg, bad = false) => { const el = document.getElementById(id); if (el) { el.textContent = msg; el.style.color = bad ? 'var(--red, #ff6b6b)' : 'var(--green)'; } };
  const status = statusIn('pkg-status');
  const list = (items) => (items?.length ? `<ul>${items.map((i) => `<li>${esc(i)}</li>`).join('')}</ul>` : '<p class="admin-note">None.</p>');
  const STYLE = `<style>
    .pkg-area section{border:1px solid var(--line);background:var(--surface);padding:16px;margin:14px 0}
    .pkg-area h3{margin:0 0 10px}
    .pkg-area .pkg-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:6px 0}
    .pkg-area .pkg-list button{display:block;width:100%;text-align:left;margin:4px 0}
    .pkg-area .pill{border:1px solid var(--line);padding:1px 8px;font-size:11px;text-transform:uppercase}
    .pkg-area .pill.live{border-color:var(--green);color:var(--green)}
    .pkg-area .pill.tested{color:#f0c674}
    .pkg-area .error{color:var(--red,#ff6b6b)} .pkg-area .warning{color:#f0c674}
    .pkg-area textarea{width:100%;min-height:220px;font-family:inherit;background:var(--bg,#000);color:inherit;border:1px solid var(--line)}
    .pkg-area textarea.short{min-height:110px}
    .pkg-area .pkg-export{border:1px solid var(--line);padding:6px 12px;color:inherit;text-decoration:none} .pkg-area pre.pkg-review{max-height:none;font-size:13px} .pkg-area pre{white-space:pre-wrap;max-height:220px;overflow:auto;border:1px solid var(--line);padding:8px;font-size:12px}
    .pkg-area table{border-collapse:collapse;width:100%} .pkg-area td,.pkg-area th{border-bottom:1px solid var(--line);padding:6px;text-align:left;vertical-align:top}
  </style>`;

  // ---------------------------------------------------------------- global PACKAGES screen
  function mount() {
    const nav = $('#admin-nav');
    if (!nav || $('#admin-packages')) return;
    const tab = document.createElement('button');
    tab.className = 'tab admin-nav-tab'; tab.dataset.adminView = 'packages'; tab.textContent = 'PLUGINS';
    nav.append(tab);
    tab.onclick = () => {
      document.querySelectorAll('.admin-screen').forEach((x) => { x.hidden = true; });
      document.querySelectorAll('.admin-nav-tab').forEach((x) => x.classList.toggle('active', x === tab));
      $('#admin-packages').hidden = false;
      refresh().catch((x) => status(x.message, true));
    };
    const screen = document.createElement('div');
    screen.id = 'admin-packages'; screen.className = 'admin-screen pkg-area'; screen.hidden = true;
    screen.innerHTML = `${STYLE}
      <div class="admin-heading"><div><h2>ADMIN // PLUGINS</h2>
        <p class="admin-note">The plugins Bob can use, shared by every client. People add one in a chat with Plugin Builder (attach a zip, or give a GitHub link; Admins can too). Open a plugin to see what it needs: work through SETUP NEEDED, then approve it. An update to a plugin replaces it when you approve the update.</p></div></div>
      <div id="pkg-status" class="admin-status"></div>
      <section><h3>PLUGINS</h3><div id="pkg-list" class="pkg-list"><div class="admin-note">No plugins yet.</div></div></section>
      <div id="pkg-detail"></div>
      <section><h3>APPROVED LIBRARIES</h3><p class="admin-note">Python libraries plugins may install beyond those Bob already has. Installs use pre-built packages only. Add one only when someone asks for it.</p>
        <p id="pkg-libraries-listed" class="admin-note"></p>
        <div class="pkg-row"><input id="pkg-libraries" placeholder="Approved by you, comma separated, e.g. statsmodels"><button id="pkg-libraries-save">SAVE</button><span id="pkg-libraries-status" class="admin-note"></span></div></section>`;
    $('#admin .admin-shell')?.append(screen);
    const showLibraries = (l) => { $('#pkg-libraries-listed').textContent = `Bob's list: ${l.listed.join(', ')}`; $('#pkg-libraries').value = l.approved.join(', '); };
    call('/api/admin/libraries').then(showLibraries).catch(() => {});
    $('#pkg-libraries-save').onclick = async () => {
      const note = $('#pkg-libraries-status');
      try { showLibraries(await call('/api/admin/libraries', { method: 'PUT', json: { approved: $('#pkg-libraries').value.split(',') } })); note.textContent = 'Saved.'; await refresh(); }
      catch (x) { note.textContent = x.message; }
    };
  }

  async function refresh() {
    const packages = await call('/api/admin/packages');
    // One row per plugin: what to review is the newest copy (an update waiting, or the live one). The list
    // comes newest first for each name.
    const rows = packages.filter((p, i) => packages.findIndex((q) => q.name === p.name) === i);
    const waiting = (p) => p.status !== 'live' && packages.some((q) => q.name === p.name && q.status === 'live');
    const todo = (p) => (p.setup || []).filter((x) => !x.done).length;
    $('#pkg-list').innerHTML = rows.map((p) => `<button data-pkg="${esc(p.id)}">${shown(p)} <span class="pill ${esc(p.status)}">${esc(waiting(p) ? 'update waiting' : p.status)}</span>${p.origin === 'built-in' ? ' <span class="pill">built-in</span>' : ''}${todo(p) ? ` <span class="pill warning">${todo(p)} to do</span>` : ''}</button>`).join('');
    $('#pkg-list').querySelectorAll('[data-pkg]').forEach((b) => { b.onclick = () => { selectedPackage = b.dataset.pkg; renderPackage(packages.find((p) => p.id === selectedPackage)); }; });
    renderPackage(packages.find((p) => p.id === selectedPackage));
  }

  // Bob's review summary (written from the code at submit) and, for an update, the files that changed.
  function reviewBox(p) {
    const c = p.changes;
    const changed = c ? `<h4>CHANGED SINCE THE APPROVED VERSION</h4>${[['Added', c.added], ['Changed', c.changed], ['Removed', c.removed]]
      .filter(([, files]) => files.length).map(([label, files]) => `<p><strong>${label}:</strong> ${files.map(esc).join(', ')}</p>`).join('') || '<p class="admin-note">No file changes.</p>'}` : '';
    const review = p.review ? `<h4>REVIEW · WRITTEN BY BOB FROM THE CODE</h4><pre class="pkg-review">${esc(p.review)}</pre><p class="admin-note">Check anything that surprises you against the files, or ask the builder.</p>` : '';
    return review + changed;
  }

  function renderPackage(p) {
    const target = $('#pkg-detail');
    if (!p) { target.innerHTML = ''; return; }
    const builtIn = p.origin === 'built-in', s = p.summary;
    const findings = p.findings.length ? `<ul>${p.findings.map((f) => `<li class="${esc(f.level)}">${esc(f.level.toUpperCase())}: ${esc(f.message)}</li>`).join('')}</ul>` : '<p class="admin-note">No problems found.</p>';
    const inputs = s ? s.inputs.map((i) => `<tr><td>${esc(i.name)}</td><td>${esc(i.description)}</td><td>${p.sample_inputs.includes(i.name) ? 'uploaded' : '<span class="error">missing</span>'}</td><td><input type="file" data-sample="${esc(i.name)}"></td></tr>`).join('') : '';
    const results = p.test?.results ? p.test.results.map((r) => `<p>${esc(r.command)}: ${r.exit_code === 0 ? 'OK' : `<span class="error">failed (exit ${r.exit_code})</span>`}</p><pre>${esc((r.output || '').slice(0, 1500))}${r.error ? '\n' + esc(r.error.slice(-1500)) : ''}</pre>`).join('') : '<p class="admin-note">Not tested yet.</p>';
    const libraries = p.environment?.installed ? Object.entries(p.environment.installed).map(([k, v]) => `${k} ${v}`).join(', ') : (s?.python || []).join(', ');
    const editable = !builtIn && p.status !== 'live';
    const setup = p.setup || [];
    const setupBox = builtIn || !setup.length ? '' : `<h4>SETUP NEEDED · ${setup.filter((x) => x.done).length} of ${setup.length} done</h4><ul>${setup.map((x) => `<li>${x.done ? '☑' : '☐'} ${esc(x.label)}${x.hint ? `<br><span class="admin-note">${esc(x.hint)}</span>` : ''}</li>`).join('')}</ul>`;
    target.innerHTML = `
      <section><h3>${shown(p)} <span class="pill ${esc(p.status)}">${esc(p.status)}</span>${builtIn ? ' <span class="pill">built-in</span>' : ''}</h3>
        <div class="pkg-row"><input id="pkg-label" value="${esc(p.label || p.name)}" maxlength="40" aria-label="Name people see"><button id="pkg-rename">RENAME</button><span class="admin-note">The name people see. Its id stays <code>${esc(p.name)}</code>.</span></div>${p.source ? `<p class="admin-note">From ${esc(p.source)}</p>` : ''}${reviewBox(p)}${setupBox}${list(p.notes)}
        <h4>WHAT IT IS FOR</h4><p>${esc(s?.use_when || 'The manifest has errors; fix it below.')}</p>
        <h4>CHECKS</h4>${findings}
        ${builtIn ? '' : `<h4>FILES</h4><div class="pkg-row" style="align-items:start"><div><strong>Kept</strong>${list(p.files.kept)}</div><div><strong>Ignored</strong>${list(p.files.ignored)}</div><div><strong>Data offered as inputs</strong>${list(p.files.inputs)}</div></div>`}
        <h4>COMMANDS</h4>${s ? list(Object.entries(s.commands).map(([k, v]) => `${k}: ${v}`)) : ''}
        <h4>LIBRARIES</h4><p>${esc(libraries || 'None')}</p>
        ${builtIn || !inputs ? '' : `<h4>TEST INPUTS</h4><table><tr><th>Input</th><th>Description</th><th>Test file</th><th>Replace</th></tr>${inputs}</table>`}
        <h4>PACKAGE.YAML</h4><textarea id="pkg-manifest" ${editable ? '' : 'readonly'}>${esc(p.manifest_yaml)}</textarea>
        <h4>TEST QUESTIONS (one per line; ask them in chat once live)</h4><textarea id="pkg-questions" class="short" ${editable ? '' : 'readonly'}>${esc(p.questions.join('\n'))}</textarea>
        <div class="pkg-row">${editable ? '<button id="pkg-save">SAVE</button>' : ''}
          ${builtIn || p.status === 'live' ? '' : p.can_test ? '<button id="pkg-test">RUN TEST</button>' : '<button disabled title="Fix the errors under CHECKS first">RUN TEST</button><span class="admin-note">Fix the errors under CHECKS, then SAVE, to run it.</span>'}
          ${p.status === 'tested' && !p.personal ? '<button id="pkg-publish">GO LIVE</button>' : ''}
          ${p.personal && ['personal', 'tested'].includes(p.status) ? '<button id="pkg-share">APPROVE FOR CLIENT</button>' : ''}
          ${builtIn ? '' : `<a class="pkg-export" href="/api/admin/packages/${esc(p.id)}/export" download="${esc(p.name)}.zip">EXPORT ZIP</a>`}
          ${builtIn ? '' : '<button id="pkg-delete" class="danger">DELETE PLUGIN</button>'}</div>
        ${builtIn ? '' : '<label id="pkg-door-row" class="admin-note" hidden><input type="checkbox" id="pkg-door"> Offer in bob-growth-os (people using Bob from their own Claude or Codex). Switch it off for a plugin whose output only makes sense in Bob, such as images or video.</label><div id="pkg-reports" hidden></div>'}
        ${p.personal ? `<p class="admin-note">From ${esc(p.personal.author)} for ${esc(p.personal.client)}: ${esc(p.personal.summary)}. ${p.status === 'personal' ? 'Until you approve it, only they can use it, with no internet or keys. ' : ''}Approving it makes it live, replaces any earlier copy and switches it on for that client.</p>` : ''}
        ${builtIn ? '' : `<h4>TEST RESULTS</h4>${results}`}</section>
      <div id="pkg-sign-in-app"></div>`;
    // Built-in plugins can be renamed too, so this is wired before their early return.
    $('#pkg-rename').onclick = () => act(`Renamed: people now see ${$('#pkg-label').value.trim() || p.name}.`, () => call(
      `/api/admin/plugins/${encodeURIComponent(p.name)}/label`, { method: 'PUT', json: { label: $('#pkg-label').value } }));
    if (s?.sign_in) signInApp(p.name, $('#pkg-sign-in-app')).catch((x) => status(x.message, true));
    if (builtIn) return;
    const base = `/api/admin/packages/${p.id}`;
    call(`/api/admin/plugins/${encodeURIComponent(p.name)}/door`).then((door) => {   // once Bob has a public address
      if (!door.available || !$('#pkg-door')) return;
      $('#pkg-door-row').hidden = false;
      $('#pkg-door').checked = door.offered;
      $('#pkg-door').onchange = (e) => act(e.target.checked ? 'Offered in bob-growth-os.' : 'Kept in Bob: bob-growth-os no longer offers it.',
        () => call(`/api/admin/plugins/${encodeURIComponent(p.name)}/door`, { method: 'PUT', json: { enabled: e.target.checked } }));
    }).catch(() => {});
    // Problems people's AIs reported about this plugin through the door (server.door.tools, bob_report_problem).
    call(`/api/admin/plugins/${encodeURIComponent(p.name)}/reports`).then((reports) => {
      if (!reports.length || !$('#pkg-reports')) return;
      $('#pkg-reports').hidden = false;
      $('#pkg-reports').innerHTML = `<h4>REPORTED PROBLEMS (${reports.length})</h4>` + reports.map((r) =>
        `<div class="admin-note"><b>${esc(r.person)}</b> · ${esc(r.client)} · ${esc(new Date(r.created_at * 1000).toLocaleString())}`
        + `${r.command ? ` · <code>${esc(r.command)}</code>` : ''}<br>${esc(r.what)}${r.expected ? `<br>Expected: ${esc(r.expected)}` : ''}</div>`).join('');
    }).catch(() => {});
    // Saving runs its check straight away when the label has no errors, so the next step is approving it.
    $('#pkg-save') && ($('#pkg-save').onclick = () => act('Saved. Its check result is below.', async () => {
      const saved = await call(base, { method: 'PUT', json: { manifest_yaml: $('#pkg-manifest').value, questions: $('#pkg-questions').value.split('\n') } });
      if (saved.can_test) { status('Saved. Installing libraries and running its check…'); await call(`${base}/test`, { method: 'POST' }); }
    }));
    $('#pkg-test') && ($('#pkg-test').onclick = () => { status('Installing libraries and running every command on the test inputs…'); act('Test finished.', () => call(`${base}/test`, { method: 'POST' })); });
    $('#pkg-share') && ($('#pkg-share').onclick = () => act('Approved: it is switched on for that client. Enter any keys on the client\'s PLUGINS tab.', () => call(`${base}/share`, { method: 'POST' })));
    $('#pkg-delete') && ($('#pkg-delete').onclick = async () => {
      try {
        const g = await call(`${base}/delete`);
        const what = [`${g.name} (${g.copies} cop${g.copies === 1 ? 'y' : 'ies'})`, g.clients.length ? `switched on for: ${g.clients.join(', ')}` : '',
          g.resources.length ? `resources and their files: ${g.resources.join(', ')}` : '', g.connected_clients ? `keys entered for ${g.connected_clients} client(s)` : '',
          g.ticked_users ? `${g.ticked_users} ticked user(s)` : ''].filter(Boolean).join('\n- ');
        if (!confirm(`Delete this plugin everywhere? This cannot be undone.\n- ${what}\nWiki pages it made stay.`)) return;
        await call(base, { method: 'DELETE' }); selectedPackage = null; status(`Deleted ${g.name}.`); await refresh();
      } catch (x) { status(x.message, true); }
    });
    $('#pkg-publish') && ($('#pkg-publish').onclick = () => act('Live. Switch it on for a client on that client\'s PLUGINS tab.', () => call(`${base}/publish`, { method: 'POST' })));
    target.querySelectorAll('[data-sample]').forEach((input) => { input.onchange = () => act('Test file replaced.', () => upload(`${base}/sample-inputs/${input.dataset.sample}`, input.files[0])); });
  }

  // A plugin that signs each user in: Bob's app with its service, entered once for this environment.
  async function signInApp(name, root) {
    const path = `/api/admin/plugins/${encodeURIComponent(name)}/sign-in-app`;
    const [app, settings] = await Promise.all([call(path), call('/api/admin/settings')]);
    const field = (f) => `<label>${esc(f.label)} <input data-app-field="${esc(f.name)}" ${f.secret ? `type="password" placeholder="${f.saved ? 'Saved · leave blank to keep' : 'Required'}"` : `value="${esc(f.value)}" size="40"`}></label>`;
    root.innerHTML = `<section><h3>SIGN-IN APP <span class="pill ${app.configured ? 'live' : ''}">${app.configured ? 'set up' : 'not set up'}</span></h3>
      <p class="admin-note">Each person signs in to ${esc(name)} themselves. First enter Bob's app with that service, once for this environment (${esc(app.environment)}).</p>
      <div class="pkg-row">${app.fields.map(field).join('')}</div>
      <div class="pkg-row"><button id="pkg-save-sign-in-app">SAVE APP</button></div>
      <p>Address to register with the service: <code>${esc(app.redirect_uri)}</code></p>
      <div class="pkg-row"><label>Bob base URL (all plugins) <input id="pkg-base-url" value="${esc(settings.base_url)}" size="40"></label><button id="pkg-save-base">SAVE BASE URL</button></div></section>`;
    const again = (done, fn) => async () => { try { await fn(); status(done); await signInApp(name, root); } catch (x) { status(x.message, true); } };
    root.querySelector('#pkg-save-sign-in-app').onclick = again('App saved.', () => call(path, { method: 'PUT', json: {
      values: Object.fromEntries([...root.querySelectorAll('[data-app-field]')].map((el) => [el.dataset.appField, el.value])) } }));
    root.querySelector('#pkg-save-base').onclick = again('Base URL saved.', () => call('/api/admin/settings', { method: 'PUT', json: { base_url: root.querySelector('#pkg-base-url').value } }));
  }

  async function act(done, fn) {
    try { await fn(); status(done); await refresh(); } catch (x) { status(x.message, true); }
  }

  // ---------------------------------------------------------------- client page → PACKAGES tab
  async function renderClientPackages(container, clientId) {
    const clientStatus = statusIn('client-pkg-status');
    const packages = await call(`/api/admin/clients/${clientId}/packages`);
    container.classList.add('pkg-area');
    container.innerHTML = `${STYLE}<div id="client-pkg-status" class="admin-status"></div>` + (packages.length ? packages.map((p) => `
      <section data-client-package="${esc(p.name)}"><div class="pkg-row" style="justify-content:space-between">
        <h3>${shown(p)} <span class="pill">${esc(p.origin)}</span></h3>
        ${p.status === 'live' ? `<label><input type="checkbox" data-enable="${esc(p.name)}" ${p.enabled ? 'checked' : ''}> USE FOR THIS CLIENT</label>` : `<span class="pill ${esc(p.status)}">${esc(p.status)}</span>`}</div>
        <p class="admin-note">${esc(p.use_when)}</p>
        <div data-client-setup="${esc(p.name)}">${p.status !== 'live' ? `<p class="warning">Not approved yet. Open PLUGINS → ${esc(p.label || p.name)} and work through SETUP NEEDED: its check must pass, then approve it there. It is then switched on here, and you enter its keys on this tab.</p>` : p.enabled ? '' : '<p class="admin-note">Switched off. Switch it on to set it up for this client.</p>'}</div></section>`).join('')
      : '<p class="admin-note">No live plugins yet. Upload or put one live on the PLUGINS screen.</p>');
    const again = () => renderClientPackages(container, clientId);
    container.querySelectorAll('[data-enable]').forEach((box) => {
      box.onchange = async () => {
        try { await call(`/api/admin/clients/${clientId}/packages/${box.dataset.enable}/enabled`, { method: 'PUT', json: { enabled: box.checked } }); await again(); }
        catch (x) { clientStatus(x.message, true); box.checked = !box.checked; }
      };
    });
    for (const p of packages.filter((x) => x.enabled && x.status === 'live')) {
      const holder = container.querySelector(`[data-client-setup="${CSS.escape(p.name)}"]`);
      renderUploadedSetup(holder, p, clientId, clientStatus, again);
    }
  }

  // Settings drawn from what the plugin declares: per resource (resource_settings) or per client (client_settings).
  function settingsForm(specs, values, setNames, id) {
    if (!specs.length) return '';
    const field = (s) => {
      const value = values[s.name] ?? '';
      const set = setNames.includes(s.name);
      const input = s.choices
        ? `<select data-setting="${esc(s.name)}">${s.choices.map((c) => `<option value="${esc(c)}" ${String(value) === c ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select>`
        : `<input data-setting="${esc(s.name)}" ${s.type === 'number' ? 'inputmode="decimal"' : ''} value="${esc(String(value))}" placeholder="${s.default != null ? 'default ' + esc(String(s.default)) : 'not set'}">`;
      return `<label>${esc(s.label)}${set ? '' : ' <span class="admin-note">(default)</span>'}${input}</label>`;
    };
    return `<div class="pkg-row" data-settings-for="${esc(id)}">${specs.map(field).join('')}<button data-save-settings="${esc(id)}">SAVE SETTINGS</button></div>`;
  }

  // What the client wants from one resource, the same shape for every plugin (Bob's decision review reads it).
  function goalsForm(r) {
    return `<details><summary>GOALS</summary><textarea class="short" data-goals-for="${esc(r.id)}">${esc(JSON.stringify(r.goals || {}, null, 2))}</textarea>
      <button data-save-goals="${esc(r.id)}">SAVE GOALS</button></details>`;
  }

  function renderUploadedSetup(holder, p, clientId, clientStatus, again) {
    const hasSettings = (p.resource_settings || []).length > 0;
    const rows = p.resources.map((r) => `<tr data-resource-row="${esc(r.id)}"><td><input data-resource-name value="${esc(r.name)}"><br><label class="admin-note">id <input data-resource-id value="${esc(r.external_id)}" title="Correct a mistyped id; its wiki and decisions move with it"></label>
        <label><input type="checkbox" data-resource-active ${r.is_active ? 'checked' : ''}> ACTIVE</label> <button data-save-resource="${esc(r.id)}">SAVE</button>
        <button class="danger" data-delete-resource="${esc(r.id)}" data-resource-label="${esc(r.name)}">DELETE</button></td>
      <td>${p.inputs.map((i) => `<div>${esc(i.name)}: ${esc((r.inputs[i.name] || ['missing']).join(', '))} <input type="file" data-res="${esc(r.id)}" data-input="${esc(i.name)}"></div>`).join('') || 'No data needed'}</td>
      <td>${hasSettings ? settingsForm(p.resource_settings, r.settings, r.set_settings || [], r.id) : ''}${goalsForm(r)}</td></tr>`).join('');
    const shared = p.client_settings || [];
    const clientForm = shared.length ? `<h4>FOR THE WHOLE CLIENT</h4>${settingsForm(shared, p.client_values || {}, p.client_set || [], 'client')}` : '';
    const secrets = Object.entries(p.secrets || {});
    const connected = secrets.length && secrets.every(([k]) => (p.connected || []).includes(k));
    const connectionForm = secrets.length ? `<h4>CONNECTION</h4><p class="admin-note">Secrets this plugin needs for this client. Bob never sees them; only the plugin's own runs get them.</p>
      <div class="pkg-row">${secrets.map(([k, label]) => `<label>${esc(label)}${(p.secret_help || {})[k] ? `<br><span class="admin-note">Get it from: ${esc(p.secret_help[k])}</span>` : ''}<input type="password" data-secret="${esc(k)}" placeholder="${(p.connected || []).includes(k) ? 'Saved · leave blank to keep' : 'Paste it here'}"></label>`).join('')}
      <button data-save-connection>SAVE</button><span class="pill">${connected ? 'CONNECTED' : 'NOT CONNECTED'}</span></div>` : '';
    if (p.needs_resources === false) {
      holder.innerHTML = connectionForm + clientForm + '<p class="admin-note">Needs no resources: once it is switched on (and connected), everyone in this client can use it.</p>';
      wireClientSettings(holder, p, clientId, again, clientStatus);
      const saveOnly = holder.querySelector('[data-save-connection]');
      if (saveOnly) saveOnly.onclick = async () => { try { await call(`/api/admin/clients/${clientId}/packages/${p.name}/connection`, {
        method: 'PUT', json: { secrets: Object.fromEntries([...holder.querySelectorAll('[data-secret]')].map((i) => [i.dataset.secret, i.value])) } }); await again(); statusIn('client-pkg-status')('Connection saved.'); } catch (x) { clientStatus(x.message, true); } };
      return;
    }
    holder.innerHTML = connectionForm + clientForm + `<h4>RESOURCES</h4><p class="admin-note">A resource holds this client's own data for the plugin. New resources start with the plugin's test files; replace them below. Give users access on USERS & ACCESS.</p>
      ${rows ? `<table><tr><th>Resource</th><th>Data</th><th>Settings and goals</th></tr>${rows}</table>` : '<p class="admin-note">No resources yet.</p>'}
      <div class="pkg-row"><input data-new-resource placeholder="Resource name, e.g. Funnel – India"><input data-new-resource-id placeholder="${esc((p.resource_id || {}).label || 'Its own id, if it has one (e.g. an ad account id)')}"><button data-create-resource>+ ADD RESOURCE</button></div>`;
    const act = async (done, fn) => { try { await fn(); await again(); statusIn('client-pkg-status')(done); } catch (x) { clientStatus(x.message, true); } };
    const save = holder.querySelector('[data-save-connection]');
    if (save) save.onclick = () => act('Connection saved.', () => call(`/api/admin/clients/${clientId}/packages/${p.name}/connection`, {
      method: 'PUT', json: { secrets: Object.fromEntries([...holder.querySelectorAll('[data-secret]')].map((i) => [i.dataset.secret, i.value])) } }));
    holder.querySelector('[data-create-resource]').onclick = () => act('Resource created.', () => call(`/api/admin/clients/${clientId}/resources`, {
      method: 'POST', json: { package_name: p.name, name: holder.querySelector('[data-new-resource]').value, external_id: holder.querySelector('[data-new-resource-id]').value } }));
    wireClientSettings(holder, p, clientId, again, clientStatus);
    holder.querySelectorAll('[data-save-resource]').forEach((button) => {
      const row = button.closest('[data-resource-row]');
      button.onclick = () => act('Saved.', () => call(`/api/admin/clients/${clientId}/resources/${button.dataset.saveResource}`, {
        method: 'PATCH', json: { name: row.querySelector('[data-resource-name]').value, is_active: row.querySelector('[data-resource-active]').checked,
          external_id: row.querySelector('[data-resource-id]').value } }));
    });
    holder.querySelectorAll('[data-delete-resource]').forEach((button) => {
      button.onclick = () => {
        const name = button.dataset.resourceLabel;
        if (!confirm(`Delete ${name}? Its settings, goals and who may open it are removed, and its chats lose it. Its wiki and data are kept: adding it again with the same id finds them.`)) return;
        act(`${name} deleted.`, () => call(`/api/admin/clients/${clientId}/resources/${button.dataset.deleteResource}`, { method: 'DELETE' }));
      };
    });
    holder.querySelectorAll('[data-save-goals]').forEach((button) => {
      button.onclick = () => act('Goals saved.', () => {
        let goals;
        try { goals = JSON.parse(holder.querySelector(`[data-goals-for="${CSS.escape(button.dataset.saveGoals)}"]`).value); } catch (_) { throw new Error('Goals must be valid JSON'); }
        return call(`/api/admin/clients/${clientId}/resources/${button.dataset.saveGoals}/goals`, { method: 'PUT', json: goals });
      });
    });
    holder.querySelectorAll('[data-save-settings]:not([data-save-settings="client"])').forEach((button) => {
      const form = holder.querySelector(`[data-settings-for="${CSS.escape(button.dataset.saveSettings)}"]`);
      button.onclick = () => act('Settings saved. Runs use them from the next one on.', () => call(`/api/admin/clients/${clientId}/resources/${button.dataset.saveSettings}/settings`, {
        method: 'PUT', json: { settings: Object.fromEntries([...form.querySelectorAll('[data-setting]')].map((i) => [i.dataset.setting, i.value])) } }));
    });
    holder.querySelectorAll('[data-input]').forEach((input) => {
      input.onchange = () => act('Data uploaded.', () => upload(`/api/admin/clients/${clientId}/resources/${input.dataset.res}/inputs/${input.dataset.input}`, input.files[0]));
    });
  }

  function wireClientSettings(holder, p, clientId, again, clientStatus) {
    const button = holder.querySelector('[data-save-settings="client"]');
    if (!button) return;
    const form = holder.querySelector('[data-settings-for="client"]');
    button.onclick = async () => {
      try {
        await call(`/api/admin/clients/${clientId}/packages/${p.name}/settings`, { method: 'PUT', json: {
          settings: Object.fromEntries([...form.querySelectorAll('[data-setting]')].map((i) => [i.dataset.setting, i.value])) } });
        await again(); statusIn('client-pkg-status')('Saved for the whole client. Runs use it from the next one on.');
      } catch (x) { clientStatus(x.message, true); }
    };
  }

  window.BobPackages = { renderClientPackages, call };

  function watch() {
    const nav = $('#admin-nav');
    if (!nav) return;
    if (!nav.hidden) mount();
    new MutationObserver(() => { if (!nav.hidden) mount(); }).observe(nav, { attributes: true, attributeFilter: ['hidden'] });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch); else watch();
})();

// Admin → PACKAGES: upload a package folder (zip), review what Bob kept and drafted, test it,
// put it live, then create resources from it, upload their data and grant users access.
(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  let token = null, clientId = null, clients = [], selectedPackage = null;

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
  const status = (msg, bad = false) => { const el = $('#pkg-status'); if (el) { el.textContent = msg; el.style.color = bad ? 'var(--red, #ff6b6b)' : 'var(--green)'; } };

  function mount() {
    const nav = $('#admin-nav');
    if (!nav || $('#admin-packages')) return;
    const tab = document.createElement('button');
    tab.className = 'tab admin-nav-tab'; tab.dataset.adminView = 'packages'; tab.textContent = 'PACKAGES';
    nav.append(tab);
    tab.onclick = () => {
      document.querySelectorAll('.admin-screen').forEach((x) => { x.hidden = true; });
      document.querySelectorAll('.admin-nav-tab').forEach((x) => x.classList.toggle('active', x === tab));
      $('#admin-packages').hidden = false;
      loadClients();
    };
    const screen = document.createElement('div');
    screen.id = 'admin-packages'; screen.className = 'admin-screen'; screen.hidden = true;
    screen.innerHTML = `
      <style>
        #admin-packages section{border:1px solid var(--line);background:var(--surface);padding:16px;margin:14px 0}
        #admin-packages h3{margin:0 0 10px}
        #admin-packages .pkg-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:6px 0}
        #admin-packages .pkg-list button{display:block;width:100%;text-align:left;margin:4px 0}
        #admin-packages .pill{border:1px solid var(--line);padding:1px 8px;font-size:11px;text-transform:uppercase}
        #admin-packages .pill.live{border-color:var(--green);color:var(--green)}
        #admin-packages .pill.tested{color:#f0c674}
        #admin-packages .error{color:var(--red,#ff6b6b)} #admin-packages .warning{color:#f0c674}
        #admin-packages textarea{width:100%;min-height:220px;font-family:inherit;background:var(--bg,#000);color:inherit;border:1px solid var(--line)}
        #admin-packages textarea.short{min-height:110px}
        #admin-packages pre{white-space:pre-wrap;max-height:220px;overflow:auto;border:1px solid var(--line);padding:8px;font-size:12px}
        #admin-packages table{border-collapse:collapse;width:100%} #admin-packages td,#admin-packages th{border-bottom:1px solid var(--line);padding:6px;text-align:left;vertical-align:top}
      </style>
      <div class="admin-heading"><div><h2>ADMIN // PACKAGES</h2>
        <p class="admin-note">Upload a package folder as a .zip. Bob keeps the skills, scripts and AGENTS.md, ignores everything else, and drafts package.yaml if it is missing. Test it, put it live, then create a resource and grant access.</p></div></div>
      <div class="pkg-row"><label>CLIENT <select id="pkg-client"></select></label>
        <input id="pkg-file" type="file" accept=".zip"><button id="pkg-upload">UPLOAD PACKAGE</button></div>
      <div id="pkg-status" class="admin-status"></div>
      <section><h3>PACKAGES</h3><div id="pkg-list" class="pkg-list"><div class="admin-note">No packages yet.</div></div></section>
      <div id="pkg-detail"></div>
      <section><h3>RESOURCES & ACCESS</h3><div id="pkg-resources" class="admin-note">Loading…</div></section>`;
    $('#admin .admin-shell')?.append(screen);
    $('#pkg-client').onchange = () => { clientId = $('#pkg-client').value; selectedPackage = null; refresh(); };
    $('#pkg-upload').onclick = async () => {
      const file = $('#pkg-file').files[0];
      if (!file) return status('Choose a .zip first.', true);
      status('Uploading and checking…');
      try { const pkg = await upload(`/api/admin/clients/${clientId}/packages`, file); selectedPackage = pkg.id; status(`Uploaded ${pkg.name} v${pkg.version}.`); await refresh(); }
      catch (x) { status(x.message, true); }
    };
  }

  async function loadClients() {
    try {
      clients = await call('/api/admin/clients');
      const picker = $('#pkg-client');
      picker.innerHTML = clients.map((c) => `<option value="${esc(c.id)}">${esc(c.display_name)}</option>`).join('');
      clientId = clientId && clients.some((c) => c.id === clientId) ? clientId : clients[0]?.id;
      picker.value = clientId || '';
      await refresh();
    } catch (x) { status(x.message, true); }
  }

  async function refresh() {
    if (!clientId) return;
    const packages = await call(`/api/admin/clients/${clientId}/packages`);
    $('#pkg-list').innerHTML = packages.length ? packages.map((p) => `<button data-pkg="${esc(p.id)}">${esc(p.name)} v${p.version} <span class="pill ${esc(p.status)}">${esc(p.status)}</span>${p.origin === 'built-in' ? ' <span class="pill">built-in</span>' : ''}</button>`).join('') : '<div class="admin-note">No packages yet.</div>';
    $('#pkg-list').querySelectorAll('[data-pkg]').forEach((b) => { b.onclick = () => { selectedPackage = b.dataset.pkg; renderPackage(packages.find((p) => p.id === selectedPackage)); }; });
    renderPackage(packages.find((p) => p.id === selectedPackage));
    await renderResources();
  }

  function list(items) { return items?.length ? `<ul>${items.map((i) => `<li>${esc(i)}</li>`).join('')}</ul>` : '<p class="admin-note">None.</p>'; }

  function renderPackage(p) {
    const target = $('#pkg-detail');
    if (!p) { target.innerHTML = ''; return; }
    const s = p.summary;
    const findings = p.findings.length ? `<ul>${p.findings.map((f) => `<li class="${esc(f.level)}">${esc(f.level.toUpperCase())}: ${esc(f.message)}</li>`).join('')}</ul>` : '<p class="admin-note">No problems found.</p>';
    const inputs = s ? s.inputs.map((i) => `<tr><td>${esc(i.name)}</td><td>${esc(i.description)}</td><td>${p.sample_inputs.includes(i.name) ? 'uploaded' : '<span class="error">missing</span>'}</td><td><input type="file" data-sample="${esc(i.name)}"></td></tr>`).join('') : '';
    const results = p.test?.results ? p.test.results.map((r) => `<p>${esc(r.command)}: ${r.exit_code === 0 ? 'OK' : `<span class="error">failed (exit ${r.exit_code})</span>`}</p><pre>${esc((r.output || '').slice(0, 1500))}${r.error ? '\n' + esc(r.error.slice(-1500)) : ''}</pre>`).join('') : '<p class="admin-note">Not tested yet.</p>';
    const libraries = p.environment?.installed ? Object.entries(p.environment.installed).map(([k, v]) => `${k} ${v}`).join(', ') : (s?.python || []).join(', ');
    target.innerHTML = `
      <section><h3>${esc(p.name)} v${p.version} <span class="pill ${esc(p.status)}">${esc(p.status)}</span>${p.origin === 'built-in' ? ' <span class="pill">built-in</span>' : ''}</h3>${list(p.notes)}
        <h4>WHAT IT IS FOR</h4><p>${esc(s?.use_when || 'The manifest has errors; fix it below.')}</p>
        <h4>CHECKS</h4>${findings}
        ${p.origin === 'built-in' ? '' : `<h4>FILES</h4><div class="pkg-row" style="align-items:start"><div><strong>Kept</strong>${list(p.files.kept)}</div><div><strong>Ignored</strong>${list(p.files.ignored)}</div><div><strong>Data offered as inputs</strong>${list(p.files.inputs)}</div></div>`}
        <h4>COMMANDS</h4>${s ? list(Object.entries(s.commands).map(([k, v]) => `${k}: ${v}`)) : ''}
        <h4>LIBRARIES</h4><p>${esc(libraries || 'None')}</p>
        ${p.origin === 'built-in' ? '' : `<h4>TEST INPUTS</h4><table><tr><th>Input</th><th>Description</th><th>Test file</th><th>Replace</th></tr>${inputs}</table>`}
        <h4>PACKAGE.YAML</h4><textarea id="pkg-manifest" ${p.status === 'live' ? 'readonly' : ''}>${esc(p.manifest_yaml)}</textarea>
        <h4>TEST QUESTIONS (one per line; ask them in chat once live)</h4><textarea id="pkg-questions" class="short" ${p.status === 'live' ? 'readonly' : ''}>${esc(p.questions.join('\n'))}</textarea>
        <div class="pkg-row">${p.status !== 'live' ? '<button id="pkg-save">SAVE</button>' : ''}
          ${p.can_test ? '<button id="pkg-test">RUN TEST</button>' : ''}
          ${p.status === 'tested' ? '<button id="pkg-publish">GO LIVE</button>' : ''}</div>
        ${p.origin === 'built-in' ? '' : `<h4>TEST RESULTS</h4>${results}`}</section>`;
    if (p.origin === 'built-in') { mountPackageAdmin(p, target); return; }
    const base = `/api/admin/clients/${clientId}/packages/${p.id}`;
    $('#pkg-save') && ($('#pkg-save').onclick = () => act('Saved.', () => call(base, { method: 'PUT', json: { manifest_yaml: $('#pkg-manifest').value, questions: $('#pkg-questions').value.split('\n') } })));
    $('#pkg-test') && ($('#pkg-test').onclick = () => { status('Installing libraries and running every command on the test inputs…'); act('Test finished.', () => call(`${base}/test`, { method: 'POST' })); });
    $('#pkg-publish') && ($('#pkg-publish').onclick = () => act('Live. Create a resource below.', () => call(`${base}/publish`, { method: 'POST' })));
    target.querySelectorAll('[data-sample]').forEach((input) => { input.onchange = () => act('Test file replaced.', () => upload(`${base}/sample-inputs/${input.dataset.sample}`, input.files[0])); });
  }

  const loadedScripts = {};
  async function mountPackageAdmin(p, target) {
    if (!p.admin_script) return;
    const holder = document.createElement('div');
    target.append(holder);
    if (!loadedScripts[p.admin_script]) {
      loadedScripts[p.admin_script] = new Promise((resolve, reject) => {
        const tag = document.createElement('script');
        tag.src = p.admin_script; tag.onload = resolve; tag.onerror = () => reject(new Error(`could not load ${p.name} admin`));
        document.head.append(tag);
      });
    }
    try {
      await loadedScripts[p.admin_script];
      await window.BobPackageAdmin[p.name](holder, { clientId, call, esc, status });
    } catch (x) { status(x.message, true); }
  }

  async function act(done, fn) {
    try { await fn(); status(done); await refresh(); } catch (x) { status(x.message, true); }
  }

  async function renderResources() {
    const target = $('#pkg-resources');
    const data = await call(`/api/admin/clients/${clientId}/resources`);
    const create = data.live_packages.length ? `<div class="pkg-row"><select id="res-package">${data.live_packages.map((p) => `<option>${esc(p.name)}</option>`).join('')}</select>
      <input id="res-name" placeholder="Resource name, e.g. IRF – India"><button id="res-create">CREATE RESOURCE</button></div>` : '<p class="admin-note">Put a package live to create a resource from it.</p>';
    const rows = data.resources.map((r) => {
      const pkg = data.live_packages.find((p) => p.name === r.package_name);
      const inputs = (pkg?.inputs || []).map((name) => `<div>${esc(name)}: ${esc((r.inputs[name] || ['missing']).join(', '))} <input type="file" data-res="${esc(r.id)}" data-input="${esc(name)}"></div>`).join('');
      const access = data.members.length ? data.members.map((m) => `<div>${esc(m.email_or_identifier)} <select data-grant="${esc(r.id)}" data-user="${esc(m.id)}">${['none', 'read', 'read_write'].map((v) => `<option ${(r.grants[m.id] || 'none') === v ? 'selected' : ''}>${v}</option>`).join('')}</select></div>`).join('') : '<span class="admin-note">Add users to this client first (CLIENTS → USERS & ACCESS).</span>';
      const data = pkg ? inputs : `<span class="admin-note">${esc(r.external_id || 'Managed by the package')}</span>`;
      return `<tr><td><strong>${esc(r.name)}</strong><br><span class="admin-note">${esc(r.package_name)}</span></td><td>${data}</td><td>${access}</td></tr>`;
    }).join('');
    const allRows = rows;
    target.innerHTML = create + (allRows ? `<table><tr><th>Resource</th><th>Data</th><th>Who can use it</th></tr>${allRows}</table>` : '<p class="admin-note">No resources yet.</p>');
    $('#res-create') && ($('#res-create').onclick = () => act('Resource created.', () => call(`/api/admin/clients/${clientId}/resources`, { method: 'POST', json: { package_name: $('#res-package').value, name: $('#res-name').value } })));
    target.querySelectorAll('[data-input]').forEach((input) => { input.onchange = () => act('Data uploaded.', () => upload(`/api/admin/clients/${clientId}/resources/${input.dataset.res}/inputs/${input.dataset.input}`, input.files[0])); });
    target.querySelectorAll('[data-grant]').forEach((select) => {
      select.onchange = () => act('Access updated.', () => select.value === 'none'
        ? call(`/api/admin/clients/${clientId}/resources/${select.dataset.grant}/grants/${select.dataset.user}`, { method: 'DELETE' })
        : call(`/api/admin/clients/${clientId}/resources/${select.dataset.grant}/grants`, { method: 'POST', json: { user_id: select.dataset.user, permission: select.value } }));
    });
  }

  function watch() {
    const nav = $('#admin-nav');
    if (!nav) return;
    if (!nav.hidden) mount();
    new MutationObserver(() => { if (!nav.hidden) mount(); }).observe(nav, { attributes: true, attributeFilter: ['hidden'] });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch); else watch();
})();

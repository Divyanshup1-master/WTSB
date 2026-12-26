(() => {
  'use strict';

  const CSRF = document.querySelector('meta[name="wtsb-token"]')?.getAttribute('content') || '';
  const THEME_KEY = 'wtsb_theme_pref';

  const TAB_TITLES = {
    home: 'Home',
    updates: 'Update from Phone',
    'new-backup': 'New Backup',
    zip: 'Import .zip',
    cloud: 'Cloud Drive',
    reports: 'Reports',
    advanced: 'Tools',
    guide: 'Guide',
    settings: 'Settings',
  };

  const WIZ_MAX = { nb: 7, zip: 3 };
  const wizStep = { nb: 1, zip: 1 };

  const state = {
    status: null,
    jobRunning: false,
    progressDismissed: false,
    lastJobId: 0,
    lastAction: '',
    lastActionOptions: {},
    cursor: 0,
    seenMaxSeq: -1,
    pollInFlight: false,
    pollTimer: null,
    cloudUnlocked: false,
    toastTimer: null,
    consoleEntries: [],
    consoleFilter: 'all',
    consoleSearch: '',
    consoleOpen: false,
    zipQueue: [],
    lastReportPath: null,
    lastReportFile: null,
    inspectedReportPath: null,
    inspectedReportFile: null,
    inspectedReportObj: null,
  };

  const $ = (id) => document.getElementById(id);

  function fmtNum(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
    return Number(val).toLocaleString();
  }
  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
    return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }
  function fmtDur(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return '—';
    const s = Number(sec);
    if (s < 60) return `${s.toFixed(1)}s`;
    const m = Math.floor(s / 60);
    return `${m}m ${String(Math.round(s % 60)).padStart(2, '0')}s`;
  }
  function fmtTimeLocal(iso) {
    if (!iso) return '—';
    try { return new Date(iso).toLocaleString(undefined, { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' }); }
    catch { return String(iso); }
  }
  function defaultCopyName() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return `main_${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  }

  // Theme (Light default)
  function applyTheme(t) {
    const theme = t === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem(THEME_KEY, theme);
    $('btn-theme-toggle').textContent = theme === 'dark' ? '☀ Light' : '☾ Dark';
  }
  applyTheme(localStorage.getItem(THEME_KEY) || 'light');

  // Collapsible Console helpers
  function setConsoleOpen(open) {
    state.consoleOpen = Boolean(open);
    const dock = $('console-dock');
    dock.classList.toggle('collapsed', !state.consoleOpen);
    if (!state.consoleOpen) dock.classList.remove('tall');
    document.body.classList.toggle('console-open', state.consoleOpen);
    document.body.classList.toggle('console-tall', state.consoleOpen && dock.classList.contains('tall'));
    $('btn-toggle-console').textContent = state.consoleOpen ? 'Hide ▾' : 'Open ▴';
  }
  setConsoleOpen(false);

  // Wizard stepper helper (New Backup & Import .zip)
  function setWizardStep(wiz, step) {
    if (state.jobRunning) {
      showToast('Wait for the running job to finish (or click Stop) before changing steps.', 'info');
      return;
    }
    const max = WIZ_MAX[wiz];
    const target = Math.max(1, Math.min(max, Number(step) || 1));
    wizStep[wiz] = target;
    document.querySelectorAll(`[data-wiz="${wiz}"].step-pill`).forEach((btn) => {
      const s = Number(btn.dataset.step);
      btn.classList.toggle('active', s === target);
      btn.classList.toggle('done', s < target);
    });
    document.querySelectorAll(`[data-wiz-pane="${wiz}"]`).forEach((pane) => {
      pane.classList.toggle('active', Number(pane.dataset.step) === target);
    });
    const ind = $(`${wiz}-step-indicator`);
    if (ind) ind.textContent = `Step ${target} of ${max}`;
    const prevBtn = $(`${wiz}-prev`);
    const nextBtn = $(`${wiz}-next`);
    if (prevBtn) prevBtn.disabled = state.jobRunning || target <= 1;
    if (nextBtn) {
      nextBtn.disabled = state.jobRunning;
      nextBtn.textContent = target >= max ? (state.jobRunning ? 'Finish (Wait...)' : 'Finish ✓') : 'Next →';
    }
  }
  ['nb', 'zip'].forEach((w) => {
    document.querySelectorAll(`[data-wiz="${w}"].step-pill`).forEach((btn) => {
      btn.addEventListener('click', () => setWizardStep(w, Number(btn.dataset.step)));
    });
    $(`${w}-prev`)?.addEventListener('click', () => setWizardStep(w, wizStep[w] - 1));
    $(`${w}-next`)?.addEventListener('click', () => {
      if (wizStep[w] < WIZ_MAX[w]) setWizardStep(w, wizStep[w] + 1);
      else switchTab('home');
    });
    setWizardStep(w, 1);
  });

  function showToast(msg, kind = 'info') {
    const el = $('toast');
    el.textContent = msg;
    el.className = 'toast' + (kind === 'ok' ? ' toast-ok' : kind === 'err' ? ' toast-err' : '');
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add('hidden'), 4200);
  }
  async function apiGet(path) {
    const res = await fetch(path, { cache: 'no-store' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }
  async function apiPost(path, body = {}) {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-WTSB-Token': CSRF },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 403 && /X-WTSB-Token|CSRF/i.test(data.error || '')) {
      $('csrf-reload-banner')?.classList.remove('hidden');
      throw new Error('WTSB restarted in the background — click Reload above to reconnect.');
    }
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function switchTab(tab) {
    document.querySelectorAll('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${tab}`));
    $('page-title').textContent = TAB_TITLES[tab] || 'WTSB';
    if (tab === 'reports') { loadSystemTelemetry(); loadReportsList(); }
    if (tab === 'updates') { loadSyncRecords(); loadPreflight(); }
    if (tab === 'new-backup' || tab === 'cloud') { loadPreflight(); }
    if (tab === 'zip') { loadPreflight(); loadImportRecheck(false); }
    if (tab === 'settings') { loadKeyHistory(); }
    if (tab === 'advanced' && $('chat-select').options.length <= 1) searchChats('');
  }

  // Console rendering
  function classifyLogLine(line) {
    if (/^===|^\[Step |^\[rclone /i.test(line)) return 'log-head';
    if (/^\$ /.test(line)) return 'log-cmd';
    if (/\[ERROR\]|\[FAIL\]|\[LEAK\]|\[WRONG_KEY\]|Traceback|RuntimeError:|ValueError:|FileNotFoundError:|failed/i.test(line)) return 'log-err';
    if (/\[PASS\]|\[OK\]|\[REPORT\]|\[SYNC RECORD\]|Finished OK|0 leaks|OK=True|Saved /i.test(line)) return 'log-ok';
    if (/\[warn\]|\[WARN\]|\[GUARD\]|warning|unauthorized|missing|mismatch/i.test(line)) return 'log-warn';
    return '';
  }
  function entryMatchesFilter(entry) {
    const txt = entry.text || '';
    if (state.consoleFilter === 'warnerr') {
      const cls = classifyLogLine(txt);
      if (cls !== 'log-warn' && cls !== 'log-err') return false;
    } else if (state.consoleFilter === 'stage') {
      if (!/^===|^\[Step |^\[rclone |^\[\d+\/\d+\]|^\[REPORT\]|^\[SYNC RECORD\]|^\[progress\]|thumbnails:/i.test(txt)) return false;
    }
    return state.consoleSearch ? txt.toLowerCase().includes(state.consoleSearch.toLowerCase()) : true;
  }
  function makeConsoleRow(entry) {
    const row = document.createElement('div'); row.className = 'clog-row';
    const num = document.createElement('span'); num.className = 'clog-num tabular'; num.textContent = String((entry.seq ?? 0) + 1); row.appendChild(num);
    if ($('console-timestamps').checked && entry.ts) {
      const ts = document.createElement('span'); ts.className = 'clog-ts tabular'; ts.textContent = entry.ts; row.appendChild(ts);
    }
    const txt = document.createElement('span'); txt.className = 'clog-txt';
    const cls = classifyLogLine(entry.text || ''); if (cls) txt.classList.add(cls);
    txt.textContent = entry.text || ''; row.appendChild(txt);
    return row;
  }
  function rebuildConsoleView() {
    const out = $('console-output'); out.innerHTML = '';
    const vis = state.consoleEntries.filter(entryMatchesFilter);
    if (!vis.length) { out.innerHTML = '<div class="clog-row"><span class="clog-txt log-muted">No matching lines.</span></div>'; return; }
    const frag = document.createDocumentFragment();
    for (const e of vis) frag.appendChild(makeConsoleRow(e));
    out.appendChild(frag);
    if ($('console-autoscroll').checked) out.scrollTop = out.scrollHeight;
  }
  function appendConsoleEntries(entries, replace = false) {
    if (replace) {
      state.consoleEntries = [];
      state.seenMaxSeq = -1;
    }
    const raw = (entries || []).map((e, i) => (
      typeof e === 'string' ? { seq: state.consoleEntries.length + i, ts: '', text: e } : e
    ));
    if (replace) {
      const seen = new Set();
      state.consoleEntries = raw.filter((e) => {
        if (typeof e.seq === 'number') {
          if (seen.has(e.seq)) return false;
          seen.add(e.seq);
          if (e.seq > state.seenMaxSeq) state.seenMaxSeq = e.seq;
        }
        return true;
      });
      rebuildConsoleView();
      return;
    }
    const out = $('console-output');
    const frag = document.createDocumentFragment();
    for (const e of raw) {
      if (typeof e.seq === 'number') {
        if (e.seq <= state.seenMaxSeq) continue;
        state.seenMaxSeq = e.seq;
      }
      state.consoleEntries.push(e);
      if (entryMatchesFilter(e)) frag.appendChild(makeConsoleRow(e));
    }
    if (frag.childNodes.length) {
      out.appendChild(frag);
      if ($('console-autoscroll').checked) out.scrollTop = out.scrollHeight;
    }
  }

  function renderStages(stages) {
    const box = $('stages-list'); const tag = $('stages-count-tag');
    if (!stages || !stages.length) { tag.textContent = '0 Stages'; return; }
    tag.textContent = `${stages.length} Stage${stages.length === 1 ? '' : 's'}`;
    box.innerHTML = '';
    for (const st of stages) {
      const row = document.createElement('div'); row.className = 'stage-row';
      const lbl = document.createElement('strong'); lbl.textContent = st.label || 'Stage';
      const dur = document.createElement('span'); dur.className = 'muted-note tabular';
      dur.textContent = st.durationSec !== null && st.durationSec !== undefined ? fmtDur(st.durationSec) : 'running...';
      row.append(lbl, dur); box.appendChild(row);
    }
  }

  function setJobUI(job) {
    const status = job?.status || 'idle';
    const running = status === 'running';
    state.jobRunning = running;
    state.lastReportPath = job?.lastReportPath || null;
    state.lastReportFile = job?.lastReportFile || null;

    if (running) state.progressDismissed = false;

    const showBanner = status !== 'idle' && !state.progressDismissed;
    const pb = $('progress-banner');
    pb.className = `progress-banner status-${status}` + (showBanner ? '' : ' hidden');

    const pill = $('job-status-pill');
    pill.className = `job-pill status-${status}` + (status === 'idle' ? ' hidden' : '');
    pill.textContent = running ? 'Running' : status === 'succeeded' ? 'Done' : status === 'failed' ? 'Failed' : status === 'stopped' ? 'Stopped' : 'Idle';

    $('topbar-stop-btn').classList.toggle('hidden', !(running && state.progressDismissed));
    $('pb-stop-btn').classList.toggle('hidden', !running);
    $('pb-dismiss-btn').classList.toggle('hidden', running);
    $('pb-open-report-btn').classList.toggle('hidden', !state.lastReportFile || running);
    $('pb-copy-report-btn').classList.toggle('hidden', !state.lastReportPath || running);

    const dc = running ? 'dot-blue' : status === 'succeeded' ? 'dot-green' : status === 'failed' ? 'dot-red' : status === 'stopped' ? 'dot-amber' : 'dot-muted';
    $('pb-dot').className = `dot ${dc}`;
    $('console-dot').className = `dot ${dc}`;

    const prog = job?.progress || {}; const tel = job?.telemetry || {};
    const durLabel = fmtDur(job?.durationSec ?? job?.elapsedSec);
    $('pb-label').textContent = status === 'succeeded'
      ? `Done: ${job?.label || 'Job'} (${durLabel})`
      : status === 'failed'
        ? `Failed: ${job?.label || 'Job'} — check Console / Report`
        : status === 'stopped'
          ? `Stopped: ${job?.label || 'Job'}`
          : (prog.label || job?.label || job?.action || status);
    $('pb-cmd').textContent = job?.command || '';

    const hasPct = typeof prog.pct === 'number' && !Number.isNaN(prog.pct);
    const fill = $('pb-fill');
    if (running && !hasPct) { fill.classList.add('indeterminate'); $('pb-pct').textContent = 'LIVE'; }
    else {
      fill.classList.remove('indeterminate');
      const pctVal = hasPct ? Math.max(0, Math.min(100, prog.pct)) : (status === 'succeeded' ? 100 : 0);
      fill.style.width = `${pctVal}%`;
      $('pb-pct').textContent = `${Math.round(pctVal)}%`;
    }

    $('pb-items').textContent = prog.current !== null && prog.current !== undefined
      ? (prog.total ? `${fmtNum(prog.current)} / ${fmtNum(prog.total)} ${prog.unit || ''}` : `${fmtNum(prog.current)} ${prog.unit || ''}`).trim()
      : '—';
    $('pb-rate').textContent = prog.rateLabel || '—';
    $('pb-elapsed').textContent = fmtDur(job?.elapsedSec ?? job?.durationSec);
    $('pb-eta').textContent = prog.etaLabel || (status === 'succeeded' ? '0s' : '—');
    $('pb-pid').textContent = job?.pid ? String(job.pid) : '—';
    $('pb-exit').textContent = job?.exitCode !== null && job?.exitCode !== undefined ? String(job.exitCode) : '—';
    $('pb-lines').textContent = fmtNum(tel.totalLines ?? job?.totalLines ?? 0);
    $('pb-warns').textContent = fmtNum(tel.warningCount ?? 0);
    $('pb-errs').textContent = fmtNum(tel.errorCount ?? 0);
    $('pb-report-file').textContent = state.lastReportFile ? `Report: ${state.lastReportFile}` : 'Auto-report: ON';

    $('console-summary-text').textContent = running
      ? `Console · ${job?.label || 'Running'}`
      : status === 'failed' ? 'Console · Failed (check log)'
      : status === 'succeeded' ? `Console · Last run OK`
      : 'Console · Ready';
    $('console-mini-meta').textContent = `${tel.warningCount ?? 0} warn · ${tel.errorCount ?? 0} err`;

    if (prog.stages) renderStages(prog.stages);

    if (status === 'failed') {
      setConsoleOpen(true);
      if (job?.wrongKeyDetected) $('wrong-key-box').classList.remove('hidden');
    }

    const updBtn = $('btn-run-update');
    if (updBtn) updBtn.textContent = running ? 'Running...' : '↻ Update Now';

    // Comprehensive running-job lock across ALL wizards, actions, queues, and mutation inputs
    $('zip-dropzone')?.classList.toggle('is-locked', running);
    const lockMsg = running ? 'Wait until the running job finishes (or click Stop).' : '';
    ['nb', 'zip'].forEach((w) => {
      const prevBtn = $(`${w}-prev`);
      const nextBtn = $(`${w}-next`);
      if (prevBtn) { prevBtn.disabled = running || wizStep[w] <= 1; prevBtn.title = running ? lockMsg : ''; }
      if (nextBtn) {
        nextBtn.disabled = running;
        nextBtn.title = running ? lockMsg : '';
        nextBtn.textContent = wizStep[w] >= WIZ_MAX[w] ? (running ? 'Finish (Wait...)' : 'Finish ✓') : 'Next →';
      }
      document.querySelectorAll(`[data-wiz="${w}"].step-pill`).forEach((p) => {
        p.disabled = running;
        p.title = running ? lockMsg : '';
      });
    });

    document.querySelectorAll(
      '[data-run-action], #btn-run-update, #btn-preview-media-diff, #btn-nb-pull-db, #btn-nb-pull-media, #btn-nb-decrypt, #btn-nb-merge, #btn-nb-build-index, ' +
      '#btn-nb-save-folder, #btn-nb-create-phone, #btn-toggle-nb-newphone, #btn-doctor-quick, #btn-check-adb, #btn-upd-recheck, #btn-preflight-all, ' +
      '#btn-snapshot-top, #btn-take-snapshot, #btn-apply-reuse-db, #btn-toggle-new-phone, #btn-create-new-phone, ' +
      '#btn-browse-zip, #btn-zip-add-path, #btn-zip-clear-all, #btn-preview-zip, #btn-import-zip, #btn-recheck-imports, #btn-recheck-rebuild, #recheck-summary-area button, #recheck-batches-tbody button, #recheck-batches-tbody input, ' +
      '#zip-path, #zip-chat, #zip-me, #zip-my-phone, #zip-same-chat-toggle, #zip-rebuild-index, .zip-q-row input, .zip-q-row button, ' +
      '#upd-do-db, #upd-do-contacts, #upd-pull-media, #upd-do-thumbs, #upd-archive-conflicts, #upd-reuse-local-db, #upd-copy-name, #upd-key, #upd-force-same-phone, ' +
      '#btn-decrypt, #btn-merge-db, #btn-thumbnails, #btn-export, #btn-export-chat, #btn-run-leaks, #btn-save-config, #btn-save-key, #btn-save-phone-profile, ' +
      '#btn-retry-saved-key, #btn-retry-new-key, #btn-drive-config, #btn-drive-ids, [data-drive-action], #btn-cloud-unlock, #btn-shutdown, .profile-chip, ' +
      '#exp-skip-match, #exp-skip-thumbs, #nb-vault-dir, #nb-copy-name, #nb-key, #nb-key-label, #cfg-vault-dir, #cfg-key-file, #cfg-drive-remote, #cfg-drive-folder, #cfg-thumb-workers'
    ).forEach((el) => {
      if (el.closest('#cloud-actions-grid') && !state.cloudUnlocked) {
        el.disabled = true;
      } else if (el.tagName === 'INPUT' && el.closest('#zip-queue-list') && $('zip-same-chat-toggle')?.checked) {
        el.disabled = true;
      } else {
        el.disabled = running;
      }
    });
  }

  function renderDoctor(doctor) {
    const grid = $('doctor-grid'); if (!doctor || typeof doctor !== 'object') return;
    grid.innerHTML = '';
    for (const [k, v] of Object.entries(doctor)) {
      const ok = String(v).toUpperCase() !== 'MISSING';
      const div = document.createElement('div'); div.className = 'doc-item';
      const title = document.createElement('strong');
      const dot = document.createElement('span'); dot.className = `dot ${ok ? 'dot-green' : 'dot-red'}`;
      title.append(dot, document.createTextNode(k));
      const sub = document.createElement('span'); sub.textContent = String(v); sub.title = String(v);
      div.append(title, sub); grid.appendChild(div);
    }
  }
  function renderKV(id, pairs) {
    const box = $(id); box.innerHTML = '';
    for (const [k, v] of pairs) {
      const item = document.createElement('div'); item.className = 'kv-item';
      const ke = document.createElement('div'); ke.className = 'kv-k'; ke.textContent = k;
      const ve = document.createElement('div'); ve.className = 'kv-v'; ve.textContent = v === null || v === undefined || v === '' ? '—' : String(v);
      item.append(ke, ve); box.appendChild(item);
    }
  }
  function renderRecentVaults(cfg) {
    const box = $('recent-vaults-list');
    const recents = Array.isArray(cfg.recent_vault_dirs) && cfg.recent_vault_dirs.length ? cfg.recent_vault_dirs : (cfg.vault_dir ? [cfg.vault_dir] : []);
    box.innerHTML = '';
    if (!recents.length) { box.innerHTML = '<span class="muted-note">No recent vaults yet.</span>'; return; }
    for (const dir of recents) {
      const chip = document.createElement('button'); chip.type = 'button';
      chip.className = 'profile-chip' + (cfg.vault_dir && dir.toLowerCase() === cfg.vault_dir.toLowerCase() ? ' active' : '');
      chip.textContent = dir;
      chip.addEventListener('click', async () => {
        try { await apiPost('/api/vault/switch', { vaultDir: dir }); showToast(`Switched vault -> ${dir}`, 'ok'); refreshStatus(); loadPreflight(); loadSyncRecords(); }
        catch (err) { showToast(err.message, 'err'); }
      });
      box.appendChild(chip);
    }
  }

  async function loadKeyHistory() {
    try {
      const res = await apiGet('/api/keys/history');
      const tbody = $('key-history-tbody'); tbody.innerHTML = '';
      const rows = res.history || [];
      if (!rows.length) { tbody.innerHTML = '<tr><td colspan="5" class="muted-note">No key history yet.</td></tr>'; return; }
      for (const k of rows) {
        const tr = document.createElement('tr');
        const tdL = document.createElement('td'); tdL.textContent = k.label || 'Key';
        const tdF = document.createElement('td'); const code = document.createElement('code'); code.textContent = k.fingerprint || '—'; tdF.appendChild(code);
        const tdS = document.createElement('td'); const badge = document.createElement('span');
        badge.className = `tag ${k.status === 'active' ? 'tag-safe' : k.status === 'failed' ? 'tag-err' : ''}`; badge.textContent = k.status || '?'; tdS.appendChild(badge);
        const tdSrc = document.createElement('td'); tdSrc.textContent = k.source || '—';
        const tdOk = document.createElement('td'); tdOk.textContent = k.lastUsedOkAt ? fmtTimeLocal(k.lastUsedOkAt) : '—';
        tr.append(tdL, tdF, tdS, tdSrc, tdOk); tbody.appendChild(tr);
      }
    } catch { /* ignore */ }
  }

  async function loadSyncRecords() {
    try {
      const res = await apiGet('/api/sync-records');
      const cp = res.cloudPending || { pendingCount: 0, pendingBytes: 0 };
      $('cq-count').textContent = fmtNum(cp.pendingCount);
      $('cq-size').textContent = fmtBytes(cp.pendingBytes);
      const tbody = $('sync-records-tbody'); tbody.innerHTML = '';
      const recs = res.records || [];
      if (!recs.length) { tbody.innerHTML = '<tr><td colspan="8" class="muted-note">No sync records yet.</td></tr>'; return; }
      for (const r of recs) {
        const tr = document.createElement('tr');
        const tdN = document.createElement('td'); const st = document.createElement('strong'); st.textContent = r.copyName || r.file; tdN.appendChild(st);
        const tdT = document.createElement('td'); tdT.textContent = fmtTimeLocal(r.recordedAt);
        const tdA = document.createElement('td'); tdA.textContent = `+${fmtNum(r.addedCount)}`;
        const tdI = document.createElement('td'); tdI.textContent = fmtNum(r.identicalCount);
        const tdC = document.createElement('td'); tdC.textContent = fmtNum(r.conflictCount);
        const tdP = document.createElement('td'); tdP.textContent = fmtNum(r.preservedDeletedCount);
        const tdF = document.createElement('td'); tdF.textContent = fmtNum(r.failedCount);
        const tdAct = document.createElement('td');
        const b = document.createElement('button'); b.className = 'btn btn-secondary btn-xs'; b.textContent = 'View';
        b.addEventListener('click', async () => {
          try {
            const vr = await apiGet(`/api/sync-records/view?name=${encodeURIComponent(r.file)}`);
            const pre = $('sync-record-json'); pre.textContent = JSON.stringify(vr.record, null, 2); pre.classList.remove('hidden');
          } catch (err) { showToast(err.message, 'err'); }
        });
        tdAct.appendChild(b); tr.append(tdN, tdT, tdA, tdI, tdC, tdP, tdF, tdAct); tbody.appendChild(tr);
      }
    } catch { /* ignore */ }
  }

  async function loadSystemTelemetry() {
    try {
      const data = await apiGet('/api/system');
      const sys = data.system || {}; const mem = sys.memory; const vd = sys.disk?.vault;
      renderKV('sys-telemetry-grid', [
        ['OS', sys.os], ['Python', sys.pythonVersion], ['CPU Cores', sys.cpuCount],
        ['RAM Used', mem ? `${mem.usedPct}% (${fmtNum(mem.totalMb - mem.freeMb)} / ${fmtNum(mem.totalMb)} MB)` : '—'],
        ['Vault Disk Free', vd ? `${vd.freeGb} GB / ${vd.totalGb} GB (${vd.usedPct}%)` : '—'],
        ['Reports Root', data.runsDir],
      ]);
      const db = data.dbTechnical || {};
      if (!db.exists) $('db-internals-grid').innerHTML = '<div class="muted-note">master_vault.sqlite not found yet.</div>';
      else {
        const rc = db.rowCounts || {};
        renderKV('db-internals-grid', [
          ['Size', `${db.sizeMb} MB`], ['Journal Mode', db.journalMode],
          ['Page Size', db.pageSize ? `${fmtNum(db.pageSize)} B` : '—'],
          ['Pages / Freelist', `${fmtNum(db.pageCount)} / ${fmtNum(db.freelistCount)}`],
          ['Rows (chats/msgs/calls)', `${fmtNum(rc.chats)} / ${fmtNum(rc.messages)} / ${fmtNum(rc.calls)}`],
        ]);
      }
    } catch (err) { showToast(`Telemetry error: ${err.message}`, 'err'); }
  }

  function showInspectedReport(name, path, obj) {
    state.inspectedReportFile = name; state.inspectedReportPath = path; state.inspectedReportObj = obj;
    $('inspector-filename').textContent = `— ${name}`;
    $('report-json-view').textContent = JSON.stringify(obj, null, 2);
    $('btn-copy-ai-prompt').disabled = !path; $('btn-copy-report-path').disabled = !path; $('btn-download-report').disabled = !obj;
  }
  async function viewReport(name) {
    try {
      const res = await apiGet(`/api/reports/view?name=${encodeURIComponent(name)}`);
      showInspectedReport(res.name, res.path, res.report);
      switchTab('reports');
      $('report-inspector-card').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) { showToast(err.message, 'err'); }
  }
  async function loadReportsList() {
    try {
      const data = await apiGet('/api/reports?limit=80');
      $('reports-dir-code').textContent = data.runsDir || 'logs/runs/';
      const reports = data.reports || []; $('reports-nav-count').textContent = String(reports.length);
      const tbody = $('reports-tbody'); tbody.innerHTML = '';
      if (!reports.length) { tbody.innerHTML = '<tr><td colspan="8" class="muted-note">No reports yet.</td></tr>'; return; }
      for (const r of reports) {
        const tr = document.createElement('tr');
        const stCls = r.status === 'succeeded' ? 'tag-safe' : r.status === 'failed' ? 'tag-err' : 'tag-warn';
        const tdTime = document.createElement('td'); tdTime.textContent = fmtTimeLocal(r.startedAt);
        const tdLbl = document.createElement('td'); tdLbl.className = 'col-action'; const st = document.createElement('strong'); st.textContent = r.label || r.action || ''; st.title = r.label || r.action || ''; tdLbl.appendChild(st);
        const tdSt = document.createElement('td'); const badge = document.createElement('span'); badge.className = `tag ${stCls}`; badge.textContent = r.status || '?'; tdSt.appendChild(badge);
        const tdExit = document.createElement('td'); tdExit.className = 'col-wide-only'; tdExit.textContent = r.exitCode ?? '—';
        const tdDur = document.createElement('td'); tdDur.textContent = fmtDur(r.durationSec);
        const tdWE = document.createElement('td');
        const sw = document.createElement('span'); sw.className = 'metric-warn'; sw.textContent = String(r.warningCount ?? 0);
        const se = document.createElement('span'); se.className = 'metric-err'; se.textContent = String(r.errorCount ?? 0);
        tdWE.append(sw, document.createTextNode(' / '), se);
        const tdPct = document.createElement('td'); tdPct.className = 'col-wide-only'; tdPct.textContent = typeof r.progressPct === 'number' ? `${r.progressPct.toFixed(1)}%` : '—';
        const tdAct = document.createElement('td');
        const bv = document.createElement('button'); bv.className = 'btn btn-secondary btn-xs'; bv.textContent = 'View'; bv.addEventListener('click', () => viewReport(r.reportFile));
        const bc = document.createElement('button'); bc.className = 'btn btn-ghost btn-xs'; bc.style.marginLeft = '4px'; bc.textContent = 'Copy';
        bc.addEventListener('click', async () => { await navigator.clipboard.writeText(r.reportPath || ''); showToast('Path copied', 'ok'); });
        tdAct.append(bv, bc); tr.append(tdTime, tdLbl, tdSt, tdExit, tdDur, tdWE, tdPct, tdAct); tbody.appendChild(tr);
      }
    } catch { /* ignore */ }
  }

  function renderStatus(data) {
    state.status = data;
    const cfg = data.config || {}; const key = data.keyStatus || {}; const vault = data.vault || {};
    const rep = data.healthReport || null; const db = rep?.masterDb || {}; const idx = rep?.pwaIndex || {};
    const disk = rep?.disk || vault.disk || {}; const buckets = rep?.mediaAndThumbsBreakdown || {};

    $('btn-launch-viewer').classList.toggle('hidden', !data.viewerAvailable);
    $('btn-home-open-viewer').classList.toggle('hidden', !data.viewerAvailable);
    $('sidebar-vault-path').textContent = cfg.vault_dir ? cfg.vault_dir : 'No vault set';

    const setIfIdle = (id, val) => { const el = $(id); if (el && document.activeElement !== el) el.value = val ?? ''; };
    setIfIdle('cfg-vault-dir', cfg.vault_dir || ''); setIfIdle('nb-vault-dir', cfg.vault_dir || '');
    setIfIdle('cfg-key-file', cfg.key_file || ''); setIfIdle('cfg-drive-remote', cfg.drive_remote || 'gdrive');
    setIfIdle('cfg-drive-folder', cfg.drive_folder || ''); setIfIdle('cfg-thumb-workers', cfg.thumb_workers || 4);
    setIfIdle('zip-my-phone', cfg.my_phone_number || '');
    setIfIdle('zip-me', cfg.my_export_names || 'You');
    if (!$('upd-copy-name').value) $('upd-copy-name').value = defaultCopyName();
    if (!$('nb-copy-name').value) $('nb-copy-name').value = defaultCopyName();
    if (document.activeElement !== $('thumb-workers')) $('thumb-workers').value = cfg.thumb_workers || 4;
    renderRecentVaults(cfg);

    const kb = $('settings-key-badge');
    kb.textContent = key.available ? (key.inKeyring ? 'DPAPI Saved' : 'Key File') : 'Missing';
    kb.className = `tag ${key.available ? 'tag-safe' : 'tag-warn'}`;

    const totalMsgs = db.messages ?? idx.totalMessages;
    const totalChats = idx.totalChats ?? db.chats;
    const totalDel = db.deletedPreserved;
    $('home-summary-line').textContent = totalMsgs
      ? `${fmtNum(totalMsgs)} messages across ${fmtNum(totalChats)} chats · ${fmtNum(totalDel)} deleted saved forever${idx.generatedAt ? ` · Updated ${fmtTimeLocal(idx.generatedAt)}` : ''}.`
      : 'Plug in your phone or run New Backup to get started.';
    const dbOk = db.quickCheck === 'ok';
    $('home-health-dot').className = `dot ${dbOk ? 'dot-green' : vault.masterDbExists ? 'dot-amber' : 'dot-muted'}`;
    $('home-health-eyebrow').textContent = dbOk ? 'Offline Vault Healthy' : vault.masterDbExists ? 'Vault Ready' : 'Setup Needed';

    $('kpi-db-size').textContent = db.sizeMb ? `${db.sizeMb} MB` : (vault.masterDbExists ? 'Present' : 'Not built');
    $('kpi-db-check').textContent = db.quickCheck ? `Health: ${db.quickCheck}` : 'Not checked yet';
    $('kpi-messages').textContent = fmtNum(totalMsgs);
    $('kpi-chats').textContent = `Across ${fmtNum(totalChats ?? db.chats)} active chats`;
    $('kpi-deleted').textContent = fmtNum(totalDel);
    $('kpi-calls').textContent = fmtNum(db.calls);
    $('kpi-shards').textContent = idx.actualLargeShards !== undefined ? `${fmtNum(idx.actualLargeShards)}/${fmtNum(idx.expectedLargeShards)}` : '—';
    $('kpi-bundles').textContent = `${fmtNum(idx.smallChatBundles)} bundles · ${fmtNum(idx.actualMediaShards)} media`;
    $('kpi-thumbs').textContent = fmtNum(idx.thumbPacks);
    $('kpi-thumb-index').textContent = idx.thumbIndexPresent ? 'Index OK' : '—';
    $('kpi-disk-free').textContent = disk.freeGb !== undefined ? `${disk.freeGb} GB` : '—';
    $('kpi-disk-total').textContent = disk.totalGb !== undefined ? `of ${disk.totalGb} GB` : 'Vault drive';
    $('kpi-key-source').textContent = key.inKeyring ? 'DPAPI' : (key.keyFileExists ? 'Key File' : 'Missing');
    $('kpi-key-sub').textContent = key.available ? 'Saved safely' : 'Needed';

    $('bkt-missing').textContent = fmtNum(buckets.missing_on_disk);
    $('bkt-zero').textContent = fmtNum(buckets.zero_byte_or_stub);
    $('bkt-short').textContent = fmtNum(buckets.short_video_recovered_at_0s);
    $('bkt-corrupt').textContent = fmtNum(buckets.corrupt_or_unsupported_codec);

    if (rep?.doctor) renderDoctor(rep.doctor);

    const warnings = rep?.warnings || []; const pullIssues = rep?.pullIssues || { count: 0 };
    const totalWarn = warnings.length + (pullIssues.count > 0 ? 1 : 0);
    const wTag = $('warnings-count-tag'); wTag.textContent = `${totalWarn} Warning${totalWarn === 1 ? '' : 's'}`;
    wTag.className = `tag ${totalWarn > 0 ? 'tag-warn' : 'tag-safe'}`;
    const wBox = $('warnings-list'); wBox.innerHTML = '';
    if (!rep) wBox.innerHTML = '<div class="muted-note">Run <strong>Check Vault Health</strong> anytime.</div>';
    else if (totalWarn === 0) wBox.innerHTML = '<div class="ok-text">All checks clean — 0 warnings!</div>';
    else {
      for (const w of warnings) { const r = document.createElement('div'); r.className = 'warn-row'; r.textContent = w; wBox.appendChild(r); }
      if (pullIssues.count > 0) { const r = document.createElement('div'); r.className = 'warn-row'; r.textContent = `pull_issues.json: ${pullIssues.count} older item(s) noted`; wBox.appendChild(r); }
    }

    if (data.job) {
      setJobUI(data.job);
      if (data.job.id !== state.lastJobId && data.job.entries?.length) {
        state.lastJobId = data.job.id; state.cursor = data.job.nextCursor; appendConsoleEntries(data.job.entries, true);
      }
      if (data.job.status === 'running') { setConsoleOpen(true); startPolling(); }
    }
  }

  async function refreshStatus() {
    try { renderStatus(await apiGet('/api/status')); } catch (err) { showToast(`Status error: ${err.message}`, 'err'); }
  }
  async function pollJobOnce() {
    if (state.pollInFlight) return;
    state.pollInFlight = true;
    try {
      const job = await apiGet(`/api/jobs/current?since=${state.cursor}`);
      if (job.id !== state.lastJobId) {
        state.lastJobId = job.id; const fresh = await apiGet('/api/jobs/current?since=0');
        state.cursor = fresh.nextCursor; appendConsoleEntries(fresh.entries || fresh.lines, true); setJobUI(fresh);
        if (fresh.status !== 'running') { stopPolling(); refreshStatus(); loadReportsList(); loadSyncRecords(); loadKeyHistory(); loadPreflight(); }
        return;
      }
      const chunk = job.entries || job.lines || []; if (chunk.length) appendConsoleEntries(chunk, false);
      state.cursor = job.nextCursor; setJobUI(job);
      if (job.status !== 'running') {
        stopPolling(); refreshStatus(); loadReportsList(); loadSyncRecords(); loadKeyHistory(); loadPreflight();
        if (job.action === 'import-zip' || job.action === 'import-zip-batch') {
          loadImportRecheck(true);
        }
        if (job.status === 'succeeded') showToast(`${job.label} finished!`, 'ok');
        else if (job.status === 'failed') showToast(`${job.label} hit an error — check Console`, 'err');
      }
    } catch { stopPolling(); }
    finally { state.pollInFlight = false; }
  }
  function startPolling() { if (!state.pollTimer) state.pollTimer = setInterval(pollJobOnce, 250); }
  function stopPolling() { if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; } }

  async function runAction(action, options = {}) {
    state.lastAction = action; state.lastActionOptions = { ...options };
    try {
      const job = await apiPost('/api/jobs/run', { action, options });
      $('wrong-key-box').classList.add('hidden');
      state.progressDismissed = false;
      state.lastJobId = job.id; state.cursor = job.nextCursor;
      appendConsoleEntries(job.entries || job.lines, true);
      setConsoleOpen(true);
      setJobUI(job);
      startPolling();
      showToast(`Started: ${job.label}`, 'info');
    } catch (err) {
      setConsoleOpen(true);
      showToast(err.message, 'err');
      appendConsoleEntries([{ seq: state.consoleEntries.length, ts: '', text: `[ERROR] ${err.message}` }], false);
    }
  }
  async function stopRunningJob() {
    try { await apiPost('/api/jobs/stop'); showToast('Stopping...', 'info'); pollJobOnce(); } catch (err) { showToast(err.message, 'err'); }
  }
  async function takeDiagnosticSnapshot() {
    const b = $('btn-snapshot-top'); const b2 = $('btn-take-snapshot');
    if (b2.disabled) return; b.disabled = true; b2.disabled = true;
    try {
      showToast('Saving snapshot...', 'info');
      const res = await apiPost('/api/reports/snapshot', { includeAdb: true, includeDrive: false });
      showToast(`Saved: ${res.reportFile}`, 'ok'); await loadReportsList(); await viewReport(res.reportFile);
    } catch (err) { showToast(err.message, 'err'); }
    finally { b.disabled = state.jobRunning; b2.disabled = state.jobRunning; }
  }

  function setChip(key, level, subText, tagText, tooltip = '') {
    const dot = $(`pc-dot-${key}`); const sub = $(`pc-sub-${key}`); const tag = $(`pc-tag-${key}`); const row = $(`pc-row-${key}`);
    if (!dot || !sub || !tag) return;
    dot.className = `dot ${level === 'ok' ? 'dot-green' : level === 'warn' ? 'dot-amber' : level === 'err' ? 'dot-red' : 'dot-muted'}`;
    sub.textContent = subText;
    tag.textContent = tagText;
    tag.className = `tag ${level === 'ok' ? 'tag-safe' : level === 'warn' ? 'tag-warn' : level === 'err' ? 'tag-err' : ''}`;
    if (row) row.title = tooltip || subText;
  }

  let preflightPromise = null;
  async function loadPreflight(showToastMsg = false) {
    if (preflightPromise && !showToastMsg) return preflightPromise;
    preflightPromise = (async () => {
      try {
        const data = await apiGet('/api/preflight');
        const checks = data.checks || {};
        document.querySelectorAll('[data-pf]').forEach((el) => {
          const c = checks[el.dataset.pf]; if (!c) return;
          const cls = c.level === 'ok' ? 'pf-ok' : c.level === 'warn' ? 'pf-warn' : 'pf-block';
          const badge = c.level === 'ok' ? 'READY' : c.level === 'warn' ? 'WARN' : 'BLOCKED';
          el.className = `pf-strip ${cls}`; el.innerHTML = '';
          const b = document.createElement('strong'); b.textContent = `[${badge}] `;
          el.append(b, document.createTextNode(c.summary || ''));
          if (Array.isArray(c.hints) && c.hints.length) {
            const ul = document.createElement('ul'); ul.className = 'pf-hints';
            for (const h of c.hints) { const li = document.createElement('li'); li.textContent = h; ul.appendChild(li); }
            el.appendChild(ul);
          }
        });

        const adb = data.adb || {};
        const usbOk = Boolean(adb.ready?.length);
        if ($('adb-message')) $('adb-message').textContent = adb.message || 'Check phone connection';
        if ($('adb-dot')) $('adb-dot').className = `dot ${usbOk ? 'dot-green' : adb.unauthorized?.length ? 'dot-amber' : 'dot-red'}`;
        const sel = $('phone-select');
        if (sel) {
          sel.innerHTML = '<option value="">Auto-select connected phone</option>';
          for (const d of (adb.ready || [])) { const o = document.createElement('option'); o.value = d.serial; o.textContent = `${d.model || d.serial} (${d.serial})`; sel.appendChild(o); }
          sel.value = data.selectedPhoneSerial || '';
        }

        // Plain-English Compact 2×2 Chips
        const firstDev = adb.ready?.[0];
        setChip(
          'usb',
          usbOk ? 'ok' : adb.unauthorized?.length ? 'warn' : 'err',
          usbOk ? (firstDev?.model ? `${firstDev.model} connected` : 'Connected via USB') : adb.unauthorized?.length ? 'Tap Allow on phone' : 'Plug in USB + Debugging',
          usbOk ? 'Ready' : adb.unauthorized?.length ? 'Allow' : 'Offline',
          adb.message || '',
        );

        const pb = data.phoneBackup;
        const reuseHint = $('upd-reuse-hint');
        if (!usbOk || !pb) {
          setChip('db', 'muted', 'Plug in phone to check', 'Waiting');
          setChip('vcf', 'muted', 'Keeps saved list if absent', 'Optional');
          reuseHint?.classList.add('hidden');
        } else {
          const pMb = pb.phoneDbSize ? `${(pb.phoneDbSize / (1024 * 1024)).toFixed(0)} MB` : '';
          const dbLvl = (pb.freshness === 'newer' || pb.freshness === 'no_pc_copy' || pb.freshness === 'same') ? 'ok' : pb.freshness === 'older' ? 'warn' : 'err';
          const dbTag = pb.freshness === 'newer' ? 'Newer' : pb.freshness === 'same' ? 'On PC' : pb.freshness === 'no_pc_copy' ? 'Ready' : pb.freshness === 'older' ? 'Older' : 'Missing';
          const dbShort = pb.crypt15Exists ? `${pb.phoneDbDate || 'Found'} · ${pMb}` : 'Tap Back up in WhatsApp';
          setChip('db', dbLvl, dbShort, dbTag, pb.freshnessLabel || '');
          setChip(
            'vcf',
            pb.vcfFound ? 'ok' : 'warn',
            pb.vcfFound ? `Found ${pb.vcfName}` : 'Using saved contacts list',
            pb.vcfFound ? 'Found' : 'Saved',
            pb.vcfFound ? `Will merge ${pb.vcfPath} without duplicates` : 'No new *.vcf in Download/ — existing contacts.vcf stays intact.',
          );
          reuseHint?.classList.toggle('hidden', pb.freshness !== 'same' || $('upd-reuse-local-db')?.checked);
        }

        const key = data.keyStatus || {};
        const freeGb = data.disk?.freeGb;
        const ksOk = key.available && (freeGb === undefined || freeGb >= 5);
        const ksErr = freeGb !== undefined && freeGb < 2;
        setChip(
          'key',
          ksErr ? 'err' : ksOk ? 'ok' : 'warn',
          `${key.available ? 'Key ready' : 'Key needed'}${freeGb !== undefined ? ` · ${freeGb} GB free` : ''}`,
          ksErr ? 'Low disk' : ksOk ? 'Ready' : 'Check',
          `${key.label || ''}${freeGb !== undefined ? ` | ${freeGb} GB free` : ''}`,
        );

        const heroDot = $('upd-hero-dot'); const heroEye = $('upd-hero-eyebrow'); const rn = $('upd-ready-note');
        if (usbOk && pb?.crypt15Exists) {
          heroDot.className = 'dot dot-green';
          heroEye.textContent = pb.freshness === 'same' ? 'Ready · Already on PC' : 'Ready to Update';
          rn.textContent = 'Click Update Now to safely copy only new messages, photos & videos. Deleted items stay preserved forever.';
        } else if (usbOk && !pb?.crypt15Exists) {
          heroDot.className = 'dot dot-amber';
          heroEye.textContent = 'Phone Backup Needed';
          rn.textContent = 'Open WhatsApp → Settings → Chats → Chat backup → Back up, then click Re-check.';
        } else {
          heroDot.className = 'dot dot-muted';
          heroEye.textContent = 'Waiting for Phone';
          rn.textContent = 'Plug in your phone via USB (File Transfer + USB Debugging ON), then click Re-check.';
        }

        if (showToastMsg) showToast('Checks refreshed!', 'ok');
      } catch (err) { if (showToastMsg) showToast(err.message, 'err'); }
      finally { preflightPromise = null; }
    })();
    return preflightPromise;
  }

  function setCloudUnlocked(unlocked) {
    state.cloudUnlocked = unlocked;
    const grid = $('cloud-actions-grid'); grid.classList.toggle('locked', !unlocked);
    grid.querySelectorAll('button, input').forEach((el) => { el.disabled = !unlocked || (el.tagName === 'BUTTON' && state.jobRunning); });
    $('cloud-unlock-row').classList.toggle('hidden', unlocked);
    $('cloud-unlocked-bar').classList.toggle('hidden', !unlocked);
    $('cloud-gate-status').textContent = unlocked ? 'UNLOCKED' : 'LOCKED';
    $('cloud-gate-status').className = `tag ${unlocked ? 'tag-safe' : 'tag-warn'}`;
    const nb = $('cloud-nav-badge'); nb.textContent = unlocked ? 'OPEN' : 'Soon'; nb.classList.toggle('unlocked', unlocked);
  }
  async function searchChats(q = '') {
    try {
      const data = await apiGet(`/api/chats?q=${encodeURIComponent(q)}&limit=50`);
      const sel = $('chat-select'); sel.innerHTML = '';
      if (!data.chats?.length) { sel.innerHTML = '<option value="">No matching chats</option>'; return; }
      for (const c of data.chats) { const o = document.createElement('option'); o.value = c.jid; o.textContent = `${c.name} (${c.isGroup ? 'Group' : 'Chat'} · ${fmtNum(c.msgCount)})`; sel.appendChild(o); }
    } catch (err) { showToast(err.message, 'err'); }
  }
  async function launchViewer() {
    try { await apiPost('/api/launch-viewer'); showToast('Launched Viewer!', 'ok'); } catch (err) { showToast(err.message, 'err'); }
  }

  // Bindings
  document.querySelectorAll('.nav-item').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
  document.querySelectorAll('[data-goto-tab]').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.gotoTab)));
  $('btn-theme-toggle').addEventListener('click', () => applyTheme(document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark'));
  $('btn-refresh').addEventListener('click', () => { refreshStatus(); loadReportsList(); loadPreflight(); loadSyncRecords(); });
  $('btn-preflight-all').addEventListener('click', () => loadPreflight(true));
  $('btn-snapshot-top').addEventListener('click', takeDiagnosticSnapshot);
  $('topbar-stop-btn').addEventListener('click', stopRunningJob);
  $('pb-stop-btn').addEventListener('click', stopRunningJob);
  $('pb-details-toggle').addEventListener('click', () => {
    const hidden = $('pb-metrics').classList.toggle('hidden');
    $('pb-details-toggle').textContent = hidden ? 'Details ▾' : 'Details ▴';
  });
  $('pb-dismiss-btn').addEventListener('click', () => {
    state.progressDismissed = true;
    $('progress-banner').classList.add('hidden');
    if (state.jobRunning) $('topbar-stop-btn').classList.remove('hidden');
  });
  $('pb-open-report-btn').addEventListener('click', () => state.lastReportFile && viewReport(state.lastReportFile));
  $('pb-copy-report-btn').addEventListener('click', async () => { if (state.lastReportPath) { await navigator.clipboard.writeText(state.lastReportPath); showToast('Copied path', 'ok'); } });
  $('btn-open-vault').addEventListener('click', async () => { try { await apiPost('/api/open-folder', { target: 'vault' }); } catch (err) { showToast(err.message, 'err'); } });
  $('btn-launch-viewer').addEventListener('click', launchViewer);
  $('btn-home-open-viewer').addEventListener('click', launchViewer);
  $('btn-nb-open-viewer').addEventListener('click', launchViewer);
  $('btn-upd-open-viewer').addEventListener('click', launchViewer);
  $('btn-reload-page')?.addEventListener('click', () => window.location.reload());

  // Wrong-key retry
  $('btn-dismiss-wrong-key').addEventListener('click', () => $('wrong-key-box').classList.add('hidden'));
  $('btn-retry-saved-key').addEventListener('click', () => state.lastAction && runAction(state.lastAction, { ...state.lastActionOptions, key: undefined }));
  $('btn-retry-new-key').addEventListener('click', async () => {
    const k = $('retry-new-key').value.trim(); if (!k) { showToast('Paste new 64-digit key first.', 'err'); return; }
    try {
      await apiPost('/api/keys/save', { key: k, label: $('retry-new-key-label').value.trim() || 'Rotated Key' });
      $('retry-new-key').value = ''; $('retry-new-key-label').value = '';
      await loadKeyHistory(); await refreshStatus(); showToast('Saved new key. Retrying...', 'ok');
      if (state.lastAction) runAction(state.lastAction, { ...state.lastActionOptions, key: undefined });
    } catch (err) { showToast(err.message, 'err'); }
  });

  // Update from Phone
  $('btn-apply-reuse-db')?.addEventListener('click', () => {
    $('upd-reuse-local-db').checked = true;
    $('upd-reuse-hint')?.classList.add('hidden');
    showToast('Will reuse backup already on PC!', 'ok');
  });
  $('upd-reuse-local-db')?.addEventListener('change', () => {
    if ($('upd-reuse-local-db').checked) $('upd-reuse-hint')?.classList.add('hidden');
  });
  $('btn-toggle-new-phone').addEventListener('click', () => $('new-phone-card').classList.toggle('hidden'));
  $('btn-close-new-phone').addEventListener('click', () => $('new-phone-card').classList.add('hidden'));
  $('btn-create-new-phone').addEventListener('click', async () => {
    try {
      const r = await apiPost('/api/phones/new-vault', { name: $('new-phone-name').value.trim(), vaultDir: $('new-phone-dir').value.trim(), switchNow: $('new-phone-switch').checked });
      $('new-phone-name').value = ''; $('new-phone-dir').value = ''; $('new-phone-card').classList.add('hidden');
      showToast(`Created separate vault -> ${r.created}`, 'ok'); refreshStatus(); loadPreflight(); loadSyncRecords();
    } catch (err) { showToast(err.message, 'err'); }
  });
  $('btn-upd-recheck').addEventListener('click', () => loadPreflight(true));
  $('btn-preview-media-diff').addEventListener('click', () => runAction('preview-media', {}));
  $('btn-run-update').addEventListener('click', () => {
    const k = $('upd-key').value.trim();
    runAction('update', {
      copyName: $('upd-copy-name').value.trim() || defaultCopyName(),
      skipDb: !$('upd-do-db').checked,
      skipContacts: !$('upd-do-contacts').checked,
      reuseLocalDb: $('upd-reuse-local-db').checked,
      noPullMedia: !$('upd-pull-media').checked,
      noArchiveConflicts: !$('upd-archive-conflicts').checked,
      skipThumbs: !$('upd-do-thumbs').checked,
      forceSamePhone: $('upd-force-same-phone').checked,
      key: k || undefined,
    });
    $('upd-key').value = '';
  });

  // New Backup Wizard
  $('btn-doctor-quick').addEventListener('click', async () => { try { renderDoctor((await apiGet('/api/doctor')).doctor); showToast('PC Check complete!', 'ok'); } catch (err) { showToast(err.message, 'err'); } });
  $('btn-nb-save-folder').addEventListener('click', async () => {
    try { await apiPost('/api/config', { vault_dir: $('nb-vault-dir').value.trim() }); showToast('Folder saved!', 'ok'); refreshStatus(); loadPreflight(); }
    catch (err) { showToast(err.message, 'err'); }
  });
  $('btn-toggle-nb-newphone').addEventListener('click', () => $('nb-newphone-box').classList.toggle('hidden'));
  $('btn-nb-create-phone').addEventListener('click', async () => {
    try {
      const r = await apiPost('/api/phones/new-vault', { name: $('nb-new-name').value.trim(), vaultDir: $('nb-new-dir').value.trim(), switchNow: true });
      $('nb-new-name').value = ''; $('nb-new-dir').value = ''; $('nb-newphone-box').classList.add('hidden');
      showToast(`Created -> ${r.created}`, 'ok'); refreshStatus(); loadPreflight();
    } catch (err) { showToast(err.message, 'err'); }
  });
  $('btn-check-adb').addEventListener('click', () => loadPreflight(true));
  $('btn-nb-pull-db').addEventListener('click', () => runAction('pull-db', { copyName: $('nb-copy-name').value.trim() || defaultCopyName() }));
  $('btn-nb-pull-media').addEventListener('click', () => runAction('pull-media', { update: true, copyName: $('nb-copy-name').value.trim() || defaultCopyName() }));
  $('btn-nb-decrypt').addEventListener('click', async () => {
    const k = $('nb-key').value.trim(); const lbl = $('nb-key-label').value.trim();
    if (k) {
      try { await apiPost('/api/keys/save', { key: k, label: lbl || 'New Backup Key' }); $('nb-key').value = ''; $('nb-key-label').value = ''; await loadKeyHistory(); await refreshStatus(); }
      catch (err) { showToast(err.message, 'err'); return; }
    }
    runAction('decrypt', {});
  });
  $('btn-nb-merge').addEventListener('click', () => runAction('merge-db', { copyName: $('nb-copy-name').value.trim() || defaultCopyName() }));
  $('btn-nb-build-index').addEventListener('click', () => runAction('export', {}));

  // Multi-File Zip / Txt Queue + Drag & Drop + Batch Import
  function guessChatFromFilename(name) {
    const clean = String(name || '').replace(/\.(zip|txt)$/i, '').trim();
    const m = clean.match(/^WhatsApp Chat with\s+(.+)$/i);
    if (!m) return '';
    return m[1].replace(/_\d{6}_\d+$/, '').trim();
  }

  function addFilesToZipQueue(items) {
    let added = 0;
    const sameChat = $('zip-same-chat-toggle')?.checked;
    const fallbackChat = $('zip-chat')?.value.trim() || '';
    for (const it of items) {
      const p = String(it.path || '').trim();
      if (!p) continue;
      if (state.zipQueue.some((x) => x.path.toLowerCase() === p.toLowerCase())) continue;
      const name = it.name || p.split(/[\\/]/).pop() || p;
      state.zipQueue.push({
        path: p,
        name,
        size: Number(it.size || 0),
        staged: Boolean(it.staged),
        chat: sameChat && fallbackChat ? fallbackChat : (guessChatFromFilename(name) || fallbackChat),
      });
      added += 1;
    }
    renderZipQueue();
    return added;
  }

  function renderZipQueue() {
    const wrap = $('zip-queue-wrap');
    const list = $('zip-queue-list');
    const clearBtn = $('btn-zip-clear-all');
    const cntEl = $('zip-queue-count');
    const impBtn = $('btn-import-zip');
    const sameChat = $('zip-same-chat-toggle')?.checked;
    const n = state.zipQueue.length;

    wrap?.classList.toggle('hidden', n === 0);
    clearBtn?.classList.toggle('hidden', n === 0);
    if (cntEl) cntEl.textContent = `${n} file${n === 1 ? '' : 's'} selected`;
    if (impBtn) impBtn.textContent = n > 0 ? `Import All (${n} File${n === 1 ? '' : 's'})` : 'Import All Selected Files';
    if ($('zip-chat-label')) {
      $('zip-chat-label').innerHTML = sameChat
        ? 'Shared target chat <small>(optional — auto if blank)</small>'
        : 'Target chat <small>(optional — auto-detected)</small>';
    }
    if (!list) return;
    list.innerHTML = '';

    state.zipQueue.forEach((item, idx) => {
      const row = document.createElement('div');
      row.className = 'zip-q-row';

      const badge = document.createElement('span');
      const isTxt = item.name.toLowerCase().endsWith('.txt');
      badge.className = `tag ${isTxt ? '' : 'tag-safe'}`;
      badge.textContent = isTxt ? 'TXT' : 'ZIP';

      const info = document.createElement('div');
      info.className = 'zip-q-name';
      info.title = item.path;
      info.textContent = item.name;
      const meta = document.createElement('span');
      meta.className = 'zip-q-meta tabular';
      meta.textContent = `${item.size > 0 ? fmtBytes(item.size) : 'Path'}${item.staged ? ' · Dropped' : ''}`;
      info.appendChild(meta);

      const chatInput = document.createElement('input');
      chatInput.type = 'text';
      chatInput.placeholder = 'Auto-detect from file (optional)';
      chatInput.value = sameChat ? ($('zip-chat')?.value.trim() || item.chat) : item.chat;
      chatInput.disabled = Boolean(sameChat);
      chatInput.addEventListener('input', (e) => { state.zipQueue[idx].chat = e.target.value; });

      const rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'btn btn-ghost btn-xs';
      rm.title = 'Remove file';
      rm.textContent = '✕';
      rm.addEventListener('click', () => { state.zipQueue.splice(idx, 1); renderZipQueue(); });

      row.append(badge, info, chatInput, rm);
      list.appendChild(row);
    });
  }

  function resolveEffectiveZipItems() {
    const fallback = $('zip-chat')?.value.trim() || '';
    const sameChat = Boolean($('zip-same-chat-toggle')?.checked);
    const items = state.zipQueue.map((it) => ({
      path: it.path,
      name: it.name,
      chat: sameChat ? (fallback || it.chat) : (it.chat.trim() || fallback),
    }));
    // Also support single pasted path even if user didn't click "+ Add"
    const pasted = $('zip-path')?.value.trim() || '';
    if (pasted && !items.some((x) => x.path.toLowerCase() === pasted.toLowerCase())) {
      const nm = pasted.split(/[\\/]/).pop() || pasted;
      items.push({ path: pasted, name: nm, chat: fallback || guessChatFromFilename(nm) });
    }
    return items;
  }

  async function stageDroppedFiles(fileList) {
    if (state.jobRunning) { showToast('Wait until the running job finishes first.', 'info'); return; }
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const valid = files.filter((f) => /\.(zip|txt)$/i.test(f.name));
    const skipped = files.length - valid.length;
    if (!valid.length) { showToast('Only .zip and .txt files are supported.', 'err'); return; }
    showToast(`Staging ${valid.length} dropped file(s)...`, 'info');
    const stagedItems = [];
    for (const f of valid) {
      try {
        const res = await fetch('/api/zip/stage-upload', {
          method: 'POST',
          headers: {
            'X-WTSB-Token': CSRF,
            'X-Filename': encodeURIComponent(f.name),
            'Content-Type': 'application/octet-stream',
          },
          body: f,
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 403 && /X-WTSB-Token|CSRF/i.test(data.error || '')) {
          $('csrf-reload-banner')?.classList.remove('hidden');
          throw new Error('WTSB restarted — click Reload above to reconnect.');
        }
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        stagedItems.push({ path: data.path, name: data.name, size: data.size, staged: true });
      } catch (err) {
        showToast(`${f.name}: ${err.message}`, 'err');
      }
    }
    const added = addFilesToZipQueue(stagedItems);
    if (added > 0) {
      showToast(`Added ${added} dropped file(s)${skipped ? ` (${skipped} ignored)` : ''}!`, 'ok');
    }
  }

  const dropzone = $('zip-dropzone');
  if (dropzone) {
    ['dragenter', 'dragover'].forEach((ev) => {
      dropzone.addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); dropzone.classList.add('drag-over'); });
    });
    ['dragleave', 'drop'].forEach((ev) => {
      dropzone.addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); dropzone.classList.remove('drag-over'); });
    });
    dropzone.addEventListener('drop', (e) => stageDroppedFiles(e.dataTransfer?.files));
  }

  $('btn-browse-zip')?.addEventListener('click', async () => {
    const btn = $('btn-browse-zip');
    btn.disabled = true;
    try {
      const r = await apiPost('/api/pick-file', { purpose: 'zip' });
      if (r.cancelled) return;
      const list = Array.isArray(r.files) && r.files.length ? r.files : (r.path ? [{ path: r.path, name: r.name, size: 0 }] : []);
      const added = addFilesToZipQueue(list);
      showToast(added > 0 ? `Added ${added} file(s) (${state.zipQueue.length} total)!` : 'Already in queue.', 'ok');
    } catch (err) {
      showToast(err.message, 'err');
    } finally {
      btn.disabled = state.jobRunning;
    }
  });
  $('btn-zip-add-path')?.addEventListener('click', () => {
    const p = $('zip-path').value.trim().replace(/^"|"$/g, '');
    if (!p) return;
    const added = addFilesToZipQueue([{ path: p, name: p.split(/[\\/]/).pop() || p, size: 0, staged: false }]);
    $('zip-path').value = '';
    if (added > 0) showToast(`Added to queue (${state.zipQueue.length} total)`, 'ok');
  });
  $('zip-path')?.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); $('btn-zip-add-path')?.click(); } });
  $('btn-zip-clear-all')?.addEventListener('click', () => { state.zipQueue = []; renderZipQueue(); $('zip-preview-box').classList.add('hidden'); });
  $('zip-same-chat-toggle')?.addEventListener('change', renderZipQueue);
  $('zip-chat')?.addEventListener('input', () => { if ($('zip-same-chat-toggle')?.checked) renderZipQueue(); });

  $('btn-preview-zip').addEventListener('click', async () => {
    const items = resolveEffectiveZipItems();
    if (!items.length) { showToast('Select or drop at least one .zip / .txt file first.', 'err'); return; }
    const myPhone = $('zip-my-phone')?.value.trim() || '';
    if (!myPhone) { showToast('Enter your own phone number first (saved once so WTSB knows which messages are yours!).', 'err'); $('zip-my-phone')?.focus(); return; }
    const box = $('zip-preview-box'); box.classList.remove('hidden'); box.innerHTML = '';
    const me = $('zip-me').value.trim() || 'You';
    const btn = $('btn-preview-zip'); btn.disabled = true;
    let sumNew = 0; let sumDup = 0; let sumMedia = 0; let okCount = 0;
    try {
      for (const it of items) {
        const row = document.createElement('div');
        row.className = 'zip-prev-row';
        try {
          const r = await apiPost('/api/zip/preview', { path: it.path, chat: it.chat || '', me, myPhone });
          okCount += 1; sumNew += Number(r.newCount || 0); sumDup += Number(r.duplicateCount || 0); sumMedia += Number(r.mediaMatchedCount ?? r.mediaCount ?? 0);
          const nestTxt = r.nestedZipCount > 0 ? ` · ${r.nestedZipCount} nested zip` : '';
          const missTxt = r.mediaMissingCount > 0 ? ` (${r.mediaMissingCount} missing)` : '';
          const autoTxt = r.autoDetectedChat ? ' (auto-detected)' : '';
          const reasonTxt = r.matchReason && r.matchReason.startsWith('overlap:')
            ? ` [${r.matchReason.replace('overlap:', '')} overlap]`
            : (r.matchReason && r.matchReason.startsWith('sender:') ? ' [matched sender]' : '');
          const hintTxt = (!r.matchedExisting && r.overlapHint)
            ? ` • Note: ${r.overlapHint.overlapPct}% overlaps "${r.overlapHint.name}"`
            : '';
          row.textContent = `${it.name} → ${r.matchedExisting ? `Merge "${r.matchedName}"${reasonTxt}` : `New "${r.matchedName}"`}${autoTxt}${hintTxt} · +${fmtNum(r.newCount)} new, ${fmtNum(r.duplicateCount)} dups, ${fmtNum(r.fromMeCount)} yours · Media ${fmtNum(r.mediaMatchedCount ?? r.mediaCount)}/${fmtNum(r.mediaCount)}${missTxt}${nestTxt}`;
          if (Number(r.fromMeCount || 0) === 0 && Array.isArray(r.sendersFound) && r.sendersFound.length > 0) {
            const chipWrap = document.createElement('div');
            chipWrap.className = 'sender-chips';
            const lbl = document.createElement('span');
            lbl.className = 'muted-note';
            lbl.textContent = '0 matched as YOU — click your name in this file:';
            chipWrap.appendChild(lbl);
            for (const snd of r.sendersFound.slice(0, 6)) {
              const cb = document.createElement('button');
              cb.type = 'button';
              cb.className = 'sender-chip';
              cb.textContent = `${snd.name} (${fmtNum(snd.count)})`;
              cb.addEventListener('click', () => {
                const curList = ($('zip-me').value || '').split(',').map((s) => s.trim()).filter(Boolean);
                if (!curList.some((x) => x.toLowerCase() === String(snd.name).toLowerCase())) {
                  curList.push(String(snd.name));
                  $('zip-me').value = curList.join(', ');
                }
                showToast(`Added "${snd.name}" as your name — re-checking...`, 'ok');
                $('btn-preview-zip').click();
              });
              chipWrap.appendChild(cb);
            }
            row.appendChild(chipWrap);
          }
        } catch (err) {
          row.classList.add('err');
          row.textContent = `${it.name}: ${err.message}`;
        }
        box.appendChild(row);
      }
      const tot = document.createElement('strong');
      tot.textContent = `Total ready (${okCount}/${items.length} files): +${fmtNum(sumNew)} new messages, ${fmtNum(sumDup)} duplicates skipped, ${fmtNum(sumMedia)} attachments.`;
      box.prepend(tot);
    } finally {
      btn.disabled = state.jobRunning;
    }
  });
  $('btn-import-zip').addEventListener('click', () => {
    const items = resolveEffectiveZipItems();
    if (!items.length) { showToast('Select or drop at least one .zip / .txt file first.', 'err'); return; }
    const myPhone = $('zip-my-phone')?.value.trim() || '';
    if (!myPhone) { showToast('Enter your own phone number first (required so WTSB knows which messages are yours!).', 'err'); $('zip-my-phone')?.focus(); return; }
    const me = $('zip-me').value.trim() || 'You';
    const rebuildIndex = $('zip-rebuild-index').checked;
    if (items.length === 1) {
      runAction('import-zip', { path: items[0].path, chat: items[0].chat || '', me, myPhone, rebuildIndex });
    } else {
      runAction('import-zip-batch', { items, me, myPhone, rebuildIndex });
    }
  });

  // Recheck & Fix Imports (auto-runs on Import .zip open and after every import!)
  let recheckDirty = false;
  async function loadImportRecheck(includeDisk = true) {
    const tag = $('recheck-status-tag');
    const area = $('recheck-summary-area');
    const btn = $('btn-recheck-imports');
    if (!tag || !area) return;
    if (btn) btn.disabled = true;
    tag.className = 'tag';
    tag.textContent = includeDisk ? 'Scanning...' : 'Checking...';
    try {
      const data = await apiGet(`/api/imports/recheck?disk=${includeDisk ? '1' : '0'}`);
      const align = data.alignmentIssues || [];
      const dups = data.duplicateChats || [];
      const dm = data.duplicateMedia || { duplicateFiles: 0, wasteBytes: 0, duplicateGroups: 0 };
      const batches = data.batches || [];
      const totalIssues = align.length + dups.length + (dm.duplicateFiles > 0 ? 1 : 0);

      tag.className = `tag ${totalIssues > 0 ? 'tag-warn' : 'tag-safe'}`;
      tag.textContent = totalIssues > 0 ? `${totalIssues} to review` : 'All clean';
      $('btn-recheck-rebuild')?.classList.toggle('hidden', !recheckDirty);

      area.innerHTML = '';
      if (totalIssues === 0) {
        const ok = document.createElement('div');
        ok.className = 'recheck-item ok';
        ok.textContent = data.totalImportedChats > 0
          ? `All ${data.totalImportedChats} imported chat(s) look clean — alignment OK, no split duplicates${includeDisk ? ', 0 duplicate media files' : ''}.`
          : 'No imported chats yet.';
        area.appendChild(ok);
      }

      // 1. Duplicate / Split Chats
      for (const d of dups) {
        const top = d.candidates?.[0];
        if (!top) continue;
        const box = document.createElement('div');
        box.className = 'recheck-item warn';
        const head = document.createElement('div');
        head.className = 'recheck-item-head';
        const title = document.createElement('strong');
        title.textContent = `Split chat: "${d.sourceName}" (${fmtNum(d.sourceCount)} msgs) → "${top.name}"`;
        const mb = document.createElement('button');
        mb.type = 'button'; mb.className = 'btn btn-warn btn-xs';
        mb.textContent = `Merge into ${top.name}`;
        mb.disabled = state.jobRunning;
        mb.addEventListener('click', async () => {
          mb.disabled = true;
          try {
            const res = await apiPost('/api/imports/merge-chats', { sourceJid: d.sourceJid, targetJid: top.jid });
            recheckDirty = true;
            showToast(`Merged! +${fmtNum(res.moved)} moved, ${fmtNum(res.deduped)} dups skipped.`, 'ok');
            loadImportRecheck(includeDisk);
          } catch (err) { showToast(err.message, 'err'); mb.disabled = false; }
        });
        head.append(title, mb);
        const sub = document.createElement('div');
        sub.className = 'recheck-item-sub';
        sub.textContent = `${top.phoneDisplay} · ${top.overlapPct > 0 ? `${top.overlapPct}% message overlap (${fmtNum(top.sharedCount)} shared)` : (top.reason || 'name match')} · Target has ${fmtNum(top.totalCount)} msgs.`;
        box.append(head, sub);
        area.appendChild(box);
      }

      // 2. Sender Alignment Issues
      for (const a of align) {
        const box = document.createElement('div');
        box.className = 'recheck-item warn';
        const head = document.createElement('div');
        head.className = 'recheck-item-head';
        const title = document.createElement('strong');
        title.textContent = `Alignment: "${a.name}" (${a.phoneDisplay}) — 0 messages on your right side`;
        const flipBtn = document.createElement('button');
        flipBtn.type = 'button'; flipBtn.className = 'btn btn-primary btn-xs';
        flipBtn.textContent = 'Flip Selected → You';
        const picked = new Set((a.suggestedSenders || []).map(String));
        flipBtn.disabled = state.jobRunning || picked.size === 0;
        head.append(title, flipBtn);
        const chips = document.createElement('div');
        chips.className = 'sender-chips';
        for (const s of (a.senders || [])) {
          const cb = document.createElement('button');
          cb.type = 'button';
          cb.className = 'sender-chip' + (picked.has(s.name) ? ' picked' : '');
          cb.textContent = `${s.name} (${fmtNum(s.count)})`;
          cb.addEventListener('click', () => {
            if (picked.has(s.name)) picked.delete(s.name);
            else picked.add(s.name);
            cb.classList.toggle('picked', picked.has(s.name));
            flipBtn.disabled = state.jobRunning || picked.size === 0;
          });
          chips.appendChild(cb);
        }
        flipBtn.addEventListener('click', async () => {
          flipBtn.disabled = true;
          try {
            const res = await apiPost('/api/imports/flip-sender', { jid: a.jid, senders: [...picked], saveAliases: true });
            recheckDirty = true;
            if (res.myExportNames) $('zip-me').value = res.myExportNames;
            showToast(`Flipped ${fmtNum(res.flipped)} msgs to your right side!`, 'ok');
            loadImportRecheck(includeDisk);
          } catch (err) { showToast(err.message, 'err'); flipBtn.disabled = false; }
        });
        const sub = document.createElement('div');
        sub.className = 'recheck-item-sub';
        sub.textContent = a.isGroup ? 'Group chat — click ONLY your own name(s), then flip.' : 'Click your own name in this export, then flip (saved for future imports!).';
        box.append(head, sub, chips);
        area.appendChild(box);
      }

      // 3. Duplicate Media on Disk
      if (dm.duplicateFiles > 0) {
        const box = document.createElement('div');
        box.className = 'recheck-item warn';
        const head = document.createElement('div');
        head.className = 'recheck-item-head';
        const title = document.createElement('strong');
        title.textContent = `Duplicate files on disk: ${fmtNum(dm.duplicateFiles)} extra copies (${fmtBytes(dm.wasteBytes)} wasted)`;
        const cb = document.createElement('button');
        cb.type = 'button'; cb.className = 'btn btn-warn btn-xs';
        cb.textContent = `Clean Duplicates (${fmtBytes(dm.wasteBytes)})`;
        cb.disabled = state.jobRunning;
        cb.addEventListener('click', async () => {
          cb.disabled = true;
          try {
            const res = await apiPost('/api/imports/dedup-media', {});
            recheckDirty = true;
            showToast(`Removed ${fmtNum(res.filesRemoved)} duplicate files — freed ${fmtBytes(res.bytesFreed)}!`, 'ok');
            loadImportRecheck(true);
          } catch (err) { showToast(err.message, 'err'); cb.disabled = false; }
        });
        head.append(title, cb);
        const sub = document.createElement('div');
        sub.className = 'recheck-item-sub';
        sub.textContent = 'SHA-256 verified before removal. Database media links update to the surviving copy first.';
        box.append(head, sub);
        area.appendChild(box);
      }

      // 4. Import Batches & Editable Custom Marks
      $('recheck-batches-count').textContent = String(batches.length);
      const tbody = $('recheck-batches-tbody');
      tbody.innerHTML = '';
      if (!batches.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="muted-note">No import batches yet.</td></tr>';
      } else {
        for (const b of batches) {
          const tr = document.createElement('tr');
          const tdC = document.createElement('td'); tdC.textContent = b.chatName; tdC.title = b.phoneDisplay;
          const tdT = document.createElement('td');
          const bd = document.createElement('span');
          bd.className = `tag ${b.isHybrid ? 'tag-warn' : ''}`;
          bd.textContent = b.isHybrid ? 'Hybrid' : 'Imported';
          tdT.appendChild(bd);
          const tdS = document.createElement('td'); tdS.className = 'col-src'; tdS.textContent = b.sourceFile || '—'; tdS.title = `${b.sourceFile} • ${fmtTimeLocal(b.importedAt ? new Date(b.importedAt).toISOString() : '')}`;
          const tdN = document.createElement('td'); tdN.textContent = fmtNum(b.msgCount);
          const tdM = document.createElement('td');
          const mr = document.createElement('div'); mr.className = 'recheck-mark-row';
          const inp = document.createElement('input'); inp.type = 'text'; inp.value = b.mark || 'Mark 1'; inp.maxLength = 32;
          const sv = document.createElement('button'); sv.type = 'button'; sv.className = 'btn btn-secondary btn-xs'; sv.textContent = 'Save';
          sv.addEventListener('click', async () => {
            try {
              await apiPost('/api/imports/rename-batch', { batchId: b.batchId, mark: inp.value.trim() });
              recheckDirty = true;
              $('btn-recheck-rebuild')?.classList.remove('hidden');
              showToast(`Mark saved -> "${inp.value.trim()}"`, 'ok');
            } catch (err) { showToast(err.message, 'err'); }
          });
          mr.append(inp, sv); tdM.appendChild(mr);
          tr.append(tdC, tdT, tdS, tdN, tdM);
          tbody.appendChild(tr);
        }
      }
    } catch (err) {
      tag.className = 'tag tag-err';
      tag.textContent = 'Error';
      area.innerHTML = '';
      const e = document.createElement('div'); e.className = 'recheck-item'; e.textContent = err.message;
      area.appendChild(e);
    } finally {
      if (btn) btn.disabled = state.jobRunning;
    }
  }
  $('btn-recheck-imports')?.addEventListener('click', () => loadImportRecheck(true));
  $('btn-recheck-rebuild')?.addEventListener('click', () => {
    recheckDirty = false;
    $('btn-recheck-rebuild')?.classList.add('hidden');
    runAction('export', { skipMatch: false, skipThumbs: false });
  });

  // Generic & Tools
  document.querySelectorAll('[data-run-action]').forEach((b) => b.addEventListener('click', () => runAction(b.dataset.runAction)));
  $('btn-thumbnails').addEventListener('click', () => {
    const lim = $('thumb-limit').value.trim();
    runAction('thumbnails', { workers: Number($('thumb-workers').value || 4), limit: lim ? Number(lim) : undefined });
  });
  $('btn-export').addEventListener('click', () => runAction('export', { skipMatch: $('exp-skip-match').checked, skipThumbs: $('exp-skip-thumbs').checked }));
  $('btn-decrypt').addEventListener('click', () => { const k = $('dec-key').value.trim(); runAction('decrypt', { key: k || undefined, input: $('dec-input').value.trim() || undefined }); $('dec-key').value = ''; });
  $('btn-merge-db').addEventListener('click', () => runAction('merge-db', { source: $('merge-source').value.trim() || undefined }));
  let cdb = null; $('chat-search-input').addEventListener('input', (e) => { clearTimeout(cdb); cdb = setTimeout(() => searchChats(e.target.value), 250); });
  $('btn-load-chats').addEventListener('click', () => searchChats($('chat-search-input').value));
  $('btn-export-chat').addEventListener('click', () => runAction('export-chat', { chat: $('chat-manual-input').value.trim() || $('chat-select').value, format: $('chat-format').value }));
  $('btn-save-phone-profile').addEventListener('click', async () => {
    try { await apiPost('/api/phones/profile', { serial: $('phone-select').value, label: $('phone-label-input').value.trim(), setActive: true }); showToast('Saved serial', 'ok'); loadPreflight(); }
    catch (err) { showToast(err.message, 'err'); }
  });

  // Cloud Gate
  $('btn-cloud-unlock').addEventListener('click', () => {
    if ($('cloud-gate-input').value.trim().toUpperCase() !== 'CLOUD') { showToast('Type CLOUD exactly.', 'err'); return; }
    $('cloud-gate-input').value = ''; setCloudUnlocked(true); showToast('Cloud unlocked', 'ok');
  });
  $('btn-cloud-lock').addEventListener('click', () => setCloudUnlocked(false));
  $('btn-cloud-check').addEventListener('click', async () => {
    $('drive-status-box').classList.remove('hidden');
    try { const r = await apiGet('/api/drive/status'); $('drive-message').textContent = r.message; $('drive-dot').className = 'dot ' + (r.remoteConfigured ? 'dot-green' : 'dot-amber'); }
    catch (err) { $('drive-message').textContent = err.message; }
  });
  $('btn-drive-config').addEventListener('click', async () => { try { await apiPost('/api/drive/configure', { confirmCloud: state.cloudUnlocked }); showToast('Opened rclone config', 'ok'); } catch (err) { showToast(err.message, 'err'); } });
  document.querySelectorAll('[data-drive-action]').forEach((b) => b.addEventListener('click', () => runAction('drive', { confirmCloud: state.cloudUnlocked, subaction: b.dataset.driveAction })));
  $('btn-drive-ids').addEventListener('click', () => runAction('drive', { confirmCloud: state.cloudUnlocked, subaction: 'ids', rebuildIndex: $('drive-ids-rebuild').checked }));

  // Reports
  $('btn-refresh-sys').addEventListener('click', loadSystemTelemetry);
  $('btn-take-snapshot').addEventListener('click', takeDiagnosticSnapshot);
  $('btn-view-latest-report').addEventListener('click', () => viewReport('latest'));
  $('btn-view-health-report').addEventListener('click', () => viewReport('health'));
  $('btn-refresh-reports').addEventListener('click', loadReportsList);
  $('btn-open-runs-folder').addEventListener('click', async () => { try { await apiPost('/api/open-folder', { target: 'runs' }); } catch (err) { showToast(err.message, 'err'); } });
  $('btn-copy-ai-prompt').addEventListener('click', async () => { if (state.inspectedReportPath) { await navigator.clipboard.writeText(`Read this WTSB background report and diagnose/fix any issue: ${state.inspectedReportPath}`); showToast('Copied fix prompt', 'ok'); } });
  $('btn-copy-report-path').addEventListener('click', async () => { if (state.inspectedReportPath) { await navigator.clipboard.writeText(state.inspectedReportPath); showToast('Copied path', 'ok'); } });
  $('btn-download-report').addEventListener('click', () => {
    if (!state.inspectedReportObj) return;
    const blob = new Blob([JSON.stringify(state.inspectedReportObj, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob); const a = document.createElement('a'); a.href = url; a.download = state.inspectedReportFile || 'wtsb_report.json'; a.click(); URL.revokeObjectURL(url);
  });

  // Settings
  $('btn-save-config').addEventListener('click', async () => {
    try {
      await apiPost('/api/config', {
        vault_dir: $('cfg-vault-dir').value.trim(), key_file: $('cfg-key-file').value.trim(),
        drive_remote: $('cfg-drive-remote').value.trim(), drive_folder: $('cfg-drive-folder').value.trim(),
        thumb_workers: Number($('cfg-thumb-workers').value || 4),
      });
      showToast('Saved config!', 'ok'); refreshStatus();
    } catch (err) { showToast(err.message, 'err'); }
  });
  $('btn-save-key').addEventListener('click', async () => {
    const val = $('save-key-input').value.trim(); if (!val) { showToast('Paste 64-digit key first.', 'err'); return; }
    try {
      const r = await apiPost('/api/keys/save', { key: val, label: $('save-key-label').value.trim() });
      $('save-key-input').value = ''; $('save-key-label').value = '';
      showToast(`Saved key (${r.source})`, 'ok'); refreshStatus(); loadKeyHistory();
    } catch (err) { showToast(err.message, 'err'); }
  });
  $('btn-run-leaks').addEventListener('click', () => runAction('check-leaks', { path: $('leak-custom-path').value.trim() || undefined }));
  document.querySelectorAll('[data-open-folder]').forEach((b) => b.addEventListener('click', async () => {
    try { const r = await apiPost('/api/open-folder', { target: b.dataset.openFolder }); showToast(`Opened ${r.opened}`, 'ok'); } catch (err) { showToast(err.message, 'err'); }
  }));
  $('btn-shutdown').addEventListener('click', async () => {
    try { await apiPost('/api/shutdown'); showToast('WTSB stopped.', 'info'); stopPolling(); setJobUI({ status: 'stopped', label: 'Server stopped' }); } catch (err) { showToast(err.message, 'err'); }
  });

  // Console controls
  $('console-bar-toggle').addEventListener('click', () => setConsoleOpen(!state.consoleOpen));
  $('btn-toggle-console').addEventListener('click', () => setConsoleOpen(!state.consoleOpen));
  $('btn-expand-console').addEventListener('click', () => {
    if (!state.consoleOpen) setConsoleOpen(true);
    const tall = $('console-dock').classList.toggle('tall');
    document.body.classList.toggle('console-tall', state.consoleOpen && tall);
    $('btn-expand-console').textContent = tall ? 'Normal' : 'Tall';
  });
  document.querySelectorAll('.fpill').forEach((b) => b.addEventListener('click', () => {
    document.querySelectorAll('.fpill').forEach((x) => x.classList.remove('active')); b.classList.add('active'); state.consoleFilter = b.dataset.filter; rebuildConsoleView();
  }));
  $('console-search').addEventListener('input', (e) => { state.consoleSearch = e.target.value; rebuildConsoleView(); });
  $('console-timestamps').addEventListener('change', rebuildConsoleView);
  $('btn-load-log').addEventListener('click', async () => { setConsoleOpen(true); try { const r = await apiGet('/api/logs/tail'); appendConsoleEntries([`=== Tail: ${r.path} ===`, ...(r.lines || [])], true); } catch (err) { showToast(err.message, 'err'); } });
  $('btn-copy-log').addEventListener('click', async () => { try { await navigator.clipboard.writeText($('console-output').innerText); showToast('Copied log', 'ok'); } catch { showToast('Clipboard blocked', 'err'); } });
  $('btn-clear-log').addEventListener('click', () => appendConsoleEntries([], true));

  // Init
  setCloudUnlocked(false);
  refreshStatus();
  loadReportsList();
  loadPreflight();
  loadSyncRecords();
  loadKeyHistory();
})();

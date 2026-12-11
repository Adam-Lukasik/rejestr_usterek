// tickets.js — System Zgłoszeń (frontend): tickety ECR/ECN, kanban, kalendarz.
// Działa wyłącznie gdy serwer zwraca serverMode=true. Ładowany po translations.js,
// korzysta z globalnych helperów rejestr_usterek.html: STATE, t(), apiCall(),
// escapeHtml(), showToast(), openModal(), closeModal().

/* global STATE, t, apiCall, escapeHtml, showToast, openModal, closeModal, switchView, loadAllData */

const TK = {
  meta: null,          // {types, priorities, statuses, departments, badges}
  users: [],           // lista użytkowników (do wykonawców/obserwatorów)
  projects: [],        // kody PS
  filters: { department: '', type: '', priority: '', mine: '', status: '', q: '', project_ps: '' },
  list: [],
  current: null,       // detal otwartego ticketu
  pendingPhotos: [],   // zdjęcia do wgrania przy tworzeniu
  pendingDocs: [],
  editingId: null,     // id edytowanego ticketu (null = nowy)
  kanbanTimer: null,
  calCursor: (() => { const d = new Date(); return { y: d.getFullYear(), m: d.getMonth() }; })(),
  calMode: 'month',
  calScope: 'mine',
  adminTab: 'depts',
  inited: false,
};
window.TK = TK;

/* ── Dostępność systemu zgłoszeń ─────────────────────────────────────────── */
function ticketsAvailable() {
  return !!(STATE.serverMode && STATE.activeUser);
}

function ticketsInitDone() { return TK.inited; }

/* ── Widoczność sekcji zgłoszeń w menu (serverMode + rola) ───────────────── */
function ticketsNavVisibility() {
  const u = STATE.activeUser;
  const serverMode = !!STATE.serverMode;
  const isOperator = u && u.role === 'operator';
  const showTickets = serverMode && !!u;

  // sekcja Zgłoszenia
  const ids = ['nav-section-tickets', 'nav-tickets-kanban', 'nav-tickets-calendar',
               'nav-tickets-list', 'nav-tickets-new'];
  ids.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = showTickets ? '' : 'none';
  });
  const adm = document.getElementById('nav-tickets-admin');
  if (adm) adm.style.display = (showTickets && u.is_ticket_admin) ? '' : 'none';

  // operator — ukryj wszystko poza zgłoszeniami i kontem
  const registerItems = [
    'nav-unit-list', 'nav-dashboard', 'nav-new-defect', 'nav-zuken-menu',
    'nav-project-hub', 'nav-projects', 'nav-dictionaries', 'nav-developer',
    'nav-users', 'nav-backup', 'nav-refresh',
  ];
  registerItems.forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    if (isOperator) {
      el.dataset.opHidden = '1';
      el.style.display = 'none';
    } else if (el.dataset.opHidden) {
      delete el.dataset.opHidden;
      el.style.display = '';
      // przywróć logikę widoczności zależną od roli (users/dev) — updateUserBadge to przestawia
    }
  });
  // tytuły sekcji Codzienne/Projekt/Konfiguracja
  document.querySelectorAll('.nav-section-title').forEach(el => {
    if (el.id === 'nav-section-tickets') return;
    el.style.display = isOperator ? 'none' : '';
  });
  // sidebar: selektor projektu i lampa — bez sensu dla operatora
  const psWrap = document.getElementById('global-ps-select');
  if (psWrap && psWrap.closest) {
    const w = psWrap.closest('div');
    if (w) w.style.display = isOperator ? 'none' : '';
  }
  // kafelek w panelu projektu
  const hubTile = document.getElementById('hub-tile-tickets');
  if (hubTile) hubTile.style.display = showTickets ? '' : 'none';
  // gdy użytkownik NIE jest operatorem, przywróć standardową widoczność users/dev
  if (!isOperator && typeof updateUserBadge === 'function') {
    // updateUserBadge zarządza nav-users/nav-developer wg roli — nic nie rób tutaj
  }
}

/* ── Inicjalizacja po zalogowaniu ────────────────────────────────────────── */
async function ticketsInit() {
  if (!ticketsAvailable()) return;
  try {
    const [meta, users, projects] = await Promise.all([
      apiCall('/api/tickets/meta'),
      apiCall('/api/users/list').catch(() => []),
      apiCall('/api/tickets/projects').catch(() => ({ projects: [] })),
    ]);
    TK.meta = meta;
    TK.users = users || [];
    TK.projects = (projects && projects.projects) || [];
    TK.inited = true;
    tkUpdateBadges();
    tkRouteFromHash();
  } catch (e) {
    console.warn('[tickets] init failed:', e);
  }
}

/* ── Hash routing #ticket=<id> ───────────────────────────────────────────── */
function tkRouteFromHash() {
  const m = (location.hash || '').match(/ticket=([0-9a-f-]{36})/i);
  if (m) tkOpenTicket(m[1]);
}
window.addEventListener('hashchange', () => {
  if (ticketsAvailable() && TK.inited) tkRouteFromHash();
});

function tkSetHash(id) {
  try {
    history.replaceState(null, '', id ? ('#ticket=' + id) : location.pathname);
  } catch (e) {}
}

/* ── Etykiety i kolory ───────────────────────────────────────────────────── */
function tkTypeLabel(key) {
  const tp = (TK.meta && TK.meta.types || []).find(x => x.key === key);
  if (tp) return tp.label;
  const k = 'tickets.type.' + key;
  const v = t(k);
  return v === k ? key : v;
}
function tkTypePrefix(key) {
  const tp = (TK.meta && TK.meta.types || []).find(x => x.key === key);
  return tp ? (tp.prefix || tp.key).toUpperCase() : key.toUpperCase();
}
function tkStatusLabel(st) {
  const v = t('tickets.status.' + st);
  return v === 'tickets.status.' + st ? st : v;
}
function tkPriorityLabel(p) {
  const v = t('tickets.priority.' + p);
  return v === 'tickets.priority.' + p ? p : v;
}
function tkStatusColor(st) {
  return { new: '#f59e0b', in_progress: '#3b82f6', verification: '#a855f7',
           closed: '#10b981', rejected: '#ef4444', on_hold: '#64748b' }[st] || '#64748b';
}
function tkPriorityColor(p) {
  return { low: '#94a3b8', normal: '#3b82f6', high: '#f59e0b', critical: '#ef4444' }[p] || '#3b82f6';
}
function tkDept(key) {
  return (TK.meta && TK.meta.departments || []).find(d => d.key === key);
}
function tkDeptName(key) {
  const d = tkDept(key);
  return d ? d.name : key;
}
function tkDeptColor(key) {
  const d = tkDept(key);
  return d ? (d.color || '#2563eb') : '#2563eb';
}
function tkUserName(uid) {
  const u = TK.users.find(x => x.id === uid);
  return u ? (u.full_name || u.username) : '';
}
function tkUserDept(uid) {
  const u = TK.users.find(x => x.id === uid);
  return u ? (u.department || '') : '';
}
function tkInitials(name) {
  if (!name) return '?';
  const parts = name.trim().split(/\s+/);
  return (parts[0][0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase();
}
function tkIsManagerOf(deptKey) {
  const u = STATE.activeUser;
  if (!u) return false;
  if (u.is_ticket_admin) return true;
  return !!(u.is_manager && u.department === deptKey);
}
function tkOverdue(tk) {
  if (!tk.due_date || tk.status === 'closed' || tk.status === 'rejected') return false;
  return tk.due_date < new Date().toISOString().slice(0, 10);
}
function tkEsc(s) { return escapeHtml(s == null ? '' : String(s)); }
function tkFmtDate(iso) {
  if (!iso) return '—';
  return iso.slice(0, 10).split('-').reverse().join('.');
}
function tkFmtDateTime(iso) {
  if (!iso) return '—';
  const d = iso.replace('T', ' ').slice(0, 16);
  return d.slice(0, 10).split('-').reverse().join('.') + ' ' + d.slice(11);
}

/* ── Badges w menu ───────────────────────────────────────────────────────── */
async function tkUpdateBadges() {
  try {
    const meta = await apiCall('/api/tickets/meta');
    TK.meta = meta;
    const b = meta.badges || {};
    const n = (b.mine_open || 0);
    const el = document.getElementById('nav-badge-tickets');
    if (el) {
      el.textContent = n;
      el.style.display = n ? '' : 'none';
    }
    const hb = document.getElementById('hub-badge-tickets');
    if (hb) {
      hb.textContent = n;
      hb.style.display = n ? '' : 'none';
    }
  } catch (e) {}
}

/* ── Filtry — wspólny pasek dla listy/kanbana/kalendarza ─────────────────── */
function tkFilterBarHtml(idPrefix, opts) {
  opts = opts || {};
  const f = TK.filters;
  const depts = (TK.meta && TK.meta.departments) || [];
  const types = (TK.meta && TK.meta.types) || [];
  const pris = (TK.meta && TK.meta.priorities) || [];
  return `
  <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center; padding:10px 20px; background:var(--bg-card); border-bottom:1px solid var(--border); flex-shrink:0;">
    <input type="text" id="${idPrefix}-q" value="${tkEsc(f.q)}" placeholder="${tkEsc(t('tickets.filter.search'))}"
      style="padding:6px 10px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px; width:180px;">
    <select id="${idPrefix}-dept" style="padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <option value="">${tkEsc(t('tickets.filter.allDepts'))}</option>
      ${depts.map(d => `<option value="${tkEsc(d.key)}" ${f.department === d.key ? 'selected' : ''}>${tkEsc(d.name)}</option>`).join('')}
    </select>
    <select id="${idPrefix}-type" style="padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <option value="">${tkEsc(t('tickets.filter.allTypes'))}</option>
      ${types.map(x => `<option value="${tkEsc(x.key)}" ${f.type === x.key ? 'selected' : ''}>${tkEsc(x.label)}</option>`).join('')}
    </select>
    <select id="${idPrefix}-priority" style="padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <option value="">${tkEsc(t('tickets.filter.allPriorities'))}</option>
      ${pris.map(p => `<option value="${p}" ${f.priority === p ? 'selected' : ''}>${tkEsc(tkPriorityLabel(p))}</option>`).join('')}
    </select>
    <select id="${idPrefix}-mine" style="padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <option value="">${tkEsc(t('tickets.filter.allTickets'))}</option>
      <option value="assignee" ${f.mine === 'assignee' ? 'selected' : ''}>${tkEsc(t('tickets.filter.myAssignee'))}</option>
      <option value="created" ${f.mine === 'created' ? 'selected' : ''}>${tkEsc(t('tickets.filter.myCreated'))}</option>
      <option value="watcher" ${f.mine === 'watcher' ? 'selected' : ''}>${tkEsc(t('tickets.filter.myWatched'))}</option>
    </select>
    ${opts.status ? `<select id="${idPrefix}-status" style="padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <option value="">${tkEsc(t('tickets.filter.allStatuses'))}</option>
      ${((TK.meta && TK.meta.statuses) || []).map(s => `<option value="${s}" ${f.status === s ? 'selected' : ''}>${tkEsc(tkStatusLabel(s))}</option>`).join('')}
    </select>` : ''}
    ${opts.project ? `<select id="${idPrefix}-project" style="padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <option value="">${tkEsc(t('tickets.filter.allProjects'))}</option>
      ${TK.projects.map(p => `<option value="${tkEsc(p)}" ${f.project_ps === p ? 'selected' : ''}>${tkEsc(p)}</option>`).join('')}
    </select>` : ''}
    <button class="btn-secondary-action" id="${idPrefix}-apply" style="padding:6px 12px; font-size:12.5px;">${tkEsc(t('tickets.filter.apply'))}</button>
    <span id="${idPrefix}-count" style="margin-left:auto; font-size:12px; color:var(--text-muted);"></span>
  </div>`;
}

function tkReadFilters(idPrefix, opts) {
  opts = opts || {};
  const g = id => { const el = document.getElementById(idPrefix + '-' + id); return el ? el.value : ''; };
  TK.filters.q = g('q');
  TK.filters.department = g('dept');
  TK.filters.type = g('type');
  TK.filters.priority = g('priority');
  TK.filters.mine = g('mine');
  if (opts.status) TK.filters.status = g('status');
  if (opts.project) TK.filters.project_ps = g('project');
}

function tkFilterQuery() {
  const f = TK.filters;
  const p = new URLSearchParams();
  if (f.q) p.set('q', f.q);
  if (f.department) p.set('department', f.department);
  if (f.type) p.set('type', f.type);
  if (f.priority) p.set('priority', f.priority);
  if (f.mine) p.set('mine', f.mine);
  if (f.status) p.set('status', f.status);
  if (f.project_ps) p.set('project_ps', f.project_ps);
  return p.toString();
}

/* ── Widok LISTA zgłoszeń ────────────────────────────────────────────────── */
async function tkRenderList() {
  const host = document.getElementById('view-tickets-list');
  if (!host || !TK.inited) return;
  host.innerHTML = tkFilterBarHtml('tkl', { status: true, project: true }) +
    `<div id="tkl-body" style="flex:1; overflow-y:auto; padding:14px 20px;"></div>`;
  // przycisk eksportu CSV przy liczniku
  const cntSpan = host.querySelector('#tkl-count');
  if (cntSpan && !document.getElementById('tkl-export')) {
    const btn = document.createElement('button');
    btn.id = 'tkl-export';
    btn.className = 'btn-secondary-action';
    btn.style.cssText = 'padding:5px 10px; font-size:12px; margin-left:8px;';
    btn.textContent = '⬇ CSV';
    btn.title = t('tickets.list.exportTitle');
    btn.onclick = tkExportCsv;
    cntSpan.parentNode.insertBefore(btn, cntSpan);
  }
  document.getElementById('tkl-apply').onclick = () => { tkReadFilters('tkl', { status: true, project: true }); tkRenderListRows(); };
  document.getElementById('tkl-q').addEventListener('keydown', e => {
    if (e.key === 'Enter') { tkReadFilters('tkl', { status: true, project: true }); tkRenderListRows(); }
  });
  await tkRenderListRows();
}

async function tkRenderListRows() {
  const body = document.getElementById('tkl-body');
  if (!body) return;
  body.innerHTML = `<div style="padding:30px; text-align:center; color:var(--text-muted);">…</div>`;
  let rows = [];
  try {
    const d = await apiCall('/api/tickets?' + tkFilterQuery());
    rows = d.tickets || [];
  } catch (e) {
    body.innerHTML = `<div style="padding:30px; text-align:center; color:var(--red);">${tkEsc(e.message)}</div>`;
    return;
  }
  TK.list = rows;
  const cnt = document.getElementById('tkl-count');
  if (cnt) cnt.textContent = t('tickets.list.count', { v: rows.length });
  if (!rows.length) {
    body.innerHTML = `<div style="padding:40px; text-align:center; color:var(--text-muted);">${tkEsc(t('tickets.list.empty'))}</div>`;
    return;
  }
  body.innerHTML = `
  <table style="width:100%; border-collapse:collapse; font-size:12.5px;">
    <thead><tr style="text-align:left; color:var(--text-muted); border-bottom:2px solid var(--border);">
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.number'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.title'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.department'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.status'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.priority'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.assignee'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.due'))}</th>
      <th style="padding:7px 8px;">${tkEsc(t('tickets.col.created'))}</th>
    </tr></thead>
    <tbody>${rows.map(r => {
      const od = tkOverdue(r);
      return `<tr style="border-bottom:1px solid var(--border); cursor:pointer;" onclick="tkOpenTicket('${r.id}')" onmouseover="this.style.background='var(--bg-card-subtle)'" onmouseout="this.style.background=''">
        <td style="padding:7px 8px; white-space:nowrap; font-weight:600; color:var(--accent);">${tkEsc(r.number)}</td>
        <td style="padding:7px 8px; max-width:340px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
          <span style="display:inline-block; font-size:10px; font-weight:700; padding:1px 5px; border-radius:4px; color:#fff; background:${tkDeptColor(r.department)}; margin-right:5px;">${tkEsc(tkTypePrefix(r.type))}</span>
          ${tkEsc(r.title)}</td>
        <td style="padding:7px 8px;">${tkEsc(tkDeptName(r.department))}</td>
        <td style="padding:7px 8px;"><span style="font-size:11px; font-weight:600; padding:2px 8px; border-radius:10px; color:#fff; background:${tkStatusColor(r.status)};">${tkEsc(tkStatusLabel(r.status))}</span></td>
        <td style="padding:7px 8px;"><span style="color:${tkPriorityColor(r.priority)}; font-weight:600;">●</span> ${tkEsc(tkPriorityLabel(r.priority))}</td>
        <td style="padding:7px 8px;">${tkEsc(r.assignee_name || '—')}</td>
        <td style="padding:7px 8px; ${od ? 'color:var(--red); font-weight:700;' : ''}">${r.due_date ? tkFmtDate(r.due_date) : '—'}${od ? ' ⚠' : ''}</td>
        <td style="padding:7px 8px; color:var(--text-muted);">${tkFmtDate(r.created)}</td>
      </tr>`;
    }).join('')}</tbody>
  </table>`;
}

function tkExportCsv() {
  const qs = tkFilterQuery();
  const url = '/api/tickets/export' + (qs ? '?' + qs : '') + (qs ? '&' : '?') + 'token=' + encodeURIComponent(STATE.authToken || '');
  window.open(url, '_blank');
}

/* ── Formularz tworzenia/edycji ticketu ──────────────────────────────────── */
function tkOpenForm(editId, preset) {
  preset = preset || {};
  TK.editingId = editId || null;
  TK.pendingPhotos = [];
  TK.pendingDocs = [];
  const types = (TK.meta && TK.meta.types) || [];
  const depts = (TK.meta && TK.meta.departments) || [];
  document.getElementById('tkf-title-modal').textContent = editId ? t('tickets.form.editTitle') : t('tickets.form.newTitle');
  document.getElementById('tkf-type').innerHTML = types.map(x =>
    `<option value="${tkEsc(x.key)}" ${preset.type === x.key ? 'selected' : ''}>${tkEsc(x.label)}</option>`).join('');
  document.getElementById('tkf-dept').innerHTML = `<option value="">—</option>` + depts.map(d =>
    `<option value="${tkEsc(d.key)}" ${preset.department === d.key ? 'selected' : ''}>${tkEsc(d.name)}</option>`).join('');
  document.getElementById('tkf-project').innerHTML = `<option value="">—</option>` + TK.projects.map(p =>
    `<option value="${tkEsc(p)}" ${preset.project_ps === p ? 'selected' : ''}>${tkEsc(p)}</option>`).join('');
  document.getElementById('tkf-title').value = preset.title || '';
  document.getElementById('tkf-desc').value = preset.description || '';
  document.getElementById('tkf-record').value = preset.record_id || '';
  document.getElementById('tkf-record-row').style.display = preset.record_id ? '' : 'none';
  document.getElementById('tkf-err').style.display = 'none';
  // przy edycji pola typ/dział są zablokowane dla nie-adminów (dział przenosi tylko ticket admin)
  const isEdit = !!editId;
  document.getElementById('tkf-type').disabled = false;
  document.getElementById('tkf-dept').disabled = isEdit && !(STATE.activeUser && STATE.activeUser.is_ticket_admin);
  tkRenderFormAttachments();
  openModal('modal-ticket-form');
  setTimeout(() => document.getElementById('tkf-title').focus(), 80);
}

function tkRenderFormAttachments() {
  const host = document.getElementById('tkf-attachments');
  if (!host) return;
  const items = [];
  TK.pendingPhotos.forEach((p, i) => items.push(
    `<span style="display:inline-flex; align-items:center; gap:4px; font-size:11.5px; background:var(--bg-card-subtle); border:1px solid var(--border); border-radius:6px; padding:3px 7px;">
       📷 ${tkEsc(p.filename)} <button type="button" onclick="tkRemovePendingPhoto(${i})" style="border:none; background:none; color:var(--red); cursor:pointer; font-size:12px;">✕</button></span>`));
  TK.pendingDocs.forEach((p, i) => items.push(
    `<span style="display:inline-flex; align-items:center; gap:4px; font-size:11.5px; background:var(--bg-card-subtle); border:1px solid var(--border); border-radius:6px; padding:3px 7px;">
       📄 ${tkEsc(p.filename)} <button type="button" onclick="tkRemovePendingDoc(${i})" style="border:none; background:none; color:var(--red); cursor:pointer; font-size:12px;">✕</button></span>`));
  host.innerHTML = items.join(' ');
}
function tkRemovePendingPhoto(i) { TK.pendingPhotos.splice(i, 1); tkRenderFormAttachments(); }
function tkRemovePendingDoc(i) { TK.pendingDocs.splice(i, 1); tkRenderFormAttachments(); }

function tkHandleFormFiles(input, kind) {
  const files = Array.from(input.files || []);
  files.forEach(f => {
    const rd = new FileReader();
    rd.onload = () => {
      const b64 = String(rd.result).split(',')[1] || '';
      if (kind === 'photo') TK.pendingPhotos.push({ filename: f.name, data: b64 });
      else TK.pendingDocs.push({ filename: f.name, data: b64 });
      tkRenderFormAttachments();
    };
    rd.readAsDataURL(f);
  });
  input.value = '';
}

async function tkSubmitForm(e) {
  e.preventDefault();
  const errBox = document.getElementById('tkf-err');
  errBox.style.display = 'none';
  const payload = {
    title: document.getElementById('tkf-title').value.trim(),
    type: document.getElementById('tkf-type').value,
    department: document.getElementById('tkf-dept').value,
    description: document.getElementById('tkf-desc').value.trim(),
    project_ps: document.getElementById('tkf-project').value,
    record_id: document.getElementById('tkf-record').value.trim(),
  };
  if (!payload.title || !payload.type || !payload.department) {
    errBox.textContent = t('tickets.form.required');
    errBox.style.display = 'block';
    return;
  }
  const btn = document.getElementById('tkf-submit');
  btn.disabled = true;
  try {
    let ticketId = TK.editingId;
    if (TK.editingId) {
      const cur = TK.current;
      payload.updated_at = cur && cur.id === TK.editingId ? cur.updated_at : null;
      await apiCall('/api/tickets/' + TK.editingId, 'PUT', payload);
    } else {
      const res = await apiCall('/api/tickets', 'POST', payload);
      ticketId = res.ticket.id;
    }
    // upload załączników po utworzeniu
    for (const p of TK.pendingPhotos) {
      await apiCall('/api/tickets/' + ticketId + '/photos', 'POST', p).catch(() => {});
    }
    for (const p of TK.pendingDocs) {
      await apiCall('/api/tickets/' + ticketId + '/documents', 'POST', p).catch(() => {});
    }
    closeModal('modal-ticket-form');
    showToast(t('tickets.form.saved'), 'success');
    tkUpdateBadges();
    if (TK.editingId) {
      tkOpenTicket(TK.editingId);
    } else {
      tkOpenTicket(ticketId);
      // odśwież aktywny widok
      if (STATE.currentView === 'tickets-list') tkRenderListRows();
      if (STATE.currentView === 'tickets-kanban' && typeof tkRenderKanban === 'function') tkRenderKanban();
      if (STATE.currentView === 'unit-list' && typeof UNIT_STATE !== 'undefined' && UNIT_STATE.unit && typeof loadUnitList === 'function') loadUnitList(UNIT_STATE.unit);
    }
  } catch (err) {
    errBox.textContent = err.message;
    errBox.style.display = 'block';
  } finally {
    btn.disabled = false;
  }
}

/* ── Widok KANBAN ────────────────────────────────────────────────────────── */
const TK_KANBAN_COLS = ['new', 'in_progress', 'verification', 'on_hold', 'rejected', 'closed'];

async function tkRenderKanban() {
  const host = document.getElementById('view-tickets-kanban');
  if (!host || !TK.inited) return;
  host.innerHTML = tkFilterBarHtml('tkk', { project: true }) +
    `<div id="tkk-board" style="flex:1; overflow-x:auto; overflow-y:hidden; display:flex; gap:12px; padding:14px 20px; align-items:flex-start;"></div>`;
  document.getElementById('tkk-apply').onclick = () => { tkReadFilters('tkk', { project: true }); tkRenderKanbanRows(); };
  document.getElementById('tkk-q').addEventListener('keydown', e => {
    if (e.key === 'Enter') { tkReadFilters('tkk', { project: true }); tkRenderKanbanRows(); }
  });
  await tkRenderKanbanRows();
  tkKanbanAutoRefresh();
}

function tkKanbanAutoRefresh() {
  if (TK.kanbanTimer) { clearInterval(TK.kanbanTimer); TK.kanbanTimer = null; }
  TK.kanbanTimer = setInterval(() => {
    if (STATE.currentView !== 'tickets-kanban' || !document.getElementById('tkk-board')) {
      clearInterval(TK.kanbanTimer); TK.kanbanTimer = null; return;
    }
    // nie odświeżaj w trakcie przeciągania albo gdy otwarty jest detal
    if (TK.dragging) return;
    const det = document.getElementById('modal-ticket-detail');
    if (det && getComputedStyle(det).display !== 'none') return;
    tkRenderKanbanRows(true);
  }, 15000);
}

async function tkRenderKanbanRows(silent) {
  const board = document.getElementById('tkk-board');
  if (!board) return;
  if (!silent) board.innerHTML = `<div style="padding:30px; color:var(--text-muted);">…</div>`;
  let rows = [];
  try {
    const d = await apiCall('/api/tickets?' + tkFilterQuery());
    rows = d.tickets || [];
  } catch (e) {
    board.innerHTML = `<div style="padding:30px; color:var(--red);">${tkEsc(e.message)}</div>`;
    return;
  }
  TK.list = rows;
  const cnt = document.getElementById('tkk-count');
  if (cnt) cnt.textContent = t('tickets.list.count', { v: rows.length });

  const byStatus = {};
  TK_KANBAN_COLS.forEach(s => { byStatus[s] = []; });
  rows.forEach(r => { if (byStatus[r.status]) byStatus[r.status].push(r); });
  // sortowanie w kolumnach: przeterminowane i krytyczne na górze, potem termin, potem najnowsze
  const prRank = { critical: 0, high: 1, normal: 2, low: 3 };
  Object.values(byStatus).forEach(arr => arr.sort((a, b) => {
    const oa = tkOverdue(a) ? 0 : 1, ob = tkOverdue(b) ? 0 : 1;
    if (oa !== ob) return oa - ob;
    const pa = prRank[a.priority] != null ? prRank[a.priority] : 2;
    const pb = prRank[b.priority] != null ? prRank[b.priority] : 2;
    if (pa !== pb) return pa - pb;
    const da = a.due_date || '9999', db = b.due_date || '9999';
    if (da !== db) return da < db ? -1 : 1;
    return (b.created || '') < (a.created || '') ? -1 : 1;
  }));

  board.innerHTML = TK_KANBAN_COLS.map(st => {
    const cards = byStatus[st];
    const color = tkStatusColor(st);
    return `<div class="tk-col" data-status="${st}"
      style="flex:0 0 272px; max-height:100%; display:flex; flex-direction:column; background:var(--bg-card); border:1px solid var(--border); border-radius:var(--radius-lg); overflow:hidden;">
      <div style="padding:9px 12px; border-bottom:1px solid var(--border); display:flex; align-items:center; gap:8px; flex-shrink:0;">
        <span style="width:9px; height:9px; border-radius:3px; background:${color};"></span>
        <span style="font-size:12.5px; font-weight:700;">${tkEsc(tkStatusLabel(st))}</span>
        <span style="margin-left:auto; font-size:11px; font-weight:700; color:var(--text-muted); background:var(--bg-card-subtle); border-radius:9px; padding:1px 7px;">${cards.length}</span>
      </div>
      <div class="tk-col-body" data-status="${st}" style="flex:1; overflow-y:auto; padding:8px; display:flex; flex-direction:column; gap:8px; min-height:60px;">
        ${cards.map(tkKanbanCardHtml).join('')}
      </div>
    </div>`;
  }).join('');
  tkKanbanWireDnd();
}

function tkKanbanCardHtml(r) {
  const od = tkOverdue(r);
  const assignee = r.assignee_name || '';
  return `<div class="tk-card" draggable="true" data-id="${r.id}"
    style="background:var(--bg-main); border:1px solid var(--border); border-left:3px solid ${tkDeptColor(r.department)}; border-radius:8px; padding:8px 10px; cursor:grab; flex-shrink:0;">
    <div style="display:flex; align-items:center; gap:6px; margin-bottom:4px;">
      <span style="font-size:10px; font-weight:700; padding:1px 5px; border-radius:4px; color:#fff; background:${tkDeptColor(r.department)};">${tkEsc(tkTypePrefix(r.type))}</span>
      <span style="font-size:11px; font-weight:700; color:var(--accent);">${tkEsc(r.number)}</span>
      <span style="margin-left:auto; color:${tkPriorityColor(r.priority)}; font-size:13px;" title="${tkEsc(tkPriorityLabel(r.priority))}">●</span>
    </div>
    <div style="font-size:12.5px; font-weight:600; line-height:1.35; margin-bottom:6px; display:-webkit-box; -webkit-line-clamp:3; -webkit-box-orient:vertical; overflow:hidden;">${tkEsc(r.title)}</div>
    <div style="display:flex; align-items:center; gap:6px; font-size:10.5px; color:var(--text-muted);">
      ${r.project_ps ? `<span style="font-weight:600;">${tkEsc(r.project_ps)}</span>` : ''}
      ${r.due_date ? `<span style="${od ? 'color:var(--red); font-weight:700;' : ''}">📅 ${tkFmtDate(r.due_date)}${od ? ' ⚠' : ''}</span>` : ''}
      ${assignee ? `<span style="margin-left:auto; display:inline-flex; align-items:center; justify-content:center; width:20px; height:20px; border-radius:50%; background:${tkDeptColor(r.department)}; color:#fff; font-size:9px; font-weight:700;" title="${tkEsc(assignee)}">${tkEsc(tkInitials(assignee))}</span>` : ''}
    </div>
  </div>`;
}

/* ── Drag & drop ─────────────────────────────────────────────────────────── */
function tkKanbanWireDnd() {
  const board = document.getElementById('tkk-board');
  if (!board) return;
  board.querySelectorAll('.tk-card').forEach(card => {
    card.addEventListener('dragstart', e => {
      TK.dragging = card.dataset.id;
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', card.dataset.id);
      card.style.opacity = '0.45';
    });
    card.addEventListener('dragend', () => {
      TK.dragging = null;
      card.style.opacity = '';
      board.querySelectorAll('.tk-col-body').forEach(cb => cb.style.background = '');
    });
    card.addEventListener('click', () => {
      if (card.dataset.id) tkOpenTicket(card.dataset.id);
    });
  });
  board.querySelectorAll('.tk-col-body').forEach(cb => {
    cb.addEventListener('dragover', e => {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      cb.style.background = 'var(--bg-card-subtle)';
    });
    cb.addEventListener('dragleave', () => { cb.style.background = ''; });
    cb.addEventListener('drop', e => {
      e.preventDefault();
      cb.style.background = '';
      const id = e.dataTransfer.getData('text/plain');
      const target = cb.dataset.status;
      if (!id || !target) return;
      const row = TK.list.find(x => x.id === id);
      if (!row || row.status === target) return;
      tkKanbanMove(id, target, row);
    });
  });
}

async function tkKanbanMove(id, target, row) {
  // walidacja przejścia po uprawnieniach z listy (can.move_to)
  const mt = (row.can && row.can.move_to) || [];
  if (!mt.includes(target)) {
    showToast(t('tickets.kanbanMoveDenied'), 'error');
    return;
  }
  // powrót z weryfikacji do realizacji wymaga powodu
  let reason = '';
  if (row.status === 'verification' && target === 'in_progress') {
    reason = prompt(t('tickets.detail.returnReasonPrompt')) || '';
    if (!reason.trim()) {
      showToast(t('tickets.detail.returnReasonRequired'), 'error');
      return;
    }
  }
  try {
    await apiCall('/api/tickets/' + id + '/status', 'PATCH', { status: target, reason: reason });
    tkRenderKanbanRows(true);
    tkUpdateBadges();
  } catch (e) {
    showToast(e.message, 'error');
    tkRenderKanbanRows(true);
  }
}

/* ── Widok KALENDARZ ─────────────────────────────────────────────────────── */
function tkCalMondayFirst(jsDay) { return (jsDay + 6) % 7; } // nd=0 → 6

function tkCalMonthName(m) {
  const arr = t('tickets.cal.months');
  return Array.isArray(arr) ? arr[m] : String(m + 1);
}
function tkCalDayName(d, short) {
  const arr = short ? t('tickets.cal.daysShort') : t('tickets.cal.days');
  return Array.isArray(arr) ? arr[d] : ['Pn','Wt','Śr','Cz','Pt','So','Nd'][d];
}

function tkCalRange() {
  // zakres dat (YYYY-MM-DD) widoczny na siatce miesiąca/tygodnia
  const { y, m } = TK.calCursor;
  if (TK.calMode === 'week') {
    // tydzień zawierający 1. dzień miesiąca przesunięty o calWeekOffset — prościej: TK.calWeekStart (Date)
    const ws = TK.calWeekStart ? new Date(TK.calWeekStart) : (() => { const d = new Date(); d.setDate(d.getDate() - tkCalMondayFirst(d.getDay())); return d; })();
    const from = new Date(ws);
    const to = new Date(ws); to.setDate(to.getDate() + 6);
    return { from: tkIsoDate(from), to: tkIsoDate(to) };
  }
  const first = new Date(y, m, 1);
  const startOffset = tkCalMondayFirst(first.getDay());
  const from = new Date(y, m, 1 - startOffset);
  const lastDay = new Date(y, m + 1, 0).getDate();
  const totalCells = Math.ceil((startOffset + lastDay) / 7) * 7;
  const to = new Date(y, m, 1 - startOffset + totalCells - 1);
  return { from: tkIsoDate(from), to: tkIsoDate(to) };
}

function tkIsoDate(d) {
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
}

async function tkRenderCalendar() {
  const host = document.getElementById('view-tickets-calendar');
  if (!host || !TK.inited) return;
  host.innerHTML = `
  <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center; padding:10px 20px; background:var(--bg-card); border-bottom:1px solid var(--border); flex-shrink:0;">
    <button class="btn-secondary-action" id="tkc-prev" style="padding:5px 11px; font-size:13px;">←</button>
    <button class="btn-secondary-action" id="tkc-today" style="padding:5px 11px; font-size:12.5px;">${tkEsc(t('tickets.cal.today'))}</button>
    <button class="btn-secondary-action" id="tkc-next" style="padding:5px 11px; font-size:13px;">→</button>
    <span id="tkc-label" style="font-size:15px; font-weight:700; margin:0 8px;"></span>
    <span style="margin-left:auto; display:flex; gap:6px; align-items:center;">
      <select id="tkc-scope" style="padding:5px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
        <option value="mine">${tkEsc(t('tickets.cal.scopeMine'))}</option>
        <option value="all">${tkEsc(t('tickets.cal.scopeAll'))}</option>
      </select>
      <select id="tkc-mode" style="padding:5px 8px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
        <option value="month">${tkEsc(t('tickets.cal.modeMonth'))}</option>
        <option value="week">${tkEsc(t('tickets.cal.modeWeek'))}</option>
      </select>
    </span>
  </div>
  <div id="tkc-grid" style="flex:1; overflow-y:auto; padding:10px 20px 16px;"></div>`;
  document.getElementById('tkc-scope').value = TK.calScope;
  document.getElementById('tkc-mode').value = TK.calMode;
  document.getElementById('tkc-prev').onclick = () => tkCalNav(-1);
  document.getElementById('tkc-next').onclick = () => tkCalNav(1);
  document.getElementById('tkc-today').onclick = () => {
    const d = new Date();
    TK.calCursor = { y: d.getFullYear(), m: d.getMonth() };
    d.setDate(d.getDate() - tkCalMondayFirst(d.getDay()));
    TK.calWeekStart = d;
    tkRenderCalendarRows();
  };
  document.getElementById('tkc-scope').onchange = e => { TK.calScope = e.target.value; tkRenderCalendarRows(); };
  document.getElementById('tkc-mode').onchange = e => { TK.calMode = e.target.value; tkRenderCalendarRows(); };
  if (!TK.calWeekStart) {
    const d = new Date();
    d.setDate(d.getDate() - tkCalMondayFirst(d.getDay()));
    TK.calWeekStart = d;
  }
  await tkRenderCalendarRows();
}

function tkCalNav(dir) {
  if (TK.calMode === 'week') {
    const ws = new Date(TK.calWeekStart);
    ws.setDate(ws.getDate() + dir * 7);
    TK.calWeekStart = ws;
  } else {
    let { y, m } = TK.calCursor;
    m += dir;
    if (m < 0) { m = 11; y--; }
    if (m > 11) { m = 0; y++; }
    TK.calCursor = { y, m };
  }
  tkRenderCalendarRows();
}

async function tkRenderCalendarRows() {
  const grid = document.getElementById('tkc-grid');
  if (!grid) return;
  const range = tkCalRange();
  const label = document.getElementById('tkc-label');
  if (TK.calMode === 'week') {
    const ws = new Date(TK.calWeekStart);
    const we = new Date(ws); we.setDate(we.getDate() + 6);
    label.textContent = tkFmtDate(tkIsoDate(ws)) + ' – ' + tkFmtDate(tkIsoDate(we));
  } else {
    label.textContent = tkCalMonthName(TK.calCursor.m) + ' ' + TK.calCursor.y;
  }
  // pobierz tickety z terminami w zakresie (plus przeterminowane bezterminowo? nie — tylko zakres)
  const p = new URLSearchParams({ due_from: range.from, due_to: range.to });
  if (TK.calScope === 'mine') {
    p.set('mine', 'assignee');
  }
  let rows = [];
  try {
    const d = await apiCall('/api/tickets?' + p.toString());
    rows = d.tickets || [];
    if (TK.calScope === 'mine') {
      // mine=assignee + obserwowane — dociągnij też obserwowane i zdeduplikuj
      const p2 = new URLSearchParams({ due_from: range.from, due_to: range.to, mine: 'watcher' });
      const d2 = await apiCall('/api/tickets?' + p2.toString()).catch(() => ({ tickets: [] }));
      const ids = new Set(rows.map(r => r.id));
      (d2.tickets || []).forEach(r => { if (!ids.has(r.id)) rows.push(r); });
    }
  } catch (e) {
    grid.innerHTML = `<div style="padding:30px; color:var(--red);">${tkEsc(e.message)}</div>`;
    return;
  }
  const byDate = {};
  rows.forEach(r => {
    if (!r.due_date) return;
    const d = r.due_date.slice(0, 10);
    (byDate[d] = byDate[d] || []).push(r);
  });

  // budowa siatki
  const todayIso = tkIsoDate(new Date());
  let cells = [];
  if (TK.calMode === 'week') {
    const ws = new Date(TK.calWeekStart);
    for (let i = 0; i < 7; i++) {
      const d = new Date(ws); d.setDate(d.getDate() + i);
      cells.push(d);
    }
  } else {
    const { y, m } = TK.calCursor;
    const first = new Date(y, m, 1);
    const startOffset = tkCalMondayFirst(first.getDay());
    const lastDay = new Date(y, m + 1, 0).getDate();
    const totalCells = Math.ceil((startOffset + lastDay) / 7) * 7;
    for (let i = 0; i < totalCells; i++) {
      cells.push(new Date(y, m, 1 - startOffset + i));
    }
  }
  const curMonth = TK.calCursor.m;

  const head = [0,1,2,3,4,5,6].map(d =>
    `<div style="padding:6px 8px; font-size:11px; font-weight:700; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.5px;">${tkEsc(tkCalDayName(d, true))}</div>`
  ).join('');

  const cellH = TK.calMode === 'week' ? 'min-height:300px;' : 'min-height:118px;';
  grid.innerHTML = `
    <div style="display:grid; grid-template-columns:repeat(7,1fr); gap:6px;">
      ${head}
      ${cells.map(d => {
        const iso = tkIsoDate(d);
        const inMonth = TK.calMode === 'week' || d.getMonth() === curMonth;
        const dayRows = (byDate[iso] || []);
        const isToday = iso === todayIso;
        return `<div style="${cellH} background:${inMonth ? 'var(--bg-card)' : 'transparent'}; border:1px solid ${isToday ? 'var(--accent)' : 'var(--border)'}; border-radius:8px; padding:5px 6px; overflow:hidden; ${inMonth ? '' : 'opacity:0.45;'}">
          <div style="font-size:11.5px; font-weight:${isToday ? '800' : '600'}; color:${isToday ? 'var(--accent)' : 'var(--text-muted)'}; margin-bottom:4px; display:flex; justify-content:space-between;">
            <span>${d.getDate()}</span>
            ${dayRows.length ? `<span style="font-size:10px; color:var(--text-muted);">${dayRows.length}</span>` : ''}
          </div>
          <div style="display:flex; flex-direction:column; gap:3px;">
            ${dayRows.slice(0, TK.calMode === 'week' ? 30 : 4).map(r => {
              const od = tkOverdue(r);
              return `<div onclick="tkOpenTicket('${r.id}')" title="${tkEsc(r.number)} — ${tkEsc(r.title)}"
                style="font-size:10.5px; line-height:1.3; padding:2px 6px; border-radius:5px; cursor:pointer; color:#fff; background:${r.status === 'closed' ? '#64748b' : tkDeptColor(r.department)}; ${r.status === 'closed' ? 'opacity:0.7; text-decoration:line-through;' : ''} ${od ? 'box-shadow:inset 0 0 0 2px rgba(239,68,68,0.9);' : ''} white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
                ${tkEsc(r.number)} ${tkEsc(r.title)}</div>`;
            }).join('')}
            ${dayRows.length > 4 && TK.calMode === 'month' ? `<div style="font-size:10px; color:var(--text-muted); padding-left:4px;">+${dayRows.length - 4}…</div>` : ''}
          </div>
        </div>`;
      }).join('')}
    </div>
    ${TK.calMode === 'month' ? `<div style="margin-top:8px; font-size:11px; color:var(--text-muted);">${tkEsc(t('tickets.cal.hint'))}</div>` : ''}
  `;
}

/* ── Detal ticketu ───────────────────────────────────────────────────────── */
async function tkOpenTicket(id) {
  let d;
  try {
    d = await apiCall('/api/tickets/' + id);
  } catch (e) {
    showToast(e.message, 'error');
    return;
  }
  TK.current = d.ticket;
  tkRenderDetail();
  tkSetHash(id);
  openModal('modal-ticket-detail');
}

function tkCloseDetail() {
  closeModal('modal-ticket-detail');
  tkSetHash(null);
  TK.current = null;
  if (STATE.currentView === 'tickets-list') tkRenderListRows();
  if (STATE.currentView === 'tickets-kanban' && typeof tkRenderKanban === 'function') tkRenderKanban();
  if (STATE.currentView === 'tickets-calendar' && typeof tkRenderCalendar === 'function') tkRenderCalendar();
  tkUpdateBadges();
}

function tkActionButtonsHtml(tk) {
  const can = tk.can || {};
  const mt = can.move_to || [];
  const btns = [];
  const st = tk.status;
  const btn = (label, onclick, style) =>
    `<button class="btn-secondary-action" style="font-size:12px; padding:5px 10px; ${style || ''}" onclick="${onclick}">${label}</button>`;
  if (mt.includes('in_progress') && st === 'new')
    btns.push(btn(tkEsc(t('tickets.action.start')), `tkSetStatus('in_progress')`, 'color:var(--accent); border-color:var(--accent);'));
  if (mt.includes('verification') && st === 'in_progress')
    btns.push(btn(tkEsc(t('tickets.action.toVerify')), `tkSetStatus('verification')`, 'color:#a855f7; border-color:#a855f7;'));
  if (mt.includes('closed'))
    btns.push(btn(tkEsc(t('tickets.action.close')), `tkSetStatus('closed')`, 'color:var(--green); border-color:var(--green);'));
  if (mt.includes('in_progress') && st === 'verification')
    btns.push(btn(tkEsc(t('tickets.action.return')), `tkAskReturnReason()`));
  if (mt.includes('in_progress') && st === 'closed')
    btns.push(btn(tkEsc(t('tickets.action.reopen')), `tkSetStatus('in_progress')`));
  if (mt.includes('new') && (st === 'rejected' || st === 'on_hold'))
    btns.push(btn(tkEsc(t('tickets.action.reopen')), `tkSetStatus('new')`));
  if (mt.includes('in_progress') && st === 'on_hold')
    btns.push(btn(tkEsc(t('tickets.action.resume')), `tkSetStatus('in_progress')`));
  if (mt.includes('on_hold'))
    btns.push(btn(tkEsc(t('tickets.action.hold')), `tkSetStatus('on_hold')`));
  if (mt.includes('rejected'))
    btns.push(btn(tkEsc(t('tickets.action.reject')), `tkSetStatus('rejected')`, 'color:var(--red); border-color:var(--red);'));
  return btns.join(' ');
}

function tkRenderDetail() {
  const tk = TK.current;
  if (!tk) return;
  const can = tk.can || {};
  const od = tkOverdue(tk);
  document.getElementById('tkd-title').innerHTML =
    `<span style="color:var(--accent);">${tkEsc(tk.number)}</span> — ${tkEsc(tk.title)}`;

  const dept = tkDept(tk.department);
  const watchers = (tk.watchers || []).map(w => tkEsc(w.full_name || w.username)).join(', ');
  const metaRows = [
    [t('tickets.col.type'), `<span style="font-size:10.5px; font-weight:700; padding:2px 7px; border-radius:4px; color:#fff; background:${tkDeptColor(tk.department)};">${tkEsc(tkTypePrefix(tk.type))}</span> ${tkEsc(tkTypeLabel(tk.type))}`],
    [t('tickets.col.department'), `<span style="display:inline-block; width:9px; height:9px; border-radius:2px; background:${tkDeptColor(tk.department)}; margin-right:5px;"></span>${tkEsc(tkDeptName(tk.department))}`],
    [t('tickets.col.status'), `<span style="font-size:11px; font-weight:600; padding:2px 9px; border-radius:10px; color:#fff; background:${tkStatusColor(tk.status)};">${tkEsc(tkStatusLabel(tk.status))}</span>`],
    [t('tickets.col.priority'), `<span style="color:${tkPriorityColor(tk.priority)}; font-weight:600;">●</span> ${tkEsc(tkPriorityLabel(tk.priority))}`],
    [t('tickets.col.assignee'), tkEsc(tk.assignee_name || '—')],
    [t('tickets.col.due'), `<span style="${od ? 'color:var(--red); font-weight:700;' : ''}">${tk.due_date ? tkFmtDate(tk.due_date) : '—'}${od ? ' ⚠ ' + tkEsc(t('tickets.detail.overdue')) : ''}</span>`],
    [t('tickets.col.project'), tkEsc(tk.project_ps || '—')],
    [t('tickets.detail.createdBy'), `${tkEsc(tk.creator_name || '')} · ${tkFmtDateTime(tk.created)}`],
  ];
  if (tk.closed_at) metaRows.push([t('tickets.detail.closedBy'), `${tkEsc(tk.closed_by_name || '')} · ${tkFmtDateTime(tk.closed_at)}`]);
  if (watchers) metaRows.push([t('tickets.detail.watchers'), watchers]);

  // skalowanie zdjęć do galerii
  const photosHtml = (tk.photos || []).map(p =>
    `<div style="position:relative; display:inline-block;">
       <img src="/api/ticket-photos/${p.id}/raw?token=${encodeURIComponent(STATE.authToken)}" alt="${tkEsc(p.filename)}" loading="lazy"
         style="width:92px; height:92px; object-fit:cover; border-radius:8px; border:1px solid var(--border); cursor:pointer;"
         onclick="tkShowPhoto('${p.id}')">
       ${can.edit ? `<button onclick="tkDeletePhoto('${p.id}')" title="${tkEsc(t('ui.common.delete'))}" style="position:absolute; top:2px; right:2px; width:18px; height:18px; border-radius:50%; border:none; background:rgba(0,0,0,0.55); color:#fff; font-size:10px; cursor:pointer;">✕</button>` : ''}
     </div>`).join(' ');
  const docsHtml = (tk.documents || []).map(dc =>
    `<div style="display:inline-flex; align-items:center; gap:6px; font-size:12px; background:var(--bg-card-subtle); border:1px solid var(--border); border-radius:6px; padding:4px 9px;">
       📄 <a href="/api/ticket-documents/${dc.id}/raw?token=${encodeURIComponent(STATE.authToken)}" target="_blank" style="color:var(--accent); text-decoration:none;">${tkEsc(dc.filename)}</a>
       <span style="color:var(--text-muted); font-size:10.5px;">${Math.round((dc.filesize || 0) / 1024)} KB</span>
       ${can.edit ? `<button onclick="tkDeleteDoc('${dc.id}')" style="border:none; background:none; color:var(--red); cursor:pointer;">✕</button>` : ''}
     </div>`).join(' ');

  // oś czasu: komentarze + eventy scalone chronologicznie
  const items = [];
  (tk.comments || []).forEach(c => items.push({ ts: c.created, kind: 'comment', c }));
  (tk.events || []).forEach(ev => items.push({ ts: ev.ts, kind: 'event', ev }));
  items.sort((a, b) => a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : 0);
  const timelineHtml = items.map(it => {
    if (it.kind === 'comment') {
      const c = it.c;
      const own = STATE.activeUser && c.author_id === STATE.activeUser.id;
      return `<div style="padding:8px 0; border-bottom:1px solid var(--border);">
        <div style="display:flex; gap:8px; align-items:baseline;">
          <strong style="font-size:12.5px;">${tkEsc(c.author_name || c.author_username || '?')}</strong>
          <span style="font-size:11px; color:var(--text-muted);">${tkFmtDateTime(c.created)}</span>
          ${own || (STATE.activeUser && STATE.activeUser.is_ticket_admin) ? `<button onclick="tkDeleteComment('${c.id}')" style="margin-left:auto; border:none; background:none; color:var(--red); cursor:pointer; font-size:11px;">✕</button>` : ''}
        </div>
        <div style="font-size:13px; margin-top:3px; white-space:pre-wrap;">${tkEsc(c.body)}</div>
      </div>`;
    }
    const ev = it.ev;
    return `<div style="padding:4px 0; font-size:11.5px; color:var(--text-muted); border-bottom:1px dashed var(--border);">
      ⚙ ${tkFmtDateTime(ev.ts)} · <strong>${tkEsc(ev.actor_name || '')}</strong> — ${tkEsc(tkEventText(ev))}
    </div>`;
  }).join('');

  const recordLink = tk.record_id && STATE.activeUser && STATE.activeUser.role !== 'operator'
    ? `<button class="btn-secondary-action" style="font-size:12px; padding:4px 10px;" onclick="tkOpenLinkedRecord('${tkEsc(tk.record_id)}')">${tkEsc(t('tickets.detail.openDefect'))}</button>`
    : (tk.record_id ? `<span style="font-size:12px; color:var(--text-muted);">${tkEsc(t('tickets.detail.linkedDefect'))}</span>` : '');

  document.getElementById('tkd-body').innerHTML = `
  <div style="display:grid; grid-template-columns: 1fr 300px; gap:18px;">
    <div>
      <div style="font-size:13.5px; white-space:pre-wrap; line-height:1.55; padding:12px 14px; background:var(--bg-card-subtle); border-radius:var(--radius-md); min-height:54px;">${tkEsc(tk.description) || '<span style="color:var(--text-muted);">—</span>'}</div>
      <div style="margin-top:12px; display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
        ${photosHtml}
        <label style="font-size:12px; color:var(--accent); cursor:pointer;">
          + ${tkEsc(t('tickets.detail.addPhoto'))}
          <input type="file" accept="image/*" style="display:none;" onchange="tkUploadPhotoDirect(this)">
        </label>
      </div>
      <div style="margin-top:10px; display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
        ${docsHtml}
        <label style="font-size:12px; color:var(--accent); cursor:pointer;">
          + ${tkEsc(t('tickets.detail.addDoc'))}
          <input type="file" style="display:none;" onchange="tkUploadDocDirect(this)">
        </label>
      </div>
      <div style="margin-top:16px;">
        <div style="font-size:12px; font-weight:700; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.4px; margin-bottom:6px;">${tkEsc(t('tickets.detail.timeline'))}</div>
        <div style="max-height:300px; overflow-y:auto; padding-right:4px;">${timelineHtml || `<div style="color:var(--text-muted); font-size:12px; padding:8px 0;">—</div>`}</div>
        <div style="display:flex; gap:8px; margin-top:8px;">
          <input type="text" id="tkd-comment" placeholder="${tkEsc(t('tickets.detail.commentPh'))}"
            style="flex:1; padding:7px 10px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;"
            onkeydown="if(event.key==='Enter')tkAddComment()">
          <button class="btn-primary-action" style="padding:7px 14px; font-size:12.5px;" onclick="tkAddComment()">${tkEsc(t('tickets.detail.send'))}</button>
        </div>
      </div>
    </div>
    <div>
      <div style="display:flex; flex-direction:column; gap:8px; padding:12px; background:var(--bg-card-subtle); border-radius:var(--radius-md); font-size:12.5px;">
        ${metaRows.map(r => `<div style="display:flex; justify-content:space-between; gap:10px; align-items:center;"><span style="color:var(--text-muted); font-size:11.5px;">${tkEsc(r[0])}</span><span style="text-align:right;">${r[1]}</span></div>`).join('')}
      </div>
      <div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:12px;">
        ${tkActionButtonsHtml(tk)}
      </div>
      <div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:8px;">
        ${can.assign ? `<button class="btn-secondary-action" style="font-size:12px; padding:5px 10px;" onclick="tkOpenAssign()">${tkEsc(t('tickets.action.assign'))}</button>` : ''}
        ${can.edit ? `<button class="btn-secondary-action" style="font-size:12px; padding:5px 10px;" onclick="tkEditCurrent()">${tkEsc(t('tickets.action.edit'))}</button>` : ''}
        <button class="btn-secondary-action" style="font-size:12px; padding:5px 10px;" onclick="tkToggleWatch()">${tkEsc(tk.watching ? t('tickets.action.unwatch') : t('tickets.action.watch'))}</button>
        ${recordLink}
        ${can.delete ? `<button class="btn-secondary-action" style="font-size:12px; padding:5px 10px; color:var(--red);" onclick="tkDeleteCurrent()">${tkEsc(t('tickets.action.delete'))}</button>` : ''}
      </div>
    </div>
  </div>`;
}

function tkEventText(ev) {
  const d = ev.data || {};
  const L = {
    created: () => t('tickets.ev.created', { n: d.number || '' }),
    status: () => t('tickets.ev.status', { from: tkStatusLabel(d.from || ''), to: tkStatusLabel(d.to || '') }),
    assignee: () => t('tickets.ev.assignee', { v: tkUserName(d.to) || d.to || '—' }),
    due_date: () => t('tickets.ev.due', { v: d.to ? tkFmtDate(d.to) : '—' }),
    priority: () => t('tickets.ev.priority', { v: tkPriorityLabel(d.to || '') }),
    edited: () => t('tickets.ev.edited'),
  };
  return (L[ev.kind] || (() => ev.kind))();
}

async function tkSetStatus(target, reason) {
  const tk = TK.current;
  if (!tk) return;
  try {
    await apiCall('/api/tickets/' + tk.id + '/status', 'PATCH', { status: target, reason: reason || '' });
    tkOpenTicket(tk.id);
    tkUpdateBadges();
  } catch (e) {
    showToast(e.message, 'error');
  }
}

function tkAskReturnReason() {
  const reason = prompt(t('tickets.detail.returnReasonPrompt'));
  if (reason === null) return;
  if (!reason.trim()) {
    showToast(t('tickets.detail.returnReasonRequired'), 'error');
    return;
  }
  tkSetStatus('in_progress', reason.trim());
}

async function tkAddComment() {
  const inp = document.getElementById('tkd-comment');
  const body = (inp.value || '').trim();
  if (!body || !TK.current) return;
  try {
    await apiCall('/api/tickets/' + TK.current.id + '/comments', 'POST', { body });
    inp.value = '';
    tkOpenTicket(TK.current.id);
  } catch (e) {
    showToast(e.message, 'error');
  }
}

async function tkDeleteComment(cid) {
  if (!TK.current) return;
  try {
    await apiCall('/api/tickets/comments/' + cid, 'DELETE');
    tkOpenTicket(TK.current.id);
  } catch (e) {
    showToast(e.message, 'error');
  }
}

async function tkToggleWatch() {
  if (!TK.current) return;
  try {
    await apiCall('/api/tickets/' + TK.current.id + '/watch', 'POST', {});
    tkOpenTicket(TK.current.id);
  } catch (e) {
    showToast(e.message, 'error');
  }
}

function tkEditCurrent() {
  const tk = TK.current;
  if (!tk) return;
  closeModal('modal-ticket-detail');
  tkOpenForm(tk.id, {
    title: tk.title, type: tk.type, department: tk.department,
    description: tk.description, project_ps: tk.project_ps, record_id: tk.record_id,
  });
}

async function tkDeleteCurrent() {
  const tk = TK.current;
  if (!tk) return;
  if (!confirm(t('tickets.detail.deleteConfirm', { n: tk.number }))) return;
  try {
    await apiCall('/api/tickets/' + tk.id, 'DELETE');
    showToast(t('tickets.detail.deleted'), 'success');
    tkCloseDetail();
  } catch (e) {
    showToast(e.message, 'error');
  }
}

function tkOpenLinkedRecord(recordId) {
  // otwiera powiązaną usterkę w rejestrze (dla ról z dostępem)
  tkCloseDetail();
  if (typeof openDefectPreview === 'function') {
    openDefectPreview(recordId);
  } else if (typeof switchView === 'function') {
    switchView('dashboard');
  }
}

/* ── Załączniki w detalu ─────────────────────────────────────────────────── */
function tkUploadPhotoDirect(input) {
  const f = input.files && input.files[0];
  if (!f || !TK.current) return;
  const rd = new FileReader();
  rd.onload = async () => {
    const b64 = String(rd.result).split(',')[1] || '';
    try {
      await apiCall('/api/tickets/' + TK.current.id + '/photos', 'POST', { filename: f.name, data: b64 });
      tkOpenTicket(TK.current.id);
    } catch (e) { showToast(e.message, 'error'); }
  };
  rd.readAsDataURL(f);
  input.value = '';
}
function tkUploadDocDirect(input) {
  const f = input.files && input.files[0];
  if (!f || !TK.current) return;
  const rd = new FileReader();
  rd.onload = async () => {
    const b64 = String(rd.result).split(',')[1] || '';
    try {
      await apiCall('/api/tickets/' + TK.current.id + '/documents', 'POST', { filename: f.name, data: b64 });
      tkOpenTicket(TK.current.id);
    } catch (e) { showToast(e.message, 'error'); }
  };
  rd.readAsDataURL(f);
  input.value = '';
}
async function tkDeletePhoto(pid) {
  if (!TK.current) return;
  try {
    await apiCall('/api/ticket-photos/' + pid, 'DELETE');
    tkOpenTicket(TK.current.id);
  } catch (e) { showToast(e.message, 'error'); }
}
async function tkDeleteDoc(did) {
  if (!TK.current) return;
  try {
    await apiCall('/api/ticket-documents/' + did, 'DELETE');
    tkOpenTicket(TK.current.id);
  } catch (e) { showToast(e.message, 'error'); }
}
function tkShowPhoto(pid) {
  window.open('/api/ticket-photos/' + pid + '/raw?token=' + encodeURIComponent(STATE.authToken), '_blank');
}

/* ── Modal przydziału (kierownik / ticket admin) ─────────────────────────── */
function tkOpenAssign() {
  const tk = TK.current;
  if (!tk) return;
  const u = STATE.activeUser;
  // kierownik wybiera z działu, ticket admin — dowolną osobę
  const pool = TK.users.filter(x => {
    if (!x.id) return false;
    if (u.is_ticket_admin) return true;
    return (x.department || '') === tk.department;
  });
  document.getElementById('tka-assignee').innerHTML = `<option value="">—</option>` + pool.map(x =>
    `<option value="${x.id}" ${tk.assignee_id === x.id ? 'selected' : ''}>${tkEsc(x.full_name || x.username)}</option>`).join('');
  document.getElementById('tka-due').value = tk.due_date || '';
  document.getElementById('tka-priority').value = tk.priority || 'normal';
  document.getElementById('tka-err').style.display = 'none';
  openModal('modal-ticket-assign');
}

async function tkSubmitAssign(e) {
  e.preventDefault();
  const tk = TK.current;
  if (!tk) return;
  const errBox = document.getElementById('tka-err');
  errBox.style.display = 'none';
  try {
    await apiCall('/api/tickets/' + tk.id + '/assign', 'PATCH', {
      assignee_id: document.getElementById('tka-assignee').value,
      due_date: document.getElementById('tka-due').value,
      priority: document.getElementById('tka-priority').value,
    });
    closeModal('modal-ticket-assign');
    tkOpenTicket(tk.id);
    tkUpdateBadges();
  } catch (err) {
    errBox.textContent = err.message;
    errBox.style.display = 'block';
  }
}

/* ── Administracja zgłoszeń (is_ticket_admin) ────────────────────────────── */
async function tkRenderAdmin() {
  const host = document.getElementById('view-tickets-admin');
  if (!host) return;
  if (!(STATE.activeUser && STATE.activeUser.is_ticket_admin)) {
    host.innerHTML = `<div style="padding:40px; text-align:center; color:var(--text-muted);">${tkEsc(t('tickets.admin.forbidden'))}</div>`;
    return;
  }
  host.innerHTML = `
    <div style="padding:14px 20px; border-bottom:1px solid var(--border); display:flex; gap:8px; background:var(--bg-card); flex-shrink:0;">
      <button class="btn-secondary-action" id="tkadm-tab-depts" style="font-size:12.5px;" onclick="tkAdminTab('depts')">${tkEsc(t('tickets.admin.tabDepts'))}</button>
      <button class="btn-secondary-action" id="tkadm-tab-users" style="font-size:12.5px;" onclick="tkAdminTab('users')">${tkEsc(t('tickets.admin.tabUsers'))}</button>
    </div>
    <div id="tkadm-body" style="flex:1; overflow-y:auto; padding:16px 20px;"></div>`;
  tkAdminTab(TK.adminTab);
}

function tkAdminTab(tab) {
  TK.adminTab = tab;
  const bd = document.getElementById('tkadm-tab-depts');
  const bu = document.getElementById('tkadm-tab-users');
  if (bd) bd.style.fontWeight = tab === 'depts' ? '700' : '400';
  if (bu) bu.style.fontWeight = tab === 'users' ? '700' : '400';
  if (tab === 'depts') tkRenderAdminDepts();
  else tkRenderAdminUsers();
}

async function tkRenderAdminDepts() {
  const body = document.getElementById('tkadm-body');
  if (!body) return;
  let depts = [];
  try {
    const d = await apiCall('/api/departments?all=1');
    depts = d.departments || [];
  } catch (e) {
    body.innerHTML = `<div style="color:var(--red);">${tkEsc(e.message)}</div>`;
    return;
  }
  body.innerHTML = `
  <div style="max-width:900px;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
      <h3 style="margin:0; font-size:15px;">${tkEsc(t('tickets.admin.deptsTitle'))}</h3>
      <button class="btn-primary-action" style="font-size:12.5px; padding:6px 12px;" onclick="tkDeptForm()">${tkEsc(t('tickets.admin.newDept'))}</button>
    </div>
    <table style="width:100%; border-collapse:collapse; font-size:12.5px;">
      <thead><tr style="text-align:left; color:var(--text-muted); border-bottom:2px solid var(--border);">
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.deptKey'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.deptName'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.deptColor'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.deptWebhook'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.deptNotify'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.deptActive'))}</th>
        <th style="padding:6px 8px;"></th>
      </tr></thead>
      <tbody>${depts.map(d => `<tr style="border-bottom:1px solid var(--border);">
        <td style="padding:6px 8px; font-weight:600;">${tkEsc(d.key)}</td>
        <td style="padding:6px 8px;">${tkEsc(d.name)}</td>
        <td style="padding:6px 8px;"><span style="display:inline-block; width:14px; height:14px; border-radius:3px; background:${tkEsc(d.color || '#2563eb')};"></span></td>
        <td style="padding:6px 8px;">${d.webhook_url ? '✔' : '—'}</td>
        <td style="padding:6px 8px;">${d.notify_new ? '✔' : '—'}</td>
        <td style="padding:6px 8px;">${d.is_active ? '✔' : '—'}</td>
        <td style="padding:6px 8px; white-space:nowrap;">
          <button class="btn-secondary-action" style="font-size:11.5px; padding:3px 8px;" onclick='tkDeptForm(${JSON.stringify(d.id)})'>${tkEsc(t('ui.common.edit'))}</button>
          <button class="btn-secondary-action" style="font-size:11.5px; padding:3px 8px; color:var(--red);" onclick='tkDeptDelete(${JSON.stringify(d.id)})'>${tkEsc(t('ui.common.delete'))}</button>
        </td>
      </tr>`).join('')}</tbody>
    </table>
  </div>` + tkTeamsSettingsHtml();
  tkLoadPublicUrl();
}

async function tkDeptForm(deptId) {
  let d = { key: '', name: '', color: '#2563eb', webhook_url: '', notify_new: 0, is_active: 1 };
  if (deptId) {
    try {
      const all = await apiCall('/api/departments?all=1');
      d = (all.departments || []).find(x => x.id === deptId) || d;
    } catch (e) {}
  }
  document.getElementById('tkdf-id').value = deptId || '';
  document.getElementById('tkdf-key').value = d.key || '';
  document.getElementById('tkdf-key').disabled = !!deptId;
  document.getElementById('tkdf-name').value = d.name || '';
  document.getElementById('tkdf-color').value = d.color || '#2563eb';
  document.getElementById('tkdf-webhook').value = d.webhook_url || '';
  document.getElementById('tkdf-notify').checked = !!d.notify_new;
  document.getElementById('tkdf-active').checked = d.is_active !== 0;
  document.getElementById('tkdf-err').style.display = 'none';
  openModal('modal-ticket-dept');
}

async function tkSubmitDept(e) {
  e.preventDefault();
  const errBox = document.getElementById('tkdf-err');
  errBox.style.display = 'none';
  const id = document.getElementById('tkdf-id').value;
  const payload = {
    key: document.getElementById('tkdf-key').value.trim().toLowerCase(),
    name: document.getElementById('tkdf-name').value.trim(),
    color: document.getElementById('tkdf-color').value,
    webhook_url: document.getElementById('tkdf-webhook').value.trim(),
    notify_new: document.getElementById('tkdf-notify').checked ? 1 : 0,
    is_active: document.getElementById('tkdf-active').checked ? 1 : 0,
  };
  try {
    if (id) await apiCall('/api/departments/' + id, 'PUT', payload);
    else await apiCall('/api/departments', 'POST', payload);
    closeModal('modal-ticket-dept');
    await ticketsInit();
    tkRenderAdminDepts();
  } catch (err) {
    errBox.textContent = err.message;
    errBox.style.display = 'block';
  }
}

async function tkDeptDelete(deptId) {
  if (!confirm(t('tickets.admin.deptDeleteConfirm'))) return;
  try {
    await apiCall('/api/departments/' + deptId, 'DELETE');
    await ticketsInit();
    tkRenderAdminDepts();
  } catch (e) {
    showToast(e.message, 'error');
  }
}

async function tkRenderAdminUsers() {
  const body = document.getElementById('tkadm-body');
  if (!body) return;
  let users = [];
  try {
    const d = await apiCall('/api/tickets/users');
    users = d.users || [];
  } catch (e) {
    body.innerHTML = `<div style="color:var(--red);">${tkEsc(e.message)}</div>`;
    return;
  }
  const depts = (TK.meta && TK.meta.departments) || [];
  const deptOpts = sel => `<option value="">—</option>` + depts.map(dp =>
    `<option value="${tkEsc(dp.key)}" ${sel === dp.key ? 'selected' : ''}>${tkEsc(dp.name)}</option>`).join('');
  body.innerHTML = `
  <div style="max-width:1100px;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
      <h3 style="margin:0; font-size:15px;">${tkEsc(t('tickets.admin.usersTitle'))}</h3>
      <button class="btn-primary-action" style="font-size:12.5px; padding:6px 12px;" onclick="tkOperatorForm()">${tkEsc(t('tickets.admin.newOperator'))}</button>
    </div>
    <div style="font-size:12px; color:var(--text-muted); margin-bottom:10px;">${tkEsc(t('tickets.admin.usersNote'))}</div>
    <table style="width:100%; border-collapse:collapse; font-size:12.5px;">
      <thead><tr style="text-align:left; color:var(--text-muted); border-bottom:2px solid var(--border);">
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.userName'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.userRole'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.userDept'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.userManager'))}</th>
        <th style="padding:6px 8px;">${tkEsc(t('tickets.admin.userTAdmin'))}</th>
        <th style="padding:6px 8px;">Teams</th>
      </tr></thead>
      <tbody>${users.map(u => `<tr style="border-bottom:1px solid var(--border); ${u.is_active ? '' : 'opacity:0.45;'}">
        <td style="padding:6px 8px;"><strong>${tkEsc(u.full_name || u.username)}</strong> <span style="color:var(--text-muted); font-size:11px;">(${tkEsc(u.username)})</span></td>
        <td style="padding:6px 8px;">${tkEsc(u.role)}</td>
        <td style="padding:6px 8px;">
          <select style="font-size:12px; padding:3px 5px;" onchange="tkUserPatch('${u.id}', {department: this.value})">${deptOpts(u.department)}</select>
        </td>
        <td style="padding:6px 8px;"><input type="checkbox" ${u.is_manager ? 'checked' : ''} onchange="tkUserPatch('${u.id}', {is_manager: this.checked})"></td>
        <td style="padding:6px 8px;"><input type="checkbox" ${u.is_ticket_admin ? 'checked' : ''} onchange="tkUserPatch('${u.id}', {is_ticket_admin: this.checked})"></td>
        <td style="padding:6px 8px; white-space:nowrap;"><button class="btn-secondary-action" style="font-size:11.5px; padding:3px 8px;" onclick="tkUserWebhook('${u.id}', ${u.has_webhook ? 'true' : 'false'})">${u.has_webhook ? '✔' : '—'}</button>${u.has_webhook ? ` <button class="btn-secondary-action" style="font-size:11.5px; padding:3px 8px;" title="${tkEsc(t('tickets.teams.testTitle'))}" onclick="tkTestWebhook({user_id: '${u.id}'})">⚡</button>` : ''}</td>
      </tr>`).join('')}</tbody>
    </table>
  </div>`;
}

async function tkUserPatch(uid, fields) {
  try {
    await apiCall('/api/tickets/users/' + uid, 'PATCH', fields);
    showToast(t('tickets.admin.userSaved'), 'success');
    ticketsInit();
  } catch (e) {
    showToast(e.message, 'error');
    tkRenderAdminUsers();
  }
}

async function tkUserWebhook(uid, has) {
  const cur = has ? t('tickets.admin.webhookSet') : '';
  const url = prompt(t('tickets.admin.webhookPrompt'), cur);
  if (url === null) return;
  tkUserPatch(uid, { teams_webhook: url.trim() });
}

function tkOperatorForm() {
  document.getElementById('tkop-err').style.display = 'none';
  document.getElementById('tkop-username').value = '';
  document.getElementById('tkop-fullname').value = '';
  document.getElementById('tkop-email').value = '';
  document.getElementById('tkop-password').value = '';
  openModal('modal-ticket-operator');
}

async function tkSubmitOperator(e) {
  e.preventDefault();
  const errBox = document.getElementById('tkop-err');
  errBox.style.display = 'none';
  try {
    await apiCall('/api/tickets/operators', 'POST', {
      username: document.getElementById('tkop-username').value.trim(),
      full_name: document.getElementById('tkop-fullname').value.trim(),
      email: document.getElementById('tkop-email').value.trim(),
      password: document.getElementById('tkop-password').value,
    });
    closeModal('modal-ticket-operator');
    showToast(t('tickets.admin.operatorCreated'), 'success');
    tkRenderAdminUsers();
  } catch (err) {
    errBox.textContent = err.message;
    errBox.style.display = 'block';
  }
}
/* ── Powiadomienia Teams — konfiguracja w panelu admina ──────────────────── */
async function tkTestWebhook(fields) {
  try {
    const d = await apiCall('/api/tickets/webhook-test', 'POST', fields);
    showToast(d.ok ? t('tickets.teams.testOk') : t('tickets.teams.testFail', { v: d.info }), d.ok ? 'success' : 'error');
  } catch (e) {
    showToast(e.message, 'error');
  }
}

function tkTeamsSettingsHtml() {
  return `
  <div style="max-width:900px; margin-top:22px; background:var(--bg-card-subtle); border:1px solid var(--border); border-radius:var(--radius-lg); padding:12px 16px;">
    <div style="font-size:13px; font-weight:700; margin-bottom:6px;">${tkEsc(t('tickets.teams.title'))}</div>
    <div style="font-size:11.5px; color:var(--text-muted); margin-bottom:10px; line-height:1.5;">${tkEsc(t('tickets.teams.hint'))}</div>
    <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
      <label style="font-size:12px; font-weight:600;">${tkEsc(t('tickets.teams.publicUrl'))}</label>
      <input type="url" id="tk-public-url" placeholder="https://serwer.firma.pl:5050" style="flex:1; min-width:240px; padding:6px 10px; border:1px solid var(--border); border-radius:var(--radius-md); background:var(--bg-main); color:var(--text-main); font-size:12.5px;">
      <button class="btn-secondary-action" style="font-size:12px; padding:5px 12px;" onclick="tkSavePublicUrl()">${tkEsc(t('ui.common.save'))}</button>
    </div>
  </div>`;
}

async function tkLoadPublicUrl() {
  try {
    const d = await apiCall('/api/tickets/public-url');
    const el = document.getElementById('tk-public-url');
    if (el) el.value = d.url || '';
  } catch (e) {}
}

async function tkSavePublicUrl() {
  const el = document.getElementById('tk-public-url');
  if (!el) return;
  try {
    await apiCall('/api/tickets/public-url', 'PUT', { url: el.value.trim() });
    showToast(t('tickets.teams.urlSaved'), 'success');
  } catch (e) {
    showToast(e.message, 'error');
  }
}

/* ── Integracja z rejestrem usterek ──────────────────────────────────────── */
function tkCreateFromDefect(recordId, rowData) {
  if (!ticketsAvailable() || !TK.inited) {
    showToast(t('tickets.defect.unavailable'), 'error');
    return;
  }
  const r = (STATE.records || []).find(x => x.id === recordId) || rowData || null;
  const probPick = r ? (typeof pickLang === 'function' ? pickLang(r, 'opisProblem') : { text: r.opisProblem || '' }) : { text: '' };
  const title = r ? (r.klient + ' ' + r.model + ' — ' + (r.typ || '')).slice(0, 180) : '';
  const descParts = [];
  if (probPick.text) descParts.push(probPick.text);
  if (r && r.element) descParts.push('\n' + (t('print.element') || 'Element') + ': ' + r.element);
  if (r && r.vin) descParts.push('VIN: ' + r.vin);
  tkOpenForm(null, {
    type: 'usterka_prod',
    record_id: recordId,
    project_ps: (r && r.projekt) || '',
    title: title,
    description: descParts.join('\n'),
  });
}

async function tkRenderDefectTickets(recordId) {
  const host = document.getElementById('defect-linked-tickets');
  if (!host) return;
  let rows = [];
  try {
    const d = await apiCall('/api/tickets?record_id=' + encodeURIComponent(recordId));
    rows = d.tickets || [];
  } catch (e) { return; }
  if (!rows.length) { host.innerHTML = ''; return; }
  host.innerHTML = `
    <div class="detail-section-card" style="margin-bottom:0;">
      <div class="section-card-title">${tkEsc(t('tickets.defect.linked'))}</div>
      <div style="display:flex; flex-direction:column; gap:6px;">
        ${rows.map(r => `
          <div onclick="tkOpenTicket('${r.id}')" style="display:flex; align-items:center; gap:9px; padding:7px 11px; background:var(--bg-card-subtle); border:1px solid var(--border); border-left:3px solid ${tkDeptColor(r.department)}; border-radius:8px; cursor:pointer;">
            <span style="font-size:10px; font-weight:700; padding:1px 5px; border-radius:4px; color:#fff; background:${tkDeptColor(r.department)};">${tkEsc(tkTypePrefix(r.type))}</span>
            <span style="font-size:12px; font-weight:700; color:var(--accent);">${tkEsc(r.number)}</span>
            <span style="font-size:12.5px; flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${tkEsc(r.title)}</span>
            ${r.assignee_name ? `<span style="font-size:11px; color:var(--text-muted);">${tkEsc(r.assignee_name)}</span>` : ''}
            ${r.due_date ? `<span style="font-size:11px; ${tkOverdue(r) ? 'color:var(--red); font-weight:700;' : 'color:var(--text-muted);'}">📅 ${tkFmtDate(r.due_date)}</span>` : ''}
            <span style="font-size:10.5px; font-weight:600; padding:2px 8px; border-radius:9px; color:#fff; background:${tkStatusColor(r.status)};">${tkEsc(tkStatusLabel(r.status))}</span>
          </div>`).join('')}
      </div>
    </div>`;
}

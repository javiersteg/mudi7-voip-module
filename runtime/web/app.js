/* SPDX-License-Identifier: AGPL-3.0-only */
'use strict';

const $ = id => document.getElementById(id);
const pages = {
  overview: ['Overview', 'Cellular lines, softphones and voice service status.'],
  lines: ['SIM lines', 'Choose which calls each SIM can receive and place.'],
  softphones: ['Softphones', 'Find SIP account settings for devices on your trusted LAN.'],
  calls: ['Call log', 'Review the latest cellular calls handled by the gateway.'],
  diagnostics: ['Diagnostics', 'Check the router service and test the audio path.'],
};
const settingsInputs = {
  'country-code': 'default_country_code', 'trunk-prefix': 'national_trunk_prefix',
  'ring-seconds': 'incoming_ring_seconds', 'duration-seconds': 'maximum_call_seconds',
  'rtp-profile': 'sip_jitterbuffer_profile', 'rx-profile': 'rx_playout_profile',
};
const lineNames = {sim1: 'SIM 1', sim2: 'SIM 2'};
const callStates = {
  active: 'Call connected', held: 'On hold', dialing: 'Dialing', alerting: 'Ringing',
  incoming: 'Incoming call', waiting: 'Waiting', 'await-media': 'Connecting audio',
  ringing: 'Ringing', ended: 'Call ended',
};
const results = {
  completed: 'Completed', answered: 'Answered', missed: 'Missed', cancelled: 'Cancelled',
  rejected: 'Rejected', blocked: 'Blocked',
  failed: 'Failed', in_progress: 'In progress', unknown_after_restart: 'Interrupted',
};
let csrf = '';
let state = null;
let dirty = false;
let busy = false;
let revision = 'new';
let timer;
let pendingRefresh;
let lastInteraction = 0;

function el(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}

function notice(message = '', error = false) {
  $('notice').textContent = message;
  $('notice').hidden = !message;
  $('notice').classList.toggle('error', error);
}

async function api(path, body, signal) {
  const options = {cache: 'no-store', credentials: 'same-origin', signal};
  if (body !== undefined) {
    options.method = 'POST';
    options.headers = {'Content-Type': 'application/json', 'X-CSRF-Token': csrf};
    options.body = JSON.stringify(body);
  }
  const response = await fetch('/api/' + path, options);
  const data = await response.json();
  if (response.status === 401 && path !== 'login') leave('Your session expired. Sign in again.');
  if (!response.ok) throw new Error(data.error || 'The router could not complete the request.');
  return data;
}

function navigate(focus = false) {
  const requested = location.hash.slice(1);
  const view = Object.hasOwn(pages, requested) ? requested : 'overview';
  for (const section of document.querySelectorAll('[data-page]')) section.hidden = section.dataset.page !== view;
  for (const link of document.querySelectorAll('nav [data-view]')) {
    if (link.dataset.view === view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  $('page-title').textContent = pages[view][0];
  $('page-description').textContent = pages[view][1];
  if (focus) $('page-title').focus({preventScroll: true});
}

function pill(text, tone = '') {
  return el('span', text, `pill ${tone}`.trim());
}

function row(values) {
  const line = el('tr');
  for (const value of values) {
    const cell = el('td');
    if (value instanceof Node) cell.append(value);
    else cell.textContent = value;
    line.append(cell);
  }
  return line;
}

function emptyRow(cols, text) {
  const line = row([text]);
  line.children[0].colSpan = cols;
  line.children[0].className = 'table-empty';
  return line;
}

function displayDirection(line) {
  if (!line.enabled || (!line.incoming && !line.outgoing)) return pill('Off');
  return pill(line.incoming && line.outgoing ? 'Incoming & outgoing' : line.incoming ? 'Incoming only' : 'Outgoing only', 'good');
}

function readOnlyStatus() {
  const running = state.status !== 'stopped';
  const ready = state.status === 'ready';
  $('service-command').textContent = running ? 'Stop voice' : 'Start voice';
  $('service-command').className = running ? 'secondary' : 'primary';
  $('service-command').disabled = busy || !!state.active || (!running && !state.configured) || (running && !ready);
  $('boot-command').textContent = state.autostart ? 'Disable at boot' : 'Enable at boot';
  $('boot-command').disabled = busy || (!state.configured && !state.autostart);
  $('save-settings').disabled = busy || !!state.active || state.status === 'starting';
  $('save-help').textContent = state.active ? 'Finish the current call before saving settings.' :
    running ? 'Saving restarts the running voice service after both lines are idle.' : 'Save these settings before starting the voice service.';
}

function render() {
  if (!state) return;
  const ready = state.status === 'ready';
  const running = state.status === 'starting';
  const status = ready ? 'Ready' : running ? 'Starting' : 'Stopped';
  $('service-badge').textContent = `Voice ${status.toLowerCase()}`;
  $('service-badge').className = 'pill' + (ready ? ' good' : running ? ' warn' : '');
  $('voice-value').textContent = status;
  $('voice-detail').textContent = ready ? (state.pcm ? 'Asterisk and PCM ready' : 'Asterisk connected') :
    running ? 'Waiting for Asterisk and the modem' : state.configured ? 'Start when the lines are ready' : 'Save your line settings first';
  const enabled = state.lines.filter(line => line.enabled);
  const tracked = enabled.length > 0 && enabled.every(line => Number.isInteger(line.contacts));
  $('line-value').textContent = enabled.length;
  $('line-detail').textContent = enabled.length ? enabled.map(line => lineNames[line.id]).join(' and ') : 'Set up the gateway to enable SIM 1';
  $('sip-value').textContent = tracked ? enabled.reduce((count, line) => count + line.contacts, 0) : '—';
  $('sip-detail').textContent = tracked ? 'Registered Asterisk contacts' : 'Waiting for contact status';
  $('overview-lines').replaceChildren(...state.lines.map(line => row([
    el('strong', lineNames[line.id]), el('code', line.account), line.contacts ?? '—', displayDirection(line),
  ])));
  const calls = state.active;
  $('active-call').textContent = calls ? callStates[calls.state] || 'Call in progress' : 'No active call';
  $('active-detail').textContent = calls ? [lineNames[calls.line], calls.direction === 'incoming' ? 'Incoming' : 'Outgoing',
    calls.held ? 'On hold' : calls.audio ? 'Audio running' : 'Audio connecting'].filter(Boolean).join(' · ') :
    'The gateway can carry one cellular call at a time.';
  $('startup-text').textContent = state.autostart ? 'Voice starts automatically when the router boots.' : 'Voice starts manually.';
  $('account-lines').replaceChildren(...state.lines.map(line => {
    const button = el('button', 'Account details', 'secondary');
    button.type = 'button';
    button.disabled = !line.enabled;
    button.setAttribute('aria-label', `${lineNames[line.id]} account details`);
    button.addEventListener('click', () => showAccount(line.id));
    return row([el('strong', lineNames[line.id]), el('code', line.account), line.enabled ? state.address || '—' : '—',
      line.enabled ? pill(Number.isInteger(line.contacts) ? `${line.contacts} registered` : 'Waiting', line.contacts > 0 ? 'good' : '') : pill('Disabled'), button]);
  }));
  if (!dirty) loadForm(state.settings);
  renderCalls();
  readOnlyStatus();
}

function renderCalls() {
  if (!state) return;
  const selection = $('call-filter').value;
  const history = state.history.filter(call => selection === 'all' || selection === call.line).slice().reverse();
  if (!history.length) return $('call-rows').replaceChildren(emptyRow(6, 'No calls recorded for this selection.'));
  const fmt = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'short'});
  $('call-rows').replaceChildren(...history.map(call => row([
    Number.isFinite(call.time) && call.time >= 0 && call.time < 8e12 ? fmt.format(new Date(call.time * 1000)) : '—',
    lineNames[call.line] || '—', call.direction === 'incoming' ? 'Incoming' : call.direction === 'outgoing' ? 'Outgoing' : '—',
    call.number || 'Private', results[call.outcome] || call.outcome.replaceAll('_', ' ') || '—',
    Number.isFinite(call.duration) ? `${Math.round(call.duration)} s` : '—',
  ])));
}

function switchSecondary() {
  const enabled = $('sim2-enabled').checked;
  $('sim2-state').textContent = enabled ? 'Enabled' : 'Optional';
  $('sim2-state').classList.toggle('good', enabled);
  $('sim2-incoming').disabled = $('sim2-outgoing').disabled = !enabled;
}

function loadForm(settings) {
  revision = settings.revision;
  for (const [id, key] of Object.entries(settingsInputs)) $(id).value = settings[key];
  $('sim2-enabled').checked = settings.sim2;
  for (const [name, directions] of Object.entries(settings.directions)) {
    for (const direction of ['incoming', 'outgoing']) $(`${name}-${direction}`).checked = directions[direction];
  }
  switchSecondary();
}

function readForm() {
  const payload = {revision, sim2: $('sim2-enabled').checked, directions: {}};
  for (const [id, key] of Object.entries(settingsInputs)) payload[key] = $(id).type === 'number' ? $(id).valueAsNumber : $(id).value;
  for (const name of Object.keys(lineNames)) payload.directions[name] = {
    incoming: $(`${name}-incoming`).checked, outgoing: $(`${name}-outgoing`).checked,
  };
  return payload;
}

function poll() {
  clearTimeout(timer);
  if (csrf && !document.hidden) timer = setTimeout(refresh, state?.status === 'starting' ? 3500 : 8000);
}

async function refresh(force = false) {
  if (!csrf || document.hidden && !force) return;
  if (pendingRefresh && !force) return;
  pendingRefresh?.abort();
  const current = new AbortController();
  pendingRefresh = current;
  $('refresh').disabled = true;
  try {
    const result = await api('state', undefined, current.signal);
    if (csrf && pendingRefresh === current) {
      state = result;
      render();
    }
  } catch (error) {
    if (error.name !== 'AbortError' && csrf) notice(error.message, true);
  } finally {
    if (pendingRefresh === current) {
      pendingRefresh = null;
      $('refresh').disabled = false;
      poll();
    }
  }
}

function clearPassword() {
  $('account-password').value = '';
  $('account-password').type = 'password';
  $('account-notice').textContent = '';
  $('account-info').replaceChildren();
  $('show-password').textContent = 'Show';
}

function leave(message = '') {
  csrf = '';
  state = null;
  dirty = false;
  busy = false;
  pendingRefresh?.abort();
  clearTimeout(timer);
  if ($('account-dialog').open) $('account-dialog').close();
  clearPassword();
  for (const id of ['call-rows', 'account-lines', 'overview-lines', 'check-results']) $(id).replaceChildren();
  $('console').hidden = true;
  $('sign-in').hidden = false;
  $('login-password').value = '';
  $('login-error').textContent = message;
  $('login-error').hidden = !message;
  $('login-password').focus();
}

async function enter(token) {
  csrf = token;
  notice();
  $('sign-in').hidden = true;
  $('console').hidden = false;
  lastInteraction = Date.now();
  navigate(false);
  await refresh(true);
}

async function showAccount(name) {
  try {
    const account = await api('account', {line: name});
    if (!csrf) return;
    clearPassword();
    $('account-title').textContent = `${lineNames[name]} SIP account`;
    $('account-info').replaceChildren(...[
      ['Registrar', account.server], ['Username and auth ID', account.username],
      ['Port', account.port], ['Transport', account.transport],
    ].map(([label, value]) => {
      const item = el('div');
      item.append(el('dt', label), el('dd', value));
      return item;
    }));
    $('account-password').value = account.password;
    if (!$('account-dialog').open) $('account-dialog').showModal();
  } catch (error) {
    if (csrf) notice(error.message, true);
  }
}

async function mutation(path, settings) {
  if (busy) return;
  busy = true;
  readOnlyStatus();
  notice(path === 'settings' ? 'Saving settings…' : 'Applying service action…');
  try {
    const updated = await api(path, settings);
    if (path === 'settings') dirty = false;
    notice(updated.message);
    await refresh(true);
  } catch (error) {
    if (csrf) notice(error.message, true);
  } finally {
    busy = false;
    if (state) readOnlyStatus();
  }
}

$('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector('button');
  button.disabled = true;
  $('login-error').hidden = true;
  try {
    const login = await api('login', {password: $('login-password').value});
    $('login-password').value = '';
    await enter(login.csrf);
  } catch (error) {
    leave(error.message);
  } finally {
    button.disabled = false;
  }
});
$('sign-out').addEventListener('click', async () => {
  try {
    await api('logout', {});
    leave();
  } catch (error) {
    if (csrf) notice(error.message, true);
  }
});
$('refresh').addEventListener('click', () => refresh(true));
$('call-filter').addEventListener('change', renderCalls);
$('line-form').addEventListener('input', () => { dirty = true; });
$('sim2-enabled').addEventListener('change', switchSecondary);
$('line-form').addEventListener('submit', event => {
  event.preventDefault();
  if (state && event.currentTarget.reportValidity()) mutation('settings', readForm());
});
$('reset-form').addEventListener('click', () => {
  dirty = false;
  if (state) loadForm(state.settings);
  notice();
});
$('service-command').addEventListener('click', () => {
  if (!state) return;
  const action = state.status === 'stopped' ? 'start' : 'stop';
  if (action === 'start' || window.confirm('Stop the voice service? Registered softphones will disconnect.')) {
    mutation('service', {action});
  }
});
$('boot-command').addEventListener('click', () => {
  if (state) mutation('service', {action: state.autostart ? 'disable' : 'enable'});
});
$('run-checks').addEventListener('click', async () => {
  $('run-checks').disabled = true;
  $('check-results').replaceChildren(el('p', 'Checking the router…'));
  try {
    const data = await api('diagnostics', {});
    if (!csrf) return;
    $('check-results').replaceChildren(...data.checks.map(check => {
      const item = el('div');
      const detail = el('article');
      detail.append(el('strong', check.name), el('p', check.detail));
      item.append(detail, check.status === 'passed' ? pill('Passed', 'good') :
        check.status === 'attention' ? pill('Review', 'warn') : pill('Pending'));
      return item;
    }));
  } catch (error) {
    if (csrf) $('check-results').replaceChildren(el('p', error.message));
  } finally {
    $('run-checks').disabled = false;
  }
});
$('account-close').addEventListener('click', () => $('account-dialog').close());
$('account-dialog').addEventListener('close', clearPassword);
$('show-password').addEventListener('click', () => {
  const input = $('account-password');
  input.type = input.type === 'password' ? 'text' : 'password';
  $('show-password').textContent = input.type === 'password' ? 'Show' : 'Hide';
});
$('copy-password').addEventListener('click', async () => {
  const input = $('account-password');
  try {
    await navigator.clipboard.writeText(input.value);
    $('account-notice').textContent = 'SIP password copied.';
  } catch {
    input.type = 'text';
    input.focus();
    input.select();
    $('show-password').textContent = 'Hide';
    $('account-notice').textContent = 'Copy the selected password using your device controls.';
  }
});
window.addEventListener('hashchange', () => { notice(); navigate(Boolean(csrf)); });
document.addEventListener('visibilitychange', () => document.hidden ? clearTimeout(timer) : refresh(true));
for (const event of ['pointerdown', 'keydown']) {
  document.addEventListener(event, () => {
    if (!csrf || Date.now() - lastInteraction < 120000) return;
    lastInteraction = Date.now();
    api('touch', {}).catch(() => {});
  }, {passive: true});
}
api('session').then(session => session.authenticated ? enter(session.csrf) : leave())
  .catch(() => leave('Panel connection failed. Check the router address and reload.'));

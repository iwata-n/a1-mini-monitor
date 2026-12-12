export const el = id => document.getElementById(id);
function markPage() {
  const current = location.pathname === '/slack-bot' ? '/settings' : location.pathname;
  for (const link of document.querySelectorAll('.topnav a')) {
    const hash = current === '/' && location.hash === '#eventHistory' ? location.hash : '';
    if (link.pathname === current && link.hash === hash) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
}
markPage();
window.addEventListener('hashchange', markPage);

const labels = {stopped:'停止中',checking:'確認中',waiting:'監視中',stopping:'停止処理中'};

export let busy = false;
let revision = 0;
export function showPhase(s) {
  el('phase').textContent = labels[s.phase];
  el('phase').dataset.active = s.phase !== 'stopped';
}
function disableActions(value) {
  for (const id of ['start','stop','aiDetection','builtinCamera']) if (el(id)) el(id).disabled = value;
}
function message(text) { el('message').textContent = text; el('message').hidden = !text; }
async function fetchStatus(path = '/status') {
  const response = await fetch(path, {signal: AbortSignal.timeout(10000)});
  if (!response.ok) throw Error();
  return response.json();
}
export async function poll(renderPage, onDisconnect, statusPath = () => '/status') {
  const rev = revision;
  try {
    const data = await fetchStatus(statusPath());
    if (!busy && rev === revision) renderPage(data);
  } catch {
    if (!busy && rev === revision) {
      el('phase').textContent = '画面の接続が切れました';
      el('phase').dataset.active = false;
      disableActions(true);
      if (onDisconnect) onDisconnect();
    }
  } finally { setTimeout(poll, 2000, renderPage, onDisconnect, statusPath); }
}
export async function action(path, data, render, onUnknown) {
  if (busy) return;
  busy = true; revision++; message('');
  disableActions(true);
  try {
    const state = await post(path, data);
    if (path === '/start') { location.assign('/'); return; }
    busy = false; render(state);
  } catch (e) {
    message(e.message || '設定の変更結果を確認できませんでした。');
    if (onUnknown) {
      try {
        const state = await fetchStatus();
        busy = false; render(state);
      } catch {
        onUnknown();
      }
    } else disableActions(false);
  } finally { busy = false; revision++; }
}

export async function post(path, data = {}) {
  const response = await fetch(path, {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)
  });
  const state = await response.json();
  if (!response.ok) throw Error(state.error || '設定を確認してください。');
  return state;
}

export function bindStop(render) {
  const dialog = el('confirmStop');
  el('stop').onclick = () => {
    dialog.returnValue = 'cancel';
    dialog.showModal();
  };
  dialog.addEventListener('close', () => {
    if (dialog.returnValue === 'stop' && !el('stop').disabled && !el('stop').hidden) {
      action('/stop', {}, render);
    }
  });
}

export function setSlackLink(link, target) {
  link.hidden = true;
  link.removeAttribute('href');
  if (!target) return;
  try {
    const url = new URL(target);
    if (url.protocol === 'https:' && url.hostname.endsWith('.slack.com') && !url.username && !url.password) {
      link.href = url.href;
      link.hidden = false;
    }
  } catch { /* A malformed permalink should not block monitoring. */ }
}

if (document.querySelector('.gallery-page')) poll(showPhase);

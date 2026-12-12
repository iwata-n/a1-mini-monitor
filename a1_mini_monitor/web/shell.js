export const el = id => document.getElementById(id);
function markPage() {
  const current = location.pathname.replace(/\/slack-bot$/, '/settings');
  for (const link of document.querySelectorAll('.topnav a')) {
    const hash = current.endsWith('/') && location.hash === '#eventHistory' ? location.hash : '';
    if (link.pathname === current && link.hash === hash) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
}
markPage();
window.addEventListener('hashchange', markPage);

const labels = {stopped:'停止中',checking:'確認中',waiting:'監視中',stopping:'停止処理中'};

export let busy = false;
let revision = 0;
const title = document.title.split(' · ')[0];
function updatePrinters(s) {
  const name = s.printer_model || 'Bambu Lab';
  el('printerName').textContent = name;
  el('stopTarget').textContent = name;
  document.title = title + ' · ' + name;
  document.body.dataset.camera = s.camera_protocol || '';
  if (el('cameraImage')) el('cameraImage').alt = name + ' のライブ映像';
  const list = el('printers');
  list.hidden = !(s.printers?.length > 1);
  if (list.hidden) return;
  for (const [index, printer] of s.printers.entries()) {
    let link = list.children[index];
    if (!link) {
      link = document.createElement('a');
      list.append(link);
    }
    const base = printer.slot === 1 ? '/' : '/p/' + printer.slot + '/';
    link.href = location.pathname.endsWith('/settings') ? base + 'settings' + location.hash : base;
    if (printer.slot === s.slot) link.setAttribute('aria-current', 'true');
    else link.removeAttribute('aria-current');
    const text = {RUNNING:'印刷中', PAUSE:'一時停止', PREPARE:'準備中', FINISH:'完了', IDLE:'待機中', FAILED:'失敗'};
    const state = printer.phase === 'stopping' ? labels.stopping : text[printer.state] || (printer.phase === 'waiting' ? '接続待ち' : labels[printer.phase]);
    const percent = Number.isFinite(printer.percent) && printer.state === 'RUNNING' ? ' ' + printer.percent + '%' : '';
    const label = printer.slot + ' · ' + printer.model + '　' + state + percent;
    if (link.textContent !== label) link.textContent = label;
  }
  while (list.children.length > s.printers.length) list.lastElementChild.remove();
}
export function showPhase(s) {
  updatePrinters(s);
  el('phase').textContent = labels[s.phase];
  el('phase').dataset.active = s.phase !== 'stopped';
}
function disableActions(value) {
  for (const id of ['start','stop','aiDetection','builtinCamera']) if (el(id)) el(id).disabled = value;
}
function message(text) { el('message').textContent = text; el('message').hidden = !text; }
async function fetchStatus(path = '/status') {
  const response = await fetch('.' + path, {signal: AbortSignal.timeout(10000)});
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
    if (path === '/start') { location.assign('./'); return; }
    if (path === '/printers') { location.assign('/p/' + state.slot + '/'); return; }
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
  const response = await fetch('.' + path, {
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

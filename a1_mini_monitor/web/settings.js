import { el, poll, post, action, busy, showPhase, bindStop, setSlackLink } from './shell.js';
import './reference-settings.js';

function selectPanel(event) {
  const target = document.getElementById(location.hash.slice(1));
  const section = target?.closest('.settings-content > section');
  const current = section || el(location.pathname.endsWith('/slack-bot') ? 'notifications' : 'monitoring');
  for (const panel of document.querySelectorAll('.settings-content > section')) panel.hidden = panel !== current;
  for (const link of document.querySelectorAll('.settings-nav a')) {
    if (link.hash === '#' + current.id) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  }
  if (location.pathname.endsWith('/slack-bot') || target?.closest('#bot')) el('bot').open = true;
  if (section && target !== current && !target.hidden) target.focus({preventScroll:true});
  if (event && target === current) {
    current.tabIndex = -1;
    current.focus({preventScroll:true});
  }
  window.scrollTo(0, 0);
}
selectPanel();
window.addEventListener('hashchange', selectPanel);

let initialized = false, wasActive = false;
let searching = false, autoSearched = false;
let adding = false, last;
const choices = el('printerModel');
function modelHint() {
  const serial = el('serial').value.trim().toUpperCase();
  const model = choices.value ? choices.selectedOptions[0] :
    [...choices.options].find(o => o.dataset.prefix && serial.startsWith(o.dataset.prefix));
  const info = model?.dataset.camera === 'rtsps' ? '内蔵映像には本体の「LAN Only Liveview」を有効にしてください。' :
    model ? '内蔵カメラはJPEGで接続します。' : 'LAN検索またはシリアル番号から機種を判別します。';
  el('modelHint').textContent = (model ? model.value + ' · ' : '') + info;
}
choices.onchange = el('serial').oninput = modelHint;
window.addEventListener('hashchange', () => {
  if (adding && el('monitoring').hidden) el('addPrinter').click();
});
el('addPrinter').onclick = () => {
  if (!last || busy) return;
  adding = !adding;
  initialized = false;
  el('connection').reset();
  el('serial').readOnly = false;
  el('choices').replaceChildren();
  el('discovery').hidden = el('message').hidden = true;
  render(last);
  if (adding) { choices.focus(); scan(); }
};

async function scan() {
  if (searching) return;
  searching = true; el('scan').disabled = true;
  el('discovery').hidden = false; el('choices').replaceChildren();
  el('scanStatus').textContent = 'LAN内のBambuプリンターを検索中…';
  try {
    const data = await post('/discover');
    if (wasActive && !adding) return;
    el('scanStatus').textContent = '使用するプリンターを選択してください。';
    for (const printer of data.printers) {
      if (el('serial').readOnly && printer.serial.toUpperCase() !== el('serial').value.toUpperCase()) continue;
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'candidate';
      b.textContent = [printer.model, printer.name, printer.host, printer.serial].filter(Boolean).join(' · ');
      b.onclick = () => {
        if (el('host').disabled) return;
        el('host').value = printer.host; el('serial').value = printer.serial;
        choices.value = [...choices.options].some(o => o.value === printer.model) ? printer.model : '';
        modelHint();
        el('code').value = ''; el('code').focus();
        el('choices').replaceChildren();
        el('scanStatus').textContent = (printer.name || printer.model || printer.host) + ' を選択しました。';
      };
      el('choices').append(b);
    }
    if (!el('choices').childElementCount) el('scanStatus').textContent = '候補が見つかりません。再検索するか、手動で入力してください。';
  } catch(e) {el('scanStatus').textContent = e.message;}
  finally {searching = false; el('scan').disabled = false;}
}
el('scan').onclick = scan;
const eventBoxes = Array.from(document.querySelectorAll('input[name="notification"]'));
function selectedEvents() { return eventBoxes.filter(box => box.checked).map(box => box.value); }
function toggleSlack() {
  const selected = selectedEvents();
  const enabled = selected.length > 0;
  el('deliverySettings').hidden = wasActive || !enabled;
  el('coolSetting').hidden = !selected.includes('cool');
  el('delivery').hidden = !enabled;
  el('slackTarget').hidden = !enabled || el('transport').value !== 'webhook';
}
el('transport').onchange = toggleSlack;
eventBoxes.forEach(box => box.onchange = toggleSlack);
function toggleProvider() {
  const api = el('provider').value === 'openai';
  el('apiSettings').hidden = !api;
  el('codexSettings').hidden = api;
  if (!api) el('apiKey').value = '';
}
el('provider').onchange = toggleProvider;
function render(s) {
  last = s;
  showPhase(s);
  el('currentPrinter').textContent = adding ? '新しいプリンター' : s.printer_model || 'Bambu Lab';
  el('addPrinter').hidden = !s.printers || (!adding && (s.printers.length >= 8 || (!s.host && s.phase === 'stopped')));
  el('addPrinter').textContent = adding ? '追加をやめる' : '＋ プリンターを追加';
  el('addPrinter').disabled = busy;
  el('newPrinter').hidden = !adding;
  el('start').textContent = adding ? '追加して監視を開始' : '監視を開始';
  el('unavailable').hidden = !s.unavailable_slots?.length;
  el('unavailable').textContent = '設定を読み込めない機体があります。保存先を確認してください。';
  el('readOnlyHint').hidden = !s.monitor_only;
  el('anomaly').disabled = Boolean(s.monitor_only);
  el('actionHint').hidden = Boolean(s.monitor_only);
  const active = s.phase !== 'stopped', p = s.preferences;
  el('aiSummary').textContent = (p.ai_enabled ? '有効' : '無効') + ' · ' +
    (p.ai_provider === 'openai' ? 'OpenAI API' : 'Codex') + ' · ' + p.minutes + '分間隔';
  const phaseChanged = !initialized || active !== wasActive;
  wasActive = active;
  el('locked').hidden = !active || adding;
  el('aiLocked').hidden = !active;
  el('connection').hidden = el('scan').hidden = active && !adding;
  el('aiSettings').hidden = active;
  el('start').disabled = busy;
  el('stop').disabled = busy || s.phase === 'stopping';
  if (phaseChanged) {
    for (const box of eventBoxes) box.checked = p.notifications.includes(box.value);
    el('eventFields').disabled = false;
    toggleSlack();
  }
  if (!active && phaseChanged) {
    if (!adding) {
      el('host').value = s.host; el('serial').value = s.serial;
      el('serial').readOnly = Boolean(s.serial && s.builtin_camera_configurable && s.printers);
      choices.value = p.printer_model || '';
    }
    for (const id of ['minutes','model','blurry','anomaly']) el(id).value = p[id];
    if (s.monitor_only) el('anomaly').value = 'continue';
    el('models').replaceChildren(...(s.models || []).map(name => new Option(name, name)));
    el('provider').value = p.ai_provider || 'codex';
    el('apiModel').value = p.api_model || '';
    toggleProvider();
    el('transport').value = p.slack_transport || 'bot';
    el('coolBed').value = p.cool_bed_c ?? 35;
    toggleSlack();
  }
  if (active && phaseChanged && !adding) {
    for (const id of ['host','serial','code','webhook','apiKey']) el(id).value = '';
    el('aiSettings').open = false;
    el('choices').replaceChildren(); el('scanStatus').textContent = '';
  }
  initialized = true;
  modelHint();
  if (active && !adding) el('discovery').hidden = true;
  if (!autoSearched && !active && !el('monitoring').hidden && !s.host) { autoSearched = true; scan(); }
}
el('connection').addEventListener('submit', e => {
  e.preventDefault();
  if (!el('connection').hidden) action(adding ? '/printers' : '/start',{
    printer_model:choices.value,
    host:el('host').value.trim(), serial:el('serial').value.trim(), code:el('code').value
  }, render);
});
bindStop(render);
async function saveSettings(path, data, button, result, success, secret) {
  const field = el(secret), entered = field.value;
  el(button).disabled = true;
  try {
    await post(path, data);
    if (field.value === entered) field.value = '';
    el(result).textContent = success;
  } catch (err) { el(result).textContent = err.message; }
  finally { el(button).disabled = false; }
}
el('aiForm').onsubmit = e => {
  e.preventDefault();
  saveSettings('/ai-settings', {
    ai_provider:el('provider').value, api_model:el('apiModel').value.trim() || el('apiModel').placeholder,
    minutes:Number(el('minutes').value), model:el('model').value.trim(),
    blurry:el('blurry').value, anomaly:el('anomaly').value, api_key:el('apiKey').value.trim()
  }, 'saveAi', 'aiResult', '画像判定の設定を保存しました。', 'apiKey');
};
el('deliverySettings').onsubmit = e => {
  e.preventDefault();
  const transport = el('transport').value, usesWebhook = transport === 'webhook';
  saveSettings('/slack-delivery', {
    slack_transport:transport, cool_bed_c:Number(el('coolBed').value),
    webhook:usesWebhook ? el('webhook').value.trim() : undefined,
    serial:usesWebhook ? (last.serial || el('serial').value.trim()) : undefined
  }, 'saveDelivery', 'deliveryResult', '投稿方法と通知温度を保存しました。', 'webhook');
};
const eventFields = el('eventFields'), eventResult = el('eventResult');
el('saveEvents').onclick = async () => {
  eventFields.disabled = true;
  try {
    const notifications = selectedEvents();
    await post('/slack-events', {notifications});
    eventResult.textContent = '通知設定を保存しました。次のイベントから適用します。';
  } catch (err) { eventResult.textContent = err.message; }
  finally { eventFields.disabled = false; }
};
const form = el('botForm'), token = el('token'), statusText = el('status');
const testPost = el('testPost'), testStatus = el('testStatus'), testLink = el('testLink');
testPost.onclick = async () => {
  if (token.value.trim()) {
    testStatus.textContent = '入力したトークンを先に保存してください。';
    return;
  }
  testPost.disabled = true;
  testLink.hidden = true;
  testStatus.textContent = '保存済みのBotから送信しています…';
  try {
    const data = await post('/slack-bot/test');
    setSlackLink(testLink, data.permalink);
    testStatus.textContent = '設定したチャンネル にテストメッセージを投稿しました。';
  } catch (err) {
    testStatus.textContent = err.message;
  } finally {
    testPost.disabled = false;
  }
};
form.onsubmit = async event => {
  event.preventDefault();
  const button = form.querySelector('button');
  button.disabled = true;
  statusText.textContent = 'SlackでBotを確認しています…';
  try {
    const data = await post('/slack-bot', {token:token.value.trim()});
    token.value = '';
    statusText.textContent = data.bot + ' のBotトークンを保存しました。';
  } catch (error) {
    statusText.textContent = error.message;
  } finally {
    button.disabled = false;
  }
};
poll(render);

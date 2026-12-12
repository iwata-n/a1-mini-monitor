const node = id => document.getElementById(id);
const eventClock = new Intl.DateTimeFormat('ja-JP', {hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'});
const eventLabels = {start:'印刷開始', pause:'一時停止', resume:'再開', finish:'印刷完了', failed:'印刷失敗', idle:'待機に戻る',
  anomaly:'異常の疑いを検知', inspection_ok:'画像判定 · 異常の兆候なし', inspection_unclear:'画像判定 · 判定困難',
  inspection_error:'画像判定エラー', recheck_ok:'再確認 · 異常の兆候なし', recheck_suspect:'再確認 · 異常の疑い',
  recheck_unclear:'再確認 · 判定困難', recheck_pending:'再確認 · 保留', auto_resume:'自動再開指示を受理',
  auto_resume_unconfirmed:'自動再開を確認できず'};
const viewLabels = {builtin:'内蔵', android:'Android'};
const cameraViews = cameras => Object.keys(viewLabels).filter(view => cameras?.includes(view));
const viewNames = cameras => cameraViews(cameras).map(view => viewLabels[view]).join('・');
const detailKinds = new Set(['anomaly','inspection_ok','inspection_unclear','inspection_error','recheck_ok','recheck_suspect',
  'recheck_unclear','auto_resume','auto_resume_unconfirmed']);
const dialog = node('inspectionDialog');
let detailRequest, detailPath;
let filter = 'all', renderedEvents, lastBatch;
const choices = document.querySelectorAll('.event-filters button');
const attentionKinds = new Set(['failed','anomaly','inspection_unclear','inspection_error',
  'recheck_suspect','recheck_unclear','recheck_pending','auto_resume_unconfirmed']);

function matches(event) {
  if (filter === 'inspection') return detailKinds.has(event.kind) || event.kind === 'recheck_pending';
  if (filter === 'attention') return attentionKinds.has(event.kind);
  if (filter === 'android') return cameraViews(event.camera_views).includes('android');
  return true;
}

function selectFilter(value) {
  filter = value;
  for (const choice of choices) choice.setAttribute('aria-pressed', String(choice.dataset.filter === value));
  if (lastBatch) renderEvents(...lastBatch);
  node('eventList').scrollTop = 0;
}
for (const choice of choices) choice.onclick = () => selectFilter(choice.dataset.filter);
node('showInspections')?.addEventListener('click', () => selectFilter('inspection'));

dialog.addEventListener('close', () => {
  detailRequest?.abort();
  node('inspectionPhotos').replaceChildren();
  const button = [...node('eventList').querySelectorAll('button')].find(button => button.dataset.path === detailPath);
  if (button) button.focus();
  else if (!node('eventList').hidden) node('eventList').focus();
});
function inspectionPhoto(view, url, expectedUrl) {
  const figure = document.createElement('figure');
  const caption = document.createElement('figcaption');
  const label = viewLabels[view];
  caption.textContent = label;
  figure.append(caption);
  const missing = document.createElement('p');
  missing.className = 'instrument-muted';
  missing.textContent = '表示できる判定写真がありません。';
  if (url === expectedUrl) {
    const link = document.createElement('a');
    link.href = '.' + url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    const image = document.createElement('img');
    image.alt = label + 'の判定写真';
    image.onerror = () => link.replaceWith(missing);
    image.src = '.' + url;
    link.append(image);
    figure.append(link);
  } else {
    figure.append(missing);
  }
  return figure;
}
async function openInspection(event, path) {
  detailRequest?.abort();
  const request = new AbortController();
  detailRequest = request;
  detailPath = path;
  node('inspectionEventTitle').textContent = eventLabels[event.kind];
  node('inspectionEventTime').textContent = new Date(event.time * 1000).toLocaleString('ja-JP');
  const status = node('inspectionLoad'), content = node('inspectionContent'), photos = node('inspectionPhotos');
  status.textContent = '画像判定の詳細を読み込んでいます…';
  status.hidden = false;
  content.hidden = true;
  photos.replaceChildren();
  if (!dialog.open) dialog.showModal();
  try {
    const response = await fetch('.' + path, {cache:'no-store', signal:request.signal});
    if (response.status === 404) {
      status.textContent = 'このイベントに対応する判定詳細が見つかりませんでした。';
      return;
    }
    if (!response.ok) throw Error();
    const detail = await response.json();
    if (request.signal.aborted) return;
    const outcomes = {ok:'異常の兆候なし',suspect:'異常の疑い',unclear:'判定困難'};
    node('inspectionVerdict').textContent = outcomes[detail.verdict] || '判定を完了できませんでした';
    node('inspectionReason').textContent = detail.reason || detail.error || '判定理由の記録がありません。';
    node('inspectionAction').textContent = detail.action_status || '';
    node('inspectionAction').hidden = !detail.action_status;
    const views = viewNames(detail.camera_views);
    const meta = [views && '撮影視点 ' + views, detail.model_reference, Number.isFinite(detail.frames) && '候補 ' + detail.frames + '枚',
      Number.isFinite(detail.sharpness) && '鮮明度 ' + detail.sharpness, detail.retaken && '再撮影済み'].filter(Boolean);
    node('inspectionMeta').textContent = meta.join(' · ');
    node('inspectionMeta').hidden = !meta.length;
    photos.append(inspectionPhoto('builtin', detail.photo_url, path + '/photo'));
    if (cameraViews(detail.camera_views).includes('android')) {
      photos.append(inspectionPhoto('android', detail.android_photo_url, path + '/android-photo'));
    }
    content.hidden = false;
    status.hidden = true;
  } catch {
    if (!request.signal.aborted) status.textContent = '判定詳細を読み込めませんでした。画面を閉じてから開き直してください。';
  }
}
export function renderEvents(batch, end, range, showDetails) {
  lastBatch = [batch, end, range, showDetails];
  document.querySelector('[data-filter=android]').hidden = !showDetails;
  const events = batch.filter(event => Object.hasOwn(eventLabels, event.kind) && matches(event));
  const list = node('eventList');
  node('eventRange').textContent = '直近' + range + ' · ' + events.length + '件';
  node('eventEmpty').hidden = !!events.length;
  list.hidden = !events.length;
  const key = JSON.stringify([showDetails, new Date(end * 1000).toDateString(), events]);
  if (key === renderedEvents) return;
  renderedEvents = key;
  const today = new Date(end * 1000).toDateString();
  const focused = list.contains(document.activeElement) && document.activeElement.dataset.path;
  list.replaceChildren(...events.map(event => {
    const row = document.createElement('li');
    const date = new Date(event.time * 1000);
    const time = document.createElement('time');
    time.dateTime = date.toISOString();
    time.textContent = (date.toDateString() !== today ? date.toLocaleDateString('ja-JP', {month:'numeric', day:'numeric'}) + ' ' : '') + eventClock.format(date);
    const label = document.createElement('strong');
    label.dataset.kind = event.kind;
    label.textContent = eventLabels[event.kind];
    row.append(time);
    if (showDetails && (detailKinds.has(event.kind) || (event.kind === 'recheck_pending' && event.inspection))) {
      const views = viewNames(event.camera_views);
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'event-open';
      button.setAttribute('aria-haspopup', 'dialog');
      button.setAttribute('aria-label', [label.textContent, views, time.textContent + 'の詳細'].filter(Boolean).join(' '));
      const path = '/inspection-events/' + event.time + '/' + event.kind + (event.inspection ? '/' + event.inspection : '');
      button.dataset.path = path;
      button.append(label);
      if (views) {
        const cameras = document.createElement('span');
        cameras.className = 'event-views';
        cameras.textContent = views;
        label.append(' ', cameras);
      }
      button.onclick = () => openInspection(event, path);
      row.append(button);
    } else {
      row.append(label);
    }
    if (Number.isInteger(event.layer)) {
      const layer = document.createElement('span');
      layer.className = 'event-layer';
      layer.textContent = event.layer + (event.total ? '/' + event.total : '') + ' 層';
      row.append(layer);
    }
    return row;
  }));
  if (focused && !dialog.open) {
    const active = [...list.querySelectorAll('button')].find(button => button.dataset.path === focused);
    (active || list).focus({preventScroll:true});
  }
}

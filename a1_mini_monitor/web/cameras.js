// The owner and read-only dashboards share one stream per view, including while zoomed.
const panel = document.getElementById('preview');
const image = panel.querySelector('img');
const status = document.getElementById('cameraStatus');
const dialog = document.getElementById('cameraDialog');
const canvas = document.getElementById('zoomImage');
let zoomed, timer;

function drawZoom() {
  if (!zoomed || zoomed.hidden || document.hidden) {
    dialog.close();
    return;
  }
  if (!zoomed.naturalWidth || !zoomed.naturalHeight) return;
  if (canvas.width !== zoomed.naturalWidth || canvas.height !== zoomed.naturalHeight) {
    canvas.width = zoomed.naturalWidth;
    canvas.height = zoomed.naturalHeight;
  }
  canvas.getContext('2d').drawImage(zoomed, 0, 0);
}
dialog.addEventListener('close', () => {
  clearInterval(timer);
  zoomed = null;
  canvas.width = 0;
});
for (const button of document.querySelectorAll('.camera-zoom')) {
  const source = button.querySelector('img');
  function updateButton() {
    button.disabled = source.hidden || !source.naturalWidth;
    if (source.hidden && source === zoomed) dialog.close();
  }
  source.addEventListener('load', updateButton);
  new MutationObserver(updateButton).observe(source, {attributes:true, attributeFilter:['hidden']});
  updateButton();
  button.onclick = () => {
    zoomed = source;
    document.getElementById('zoomTitle').textContent = source.alt;
    dialog.showModal();
    drawZoom();
    timer = setInterval(drawZoom, 250);
  };
}

export function renderPreview(preview, paused, enabled) {
  const state = preview?.state || 'stopped';
  const ready = state === 'ready' && /^\/camera\/[a-f0-9]{32}$/.test(preview.url);
  panel.dataset.error = state === 'error';
  if (ready) {
    const time = new Date(preview.time).toLocaleTimeString('ja-JP');
    status.textContent = (paused ? '印刷一時停止中 · ' : '') + '最終受信 ' + time;
    if (image.getAttribute('src') === '.' + preview.url) return;
    image.onerror = () => {
      image.hidden = true;
      image.removeAttribute('src');
      status.textContent = '映像に再接続しています…';
    };
    image.hidden = false;
    image.src = '.' + preview.url;
    return;
  }
  image.onerror = null;
  image.hidden = true;
  image.removeAttribute('src');
  const messages = {
    stopped: '監視を停止しています。',
    off: '内蔵カメラはOFFです。AI判定と完了写真を休止しています。',
    connecting: 'カメラに接続しています…',
    offline: 'プリンターの接続を待っています。',
    error: document.body.dataset.camera === 'rtsps'
      ? '映像を取得できません。本体の「LAN Only Liveview」とLAN接続を確認してください。'
      : '映像を取得できません。カメラの接続とLAN設定を確認してください。'
  };
  status.textContent = messages[state] || (enabled ? '映像を待っています。' : '印刷開始を待っています。');
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) renderPreview(null);
});

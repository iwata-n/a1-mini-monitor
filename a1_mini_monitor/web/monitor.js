import { el, poll, action, busy, showPhase, bindStop, setSlackLink } from './shell.js';
import { renderPrinterTelemetry } from './telemetry.js';
import { renderReference } from './reference.js';
import { renderPreview } from './cameras.js';

const verdicts = {ok:'異常の兆候なし',suspect:'異常の疑い',unclear:'判定困難'};
function render(s) {
  const job = s.print_progress || {};
  window.printPreview?.update(s.preview_key);
  renderPrinterTelemetry(job, s.phase, s.print_history, s.history_id, true);
  const active = s.phase !== 'stopped';
  const p = s.preferences;
  const toggle = el('aiDetection'), aiEnabled = p.ai_enabled !== false;
  const camera = el('builtinCamera'), cameraOff = p.builtin_camera_enabled === false;
  camera.hidden = !s.builtin_camera_configurable;
  camera.disabled = busy || s.phase === 'stopping';
  camera.value = cameraOff ? 'off' : p.builtin_camera_enabled === true ? 'on' : 'legacy';
  showPhase(s);
  el('configure').hidden = active;
  toggle.hidden = !active || typeof p.ai_enabled !== 'boolean';
  toggle.disabled = busy || s.phase === 'stopping';
  toggle.setAttribute('aria-checked', String(aiEnabled));
  el('aiDetectionState').textContent = aiEnabled ? 'ON' : 'OFF';
  el('interval').textContent = aiEnabled && !cameraOff ? p.minutes + '分間隔' : '';
  el('nextRow').hidden = !aiEnabled || cameraOff || !s.next_check || !active;
  el('nextLabel').textContent = s.recheck_pending ? '異常の再確認' : '次回';
  if (s.next_check) el('nextCheck').textContent = new Date(s.next_check * 1000).toLocaleTimeString('ja-JP');
  el('stop').hidden = !active; el('stop').disabled = busy || s.phase === 'stopping';
  renderReference(s.reference_version, job, s.auto_reference);
  renderPreview(cameraOff ? {state:'off'} : !active || document.hidden ? null : s.preview,
                job.state === 'PAUSE', p.builtin_camera_enabled);
  el('eventStatus').hidden = !s.event_status; el('eventStatus').textContent = s.event_status || '';
  const r = s.last;
  setSlackLink(el('postedMessage'), r?.slack_permalink);
  el('last').textContent = r ? new Date(r.time).toLocaleTimeString('ja-JP') : '—';
  let text = '監視を開始すると結果を表示します。';
  if (r) {
    const events = {startup_wait:'造形開始の確認中',idle:r.printer_state === 'PAUSE' ? '印刷一時停止中' : '印刷待ち（'+r.printer_state+'）', job_changed:'次の印刷を検知しました。撮り直します。', cancelled:'監視を停止しました。', quality_skip:'鮮明な写真が得られず、判定を見送りました。', inspection:verdicts[r.verdict], printer_error:'プリンター接続エラー',analysis_error:'AI判定エラー',recheck_blocked:'本体の状態を確認中',recheck_ended:'自動再確認を終了'};
    text = (r.recheck && r.event !== 'recheck_ended' ? '再確認 · ' : '') + (events[r.event] || '確認待ち');
  } else if (active) text = aiEnabled ? 'プリンターの状態を確認しています。' : 'AI判定を休止中です。';
  el('result').textContent = s.error || (!active ? '監視停止中です。' : !aiEnabled ? 'AI判定を休止中です。' : cameraOff ? '内蔵カメラがOFFのためAI判定を休止中です。' :
    (r?.resume_confirmed === undefined ? text : r.action_status));
  const alert = Boolean(s.error || r?.error || r?.verdict === 'suspect' || r?.resume_confirmed === false);
  el('result').dataset.tone = alert ? 'alert' : r?.verdict === 'ok' ? 'ok' : 'neutral';
  const detail = el('inspectionDetail');
  const views = r?.camera_views?.includes('android') ? '撮影視点　内蔵・Android' :
    r?.camera_views?.includes('builtin') ? '撮影視点　内蔵' : '';
  el('viewSource').textContent = views;
  el('viewSource').hidden = !views;
  const extra = [r?.reason || r?.error,r?.model_reference,r?.retaken && '再撮影済み',
    r?.resume_confirmed === undefined && r?.action_status,r?.slack_status].filter(Boolean).join('\n');
  el('resultDetail').textContent = extra;
  detail.hidden = !extra && !s.event_status;
  const key = (r?.time || '') + String(alert);
  if (detail.dataset.key !== key) { detail.open = alert; detail.dataset.key = key; }
}
bindStop(render);
el('aiDetection').onclick = () => action('/ai-detection', {
  ai_enabled: el('aiDetection').getAttribute('aria-checked') !== 'true'
}, render, () => { el('aiDetection').hidden = true; });
el('builtinCamera').onchange = () => {
  const enabled = el('builtinCamera').value === 'on';
  if (!enabled) renderPreview({state:'off'});
  action('/builtin-camera', {builtin_camera_enabled:enabled}, render, () => {
    el('builtinCamera').hidden = true;
    renderPreview(null);
  });
};
window.addEventListener('pagehide', () => renderPreview(null));
poll(render, () => {
  el('aiDetection').hidden = true;
  el('builtinCamera').hidden = true;
  renderPreview(null);
  el('cameraStatus').textContent = '監視サービスに再接続しています…';
  window.printPreview?.update(null);
  renderPrinterTelemetry({}, 'offline');
}, () => document.hidden ? '/status' : '/status?camera=1');

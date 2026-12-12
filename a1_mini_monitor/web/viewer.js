import { renderPrinterTelemetry } from './telemetry.js';
import { renderPreview } from './cameras.js';

const el = id => document.getElementById(id);
const phases = {checking:'確認中',waiting:'監視中',stopping:'停止処理中',stopped:'停止中'};
const events = {startup_wait:'造形開始の確認中',idle:'印刷待ち',quality_skip:'鮮明な写真を待っています',analysis_error:'AI判定エラー',printer_error:'プリンター接続エラー',job_changed:'次の印刷を検出',cancelled:'監視停止',recheck_blocked:'本体の状態を確認中',recheck_ended:'自動再確認を終了'};
const verdicts = {ok:'異常の兆候なし',suspect:'異常の疑い',unclear:'判定困難'};
const clock = date => new Date(date).toLocaleTimeString('ja-JP');
window.addEventListener('pagehide', () => renderPreview(null));
async function refresh(){
  try {
    const response = await fetch(document.hidden ? '/status' : '/status?camera=1',{cache:'no-store', signal:AbortSignal.timeout(10000)});
    if (!response.ok) throw Error();
    const s = await response.json(), p=s.preview, r=s.last || {};
    const job = s.print_progress || {};
    const model = s.printer_model || 'Bambu Lab';
    el('printerName').textContent = model;
    document.title = model + ' 造形監視';
    document.body.dataset.camera = s.camera_protocol || '';
    el('camera').alt = model + ' のライブ映像';
    renderPrinterTelemetry(job, s.phase, s.print_history, s.history_id);
    el('phase').textContent=phases[s.phase] || s.phase;
    const off = s.builtin_camera_enabled === false;
    el('builtinCameraMode').textContent = off ? 'OFF' : s.builtin_camera_enabled === true ? 'ON' : '印刷中のみ';
    renderPreview(off ? {state:'off'} : s.phase === 'stopped' || document.hidden ? null : p,
                  job.state === 'PAUSE', s.builtin_camera_enabled);
    el('phase').dataset.active = s.phase !== 'stopped';
    const result=r.event==='idle' && r.printer_state==='PAUSE' ? '印刷一時停止中' : verdicts[r.verdict] || events[r.event] || '確認待ち';
    const resume = r.resume_confirmed ? '自動再開指示を受理' : '自動再開を確認できません';
    const latest = r.resume_confirmed === undefined
      ? (r.recheck && r.event !== 'recheck_ended' ? '再確認 · ' : '') + result : resume;
    el('verdict').textContent = s.phase === 'stopped' ? '監視停止中です。' :
      off || s.ai_enabled === false ? 'AI判定を休止中です。' : latest;
    const alert = r.verdict === 'suspect' || ['analysis_error','printer_error'].includes(r.event) || r.resume_confirmed === false;
    el('verdict').dataset.tone = alert ? 'alert' : r.verdict === 'ok' ? 'ok' : 'neutral';
    const aiStatus = s.ai_enabled === false ? 'AI異常検知 OFF' : off ? 'AI判定休止中' : '監視間隔 '+s.minutes+'分';
    el('timing').textContent=[r.time && '最終確認 '+clock(r.time),s.next_check && (s.recheck_pending ? '異常の再確認 ' : '次回確認 ')+clock(s.next_check * 1000),aiStatus].filter(Boolean).join(' · ');
  } catch {
    renderPreview(null);el('phase').dataset.active=false;el('builtinCameraMode').textContent='';el('cameraStatus').textContent='監視サービスに再接続しています…';
    el('phase').textContent='監視サービスに再接続中';renderPrinterTelemetry({},'offline');
  }
  finally {setTimeout(refresh,2000);}
}
refresh();

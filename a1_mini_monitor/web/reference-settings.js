import { el } from './shell.js';

function showReference(info) {
  el('referenceInfo').textContent = info ? [info.job, 'プレート' + info.plate,
    info.layers ? info.layers + '層の造形経路' : '完成予定の配置',
    info.objects ? info.objects + '個' : ''].filter(Boolean).join(' · ') : '参照3MFは未登録です。';
  el('referenceClear').hidden = !info;
}
async function referenceRequest(path, options) {
  const response = await fetch('.' + path, options);
  const data = await response.json();
  if (!response.ok) throw Error(data.error || '参照3MFを更新できませんでした。');
  showReference(data.reference);
}
let defaultJob = '';
el('referenceFile').onchange = () => {
  const file = el('referenceFile').files[0];
  if (file) {
    const name = file.name.replace(/(?:\.gcode)?\.3mf$/i, '');
    if (!el('referenceJob').value || el('referenceJob').value === defaultJob) el('referenceJob').value = name;
    defaultJob = name;
  }
};
async function updateReference(clear) {
  const message = el('referenceMessage');
  el('referenceSave').disabled = el('referenceClear').disabled = true;
  try {
    if (clear) {
      await referenceRequest('/reference/clear', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
      message.textContent = '参照を解除しました。';
    } else {
      const file = el('referenceFile').files[0];
      if (file.size > 96 * 1024 * 1024) throw Error('3MFは96 MiBまでです。');
      message.textContent = 'プレートを解析中…';
      await referenceRequest('/reference', {method:'POST', headers:{'Content-Type':'application/octet-stream',
        'X-Reference-Plate':el('referencePlate').value, 'X-Reference-Job':encodeURIComponent(el('referenceJob').value.trim())}, body:file});
      message.textContent = '登録しました。該当するジョブの次の判定から使用します。';
    }
  } catch (err) { message.textContent = err.message; }
  finally { el('referenceSave').disabled = el('referenceClear').disabled = false; }
}
el('referenceForm').onsubmit = e => { e.preventDefault(); updateReference(false); };
el('referenceClear').onclick = () => updateReference(true);
referenceRequest('/reference').catch(() => { el('referenceInfo').textContent = '登録状況を確認できません。'; });

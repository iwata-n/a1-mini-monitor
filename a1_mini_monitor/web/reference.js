import { el } from './shell.js';

let referenceKey;
export async function renderReference(version, job, automatic) {
  const key = JSON.stringify([version, automatic, job.subtask_name, job.gcode_file, job.state, job.layer, job.total]);
  if (key === referenceKey) return;
  referenceKey = key;
  const panel = el('modelPanel'), img = el('modelDiagram'), legend = el('modelLegend');
  panel.hidden = !version && !automatic;
  img.hidden = legend.hidden = true;
  img.removeAttribute('src');
  const automaticLabel = {fetching:'G-codeを取得中', ready:'積層の開始待ち', unavailable:'自動取得できません'}[automatic?.state];
  const automaticNote = automatic?.reason || (automatic?.state === 'fetching' ? 'プリンターの印刷キャッシュと全層数を照合しています。' : '');
  if (!version) {
    if (!automatic) { panel.open = false; delete panel.dataset.match; }
    el('modelState').textContent = automaticLabel || '';
    el('modelCaption').textContent = automaticNote;
    return;
  }
  el('modelCaption').textContent = '参照図を確認中…';
  try {
    const response = await fetch('./reference/current');
    if (!response.ok) throw Error();
    const view = await response.json();
    if (key !== referenceKey) return;
    if (!view) {
      panel.hidden = !automatic;
      el('modelState').textContent = automaticLabel || '';
      el('modelCaption').textContent = automaticNote;
      delete panel.dataset.match;
      return;
    }
    const info = view.info;
    const match = version + ':' + String(view.matched);
    if (panel.dataset.match !== match) { panel.open = Boolean(view.matched); panel.dataset.match = match; }
    const source = info.source === 'printer' ? 'プリンターから取得したG-code' : '登録3MF';
    el('modelState').textContent = view.matched ? source : automaticLabel || '対応ジョブ待ち';
    const details = [info.job];
    if (info.plate != null) details.push('プレート' + info.plate);
    if (view.matched) {
      details.push('第' + view.layer + (info.layers ? ' / ' + info.layers : '') + '層');
      if (view.z != null) details.push('予定高さ ' + view.z + ' mm');
      if (!info.layers && info.view) details.push(info.view);
      if (view.image_url) { img.src = view.image_url; img.hidden = false; legend.hidden = !info.layers; }
    } else {
      details.push('登録3MFは対応するジョブと層の確認待ち');
      if (automaticNote) details.push(automaticNote);
    }
    el('modelCaption').textContent = details.join(' · ');
  } catch {
    if (key === referenceKey) { el('modelState').textContent = '再接続中'; el('modelCaption').textContent = '参照図に再接続しています…'; referenceKey = null; }
  }
}

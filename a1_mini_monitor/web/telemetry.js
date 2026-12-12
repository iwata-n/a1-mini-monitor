import { renderEvents } from './events.js';

export const renderPrinterTelemetry = (() => {
  const node = id => document.getElementById(id);
  document.querySelector('.job-card').append(node('jobSummary').content.cloneNode(true));
  const clock = new Intl.DateTimeFormat('ja-JP', {hour:'2-digit', minute:'2-digit', hourCycle:'h23'});
  const states = {PREPARE:'印刷準備中', RUNNING:'印刷中', PAUSE:'一時停止中', FINISH:'印刷完了', IDLE:'待機中', FAILED:'印刷失敗'};
  const eventMarkers = {pause:{colour:'#a66522', dash:[5,3]}, resume:{colour:'#087766', dash:[2,3]},
    anomaly:{colour:'#a3352a', dash:[]}, recheck:{colour:'#6553a0', dash:[4,3]}};
  const markerKind = kind => kind.startsWith('recheck_') ? 'recheck' : kind;
  const charts = [
    {panel:node('instrumentHeat'), canvas:node('tempTrace'), empty:node('traceEmpty'), unit:'°C', tick:'°',
     lines:[{key:'nozzle', label:'ノズル', colour:'#b44f16'}, {key:'bed', label:'ベッド', colour:'#00786e', dash:[5,3]}]},
    {panel:node('instrumentFan'), canvas:node('fanTrace'), empty:node('fanTraceEmpty'), unit:'%', tick:'%', maximum:100, stepped:true,
     lines:[{key:'fan_percent', label:'造形冷却ファン出力', colour:'#5d52a4'}]}
  ];
  let instruments = null, printEvents = [], seconds = 3600;
  let openHistoryLink = location.hash === '#eventHistory';
  let archive, archiveId, nextArchiveRead = 0, lastRender;
  const day = 86400;
  const rangeLabel = () => seconds === day ? '24時間' : seconds / 60 + '分';
  async function loadArchive() {
    if (seconds !== day || !lastRender || lastRender[1] === 'offline' || Date.now() < nextArchiveRead) return;
    nextArchiveRead = Date.now() + 30000;
    if (!archive) node('historyLoad').textContent = '24時間の記録を読み込んでいます…';
    node('historyLoad').hidden = Boolean(archive);
    const requestedId = archiveId;
    try {
      const response = await fetch('./history', {cache:'no-store'});
      if (!response.ok) throw Error();
      const data = await response.json();
      if (requestedId !== archiveId || data.id !== requestedId) return;
      archive = data;
      node('historyLoad').hidden = true;
      render(...lastRender);
    } catch {
      if (requestedId === archiveId) node('historyLoad').textContent = '24時間の記録を取得できません。再接続しています。';
    }
  }
  function readings(key) {
    const recent = instruments?.history?.[key] || [];
    if (seconds !== day || !archive) return recent;
    return [...archive.readings[key], ...recent.filter(point => point[0] > archive.end)];
  }
  function historyEnd() {
    const latest = Math.max(seconds === day ? archive?.end ?? 0 : 0,
      instruments?.history_end ?? instruments?.updated_at ?? Date.now() / 1000, printEvents[0]?.time ?? 0);
    return latest;
  }
  function inRange(time, end) {
    return time >= end - seconds && time <= end;
  }
  function drawChart(chart) {
    if (chart.panel.hidden) return;
    const canvas = chart.canvas;
    const end = historyEnd();
    const series = chart.lines.map(line => readings(line.key).filter(p => inRange(p[0], end)));
    const hasMeasurements = series.some(points => points.some(p => Number.isFinite(p[1])));
    chart.empty.hidden = hasMeasurements;
    canvas.hidden = !hasMeasurements;
    if (!hasMeasurements || !canvas.clientWidth) return;
    const width = canvas.clientWidth, height = canvas.clientHeight;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale); canvas.height = Math.round(height * scale);
    const ctx = canvas.getContext('2d');
    ctx.scale(scale, scale);
    const left = 41, right = width - 5, top = 11, bottom = height - 26;
    const maximum = chart.maximum ?? Math.max(50, Math.ceil(Math.max(...series.flat().map(p => p[1] ?? 0)) / 50) * 50);
    const x = time => left + (time - end + seconds) / seconds * (right - left);
    const y = value => bottom - value / maximum * (bottom - top);
    ctx.font = '12px system-ui, sans-serif'; ctx.fillStyle = '#53675d'; ctx.textBaseline = 'middle';
    ctx.textAlign = 'right';
    for (const tick of [0, maximum / 2, maximum]) {
      ctx.fillText(tick + chart.tick, left - 7, y(tick)); ctx.strokeStyle = '#d8e2db';
      ctx.beginPath(); ctx.moveTo(left,y(tick)); ctx.lineTo(right,y(tick)); ctx.stroke();
    }
    for (const [offset,align] of [[seconds,'left'],[seconds/2,'center'],[0,'right']]) {
      ctx.textAlign = align; ctx.fillText(clock.format((end - offset) * 1000), x(end - offset), height - 10);
    }
    for (const event of printEvents) {
      const marker = eventMarkers[markerKind(event.kind)];
      if (!marker || !inRange(event.time, end)) continue;
      const position = x(event.time);
      ctx.strokeStyle = marker.colour; ctx.lineWidth = 1.25; ctx.setLineDash(marker.dash);
      ctx.beginPath(); ctx.moveTo(position, top); ctx.lineTo(position, bottom); ctx.stroke();
    }
    const descriptions = [];
    for (const [index, points] of series.entries()) {
      const line = chart.lines[index];
      ctx.strokeStyle = ctx.fillStyle = line.colour; ctx.lineWidth = 2.25; ctx.setLineDash(line.dash || []);
      let previous = null;
      const values = [];
      for (const [time,value] of points) {
        if (!Number.isFinite(value)) { previous = null; continue; }
        if (previous && time - previous[0] <= 60) {
          ctx.beginPath(); ctx.moveTo(x(previous[0]), y(previous[1]));
          if (chart.stepped) ctx.lineTo(x(time), y(previous[1]));
          ctx.lineTo(x(time),y(value)); ctx.stroke();
        } else {
          ctx.beginPath(); ctx.arc(x(time),y(value),2.3,0,Math.PI * 2); ctx.fill();
        }
        previous = [time,value]; values.push(value);
      }
      if (values.length) descriptions.push(line.label + ' ' + Math.min(...values) + '〜' + Math.max(...values) + ' ' + chart.unit);
    }
    canvas.setAttribute('aria-label', '過去' + rangeLabel() + '。' + descriptions.join('、'));
  }
  function drawCharts() {
    charts.forEach(drawChart);
    const key = node('eventKey');
    const hasChart = charts.some(chart => !chart.panel.hidden && !chart.canvas.hidden);
    const end = historyEnd();
    const visibleEvents = new Set(printEvents.filter(event => inRange(event.time, end)).map(event => markerKind(event.kind)));
    for (const label of key.children) label.hidden = !hasChart || !visibleEvents.has(label.dataset.kind);
    key.hidden = [...key.children].every(label => label.hidden);
  }
  const observer = new ResizeObserver(drawCharts);
  for (const chart of charts) observer.observe(chart.canvas);
  const periods = document.querySelectorAll('.trace-range button');
  const rangeKey = 'a1-monitor.history.seconds';
  function setPeriod(button) {
    seconds = Number(button.dataset.seconds);
    for (const choice of periods) choice.setAttribute('aria-pressed', String(choice === button));
    if (lastRender) render(...lastRender);
  }
  try {
    const saved = openHistoryLink ? String(day) : localStorage.getItem(rangeKey);
    const button = [...periods].find(choice => choice.dataset.seconds === saved);
    if (button) setPeriod(button);
  } catch { /* Storage can be unavailable in a private browser. */ }
  for (const button of periods) button.onclick = () => {
    setPeriod(button);
    try { localStorage.setItem(rangeKey, button.dataset.seconds); } catch { /* The selection still applies in this tab. */ }
  };
  window.addEventListener('hashchange', () => {
    if (location.hash === '#eventHistory') {
      setPeriod(document.querySelector('[data-seconds="86400"]'));
      node('eventHistory').focus({preventScroll:true});
      node('eventHistory').scrollIntoView();
    }
  });
  function makeSlot(_, index) {
    const item = document.createElement('li');
    item.className = 'instrument-slot';
    const label = document.createElement('span');
    label.className = 'slot-head';
    const swatch = document.createElement('i');
    swatch.className = 'slot-swatch';
    swatch.setAttribute('aria-hidden', 'true');
    label.append(swatch, 'スロット' + (index + 1));
    const detail = document.createElement('span');
    detail.className = 'slot-detail';
    item.append(label, document.createElement('strong'), detail);
    node('feederSlots').append(item);
    return item;
  }
  let slots = [];
  function renderFeeder(feeder) {
    node('instrumentFeeder').hidden = !feeder;
    if (!feeder) return;
    const length = feeder.slots.length === 7 ? 7 : 4;
    if (length !== slots.length) {
      node('feederSlots').replaceChildren();
      slots = Array.from({length}, makeSlot);
    }
    node('feederName').textContent = length === 7 ? 'AMS 3P' : 'AMS';
    const active = feeder.active, external = feeder.external || {};
    let source = '使用先未取得';
    if (Number.isInteger(active) && active >= 0 && active < length) source = 'スロット' + (active + 1) + ' 使用中';
    else if (active === 254) source = ['外部スプール使用中', external.material, external.colour].filter(Boolean).join(' · ');
    else if (feeder.connected === false) source = '未接続';
    else if (active === 255) source = '未装填';
    node('feederSource').textContent = source;
    node('feederSlots').hidden = feeder.connected === false;
    slots.forEach((item,index) => {
      const slot = feeder.slots[index] || {}, selected = active === index, empty = slot.present === false;
      item.dataset.active = selected;
      item.querySelector('strong').textContent = empty ? '空き' : slot.material || (slot.present ? '材料未登録' : '未取得');
      item.querySelector('.slot-detail').textContent = [selected && '使用中', !empty && slot.colour].filter(Boolean).join(' · ');
      const swatch = item.querySelector('i');
      swatch.style.background = !empty && /^#[0-9a-f]{6}$/i.test(slot.rgb) ? slot.rgb : '';
    });
  }
  function render(job, phase, events = [], id, owner = false) {
    lastRender = [job, phase, events, id, owner];
    if (id !== archiveId) {
      archive = undefined;
      archiveId = id;
      nextArchiveRead = 0;
    }
    if (seconds !== day || phase === 'offline') node('historyLoad').hidden = true;
    else loadArchive();
    const data = job.telemetry;
    const stale = data && !data.historical && Number.isFinite(data.updated_at) &&
      Date.now() / 1000 - data.updated_at > 60;
    node('staleTelemetry').hidden = !stale;
    const mode = node('instrumentMode');
    mode.hidden = !job.state;
    mode.textContent = (stale ? '最終受信時 · ' : '') + (states[job.state] || job.state || '');
    mode.dataset.state = stale ? 'stale' : job.state || '';
    const name = node('instrumentJobName');
    name.hidden = !job.subtask_name; name.textContent = job.subtask_name || '';
    node('layerCount').textContent = (job.layer ?? '—') + ' / ' + (job.total ?? '—') + ' 層';
    const eta = !stale && job.eta ? new Date(job.eta) : null;
    const sameDay = eta && eta.toDateString() === new Date().toDateString();
    node('finishEstimate').textContent = eta ? (sameDay ? '' : eta.toLocaleDateString('ja-JP',{month:'numeric',day:'numeric'}) + ' ') + clock.format(eta) + ' 頃' : '—';
    node('finishRemaining').textContent = eta ? (job.remaining_minutes === 0 ? '残り1分未満' : '残り約' + job.remaining_minutes + '分') : '';
    const percent = job.percent;
    const wait = node('instrumentWait');
    wait.textContent = phase === 'stopped' ? '監視を開始すると、本体の状態を表示します。' :
      phase === 'offline' ? '監視サービスに再接続しています。' : '本体のデータを待っています。';
    node('instrumentJob').hidden = !Number.isFinite(percent);
    if (Number.isFinite(percent)) {
      node('instrumentProgress').value = percent; node('instrumentProgressLabel').textContent = percent + '%';
    }
    instruments = data;
    printEvents = events || [];
    const currentHeat = data && ['nozzle','nozzle_target','bed','bed_target'].some(key => key in data);
    const currentFan = data && 'fan_percent' in data;
    const hasHeat = currentHeat || readings('nozzle').length || readings('bed').length;
    const hasFan = currentFan || readings('fan_percent').length;
    const hasHistory = Boolean(data || printEvents.length || (phase && phase !== 'offline'));
    node('instrumentBody').hidden = !hasHistory;
    node('instrumentBody').dataset.eventsOnly = !hasHeat && !hasFan;
    node('instrumentTrends').hidden = !hasHistory;
    wait.hidden = Boolean(data || printEvents.length || job.state);
    node('instrumentHeat').hidden = !hasHeat;
    node('instrumentFan').hidden = !hasFan;
    node('currentTemperatures').classList.toggle('history-legend', !currentHeat);
    node('fanReading').hidden = !currentFan;
    node('traceTitle').textContent = hasHeat && hasFan ? '温度・冷却ファンの推移' : hasHeat ? '温度推移' : hasFan ? '冷却ファンの推移' : '表示期間';
    node('fanReading').textContent = Number.isFinite(data?.fan_percent) ? data.fan_percent + '%' : '—';
    if (currentHeat) {
      for (const key of ['nozzle','bed']) {
        const actual = data[key], target = data[key + '_target'];
        node(key + 'Reading').textContent = Number.isFinite(actual) ? actual + ' °C' : '—';
        node(key + 'Target').textContent = '目標 ' + (Number.isFinite(target) ? target + ' °C' : '—');
      }
    }
    drawCharts();
    node('eventHistory').hidden = !hasHistory;
    const end = historyEnd();
    renderEvents(printEvents.filter(event => inRange(event.time, end)), end, rangeLabel(), owner);
    if (openHistoryLink && hasHistory) {
      openHistoryLink = false;
      requestAnimationFrame(() => node('eventHistory').scrollIntoView());
    }
    renderFeeder(data?.feeder);
    const stats = [['chamberReading','chamber',' °C'],['speedReading','speed_percent','%'],['signalReading','wifi_dbm',' dBm']];
    node('instrumentStats').hidden = !stats.some(([,key]) => data && key in data);
    node('instrumentSide').hidden = !hasHistory;
    for (const [id,key,unit] of stats) {
      const reading = node(id);
      reading.parentElement.hidden = !data || !(key in data);
      reading.textContent = Number.isFinite(data?.[key]) ? data[key] + unit : '—';
    }
    node('instrumentUpdated').hidden = !data;
    if (data) node('instrumentUpdated').textContent = (data.historical ? '保存履歴 · 最終受信 ' : '最終受信 ') +
      new Date(data.updated_at * 1000).toLocaleTimeString('ja-JP');
  }
  return render;
})();

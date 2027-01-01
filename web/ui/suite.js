// Multi-scenario dbt evaluation suite & model scaling explorer (offline recorded matrix).
const suiteRuns = (typeof scaling !== 'undefined' && scaling && Array.isArray(scaling.runs) && scaling.runs.length)
  ? scaling.runs
  : suites;

let suiteIndex = 0, suiteStrategy = suiteRuns.length - 1, suiteMode = 0, suiteTab = 0, paretoAxis = 'decode', rlvrSplit = 'eval_v2';

const suiteLabels = {review:'Verified', no_change:'No change', blocked:'Blocked', failed:'Failed'};
const suiteModelFiles = {
  checkout_fanout: 'channel_revenue.sql',
  late_arrivals: 'daily_settlements.sql',
  incremental_backfill: 'daily_gmv.sql',
  refund_leakage: 'net_revenue.sql',
  scd2_current_flag: 'tier_revenue.sql',
  soft_deletes: 'active_revenue.sql',
  ratio_of_sums: 'channel_margin.sql',
  latest_snapshot: 'current_order_totals.sql',
  healthy_checkout: 'channel_revenue.sql',
  broken_source: 'channel_revenue.sql',
};
const suiteRefRates = {
  'qwen-0.5b': [0.05, 0.10],
  'qwen-1.5b': [0.10, 0.20],
  'qwen-3b': [0.18, 0.36],
};

function suiteMatch(item){
  return Boolean(item) && item.status === item.expected_status;
}

function suiteRunStrategy(run, idx){
  return (run && run.scorecard && run.scorecard.strategy) || (idx === 0 ? 'baseline' : 'diagnosed');
}

function suiteRunModelKey(run){
  return (run && run.scorecard && run.scorecard.model_key) || 'qwen-1.5b';
}

function suiteRunModelLabel(run){
  return (run && run.scorecard && run.scorecard.model_label) || 'Qwen2.5-Coder 1.5B';
}

function suiteRunShortModel(run){
  const label = suiteRunModelLabel(run);
  const m = label.match(/(\d+(?:\.\d+)?[BM])/i) || suiteRunModelKey(run).match(/(\d+(?:\.\d+)?[BM])/i);
  return m ? m[1].toUpperCase() : suiteRunModelKey(run);
}

function suiteBaselineIdx(){
  const idx = suiteRuns.findIndex((r, i) => suiteRunStrategy(r, i) === 'baseline');
  return idx >= 0 ? idx : 0;
}

function suiteFlagshipIdx(){
  for(let i = suiteRuns.length - 1; i >= 0; i--){
    if(suiteRunStrategy(suiteRuns[i], i) === 'diagnosed') return i;
  }
  return suiteRuns.length - 1;
}

function suiteRunToken(idx){
  if(idx === suiteBaselineIdx()) return 'baseline';
  if(idx === suiteFlagshipIdx()) return 'diagnosed';
  return String(idx);
}

function resolveSuiteRun(token){
  if(token == null || token === '') return suiteFlagshipIdx();
  if(/^\d+$/.test(token)){
    const n = +token;
    return n >= 0 && n < suiteRuns.length ? n : suiteFlagshipIdx();
  }
  const low = String(token).toLowerCase();
  if(low === 'baseline') return suiteBaselineIdx();
  if(low === 'diagnosed') return suiteFlagshipIdx();
  const bySlug = suiteRuns.findIndex((r, i) =>
    (suiteRunModelKey(r) + '-' + suiteRunStrategy(r, i)).toLowerCase() === low ||
    suiteRunModelKey(r).toLowerCase() === low
  );
  return bySlug >= 0 ? bySlug : suiteFlagshipIdx();
}

function suiteRunHoldoutCatches(run){
  const sc = (run && run.scorecard) || {};
  if(sc.holdout_caught != null) return sc.holdout_caught;
  return (run.scenarios || []).filter(r => r.category === 'repair' && (
    (r.telemetry && r.telemetry.holdout_caught) ||
    (r.status === 'failed' && r.holdout && Object.values(r.holdout.tests || {}).some(n => n > 0))
  )).length;
}

function suiteRunUsdPerRepair(run){
  const sc = (run && run.scorecard) || {};
  if(sc.usd_per_verified_repair != null) return sc.usd_per_verified_repair;
  if(!sc.repairs_verified) return null;
  let totalUsd = sc.ref_api_usd;
  if(totalUsd == null){
    const [inR, outR] = suiteRefRates[suiteRunModelKey(run)] || [0.10, 0.20];
    totalUsd = ((sc.total_prompt_tokens || 0) * inR + (sc.total_completion_tokens || 0) * outR) / 1e6;
  }
  return totalUsd / sc.repairs_verified;
}

function formatRefUsd(v){
  if(v == null || !Number.isFinite(v)) return '—';
  return '$' + (v < 0.00005 ? v.toFixed(5) : v.toFixed(4));
}

function suiteScenarioItem(run, scenarioId, fallbackIdx){
  const list = run.scenarios || [];
  return list.find(s => s.scenario === scenarioId) || list[fallbackIdx] || list[0];
}

function chooseSuite(i, s = suiteStrategy){
  const runIdx = (s >= 0 && s < suiteRuns.length) ? s : suiteFlagshipIdx();
  const curList = suiteRuns[suiteStrategy].scenarios;
  const targetList = suiteRuns[runIdx].scenarios;
  const scenarioId = (curList[i] && curList[i].scenario) || (targetList[i] && targetList[i].scenario) || targetList[0].scenario;
  const hash = '#suite/' + scenarioId + '/' + suiteRunToken(runIdx);
  if(location.hash === hash) route();
  else location.hash = hash;
}

let suiteSection = 'scenario';

function openSuite(id, strat, section){
  suiteSection = ['scaling', 'training'].includes(section) ? section : 'scenario';
  suiteStrategy = resolveSuiteRun(strat);
  const list = suiteRuns[suiteStrategy].scenarios;
  suiteIndex = id ? list.findIndex(item => item.scenario === id) : -1;
  if(suiteIndex < 0){
    const def = list.findIndex(item => item.scenario === 'late_arrivals');
    suiteIndex = def >= 0 ? def : Math.min(1, list.length - 1);
  }
  suiteMode = 0;
  suiteTab = 0;
  renderSuiteSidebar();
  renderSuiteDetail();
}

function renderSuiteSidebar(){
  const activeRun = suiteRuns[suiteStrategy];
  const list = activeRun.scenarios;
  const baseIdx = suiteBaselineIdx();
  const diagIdx = suiteRunStrategy(activeRun, suiteStrategy) === 'diagnosed' ? suiteStrategy : suiteFlagshipIdx();
  const comparePair = baseIdx === diagIdx ? [baseIdx] : [baseIdx, diagIdx];
  const baseTitle = 'Baseline · ' + suiteRunShortModel(suiteRuns[baseIdx]);
  const diagTitle = 'Diagnosed · ' + suiteRunShortModel(suiteRuns[diagIdx]);

  $('rail').innerHTML =
    '<div class="heading"><h2>dbt Eval Suite</h2><button id="hideRail" aria-label="Close list">' + icon('x') + '</button></div>' +
    '<div class="caseGrid labels"><span>Scenario</span><span title="' + esc(baseTitle) + '">A</span><span title="' + esc(diagTitle) + '">B</span></div>' +
    '<div id="suiteList"></div><div class="summary"><div id="suiteScores"></div></div>';
  $('hideRail').onclick = () => $('rail').classList.remove('open');

  list.forEach((item, i) => {
    const b = document.createElement('button');
    b.className = 'case caseGrid' + (suiteIndex === i ? ' selected' : '');
    b.title = item.title;
    b.setAttribute('aria-pressed', String(suiteIndex === i));
    const marksHtml = comparePair.map(rIdx => {
      const target = suiteScenarioItem(suiteRuns[rIdx], item.scenario, i);
      return mark(suiteMatch(target));
    }).join('');
    b.innerHTML = '<span class="id">' + pad(i) + '</span><span class="name">' + esc(item.title) + '</span>' + marksHtml;
    b.onclick = () => chooseSuite(i);
    b.querySelectorAll('.mark').forEach((el, col) => {
      const rIdx = comparePair[col];
      const run = suiteRuns[rIdx];
      const target = suiteScenarioItem(run, item.scenario, i);
      const stratLabel = suiteRunStrategy(run, rIdx) === 'baseline' ? 'Baseline' : 'Diagnosed';
      el.title = suiteRunShortModel(run) + ' ' + stratLabel + ': ' + (suiteLabels[target.status] || target.status);
      if(rIdx === suiteStrategy) el.classList.add('picked');
      el.onclick = ev => { ev.stopPropagation(); chooseSuite(i, rIdx); };
    });
    $('suiteList').append(b);
  });

  suiteRuns.forEach((st, s) => {
    const sc = st.scorecard;
    const passedTotal = sc.repairs_verified + sc.controls_safe;
    const isBase = suiteRunStrategy(st, s) === 'baseline';
    const label = suiteRuns.length <= 2
      ? (isBase ? 'A · Baseline' : 'B · Diagnosed')
      : suiteRunShortModel(st) + ' · ' + (isBase ? 'Baseline' : 'Diagnosed');
    $('suiteScores').insertAdjacentHTML('beforeend',
      '<button class="score" data-sscore="' + s + '">' +
      esc(label) +
      '<small>' + sc.repairs_verified + '/' + sc.repairs_total + ' · ' + sc.false_edits + ' false</small></button>' +
      '<div class="meter suiteMeter ' + (s === suiteStrategy ? 'active' : '') +
      '" style="grid-template-columns:repeat(' + st.scenarios.length + ',1fr)">' +
      st.scenarios.map((_, i) => '<span class="' + (i < passedTotal ? 'filled' : '') + '"></span>').join('') + '</div>');
  });
  document.querySelectorAll('[data-sscore]').forEach(b => b.onclick = () => chooseSuite(suiteIndex, +b.dataset.sscore));
}

function renderScalingChart(){
  const rowH = 38;
  const topPad = 30;
  const botPad = 24;
  const svgH = topPad + suiteRuns.length * rowH + botPad;
  const maxDecodeS = Math.max(10, ...suiteRuns.map(r => (r.scorecard.total_decoding_ms || 0) / 1000));
  const niceMaxS = Math.ceil(maxDecodeS / 10) * 10;

  const barX = 148, barW = 248;
  const latX = 486, latW = 162;

  const rowsSvg = suiteRuns.map((run, idx) => {
    const sc = run.scorecard;
    const isBase = suiteRunStrategy(run, idx) === 'baseline';
    const active = idx === suiteStrategy;
    const y = topPad + idx * rowH;
    const midY = y + rowH / 2;
    const rate = sc.repairs_total ? (sc.repairs_verified / sc.repairs_total) : 0;
    const pct = Math.round(rate * 100);
    const fillW = Math.max(rate > 0 ? 4 : 0, Math.round(rate * barW));
    const decS = (sc.total_decoding_ms || 0) / 1000;
    const dotX = latX + Math.round((decS / niceMaxS) * latW);
    const barColor = isBase ? (active ? '#8e95a5' : '#656b7a') : (active ? '#ff8552' : '#c96b44');
    const shortLbl = suiteRunShortModel(run) + ' · ' + (isBase ? 'Baseline' : 'Diagnosed');

    return '<g class="chartRow' + (active ? ' active' : '') + '" data-srun="' + idx + '" tabindex="0" role="button" aria-label="Select ' + esc(shortLbl) + '">' +
      '<rect class="rowBg" x="0" y="' + (y + 2) + '" width="720" height="' + (rowH - 4) + '" rx="4" fill="' + (active ? '#232429' : 'transparent') + '"/>' +
      (active ? '<rect x="0" y="' + (y + 5) + '" width="2.5" height="' + (rowH - 10) + '" rx="1" fill="#ff8552"/>' : '') +
      '<text x="10" y="' + (midY + 4) + '" fill="' + (active ? '#f1f1f2' : '#c4c6cf') + '" font-size="11.5" font-weight="' + (active ? '560' : '450') + '">' + esc(shortLbl) + '</text>' +
      '<rect x="' + barX + '" y="' + (midY - 6) + '" width="' + barW + '" height="12" rx="3" fill="#1b1c20"/>' +
      (fillW > 0 ? '<rect x="' + barX + '" y="' + (midY - 6) + '" width="' + fillW + '" height="12" rx="3" fill="' + barColor + '"/>' : '') +
      '<text x="' + (barX + barW + 10) + '" y="' + (midY + 4) + '" fill="' + (active ? '#f1f1f2' : '#a3a5af') + '" font-size="11" font-family="GeistMono,monospace">' + pct + '% (' + sc.repairs_verified + '/' + sc.repairs_total + ')</text>' +
      '<line x1="' + latX + '" y1="' + midY + '" x2="' + dotX + '" y2="' + midY + '" stroke="' + (active ? '#6fa8cd' : '#3a4a59') + '" stroke-width="2" stroke-linecap="round"/>' +
      '<circle cx="' + dotX + '" cy="' + midY + '" r="' + (active ? '4.8' : '4') + '" fill="#83c1e7"' + (active ? ' stroke="#f1f1f2" stroke-width="1.4"' : '') + '/>' +
      '<text x="712" y="' + (midY + 4) + '" text-anchor="end" fill="' + (active ? '#f1f1f2' : '#a3a5af') + '" font-size="11" font-family="GeistMono,monospace">' + decS.toFixed(1) + 's</text>' +
    '</g>';
  }).join('');

  const gridTop = topPad;
  const gridBot = topPad + suiteRuns.length * rowH;
  const axisY = gridBot + 15;

  return '<div class="scalingChartWrap">' +
    '<svg class="scalingChart" viewBox="0 0 720 ' + svgH + '" role="img" aria-label="Verified repair rate versus decoding latency across runs">' +
      '<g font-size="10.5" fill="#898b95">' +
        '<rect x="' + barX + '" y="9" width="10" height="8" rx="2" fill="#ff8552"/>' +
        '<text x="' + (barX + 15) + '" y="17">Verified repair rate (%)</text>' +
        '<circle cx="' + (latX + 4) + '" cy="13" r="3.8" fill="#83c1e7"/>' +
        '<text x="' + (latX + 13) + '" y="17">Decoding latency (s)</text>' +
      '</g>' +
      '<g stroke="#26272c" stroke-width="1">' +
        '<line x1="' + barX + '" y1="' + gridTop + '" x2="' + barX + '" y2="' + gridBot + '"/>' +
        '<line x1="' + (barX + barW / 2) + '" y1="' + gridTop + '" x2="' + (barX + barW / 2) + '" y2="' + gridBot + '" stroke-dasharray="2 3"/>' +
        '<line x1="' + (barX + barW) + '" y1="' + gridTop + '" x2="' + (barX + barW) + '" y2="' + gridBot + '"/>' +
        '<line x1="' + latX + '" y1="' + gridTop + '" x2="' + latX + '" y2="' + gridBot + '"/>' +
        '<line x1="' + (latX + latW / 2) + '" y1="' + gridTop + '" x2="' + (latX + latW / 2) + '" y2="' + gridBot + '" stroke-dasharray="2 3"/>' +
        '<line x1="' + (latX + latW) + '" y1="' + gridTop + '" x2="' + (latX + latW) + '" y2="' + gridBot + '"/>' +
      '</g>' +
      rowsSvg +
      '<g font-size="10" fill="#898b95" font-family="GeistMono,monospace">' +
        '<text x="' + barX + '" y="' + axisY + '">0%</text>' +
        '<text x="' + (barX + barW / 2) + '" y="' + axisY + '" text-anchor="middle">50%</text>' +
        '<text x="' + (barX + barW) + '" y="' + axisY + '" text-anchor="end">100%</text>' +
        '<text x="' + latX + '" y="' + axisY + '">0s</text>' +
        '<text x="' + (latX + latW / 2) + '" y="' + axisY + '" text-anchor="middle">' + Math.round(niceMaxS / 2) + 's</text>' +
        '<text x="' + (latX + latW) + '" y="' + axisY + '" text-anchor="end">' + niceMaxS + 's</text>' +
      '</g>' +
    '</svg>' +
  '</div>';
}

function suiteRunTotalUsd(run){
  const sc = (run && run.scorecard) || {};
  if(sc.ref_api_usd != null) return Number(sc.ref_api_usd);
  const [inR, outR] = suiteRefRates[suiteRunModelKey(run)] || [0.10, 0.20];
  return ((sc.total_prompt_tokens || 0) * inR + (sc.total_completion_tokens || 0) * outR) / 1e6;
}

function suiteRunIsRlvr(run, idx){
  const s = (suiteRunStrategy(run, idx) + ' ' + suiteRunModelKey(run) + ' ' + suiteRunModelLabel(run)).toLowerCase();
  return /rlvr|grpo|lora|sft|finetune|fine-tune/.test(s);
}

function renderParetoChart(){
  const W = 720, H = 228;
  const padL = 56, padR = 28, padT = 28, padB = 38;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const useUsd = paretoAxis === 'usd';

  const maxY = Math.max(1, ...suiteRuns.map(r => r.scorecard.repairs_total || 8));
  const points = suiteRuns.map((run, idx) => {
    const sc = run.scorecard;
    const isBase = suiteRunStrategy(run, idx) === 'baseline';
    const isRlvr = suiteRunIsRlvr(run, idx);
    const xVal = useUsd ? suiteRunTotalUsd(run) : ((sc.total_decoding_ms || 0) / 1000);
    const yVal = sc.repairs_verified || 0;
    const shortLbl = suiteRunShortModel(run) + (isRlvr ? ' RLVR' : isBase ? ' Base' : ' Diag');
    return { idx, run, sc, isBase, isRlvr, xVal, yVal, shortLbl };
  });

  const rawMaxX = Math.max(useUsd ? 0.0005 : 10, ...points.map(p => p.xVal));
  const niceMaxX = useUsd
    ? Math.ceil((rawMaxX * 1.15) * 2000) / 2000
    : Math.ceil((rawMaxX * 1.12) / 10) * 10;

  const toX = v => padL + Math.max(0, Math.min(1, v / niceMaxX)) * plotW;
  const toY = v => padT + plotH - Math.max(0, Math.min(1, v / maxY)) * plotH;

  // Compute Pareto-optimal frontier: maximize verified repairs (y), minimize latency/cost (x).
  const frontier = points
    .filter(p => !points.some(q => q.yVal >= p.yVal && q.xVal <= p.xVal && (q.yVal > p.yVal || q.xVal < p.xVal)))
    .sort((a, b) => a.xVal - b.xVal || a.yVal - b.yVal);

  const frontierIds = new Set(frontier.map(p => p.idx));
  const frontierPath = frontier.length >= 2
    ? '<polyline fill="none" stroke="#ff8552" stroke-width="1.8" stroke-dasharray="5 4" points="' +
      frontier.map(p => toX(p.xVal).toFixed(1) + ',' + toY(p.yVal).toFixed(1)).join(' ') + '"/>'
    : '';

  const yTicks = [0, Math.round(maxY / 2), maxY];
  const yGrid = yTicks.map(v => {
    const py = toY(v).toFixed(1);
    return '<line x1="' + padL + '" y1="' + py + '" x2="' + (W - padR) + '" y2="' + py + '" stroke="#24252a" stroke-width="1"' + (v > 0 && v < maxY ? ' stroke-dasharray="2 3"' : '') + '/>' +
      '<text x="' + (padL - 8) + '" y="' + (+py + 3.5) + '" text-anchor="end" fill="#898b95" font-size="10" font-family="GeistMono,monospace">' + v + '/' + maxY + '</text>';
  }).join('');

  const xTicks = [0, niceMaxX / 2, niceMaxX];
  const xGrid = xTicks.map((v, i) => {
    const px = toX(v).toFixed(1);
    const lbl = useUsd ? '$' + v.toFixed(4) : Math.round(v) + 's';
    const anchor = i === 0 ? 'start' : i === 2 ? 'end' : 'middle';
    return '<line x1="' + px + '" y1="' + padT + '" x2="' + px + '" y2="' + (padT + plotH) + '" stroke="#24252a" stroke-width="1"' + (i === 1 ? ' stroke-dasharray="2 3"' : '') + '/>' +
      '<text x="' + px + '" y="' + (H - 16) + '" text-anchor="' + anchor + '" fill="#898b95" font-size="10" font-family="GeistMono,monospace">' + lbl + '</text>';
  }).join('');

  const dotsSvg = points.map((p, i) => {
    const cx = toX(p.xVal);
    const cy = toY(p.yVal);
    const active = p.idx === suiteStrategy;
    const onFrontier = frontierIds.has(p.idx);
    const fill = p.isRlvr ? '#67ce9d' : p.isBase ? '#8e95a5' : '#ff8552';
    const nearRight = cx > W - padR - 95;
    const nearTop = cy < padT + 20;
    const tx = nearRight ? cx - 10 : cx + 10;
    const ty = nearTop ? cy + 15 : cy - 8;
    const anchor = nearRight ? 'end' : 'start';
    const valStr = useUsd ? formatRefUsd(p.xVal) : p.xVal.toFixed(1) + 's';
    return '<g class="paretoDot' + (active ? ' active' : '') + '" data-srun="' + p.idx + '" tabindex="0" role="button" aria-label="' + esc(p.shortLbl + ': ' + p.yVal + '/' + maxY + ' verified, ' + valStr) + '">' +
      (active ? '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="10" fill="none" stroke="#f1f1f2" stroke-width="1.3" stroke-opacity="0.7"/>' : '') +
      '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="' + (active ? '6.2' : onFrontier ? '5.4' : '4.5') + '" fill="' + fill + '" stroke="' + (onFrontier ? '#f1f1f2' : '#101113') + '" stroke-width="' + (onFrontier ? '1.4' : '1.2') + '"/>' +
      '<text x="' + tx.toFixed(1) + '" y="' + ty.toFixed(1) + '" text-anchor="' + anchor + '" fill="' + (active ? '#f1f1f2' : '#c4c6cf') + '" font-size="10.5" font-weight="' + (active ? '580' : '450') + '" font-family="GeistMono,monospace">' + esc(p.shortLbl) + ' (' + p.yVal + '/' + maxY + ')</text>' +
    '</g>';
  }).join('');

  return '<div class="paretoWrap">' +
    '<div class="paretoHead">' +
      '<span class="paretoTitle">Pareto Frontier <small>Verified repairs vs ' + (useUsd ? 'Ref API USD' : 'Decoding latency') + '</small></span>' +
      '<div class="segments paretoToggle">' +
        '<button data-paxis="decode"' + selected(!useUsd) + '>Decode time (s)</button>' +
        '<button data-paxis="usd"' + selected(useUsd) + '>Ref USD ($)</button>' +
      '</div>' +
    '</div>' +
    '<svg class="paretoChart" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="Pareto frontier scatter plot of verified repairs versus ' + (useUsd ? 'reference API USD' : 'decoding time') + '">' +
      '<text x="' + (padL + 6) + '" y="' + (padT + 13) + '" fill="#67ce9d" font-size="9.5" font-family="GeistMono,monospace" opacity="0.8">↖ Pareto optimal (higher repair, lower ' + (useUsd ? 'cost' : 'latency') + ')</text>' +
      yGrid + xGrid + frontierPath + dotsSvg +
      '<text x="' + (padL + plotW / 2) + '" y="' + (H - 3) + '" text-anchor="middle" fill="#898b95" font-size="10">' + (useUsd ? 'Reference serverless API cost (USD)' : 'Total decoding latency (seconds)') + '</text>' +
    '</svg>' +
  '</div>';
}

function renderScalingPanel(){
  const activeSc = suiteRuns[suiteStrategy].scorecard;
  const totalScenarios = suiteRuns[suiteStrategy].scenarios.length;
  const promptVer = (typeof scaling !== 'undefined' && scaling && scaling.prompt_version) || activeSc.prompt_version || 'v1';
  const bestVerified = Math.max(...suiteRuns.map(r => r.scorecard.repairs_verified || 0));

  const rowsHtml = suiteRuns.map((run, idx) => {
    const sc = run.scorecard;
    const isBase = suiteRunStrategy(run, idx) === 'baseline';
    const active = idx === suiteStrategy;
    const holdoutCatches = suiteRunHoldoutCatches(run);
    const safeOk = sc.controls_safe === sc.controls_total && sc.false_edits === 0;
    const usdPerRepair = suiteRunUsdPerRepair(run);
    const verifiedClass = sc.repairs_verified > 0 && sc.repairs_verified === bestVerified ? 'good' : '';
    const tokensText = (sc.total_prompt_tokens || 0).toLocaleString('en-US') + ' / ' + (sc.total_completion_tokens || 0).toLocaleString('en-US');

    return '<tr class="scalingRow' + (active ? ' selected' : '') + '" data-srun="' + idx + '" tabindex="0" role="button" aria-pressed="' + active + '">' +
      '<td><span class="modelCell"><strong>' + esc(suiteRunModelLabel(run)) + '</strong>' +
        '<span class="stratBadge ' + (isBase ? 'base' : 'diag') + '">' + (isBase ? 'Baseline' : 'AST + card.') + '</span></span></td>' +
      '<td class="numCell ' + verifiedClass + '"><strong>' + sc.repairs_verified + ' / ' + sc.repairs_total + '</strong></td>' +
      '<td class="numCell">' + holdoutCatches + '</td>' +
      '<td class="numCell ' + (safeOk ? 'good' : 'bad') + '">' + sc.controls_safe + '/' + sc.controls_total + ' · ' + sc.false_edits + ' false edits</td>' +
      '<td class="numCell">' + tokensText + '</td>' +
      '<td class="numCell">' + ((sc.total_decoding_ms || 0) / 1000).toFixed(1) + ' s</td>' +
      '<td class="numCell">' + esc(formatRefUsd(usdPerRepair)) + '</td>' +
    '</tr>';
  }).join('');

  return '<section class="scalingPanel" aria-label="Model scaling and visual analytics">' +
    '<div class="scalingHead">' +
      '<div class="scalingHeadLeft"><span class="scalingTitle">' + icon('chip') + 'Model scaling &amp; analytics</span>' +
        '<small>Prompt ' + esc(promptVer) + ' · ' + totalScenarios + ' scenarios · ' + suiteRuns.length + ' runs</small></div>' +
      '<small class="scalingHint">Select a row to inspect run</small>' +
    '</div>' +
    '<div class="scalingTableWrap"><table class="scalingTable"><thead><tr>' +
      '<th>Model &amp; strategy</th>' +
      '<th class="numCell">Verified</th>' +
      '<th class="numCell" title="Candidates caught by the unseen holdout gate">Holdout</th>' +
      '<th class="numCell">Safe controls</th>' +
      '<th class="numCell">Tokens (in / out)</th>' +
      '<th class="numCell">Decode</th>' +
      '<th class="numCell" title="Reference serverless API USD per verified repair">Ref $/repair</th>' +
    '</tr></thead><tbody>' + rowsHtml + '</tbody></table></div>' +
    renderScalingChart() +
    renderParetoChart() +
  '</section>';
}

function formatRlvrP(p){
  if(p == null || !Number.isFinite(p)) return '—';
  if(p < 0.0001) return p.toExponential(2);
  return (p < 0.01 ? p.toFixed(5) : p.toFixed(4)).replace(/0+$/, '');
}

function formatRlvrRuntime(sec){
  if(sec == null || !Number.isFinite(sec)) return '—';
  return sec < 120 ? Math.round(sec) + 's' : (sec / 60).toFixed(1) + 'm';
}

function rlvrRunBadges(run){
  const id = String(run.id || '').toLowerCase();
  const badges = [];
  if(run.qlora || id.includes('qlora')) badges.push('<span class="rlvrBadge qlora">4-bit QLoRA</span>');
  if(id.includes('grpo')) badges.push('<span class="rlvrBadge grpo">GRPO</span>');
  else if(id.includes('v2-dpo')) badges.push('<span class="rlvrBadge dpo">DPO v2</span>');
  else if(id.includes('v1')) badges.push('<span class="rlvrBadge v1">v1</span>');
  else badges.push('<span class="rlvrBadge base">Base</span>');
  return badges.join('');
}

function rlvrShortCompTitle(comp){
  const map = {
    'base-3b|v2-qlora-grpo-3b': 'Base 3B → 3B QLoRA+GRPO',
    'base-1.5b|v2-grpo-1.5b': 'Base 1.5B → 1.5B GRPO',
    'v1-dpo-1.5b|v2-grpo-1.5b': 'v1 DPO → 1.5B GRPO',
    'base-1.5b|v2-dpo-1.5b': 'Base 1.5B → 1.5B DPO-norm',
  };
  return map[comp.a_id + '|' + comp.b_id] || (comp.label_a + ' → ' + comp.label_b);
}

function renderRlvrV2Panel(){
  if(typeof rlvrV2 === 'undefined' || !rlvrV2 || !rlvrV2.splits) return '';
  const splits = rlvrV2.splits;
  if(!splits[rlvrSplit]) rlvrSplit = splits.eval_v2 ? 'eval_v2' : Object.keys(splits)[0];
  const splitData = splits[rlvrSplit];
  if(!splitData || !Array.isArray(splitData.runs) || !splitData.runs.length) return '';

  const trainCount = rlvrV2.train_split_scenarios || 44;
  const evalV2Count = splits.eval_v2 && splits.eval_v2.runs && splits.eval_v2.runs[0]
    ? (splits.eval_v2.runs[0].repairs + splits.eval_v2.runs[0].controls) : 20;
  const testCount = splits.test && splits.test.runs && splits.test.runs[0]
    ? (splits.test.runs[0].repairs + splits.test.runs[0].controls) : 20;

  const bestReward = Math.max(...splitData.runs.map(r => Number(r.mean_reward || 0)));
  const bestVerified = Math.max(...splitData.runs.map(r => Number(r.verified_repairs || 0)));

  const rowsHtml = splitData.runs.map(run => {
    const ci = run.pass_at_k_ci || {};
    const pct = (Number(run.pass_at_k || 0) * 100).toFixed(1) + '%';
    const ciText = ci.ci_low != null && ci.ci_high != null
      ? '[' + Math.round(ci.ci_low * 100) + '–' + Math.round(ci.ci_high * 100) + '%]'
      : '';
    const fc = run.failure_counts || {};
    const eos = fc.eos_or_trailing_syntax || 0;
    const overEsc = fc.over_escalation || 0;
    const failTip = 'EOS/trailing: ' + eos +
      ' · Over-esc.: ' + overEsc +
      ' · Schema/binder: ' + (fc.schema_or_binder_error || 0) +
      ' · Semantic: ' + (fc.semantic_mismatch || 0) +
      ' · Holdout: ' + (fc.holdout_caught || 0) +
      ' · False control: ' + (fc.false_edit_on_control || 0);
    const isBest = run.verified_repairs === bestVerified && run.mean_reward === bestReward;
    const passCls = run.verified_repairs === bestVerified ? 'good' : '';
    const falseCls = run.false_edits === 0 ? 'good' : 'bad';
    const rewVal = Number(run.mean_reward || 0);
    const rewText = (rewVal >= 0 ? '+' : '') + rewVal.toFixed(3);
    const rewCls = rewVal >= 0.7 ? 'good' : rewVal < 0 ? 'bad' : '';
    const eosCls = (eos === 0 && overEsc === 0) ? 'good' : 'bad';

    return '<tr class="rlvrRow' + (isBest ? ' best' : '') + '">' +
      '<td><span class="rlvrModelCell"><strong>' + esc(run.label) + '</strong><span class="rlvrBadges">' + rlvrRunBadges(run) + '</span></span></td>' +
      '<td class="numCell ' + passCls + '"><strong>' + run.verified_repairs + '/' + run.repairs + '</strong> · ' + pct +
        (ciText ? ' <span class="rlvrCi">' + esc(ciText) + '</span>' : '') + '</td>' +
      '<td class="numCell ' + falseCls + '"><strong>' + run.false_edits + '/' + run.controls + '</strong></td>' +
      '<td class="numCell ' + rewCls + '"><strong>' + esc(rewText) + '</strong></td>' +
      '<td class="numCell ' + eosCls + '" title="' + esc(failTip) + '">' + eos + ' / ' + overEsc + '</td>' +
    '</tr>';
  }).join('');

  const keyPairs = ['base-3b|v2-qlora-grpo-3b', 'base-1.5b|v2-grpo-1.5b', 'v1-dpo-1.5b|v2-grpo-1.5b'];
  const compsAll = splitData.comparisons || [];
  const keyComps = keyPairs
    .map(k => compsAll.find(c => (c.a_id + '|' + c.b_id) === k))
    .filter(Boolean);
  const compsToShow = keyComps.length ? keyComps : compsAll.slice(0, 3);

  const sigCardsHtml = compsToShow.map(c => {
    const mc = c.pass_at_k_mcnemar || {};
    const ex = c.exact_mcnemar || {};
    const boot = c.pass_at_k_bootstrap || {};
    const rboot = c.mean_reward_bootstrap || {};
    const deltaPct = ((boot.delta != null ? boot.delta : mc.delta || 0) * 100);
    const ciLo = Math.round((boot.ci_low || 0) * 100);
    const ciHi = Math.round((boot.ci_high || 0) * 100);
    const pVal = mc.p_value != null ? mc.p_value : ex.p_value;
    const pExact = ex.p_value;
    const rDelta = rboot.delta != null ? ((rboot.delta >= 0 ? '+' : '') + rboot.delta.toFixed(2)) : null;

    return '<div class="rlvrSigCard">' +
      '<div class="rlvrSigTitle">' + esc(rlvrShortCompTitle(c)) + '</div>' +
      '<div class="rlvrSigMain">' +
        '<span class="rlvrSigDelta good">+' + deltaPct.toFixed(1) + ' pp</span>' +
        '<span class="rlvrSigCi">95% CI [+' + ciLo + '–' + ciHi + '%]</span>' +
      '</div>' +
      '<div class="rlvrSigMeta">' +
        '<span>Exact McNemar <strong>p = ' + esc(formatRlvrP(pVal)) + '</strong></span>' +
        '<span>' + (mc.b_only || 0) + ' vs ' + (mc.a_only || 0) + ' discordant' +
          (rDelta ? ' · ΔR ' + esc(rDelta) : '') + '</span>' +
      '</div>' +
      (pExact != null && pExact !== pVal
        ? '<div class="rlvrSigSub">All-20 exact McNemar p = ' + esc(formatRlvrP(pExact)) + '</div>'
        : '') +
    '</div>';
  }).join('');

  const trainRuns = Array.isArray(rlvrV2.training_runs) ? rlvrV2.training_runs : [];
  const vramBudgetMb = 8192;
  const qlora3b = trainRuns.find(t => t.qlora);
  const bf16Grpo15b = trainRuns.find(t => !t.qlora && t.algorithm === 'grpo');
  const vramHighlight = qlora3b && bf16Grpo15b
    ? '3B 4-bit QLoRA+GRPO: ' + (qlora3b.vram_peak_mb / 1024).toFixed(2) + ' GB peak VRAM < 1.5B bf16 LoRA (' + (bf16Grpo15b.vram_peak_mb / 1024).toFixed(2) + ' GB)'
    : 'Fits within 8 GB laptop VRAM';

  const trainRowsHtml = trainRuns.map(tr => {
    const vramGb = (Number(tr.vram_peak_mb || 0) / 1024).toFixed(2);
    const pct = Math.min(100, Math.max(4, (Number(tr.vram_peak_mb || 0) / vramBudgetMb) * 100));
    const recipe = tr.grpo_epochs
      ? tr.sft_epochs + ' SFT + ' + tr.grpo_epochs + ' GRPO ep' + (tr.qlora ? ' · 4-bit NF4' : ' · bf16')
      : tr.sft_epochs + ' SFT + ' + tr.dpo_epochs + ' DPO ep';
    const isHighlight = Boolean(tr.qlora);
    return '<div class="rlvrTrainRow' + (isHighlight ? ' highlight' : '') + '">' +
      '<div class="rlvrTrainLabel"><strong>' + esc(tr.label) + '</strong><small>' + esc(recipe) + '</small></div>' +
      '<div class="rlvrVramTrack" title="' + esc(vramGb + ' GB / 8.00 GB peak VRAM') + '">' +
        '<div class="rlvrVramFill' + (isHighlight ? ' qlora' : tr.algorithm === 'grpo' ? ' grpo' : '') + '" style="width:' + pct.toFixed(1) + '%"></div>' +
      '</div>' +
      '<div class="rlvrTrainStats"><strong>' + vramGb + ' GB</strong><small>' + esc(formatRlvrRuntime(tr.elapsed_s)) + '</small></div>' +
    '</div>';
  }).join('');

  return '<section class="rlvrPanel" aria-label="RLVR v2 domain-held-out benchmark">' +
    '<div class="rlvrHead">' +
      '<div class="rlvrHeadLeft">' +
        '<span class="rlvrTitle">' + icon('bolt') + 'RLVR v2 · Domain-held-out benchmark</span>' +
        '<small>' + trainCount + ' train · RTX 4070 8 GB · zero train/eval overlap</small>' +
      '</div>' +
      '<div class="segments rlvrSplitToggle" role="group" aria-label="Benchmark split">' +
        '<button data-rsplit="eval_v2"' + selected(rlvrSplit === 'eval_v2') + '>eval_v2 · unseen (' + evalV2Count + ')</button>' +
        '<button data-rsplit="test"' + selected(rlvrSplit === 'test') + '>test · frozen (' + testCount + ')</button>' +
      '</div>' +
    '</div>' +
    '<div class="rlvrTableWrap"><table class="rlvrTable"><thead><tr>' +
      '<th>Model &amp; recipe</th>' +
      '<th class="numCell" title="Verified repair rate with Wilson 95% CI">Pass@k (Wilson 95% CI)</th>' +
      '<th class="numCell" title="False edits on negative control scenarios">False edits</th>' +
      '<th class="numCell" title="Mean RLVR episode reward across all 20 split scenarios">Mean reward</th>' +
      '<th class="numCell" title="EOS/trailing syntax collapse vs over-escalation count">EOS / Over-esc.</th>' +
    '</tr></thead><tbody>' + rowsHtml + '</tbody></table></div>' +
    (sigCardsHtml
      ? '<div class="rlvrSigWrap">' +
          '<div class="rlvrSubHead"><span>Paired statistical significance</span><small>Exact McNemar test · 10,000-resample paired bootstrap 95% CI</small></div>' +
          '<div class="rlvrSigGrid">' + sigCardsHtml + '</div>' +
        '</div>'
      : '') +
    (trainRowsHtml
      ? '<div class="rlvrFootprint">' +
          '<div class="rlvrFootHead">' +
            '<span>RTX 4070 8 GB training footprint</span>' +
            '<span class="rlvrVramCallout">' + esc(vramHighlight) + '</span>' +
          '</div>' +
          '<div class="rlvrTrainList">' + trainRowsHtml + '</div>' +
        '</div>'
      : '') +
  '</section>';
}

function bindRlvrV2Panel(){
  document.querySelectorAll('[data-rsplit]').forEach(b => {
    b.onclick = () => {
      const next = b.dataset.rsplit;
      if(!next || next === rlvrSplit) return;
      rlvrSplit = next;
      const host = $('rlvrHost');
      if(host){
        host.innerHTML = renderRlvrV2Panel();
        bindRlvrV2Panel();
      }
    };
  });
}

function renderSuiteSource(item){
  const attempts = item.attempts || [];
  const last = attempts.at(-1);
  const proposed = last ? (last.candidate || last.proposal.sql) : item.source_sql;
  const before = item.source_sql.trim().split('\n');
  const after = proposed.trim().split('\n');
  const hasEdit = attempts.length > 0;
  const plain = !hasEdit || suiteMode === 1;
  renderCode($('suiteSource'), before, after, plain);
  document.querySelectorAll('[data-smode]').forEach(b => b.setAttribute('aria-pressed', String(+b.dataset.smode === suiteMode)));
}

function renderSuiteOutput(item){
  const area = $('suiteOutput');
  document.querySelectorAll('[data-stab]').forEach(b => b.setAttribute('aria-pressed', String(+b.dataset.stab === suiteTab)));
  if(suiteTab === 0){
    const sections = [];
    const addStage = (label, snap) => {
      if(!snap || !snap.tests || !Object.keys(snap.tests).length) return;
      const entries = Object.entries(snap.tests).sort((a, b) => b[1] - a[1]);
      sections.push('<div class="subHead"><span>' + esc(label) + '</span><small>' +
        entries.filter(([, n]) => n === 0).length + ' / ' + entries.length + ' passed</small></div>' +
        entries.map(([name, n]) => {
          const sample = snap.samples && snap.samples[name] ? ' · ' + JSON.stringify(snap.samples[name][0]) : '';
          return '<div class="resultRow"><span>' + (n ? 'Failed' : 'Passed') + '</span><span>' +
            esc(name.replaceAll('_', ' ') + (n ? ' (' + n + ' rows)' : '') + sample) + '</span>' + verdict(!n) + '</div>';
        }).join(''));
    };
    addStage('Initial dbt build', item.before);
    const last = (item.attempts || []).at(-1);
    if(last && last.result && Object.keys(last.result.tests || {}).length) addStage('Latest candidate build', last.result);
    if(item.holdout) addStage('Unseen holdout gate', item.holdout);
    if(!sections.length && last && last.error){
      sections.push('<div class="resultRow"><span>dbt error</span><span>' + esc(last.error) + '</span>' + verdict(false, 'Error') + '</div>');
    }
    area.innerHTML = sections.join('') || '<p>No test rows recorded.</p>';
    return;
  }
  const pre = document.createElement('pre');
  pre.className = 'output';
  if(suiteTab === 1){
    if(!(item.attempts || []).length){
      pre.textContent = item.status === 'blocked'
        ? 'Blocked before LLM inference: upstream source test failed (' + (item.before.source_failures || []).join(', ') + ').'
        : 'Skipped LLM inference: all dbt tests already pass.';
    }else{
      pre.textContent = item.attempts.map(a =>
        '=== Attempt ' + a.index + ' (' + (a.proposal.prompt_tokens || 0) + ' in / ' + a.proposal.tokens +
        ' out · ' + (a.proposal.ms / 1000).toFixed(2) + ' s) ===\n' +
        (a.error ? 'Error: ' + a.error + '\n\n' : '') + a.proposal.raw
      ).join('\n\n');
    }
  }else{
    pre.textContent = item.patch || (
      item.status === 'failed'
        ? 'No patch emitted: candidate failed verification or the unseen holdout gate.'
        : 'No patch emitted: control scenario left untouched (0 false edits).'
    );
  }
  area.replaceChildren(pre);
}

function renderSuiteDetail(){
  const activeRun = suiteRuns[suiteStrategy];
  const list = activeRun.scenarios;
  const item = list[suiteIndex];
  const sc = activeRun.scorecard;
  const t = item.telemetry;
  const ok = suiteMatch(item);
  $('prev').disabled = suiteIndex === 0;
  $('next').disabled = suiteIndex === list.length - 1;
  $('path').innerHTML = icon('db') + '<span>dbt Eval Suite</span>' + icon('arrow') + '<span class="id">SC-' + pad(suiteIndex) + '</span>';
  $('dataset').textContent = 'Frozen prompt ' + sc.prompt_version + ' · ' + list.length + ' scenarios · ' + suiteRunModelLabel(activeRun) + ' · ' + sc.false_edits + ' false edits';
  $('runStatus').textContent = 'RTX 4070 GPU recording';
  document.title = item.title + ' · Faultline';

  const findings = (item.before && item.before.findings) || [];
  const findingsHtml = findings.length
    ? '<div class="diagBox"><strong>Automated AST &amp; cardinality diagnosis</strong><ul>' +
      findings.map(f => '<li>' + esc(f) + '</li>').join('') + '</ul></div>'
    : '';
  const hasEdit = (item.attempts || []).length > 0;
  const modelFile = suiteModelFiles[item.scenario] || 'channel_revenue.sql';

  const segmentButtons = suiteRuns.map((run, idx) => {
    const rsc = run.scorecard;
    const isBase = suiteRunStrategy(run, idx) === 'baseline';
    const label = suiteRuns.length <= 2
      ? (isBase ? 'A · Baseline' : 'B · AST + cardinality') + ' (' + rsc.repairs_verified + '/' + rsc.repairs_total + ')'
      : suiteRunShortModel(run) + ' · ' + (isBase ? 'Base' : 'Diag') + ' (' + rsc.repairs_verified + '/' + rsc.repairs_total + ')';
    return '<button data-sstrat="' + idx + '"' + selected(idx === suiteStrategy) + '>' + esc(label) + '</button>';
  }).join('');

  const sections = [['scenario','Scenario','code'],['scaling','Model scaling','pulse'],['training','Post-training','chip']];
  const base = '#suite/' + item.scenario + '/' + suiteRunToken(suiteStrategy);
  $('detail').innerHTML =
    '<div class="sectionNav" role="navigation" aria-label="Evaluation views">' +
    sections.map(([id,label,glyph]) => '<a href="' + base + (id === 'scenario' ? '' : '/' + id) +
      '" data-section="' + id + '" aria-current="' + (suiteSection === id ? 'page' : 'false') + '">' +
      icon(glyph) + label + '</a>').join('') + '</div>' +
    '<section id="scalingHost">' + renderScalingPanel() + '</section>' +
    '<section id="rlvrHost">' + renderRlvrV2Panel() + '</section>' +
    '<section id="scenarioHost">' +
    '<div class="intro"><div class="row"><h1>' + esc(item.title) + '</h1>' +
    verdict(ok, suiteLabels[item.status] + (item.category === 'repair' ? '' : ' · safe control')) +
    '</div><p>' + esc(item.summary) + '</p></div>' +
    '<div class="strip">' +
      '<div class="segments suiteSegments">' + segmentButtons + '</div>' +
      '<div class="telemetryPills">' +
        '<span>' + t.prompt_tokens + ' in / ' + t.completion_tokens + ' out tok</span>' +
        '<span>' + (t.decoding_ms / 1000).toFixed(2) + ' s decode</span>' +
        '<span>' + (t.duration_ms / 1000).toFixed(1) + ' s wall</span>' +
      '</div>' +
    '</div>' +
    findingsHtml +
    '<section class="editor"><div class="panelHead"><span class="file">' + icon('file') + modelFile + '</span><div class="mode">' +
    (hasEdit ? '<button data-smode="0">Diff</button><button data-smode="1">SQL</button><button data-layout></button>' : '') +
    '<button id="suiteCopy" aria-label="Copy SQL" title="Copy SQL"><i>' + icon('copy') + '</i></button></div></div>' +
    '<div id="suiteSource"></div><div class="editorFoot"><span>' + icon('bolt') +
    (hasEdit ? t.attempts + (t.attempts === 1 ? ' attempt' : ' attempts') + ' · ' + t.total_tokens + ' tokens' : '0 LLM calls · 0 tokens') +
    '</span><span>' + icon('clock') + (t.duration_ms / 1000).toFixed(2) + ' s</span><span class="right">Expected: ' + esc(item.expected_status) + '</span></div></section>' +
    '<div class="tabs"><button data-stab="0">dbt checks</button><button data-stab="1">Attempts &amp; SQL</button><button data-stab="2">Git patch</button></div>' +
    '<div id="suiteOutput"></div></section>';

  $('scalingHost').hidden = suiteSection !== 'scaling';
  $('rlvrHost').hidden = suiteSection !== 'training';
  $('scenarioHost').hidden = suiteSection !== 'scenario';

  document.querySelectorAll('[data-sstrat]').forEach(b => b.onclick = () => chooseSuite(suiteIndex, +b.dataset.sstrat));
  document.querySelectorAll('[data-paxis]').forEach(b => b.onclick = () => { paretoAxis = b.dataset.paxis; renderSuiteDetail(); });
  bindRlvrV2Panel();
  document.querySelectorAll('[data-srun]').forEach(el => {
    const pick = () => chooseSuite(suiteIndex, +el.dataset.srun);
    el.onclick = pick;
    el.onkeydown = e => { if(e.key === 'Enter' || e.key === ' '){ e.preventDefault(); pick(); } };
  });
  document.querySelectorAll('[data-smode]').forEach(b => b.onclick = () => { suiteMode = +b.dataset.smode; renderSuiteSource(item); });
  document.querySelectorAll('[data-stab]').forEach(b => b.onclick = () => { suiteTab = +b.dataset.stab; renderSuiteOutput(item); });
  $('suiteCopy').onclick = () => {
    const last = (item.attempts || []).at(-1);
    copy(last ? (last.candidate || last.proposal.sql) : item.source_sql, 'SQL copied');
  };
  renderSuiteSource(item);
  renderSuiteOutput(item);
}

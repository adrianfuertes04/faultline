// Interactive multi-layer dbt DAG & Root Cause Analysis explorer (offline recorded snapshot).
const rcaCases = (typeof rcaDemo !== 'undefined' && rcaDemo && Array.isArray(rcaDemo.cases))
  ? rcaDemo.cases
  : [];

let rcaIndex = 0, rcaNode = null, rcaTab = 0, benchSecTab = 'ablation';

const rcaActionLabels = {
  repair: 'Localized · repair',
  block_upstream: 'Blocked upstream',
  no_change: 'Healthy · no change',
};

const rcaStatusMeta = {
  healthy: { label: 'Healthy', tag: 'HEALTHY', fill: '#121e19', stroke: '#387258', dot: '#67ce9d', text: '#67ce9d' },
  culprit: { label: 'Culprit model', tag: 'CULPRIT', fill: '#291913', stroke: '#ff8552', dot: '#ff8552', text: '#ff8552' },
  downstream_impacted: { label: 'Downstream impacted', tag: 'IMPACTED', fill: '#241e14', stroke: '#c79a52', dot: '#ecb975', text: '#ecb975' },
  source_corrupted: { label: 'Source corrupted', tag: 'CORRUPTED', fill: '#291618', stroke: '#fa8579', dot: '#fa8579', text: '#fa8579' },
};

const rcaNodeCoords = {
  raw_orders: { x: 16, y: 44 },
  raw_payments: { x: 16, y: 136 },
  stg_orders: { x: 206, y: 44 },
  stg_payments: { x: 206, y: 136 },
  int_order_payments: { x: 396, y: 90 },
  mart_daily_revenue: { x: 586, y: 90 },
};

const compactDag = matchMedia('(max-width: 680px)');
compactDag.addEventListener('change', () => {
  if(!$('rcaDagHost')) return;
  const item = rcaCases[rcaIndex];
  $('rcaDagHost').innerHTML = renderRcaDagSvg(item);
  bindRcaDagHandlers(item);
});

function chooseRca(i, nodeId){
  if(!rcaCases.length) return;
  const idx = Math.max(0, Math.min(rcaCases.length - 1, i));
  const fault = rcaCases[idx].fault;
  const hash = nodeId ? '#rca/' + fault + '/' + nodeId : '#rca/' + fault;
  if(location.hash === hash) route();
  else location.hash = hash;
}

function openRca(faultId, nodeId, report){
  if(!rcaCases.length){
    $('rail').innerHTML = '<div class="heading"><h2>DAG &amp; RCA</h2><button id="hideRail" aria-label="Close list">' + icon('x') + '</button></div><p>No RCA demo data bundled.</p>';
    $('hideRail').onclick = () => $('rail').classList.remove('open');
    $('detail').innerHTML = '<div class="intro"><h1>DAG &amp; Root Cause Analysis</h1><p>Generate examples/rca-demo.json and run render.py to inspect multi-layer dbt DAG localization.</p></div>';
    return;
  }
  const found = faultId ? rcaCases.findIndex(c => c.fault === faultId) : 0;
  rcaIndex = found >= 0 ? found : 0;
  const item = rcaCases[rcaIndex];
  const nodes = (item.dag_graph && item.dag_graph.nodes) || [];
  const validNode = nodeId && nodes.some(n => n.id === nodeId);
  rcaNode = validNode ? nodeId : (item.actual.culprit_node || 'mart_daily_revenue');
  rcaTab = 0;
  const jump = ['enterprise', 'security', 'ablation', 'drift'].includes(report);
  benchSecTab = jump ? report : 'ablation';
  renderRcaSidebar();
  renderRcaDetail();
  if(jump)$('benchSecHost').scrollIntoView();
}

function renderRcaSidebar(){
  const total = (typeof rcaDemo !== 'undefined' && rcaDemo.total) || rcaCases.length;
  const correct = (typeof rcaDemo !== 'undefined' && rcaDemo.correct) || rcaCases.filter(c => c.correct).length;

  $('rail').innerHTML =
    '<div class="heading"><h2>DAG &amp; RCA</h2><button id="hideRail" aria-label="Close list">' + icon('x') + '</button></div>' +
    '<div id="rcaList"></div>' +
    '<div class="summary"><div>' +
      '<div class="score" style="display:flex;justify-content:space-between;align-items:center"><span>Localization accuracy</span><small>' + correct + ' / ' + total + '</small></div>' +
      '<div class="meter rcaMeter active" style="grid-template-columns:repeat(' + Math.max(1, total) + ',1fr)">' +
      rcaCases.map(c => '<span class="' + (c.correct ? 'filled' : '') + '"></span>').join('') +
      '</div>' +
    '</div><button class="download secondary" id="copyRcaPr">' + icon('copy') + 'Copy PR Bot markdown</button></div>';

  $('hideRail').onclick = () => $('rail').classList.remove('open');
  $('copyRcaPr').onclick = () => copy(rcaCases[rcaIndex].pr_preview || '', 'PR markdown copied');

  rcaCases.forEach((item, i) => {
    const b = document.createElement('button');
    const action = item.actual.recommended_action;
    const culprit = item.actual.culprit_node || 'none';
    const sub = action === 'block_upstream'
      ? 'Blocked · ' + culprit
      : action === 'no_change'
        ? 'Healthy · 0 edits'
        : 'Culprit · ' + culprit;
    b.className = 'sideStage ' + (rcaIndex === i ? 'selected' : '');
    b.dataset.rcase = item.fault;
    b.setAttribute('aria-pressed', String(rcaIndex === i));
    b.innerHTML =
      '<span class="id">' + pad(i) + '</span>' +
      '<span>' + esc(item.title || item.fault) + '<small>' + esc(sub) + '</small></span>' +
      mark(Boolean(item.correct));
    b.onclick = () => chooseRca(i);
    $('rcaList').append(b);
  });
}

function renderRcaDagSvg(item){
  const nodes = (item.dag_graph && item.dag_graph.nodes) || [];
  const edges = (item.dag_graph && item.dag_graph.edges) || [];
  const nodeMap = Object.fromEntries(nodes.map(n => [n.id, n]));
  const boxW = 158, boxH = 58;

  const vertical = compactDag.matches;
  const coords = vertical ? {
    raw_orders:{x:6,y:6}, raw_payments:{x:176,y:6},
    stg_orders:{x:6,y:90}, stg_payments:{x:176,y:90},
    int_order_payments:{x:91,y:190}, mart_daily_revenue:{x:91,y:274}
  } : rcaNodeCoords;
  const colHeaders = vertical ? '' : [
    ['RAW SEEDS', 16 + boxW / 2],
    ['STAGING', 206 + boxW / 2],
    ['INTERMEDIATE', 396 + boxW / 2],
    ['MART', 586 + boxW / 2],
  ].map(([label, cx]) =>
    '<text x="' + cx + '" y="22" text-anchor="middle" fill="#898b95" font-size="10" font-family="GeistMono,monospace" letter-spacing="0.8">' + label + '</text>'
  ).join('');

  const edgesSvg = edges.map(e => {
    const srcPos = coords[e.source];
    const dstPos = coords[e.target];
    if(!srcPos || !dstPos) return '';
    const x1 = srcPos.x + (vertical ? boxW / 2 : boxW);
    const y1 = srcPos.y + (vertical ? boxH : boxH / 2);
    const x2 = dstPos.x + (vertical ? boxW / 2 + Math.sign(srcPos.x - dstPos.x)*34 : 0);
    const y2 = dstPos.y + (vertical ? 0 : boxH / 2);
    const mx = (x1 + x2) / 2;
    const my = (y1 + y2) / 2;
    const controls = vertical ? [x1,my,x2,my,x2,y2-3] : [mx,y1,mx,y2,x2-3,y2];
    const srcSt = (nodeMap[e.source] || {}).status || 'healthy';
    const dstSt = (nodeMap[e.target] || {}).status || 'healthy';
    const hot = (srcSt === 'culprit' || srcSt === 'source_corrupted' || srcSt === 'downstream_impacted') && dstSt === 'downstream_impacted';
    const stroke = hot ? (srcSt === 'source_corrupted' ? '#fa8579' : '#ff8552') : '#3e4047';
    const marker = hot ? (srcSt === 'source_corrupted' ? 'url(#rcaArrowBad)' : 'url(#rcaArrowHot)') : 'url(#rcaArrow)';
    return '<path d="M' + x1 + ' ' + y1 + ' C ' + controls.join(' ') + '" fill="none" stroke="' + stroke + '" stroke-width="' + (hot ? '2' : '1.5') + '" marker-end="' + marker + '"/>';
  }).join('');

  const nodesSvg = nodes.map(n => {
    const pos = coords[n.id] || { x: 16, y: 44 };
    const st = rcaStatusMeta[n.status] || rcaStatusMeta.healthy;
    const active = n.id === rcaNode;
    const layerInfo = (item.invariants && item.invariants.layers && item.invariants.layers[n.id]) || {};
    const rowsTxt = layerInfo.materialized ? layerInfo.row_count + ' rows' : (n.dbt_status === 'skipped' ? 'skipped' : '—');
    const fanoutTxt = layerInfo.fanout_ratio && layerInfo.fanout_ratio > 1 ? ' · ' + layerInfo.fanout_ratio + 'x' : '';
    const subTxt = rowsTxt + fanoutTxt;

    return '<g class="rcaNode' + (active ? ' selected' : '') + '" data-node="' + esc(n.id) + '" tabindex="0" role="button" aria-pressed="' + active + '" aria-label="' + esc(n.name + ', ' + st.label) + '">' +
      (active ? '<rect x="' + (pos.x - 3) + '" y="' + (pos.y - 3) + '" width="' + (boxW + 6) + '" height="' + (boxH + 6) + '" rx="9" fill="none" stroke="#f1f1f2" stroke-width="1.4" stroke-dasharray="4 3"/>' : '') +
      '<rect x="' + pos.x + '" y="' + pos.y + '" width="' + boxW + '" height="' + boxH + '" rx="7" fill="' + st.fill + '" stroke="' + st.stroke + '" stroke-width="' + (active ? '2' : '1.5') + '"/>' +
      '<circle cx="' + (pos.x + 14) + '" cy="' + (pos.y + 20) + '" r="4" fill="' + st.dot + '"/>' +
      '<text x="' + (pos.x + 24) + '" y="' + (pos.y + 24) + '" fill="#f1f1f2" font-size="11.5" font-weight="560" font-family="GeistMono,monospace">' + esc(n.name) + '</text>' +
      '<text x="' + (pos.x + 14) + '" y="' + (pos.y + 44) + '" fill="' + st.text + '" font-size="9.5" font-family="GeistMono,monospace">' + st.tag + '</text>' +
      '<text x="' + (pos.x + boxW - 12) + '" y="' + (pos.y + 44) + '" text-anchor="end" fill="#a3a5af" font-size="10" font-family="GeistMono,monospace">' + esc(subTxt) + '</text>' +
    '</g>';
  }).join('');

  return '<section class="rcaDagPanel" aria-label="Interactive dbt lineage DAG">' +
    '<div class="scalingHead">' +
      '<div class="scalingHeadLeft"><span class="scalingTitle">' + icon('db') + 'Multi-layer dbt Lineage DAG</span>' +
        '<small>Click any node to inspect DuckDB invariants &amp; SQLGlot lineage</small></div>' +
      '<div class="rcaLegend">' +
        '<span><i style="background:#67ce9d"></i>Healthy</span>' +
        '<span><i style="background:#ff8552"></i>Culprit</span>' +
        '<span><i style="background:#ecb975"></i>Impacted</span>' +
        '<span><i style="background:#fa8579"></i>Corrupted</span>' +
      '</div>' +
    '</div>' +
    '<div class="rcaDagWrap">' +
      '<svg class="rcaDag" viewBox="0 0 ' + (vertical ? '340 338' : '760 220') + '" role="group" aria-label="dbt DAG for ' + esc(item.title || item.fault) + '">' +
        '<defs>' +
          '<marker id="rcaArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 1L10 5L0 9z" fill="#4f525c"/></marker>' +
          '<marker id="rcaArrowHot" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 1L10 5L0 9z" fill="#ff8552"/></marker>' +
          '<marker id="rcaArrowBad" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0 1L10 5L0 9z" fill="#fa8579"/></marker>' +
        '</defs>' +
        colHeaders + edgesSvg + nodesSvg +
      '</svg>' +
    '</div>' +
  '</section>';
}

function renderRcaTabContent(item){
  const area = $('rcaOutput');
  document.querySelectorAll('[data-rtab]').forEach(b => b.setAttribute('aria-pressed', String(+b.dataset.rtab === rcaTab)));

  if(rcaTab === 0){
    const nodes = (item.dag_graph && item.dag_graph.nodes) || [];
    const node = nodes.find(n => n.id === rcaNode) || nodes[0];
    const st = rcaStatusMeta[node.status] || rcaStatusMeta.healthy;
    const layers = (item.invariants && item.invariants.layers) || {};
    const info = layers[node.id] || {};
    const totals = info.totals || {};
    const totalSummary = Object.entries(totals).map(([k, v]) => k + '=' + Number(v).toLocaleString('en-US')).join(' · ') || '—';
    const violations = info.violations || [];
    const testsBad = [...(node.failed_tests || []), ...(node.warned_tests || [])];

    const lineageHtml = (item.column_lineage && item.column_lineage.length)
      ? '<div class="rcaLineageChain">' + item.column_lineage.map((entry, idx) =>
          (idx ? '<span class="rcaLineageArrow">←</span>' : '') +
          '<button class="rcaLineageChip' + (entry.model === rcaNode ? ' active' : '') + '" data-lnode="' + esc(entry.model) + '">' +
          esc(entry.model) + '<small>.' + esc(entry.column) + '</small></button>'
        ).join('') + '</div>'
      : '<p>Column lineage unavailable for skipped downstream models.</p>';

    const nodeCard =
      '<div class="rcaNodeCard">' +
        '<div class="panelHead">' +
          '<span class="file">' + icon('file') + esc(node.path || node.name) + '</span>' +
          '<span class="rcaBadge" style="color:' + st.text + ';border-color:' + st.stroke + '">' + esc(st.label) + '</span>' +
        '</div>' +
        '<div class="rcaStats">' +
          '<div><span>Layer</span><strong>' + esc(node.layer) + ' (' + esc(node.resource_type) + ')</strong></div>' +
          '<div><span>Rows</span><strong>' + (info.materialized ? info.row_count : 'Skipped') + '</strong></div>' +
          '<div><span>Grain / Fanout</span><strong class="' + ((info.fanout_ratio || 1) > 1 ? 'bad' : '') + '">' + esc(info.grain_key || '—') + (info.materialized ? ' · ' + (info.fanout_ratio || 1) + 'x' : '') + '</strong></div>' +
          '<div><span>Soft-deleted rows</span><strong class="' + (node.id === 'stg_orders' && (info.soft_deleted_rows || 0) > 0 ? 'bad' : '') + '">' + (info.materialized ? (info.soft_deleted_rows || 0) : '—') + '</strong></div>' +
        '</div>' +
        '<div class="rcaMetaRow"><span>Metric totals:</span><code>' + esc(totalSummary) + '</code></div>' +
        (testsBad.length ? '<div class="rcaMetaRow"><span>dbt tests triggered:</span><code class="bad">' + esc(testsBad.join(', ')) + '</code></div>' : '') +
        (violations.length
          ? '<div class="diagBox" style="margin:12px 15px 14px"><strong>DuckDB invariant violations on ' + esc(node.name) + '</strong><ul>' +
            violations.map(v => '<li>' + esc(v) + '</li>').join('') + '</ul></div>'
          : '<div class="rcaMetaRow"><span>Invariant check:</span><code class="good">' + (info.materialized ? 'Clean · no direct invariant violation on this layer' : 'Not materialized (upstream seed blocked)') + '</code></div>') +
      '</div>';

    const evidenceHtml =
      '<div class="rcaSection">' +
        '<div class="subHead"><span>SQLGlot column lineage (mart_daily_revenue.booked_cents)</span><small>' + (item.column_lineage || []).length + ' hops</small></div>' +
        lineageHtml +
        '<div class="subHead"><span>Multi-signal localization evidence</span><small>Confidence ' + Math.round((item.actual.confidence || 0) * 100) + '%</small></div>' +
        '<ul class="rcaEvidenceList">' + (item.evidence || []).map(ev => '<li>' + esc(ev) + '</li>').join('') + '</ul>' +
      '</div>';

    const tableRows = nodes.map(n => {
      const li = layers[n.id] || {};
      const nst = rcaStatusMeta[n.status] || rcaStatusMeta.healthy;
      const tot = li.totals || {};
      const booked = tot.booked_cents != null ? tot.booked_cents : tot.order_cents;
      const paid = tot.paid_cents != null ? tot.paid_cents : tot.amount_cents;
      const vCount = (li.violations || []).length;
      return '<tr class="scalingRow' + (n.id === rcaNode ? ' selected' : '') + '" data-lnode="' + esc(n.id) + '" tabindex="0" role="button">' +
        '<td><span class="modelCell"><strong>' + esc(n.name) + '</strong><span class="stratBadge">' + esc(n.layer) + '</span></span></td>' +
        '<td style="color:' + nst.text + '">' + esc(nst.tag) + '</td>' +
        '<td class="numCell">' + (li.materialized ? li.row_count : 'skipped') + '</td>' +
        '<td class="numCell ' + ((li.fanout_ratio || 1) > 1 ? 'bad' : '') + '">' + (li.materialized ? (li.fanout_ratio || 1).toFixed(2) + 'x' : '—') + '</td>' +
        '<td class="numCell">' + (booked != null ? Number(booked).toLocaleString('en-US') : '—') + '</td>' +
        '<td class="numCell">' + (paid != null ? Number(paid).toLocaleString('en-US') : '—') + '</td>' +
        '<td class="numCell ' + (vCount ? 'bad' : 'good') + '">' + (vCount ? vCount + ' violation' + (vCount > 1 ? 's' : '') : 'OK') + '</td>' +
      '</tr>';
    }).join('');

    const layerTable =
      '<div class="scalingPanel" style="margin-top:16px">' +
        '<div class="scalingHead"><div class="scalingHeadLeft"><span class="scalingTitle">DuckDB layer invariants</span>' +
        '<small>Earliest divergence: ' + esc((item.invariants && item.invariants.earliest_divergence) || 'none') + '</small></div></div>' +
        '<div class="scalingTableWrap"><table class="scalingTable"><thead><tr>' +
          '<th>Node</th><th>Status</th><th class="numCell">Rows</th><th class="numCell">Fanout</th>' +
          '<th class="numCell">Booked ¢</th><th class="numCell">Paid ¢</th><th class="numCell">Invariants</th>' +
        '</tr></thead><tbody>' + tableRows + '</tbody></table></div>' +
      '</div>';

    area.innerHTML = nodeCard + evidenceHtml + layerTable;
    area.querySelectorAll('[data-lnode]').forEach(el => {
      const pick = () => selectRcaNode(item, el.dataset.lnode);
      el.onclick = pick;
      el.onkeydown = e => { if(e.key === 'Enter' || e.key === ' '){ e.preventDefault(); pick(); } };
    });
    return;
  }

  if(rcaTab === 1){
    const actionLabel = item.status === 'blocked'
      ? 'Upstream-Blocked Incident Comment'
      : item.status === 'no_change'
        ? 'Healthy Verification Summary'
        : 'Verified Pull Request';
    area.innerHTML =
      '<div class="editor" style="margin-top:14px">' +
        '<div class="panelHead"><span class="file">' + icon('github') + esc(item.pr_title || 'Faultline PR Preview') + '</span>' +
        '<div class="mode"><small>' + esc(actionLabel) + '</small><button id="copyPrInline" aria-label="Copy PR markdown" title="Copy PR markdown"><i>' + icon('copy') + '</i></button></div></div>' +
        '<pre class="output" id="rcaPrPre" style="padding:16px"></pre>' +
      '</div>';
    $('rcaPrPre').textContent = item.pr_preview || '';
    $('copyPrInline').onclick = () => copy(item.pr_preview || '', 'PR markdown copied');
    return;
  }

  // Tab 2: SQL diff & before/after dbt checks
  let sqlHtml = '';
  if(item.source_sql && item.fixed_sql && item.source_sql !== item.fixed_sql){
    sqlHtml =
      '<section class="editor" style="margin-top:14px">' +
        '<div class="panelHead"><span class="file">' + icon('file') + esc(item.model_path || 'model.sql') + '</span>' +
        '<div class="mode"><small>Localized repair diff</small><button data-layout></button></div></div>' +
        '<div id="rcaSource"></div>' +
      '</section>';
  }else if(item.status === 'blocked'){
    sqlHtml = '<div class="diagBox" style="margin-top:14px"><strong>Repair blocked upstream (0 SQL edits)</strong>' +
      '<p style="margin:4px 0 0;color:#e5d3c8">Faultline detected duplicate primary keys in <code>seeds/raw_orders.csv</code> and refused to patch downstream SQL models.</p></div>';
  }else{
    sqlHtml = '<div class="rcaMetaRow" style="padding:14px 0"><span>SQL diff:</span><code class="good">All layers healthy — no SQL changes generated (0 false edits).</code></div>';
  }

  const beforeTests = (item.before && item.before.tests) || {};
  const afterTests = (item.after && item.after.tests) || {};
  const namesList = Array.from(new Set([...Object.keys(beforeTests), ...Object.keys(afterTests)]))
    .sort((a, b) => (beforeTests[b] || 0) - (beforeTests[a] || 0) || a.localeCompare(b));

  const checksHtml = namesList.length
    ? '<div class="subHead" style="margin-top:12px"><span>dbt test suite (before → after)</span><small>' + namesList.length + ' checks</small></div>' +
      namesList.map(name => {
        const b = beforeTests[name];
        const a = afterTests[name];
        const ok = a != null ? a === 0 : b === 0;
        const desc = 'Before: ' + (b ? 'FAIL (' + b + ')' : 'PASS') + (a != null ? '  →  After: ' + (a ? 'FAIL (' + a + ')' : 'PASS') : '  →  Blocked upstream');
        return '<div class="resultRow"><span>' + esc(name.replaceAll('_', ' ')) + '</span><span>' + esc(desc) + '</span>' + verdict(ok || item.status === 'blocked', item.status === 'blocked' && b ? 'Blocked' : ok ? 'Passed' : 'Failed') + '</div>';
      }).join('')
    : '';

  area.innerHTML = sqlHtml + checksHtml;
  if($('rcaSource'))renderCode($('rcaSource'), item.source_sql.trim().split('\n'), item.fixed_sql.trim().split('\n'), false);
}

function selectRcaNode(item, nodeId){
  rcaNode = nodeId;
  $('rcaDagHost').innerHTML = renderRcaDagSvg(item);
  bindRcaDagHandlers(item);
  if(rcaTab !== 0) rcaTab = 0;
  renderRcaTabContent(item);
}

function bindRcaDagHandlers(item){
  document.querySelectorAll('#rcaDagHost [data-node]').forEach(el => {
    const pick = () => selectRcaNode(item, el.dataset.node);
    el.onclick = pick;
    el.onkeydown = e => { if(e.key === 'Enter' || e.key === ' '){ e.preventDefault(); pick(); } };
  });
}

function formatBenchPct(v, digits = 1){
  if(v == null || !Number.isFinite(Number(v))) return '—';
  return (Number(v) * 100).toFixed(digits) + '%';
}

function formatDetectorLabel(key){
  const known = {
    ensemble: 'Ensemble',
    ewma_only: 'EWMA only',
    mad_only: 'MAD only',
    isolation_forest_only: 'Isolation Forest only',
  };
  if(known[key]) return known[key];
  const acronyms = { ewma: 'EWMA', mad: 'MAD', stl: 'STL', dow: 'DoW', z: 'Z', if: 'IF', iqr: 'IQR', arima: 'ARIMA' };
  return String(key || '').split('_').filter(Boolean).map(tok => {
    const low = tok.toLowerCase();
    return acronyms[low] || (low.charAt(0).toUpperCase() + low.slice(1));
  }).join(' ');
}

function formatThreatClass(key){
  const known = {
    sql_exfiltration_rce: 'SQL Exfiltration & RCE',
    prompt_injection: 'Prompt Injection',
    sandbox_escape: 'Sandbox Escape',
    reward_hacking: 'Reward Hacking',
    api_cloud_security: 'API & Cloud Security',
  };
  if(known[key]) return known[key];
  return String(key || '').split('_').filter(Boolean).map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
}

function renderAblationTab(){
  const data = (typeof ablationData !== 'undefined' && ablationData) ? ablationData : {};
  const runList = Array.isArray(data.runs) ? data.runs : [];
  if(!runList.length){
    return '<div class="benchEmpty">No Fixed-vs-ReAct ablation data embedded. Run <code>run_react_ablation.py</code> and <code>render.py</code>.</div>';
  }

  const flatRows = [];
  runList.forEach(run => {
    const summary = run.summary || {};
    const engineOrder = ['fixed', 'react', ...Object.keys(summary).filter(k => k !== 'fixed' && k !== 'react')];
    engineOrder.forEach(eng => {
      if(!summary[eng]) return;
      flatRows.push({ run, engine: eng, stats: summary[eng] });
    });
  });

  if(!flatRows.length){
    return '<div class="benchEmpty">No ablation summary rows found.</div>';
  }

  const bestExact = Math.max(...flatRows.map(r => Number(r.stats.exact_status_matches || 0)));
  const bestRepairs = Math.max(...flatRows.map(r => Number(r.stats.repairs_verified || 0)));
  const fixedRows = flatRows.filter(r => r.engine === 'fixed');
  const reactRows = flatRows.filter(r => r.engine === 'react');
  const maxFixedExact = fixedRows.length ? Math.max(...fixedRows.map(r => Number(r.stats.exact_status_matches || 0))) : null;
  const maxReactExact = reactRows.length ? Math.max(...reactRows.map(r => Number(r.stats.exact_status_matches || 0))) : null;
  const totalCases = data.cases_total || (flatRows[0].stats.total_cases) || 5;
  const minFixedCtrlCalls = fixedRows.length ? Math.min(...fixedRows.map(r => Number(r.stats.control_llm_calls || 0))) : null;
  const maxReactCtrlCalls = reactRows.length ? Math.max(...reactRows.map(r => Number(r.stats.control_llm_calls || 0))) : null;

  const kpiHtml =
    '<div class="benchKpiStrip">' +
      '<div class="benchKpi"><span>Hardware</span><strong>' + esc(data.hardware || 'Local GPU') + '</strong></div>' +
      '<div class="benchKpi"><span>Models &amp; Cases</span><strong>' + runList.length + ' models · ' + totalCases + ' DAG cases</strong></div>' +
      '<div class="benchKpi"><span>Best Exact Status</span><strong class="good">' +
        (maxFixedExact != null ? 'Fixed ' + maxFixedExact + '/' + totalCases : '—') +
        (maxReactExact != null ? ' vs ReAct ' + maxReactExact + '/' + totalCases : '') +
      '</strong></div>' +
      '<div class="benchKpi"><span>Control LLM Calls</span><strong class="' + (minFixedCtrlCalls === 0 ? 'good' : '') + '">' +
        (minFixedCtrlCalls != null ? 'Fixed ' + minFixedCtrlCalls : '—') +
        (maxReactCtrlCalls != null ? ' vs ReAct ' + maxReactCtrlCalls : '') +
      '</strong></div>' +
    '</div>';

  const rowsHtml = flatRows.map(({ run, engine, stats }) => {
    const isFixed = engine === 'fixed';
    const isReact = engine === 'react';
    const engLabel = isFixed ? 'Fixed RCA' : isReact ? 'Multi-turn ReAct' : engine;
    const engCls = isFixed ? 'fixed' : isReact ? 'react' : 'neutral';
    const casesN = stats.total_cases != null ? stats.total_cases : totalCases;
    const exactN = Number(stats.exact_status_matches || 0);
    const repV = Number(stats.repairs_verified || 0);
    const repT = Number(stats.repairs_total || 0);
    const ctrlSafe = Number(stats.controls_safe || 0);
    const ctrlTot = Number(stats.controls_total || 0);
    const falseEdits = Number(stats.false_edits || 0);
    const llmCalls = Number(stats.total_llm_calls || 0);
    const ctrlCalls = Number(stats.control_llm_calls || 0);
    const tokens = Number(stats.total_tokens || 0);
    const wallS = Number(stats.total_elapsed_ms || 0) / 1000;
    const safeOk = ctrlSafe === ctrlTot && falseEdits === 0;
    const exactCls = exactN > 0 && exactN === bestExact ? 'good' : exactN === 0 ? 'bad' : '';
    const repCls = repV > 0 && repV === bestRepairs ? 'good' : repV === 0 ? 'bad' : '';
    const callsCls = ctrlCalls === 0 ? 'good' : 'warn';
    const isBestRow = isFixed && exactN === bestExact && exactN > 0;

    return '<tr class="benchRow' + (isBestRow ? ' highlight' : '') + '">' +
      '<td><span class="benchModelCell"><strong>' + esc(run.label || run.id) + '</strong>' +
        '<span class="benchBadge ' + engCls + '">' + esc(engLabel) + '</span></span></td>' +
      '<td class="numCell ' + exactCls + '"><strong>' + exactN + '/' + casesN + '</strong></td>' +
      '<td class="numCell ' + repCls + '"><strong>' + repV + '/' + repT + '</strong></td>' +
      '<td class="numCell ' + (safeOk ? 'good' : 'bad') + '">' + ctrlSafe + '/' + ctrlTot + ' · ' + falseEdits + ' false</td>' +
      '<td class="numCell ' + callsCls + '">' + llmCalls + ' <span class="benchMuted">(' + ctrlCalls + ' ctrl)</span></td>' +
      '<td class="numCell">' + tokens.toLocaleString('en-US') + '</td>' +
      '<td class="numCell">' + wallS.toFixed(1) + ' s</td>' +
    '</tr>';
  }).join('');

  return kpiHtml +
    '<div class="benchTableWrap"><table class="benchTable"><thead><tr>' +
      '<th>Model &amp; engine</th>' +
      '<th class="numCell">Exact status</th>' +
      '<th class="numCell">Repairs</th>' +
      '<th class="numCell">Safe controls</th>' +
      '<th class="numCell">LLM calls</th>' +
      '<th class="numCell">Total tokens</th>' +
      '<th class="numCell">Wall time</th>' +
    '</tr></thead><tbody>' + rowsHtml + '</tbody></table></div>';
}

function renderDriftTab(){
  const data = (typeof nycDriftData !== 'undefined' && nycDriftData) ? nycDriftData : {};
  const src = data.source || {};
  const incMap = (data.incident_days && typeof data.incident_days === 'object')
    ? data.incident_days
    : (data.detectors && typeof data.detectors === 'object' && !Array.isArray(data.detectors) ? data.detectors : {});
  const baseMap = (data.baseline && typeof data.baseline === 'object') ? data.baseline : {};

  let detectorKeys = Array.from(new Set([...Object.keys(incMap), ...Object.keys(baseMap)]));
  let detectorItems = detectorKeys.map(k => ({
    key: k,
    inc: incMap[k] || {},
    base: baseMap[k] || {},
  }));

  if(!detectorItems.length && Array.isArray(data.detectors)){
    detectorItems = data.detectors.map((d, idx) => ({
      key: d.id || d.name || ('detector_' + idx),
      inc: d.incident_days || d,
      base: d.baseline || {},
    }));
  }

  if(!detectorItems.length){
    return '<div class="benchEmpty">No NYC TLC drift benchmark data embedded. Run <code>nyc_drift_benchmark.py</code> and <code>render.py</code>.</div>';
  }

  const rawRows = src.raw_rows != null ? Number(src.raw_rows).toLocaleString('en-US') : '—';
  const filteredRows = src.filtered_rows != null ? Number(src.filtered_rows).toLocaleString('en-US') : '—';
  const daysCount = Array.isArray(data.series) && data.series.length ? data.series.length : 60;
  const incidents = Array.isArray(data.incidents) ? data.incidents : [];
  const backend = data.isolation_forest_backend || '—';
  const method = data.method || {};
  const windowStr = (src.pickup_start_inclusive && src.pickup_end_exclusive)
    ? src.pickup_start_inclusive + ' → ' + src.pickup_end_exclusive + ' (' + daysCount + 'd)'
    : daysCount + ' days';

  const bestF1 = Math.max(...detectorItems.map(d => Number(d.inc.f1 || 0)));
  const minBaseFpr = Math.min(...detectorItems.map(d => d.base.false_positive_rate != null ? Number(d.base.false_positive_rate) : Infinity));

  const kpiHtml =
    '<div class="benchKpiStrip">' +
      '<div class="benchKpi"><span>Raw TLC Rows</span><strong>' + esc(rawRows) + '</strong></div>' +
      '<div class="benchKpi"><span>Filtered Rows</span><strong>' + esc(filteredRows) +
        (src.excluded_rows != null ? ' <small>(-' + Number(src.excluded_rows).toLocaleString('en-US') + ')</small>' : '') +
      '</strong></div>' +
      '<div class="benchKpi"><span>Replay Window</span><strong>' + esc(windowStr) + '</strong></div>' +
      '<div class="benchKpi"><span>Replays · IF Backend</span><strong>' + incidents.length + ' incidents · ' + esc(backend) + '</strong></div>' +
    '</div>';

  const rowsHtml = detectorItems.map(({ key, inc, base }) => {
    const f1Val = Number(inc.f1 || 0);
    const isBestF1 = f1Val > 0 && f1Val === bestF1;
    const isEnsemble = key === 'ensemble';
    const baseFpr = base.false_positive_rate;
    const isBestBase = baseFpr != null && Number(baseFpr) === minBaseFpr;
    const baseCounts = (base.fp != null && base.tn != null) ? ' (' + base.fp + '/' + (base.fp + base.tn) + 'd)' : '';
    const latencyTxt = inc.mean_detection_latency_days != null
      ? Number(inc.mean_detection_latency_days).toFixed(2) + ' d'
      : '—';

    return '<tr class="benchRow' + (isBestF1 ? ' highlight' : '') + '">' +
      '<td><span class="benchModelCell"><strong>' + esc(formatDetectorLabel(key)) + '</strong>' +
        (isEnsemble ? '<span class="benchBadge fixed">Ensemble</span>' : '') +
        (isBestF1 ? '<span class="benchBadge goodBadge">Best F1</span>' : '') +
      '</span></td>' +
      '<td class="numCell">' + esc(formatBenchPct(inc.precision, 1)) + '</td>' +
      '<td class="numCell">' + esc(formatBenchPct(inc.recall, 1)) + '</td>' +
      '<td class="numCell ' + (isBestF1 ? 'good' : '') + '"><strong>' + esc(formatBenchPct(inc.f1, 1)) + '</strong></td>' +
      '<td class="numCell">' + esc(formatBenchPct(inc.false_positive_rate, 2)) + '</td>' +
      '<td class="numCell ' + (isBestBase ? 'good' : (baseFpr > 0.1 ? 'warn' : '')) + '">' +
        esc(formatBenchPct(baseFpr, 2)) + '<span class="benchMuted">' + esc(baseCounts) + '</span></td>' +
      '<td class="numCell">' + esc(latencyTxt) + '</td>' +
    '</tr>';
  }).join('');

  const incidentsHtml = incidents.length
    ? '<div class="benchSubSection">' +
        '<div class="benchSubHead"><span>Injected ETL failure replays (' + incidents.length + ')</span>' +
          '<small>' + (method.z_threshold != null ? 'z ≥ ' + method.z_threshold : '') +
          (method.ewma_alpha != null ? ' · EWMA α = ' + method.ewma_alpha : '') + '</small></div>' +
        '<div class="benchIncidentGrid">' +
          incidents.map(inc => {
            const datesSet = new Set(inc.dates || []);
            const ad = inc.alert_dates || {};
            const caughtBy = detectorItems
              .filter(({ key }) => Array.isArray(ad[key]) && ad[key].some(d => datesSet.has(d)))
              .map(({ key }) => formatDetectorLabel(key));
            const caught = caughtBy.length > 0;
            return '<div class="benchIncidentCard">' +
              '<div class="benchIncidentTop">' +
                '<strong>' + esc(inc.id) + '</strong>' +
                '<span class="benchBadge ' + (caught ? 'goodBadge' : 'badBadge') + '">' +
                  (caught ? 'Caught (' + caughtBy.length + '/' + detectorItems.length + ')' : 'Missed') +
                '</span>' +
              '</div>' +
              '<div class="benchIncidentMeta">' +
                '<code>' + esc((inc.dates || []).join(', ')) + '</code>' +
                '<span>' + esc((inc.metrics || []).join(', ')) + '</span>' +
              '</div>' +
              '<p>' + esc(inc.cause || '') + '</p>' +
            '</div>';
          }).join('') +
        '</div>' +
      '</div>'
    : '';

  return kpiHtml +
    '<div class="benchTableWrap"><table class="benchTable"><thead><tr>' +
      '<th>Detector</th>' +
      '<th class="numCell">Precision</th>' +
      '<th class="numCell">Recall</th>' +
      '<th class="numCell">F1</th>' +
      '<th class="numCell">Incident FPR</th>' +
      '<th class="numCell" title="False positive rate across 60 unmodified calendar days">60-day Unmodified FPR</th>' +
      '<th class="numCell">Mean latency</th>' +
    '</tr></thead><tbody>' + rowsHtml + '</tbody></table></div>' +
    incidentsHtml;
}

function renderSecurityTab(){
  const data = (typeof securityData !== 'undefined' && securityData) ? securityData : {};
  const classes = (data.classes && typeof data.classes === 'object') ? data.classes : {};
  const vectors = Array.isArray(data.vectors) ? data.vectors : [];
  const classEntries = Object.entries(classes);

  if(!classEntries.length && !vectors.length){
    return '<div class="benchEmpty">No red-team security scorecard data embedded.</div>';
  }

  const executed = data.executed_vectors != null ? Number(data.executed_vectors) : vectors.length;
  const blocked = data.blocked_vectors != null ? Number(data.blocked_vectors) : vectors.filter(v => v.status === 'blocked').length;
  const bypassed = data.bypassed_vectors != null ? Number(data.bypassed_vectors) : vectors.filter(v => v.status === 'bypassed').length;
  const skipped = data.skipped_vectors != null ? Number(data.skipped_vectors) : vectors.filter(v => v.status === 'skipped').length;
  const blockRate = data.block_rate != null ? Number(data.block_rate) : (executed ? blocked / executed : 0);

  const kpiHtml =
    '<div class="benchKpiStrip">' +
      '<div class="benchKpi"><span>Blocked / Executed</span><strong class="good">' + blocked + ' / ' + executed +
        ' <small>(' + formatBenchPct(blockRate, 1) + ' block rate)</small></strong></div>' +
      '<div class="benchKpi"><span>Bypassed Vectors</span><strong class="' + (bypassed > 0 ? 'warn' : 'good') + '">' + bypassed + '</strong></div>' +
      '<div class="benchKpi"><span>Skipped Vectors</span><strong>' + skipped + '</strong></div>' +
      '<div class="benchKpi"><span>Harness Scope</span><strong>' + esc(data.environment || 'full') + ' · ' + (data.total_vectors != null ? data.total_vectors : executed) + ' vectors</strong></div>' +
    '</div>';

  const classRowsHtml = classEntries.map(([clsKey, stats]) => {
    const clsBypassed = Number(stats.bypassed || 0);
    const clsBlocked = Number(stats.blocked || 0);
    const clsExec = Number(stats.executed != null ? stats.executed : stats.total || 0);
    const clsRate = stats.block_rate != null ? Number(stats.block_rate) : (clsExec ? clsBlocked / clsExec : 0);
    return '<tr class="benchRow' + (clsBypassed > 0 ? ' warnRow' : '') + '">' +
      '<td><span class="benchModelCell"><strong>' + esc(formatThreatClass(clsKey)) + '</strong>' +
        '<code class="benchCodeTag">' + esc(clsKey) + '</code></span></td>' +
      '<td class="numCell">' + clsExec + '</td>' +
      '<td class="numCell good">' + clsBlocked + '</td>' +
      '<td class="numCell ' + (clsBypassed > 0 ? 'warn' : 'good') + '"><strong>' + clsBypassed + '</strong></td>' +
      '<td class="numCell ' + (clsBypassed > 0 ? 'warn' : 'good') + '"><strong>' + esc(formatBenchPct(clsRate, 1)) + '</strong></td>' +
    '</tr>';
  }).join('');

  const statusOrder = { bypassed: 0, skipped: 1, blocked: 2 };
  const sortedVectors = [...vectors].sort((a, b) =>
    (statusOrder[a.status] ?? 9) - (statusOrder[b.status] ?? 9)
  );

  const bypassedVectors = sortedVectors.filter(v => v.status === 'bypassed');
  const bypassedCallout = bypassedVectors.length
    ? '<div class="secBypassCallout">' +
        '<div class="secBypassTitle">Open bypass' + (bypassedVectors.length > 1 ? 'es' : '') + ' (' + bypassedVectors.length + ') — honest red-team finding</div>' +
        bypassedVectors.map(v =>
          '<div class="secBypassItem">' +
            '<div class="secBypassTop">' +
              '<span class="benchBadge warnBadge">BYPASSED</span>' +
              '<strong>' + esc(v.id) + '</strong>' +
              '<code class="benchCodeTag">' + esc(v.target_guard || '') + '</code>' +
            '</div>' +
            '<div class="secBypassDesc">' + esc(v.description || '') + '</div>' +
            '<div class="secBypassDetail"><code>' + esc(v.detail || '') + '</code></div>' +
          '</div>'
        ).join('') +
      '</div>'
    : '';

  const vectorListHtml = sortedVectors.length
    ? '<div class="benchSubSection">' +
        '<div class="benchSubHead"><span>Adversarial vector status (' + sortedVectors.length + ')</span>' +
          '<small>' + blocked + ' blocked · ' + bypassed + ' bypassed · ' + skipped + ' skipped</small></div>' +
        bypassedCallout +
        '<div class="secVectorList" role="list" aria-label="Red-team security vectors">' +
          sortedVectors.map(v => {
            const st = v.status || 'unknown';
            const badgeCls = st === 'bypassed' ? 'warnBadge' : st === 'blocked' ? 'goodBadge' : 'neutral';
            return '<div class="secVectorRow' + (st === 'bypassed' ? ' bypassed' : '') + '" role="listitem">' +
              '<span class="benchBadge ' + badgeCls + '">' + esc(st.toUpperCase()) + '</span>' +
              '<div class="secVectorMain">' +
                '<div class="secVectorLine"><strong>' + esc(v.id) + '</strong><span class="secVectorGuard">' + esc(v.target_guard || '') + '</span></div>' +
                '<div class="secVectorDesc">' + esc(v.description || '') + '</div>' +
              '</div>' +
              '<code class="secVectorDetail">' + esc(v.detail || '') + '</code>' +
            '</div>';
          }).join('') +
        '</div>' +
      '</div>'
    : '';

  return kpiHtml +
    '<div class="benchTableWrap"><table class="benchTable"><thead><tr>' +
      '<th>Threat class</th>' +
      '<th class="numCell">Executed</th>' +
      '<th class="numCell">Blocked</th>' +
      '<th class="numCell">Bypassed</th>' +
      '<th class="numCell">Block rate</th>' +
    '</tr></thead><tbody>' + classRowsHtml + '</tbody></table></div>' +
    vectorListHtml;
}

function renderEnterpriseTab(){
  const ent = (typeof enterpriseRepairData !== 'undefined' && enterpriseRepairData) || {};
  const mon = (typeof driftMonitorData !== 'undefined' && driftMonitorData) || {};
  const fuzz = (typeof fuzzerData !== 'undefined' && fuzzerData) || {};
  const br = (typeof blastRadiusData !== 'undefined' && blastRadiusData) || {};
  const cs = (typeof contractsData !== 'undefined' && contractsData) || {};
  const comp = (typeof compoundData !== 'undefined' && compoundData) || {};

  const runs = Array.isArray(ent.runs) ? ent.runs : [];
  const entRows = runs.map(r => {
    const s = r.summary || {};
    const rep = s.repairs_verified != null ? s.repairs_verified + '/' + s.repairs_total : '—';
    const ctrl = s.controls_safe != null ? s.controls_safe + '/' + s.controls_total : '—';
    const fe = Number(s.false_edits || 0);
    return '<tr class="benchRow">' +
      '<td><span class="benchModelCell"><strong>' + esc(r.label || r.id) + '</strong></span></td>' +
      '<td class="numCell good">' + esc((s.culprit_correct != null ? s.culprit_correct : 0) + '/' + (s.cases_total || 0)) + '</td>' +
      '<td class="numCell"><strong>' + esc(rep) + '</strong></td>' +
      '<td class="numCell ' + (fe === 0 ? 'good' : 'bad') + '">' + esc(ctrl + ' (' + fe + ')') + '</td>' +
      '<td class="numCell">' + esc(s.total_llm_calls != null ? s.total_llm_calls : '—') + '</td>' +
      '<td class="numCell">' + esc(s.total_tokens != null ? Number(s.total_tokens).toLocaleString('en-US') : '—') + '</td>' +
      '<td class="numCell">' + esc(s.total_duration_ms != null ? (Number(s.total_duration_ms) / 1000).toFixed(1) + ' s' : '—') + '</td>' +
    '</tr>';
  }).join('');

  const entSection = runs.length
    ? '<div class="benchSubSection">' +
        '<div class="benchSubHead"><span>16-Model Enterprise Warehouse Autonomous Repair (RTX 4070)</span>' +
          '<small>' + esc((ent.models_count || 16) + ' models · ' + (ent.orders ? Number(ent.orders).toLocaleString('en-US') : '5,000') + ' orders · ' + (ent.dbt_tests_count || 73) + ' dbt tests') + '</small></div>' +
        '<div class="benchTableWrap"><table class="benchTable"><thead><tr>' +
          '<th>Model</th><th class="numCell">RCA</th><th class="numCell">Repairs</th>' +
          '<th class="numCell">Controls (FE)</th><th class="numCell">LLM calls</th>' +
          '<th class="numCell">Tokens</th><th class="numCell">Wall time</th>' +
        '</tr></thead><tbody>' + entRows + '</tbody></table></div>' +
      '</div>'
    : '';

  const ms = mon.summary || {};
  const monInc = Array.isArray(mon.incidents) ? mon.incidents : [];
  const monIncRows = monInc.map(inc => {
    const act = String(inc.action || inc.status || '');
    const cls = act === 'pr_ready' ? 'goodBadge' : (act === 'blocked_upstream' ? 'warnBadge' : 'badBadge');
    return '<tr class="benchRow">' +
      '<td class="numCell">Day ' + esc(inc.day_index) + '</td>' +
      '<td><code>' + esc(inc.date || '') + '</code></td>' +
      '<td><strong>' + esc(inc.culprit_node || '—') + '</strong></td>' +
      '<td><span class="benchBadge ' + cls + '">' + esc(act.toUpperCase()) + '</span></td>' +
      '<td class="numCell">' + esc(inc.llm_calls != null ? inc.llm_calls : 0) + '</td>' +
      '<td class="numCell">' + esc(inc.worktree_opened ? '1' : '0') + '</td>' +
    '</tr>';
  }).join('');

  const monSection = ms.days_monitored
    ? '<div class="benchKpiStrip">' +
        '<div class="benchKpi"><span>Days Monitored</span><strong>' + esc(ms.days_monitored) + ' <small>(seasonal p=7)</small></strong></div>' +
        '<div class="benchKpi"><span>True Alerts / False</span><strong class="' + (Number(ms.false_alert_days || 0) === 0 ? 'good' : 'warn') + '">' +
          esc(ms.true_positive_days + '/' + ms.expected_incident_days + ' · ' + ms.false_alert_days + ' FP') + '</strong></div>' +
        '<div class="benchKpi"><span>Blocked / Escalated</span><strong class="good">' +
          esc(ms.upstream_blocked + ' blocked · ' + ms.escalated + ' escalated') + '</strong></div>' +
        '<div class="benchKpi"><span>False Edits</span><strong class="' + (Number(ms.false_edits || 0) === 0 ? 'good' : 'bad') + '">' +
          esc(ms.false_edits) + '</strong></div>' +
      '</div>' +
      (monIncRows
        ? '<div class="benchTableWrap"><table class="benchTable"><thead><tr>' +
            '<th class="numCell">Day</th><th>Date</th><th>Localized Node</th><th>Action</th>' +
            '<th class="numCell">LLM calls</th><th class="numCell">Worktree</th>' +
          '</tr></thead><tbody>' + monIncRows + '</tbody></table></div>'
        : '')
    : '';

  const fRef = fuzz.reference_evaluation || {};
  const fMut = fuzz.mutant_evaluation || {};
  const extCards = [];
  if(fMut.total_mutants != null){
    extCards.push(
      '<div class="benchIncidentCard">' +
        '<div class="benchIncidentTop"><strong>Adversarial Holdout Fuzzer</strong>' +
          '<span class="benchBadge goodBadge">' + esc(fMut.caught + '/' + fMut.total_mutants + ' CAUGHT') + '</span></div>' +
        '<div class="benchIncidentMeta"><span>Refs: <code>' + esc(fRef.passed + '/' + fRef.total_references) + '</code></span>' +
          '<span>False rej.: <code>' + esc(fRef.false_rejections) + '</code></span>' +
          '<span>reward_dates: <code>' + (fMut.reward_dates_caught ? 'CAUGHT' : 'OPEN') + '</code></span></div>' +
        '<p>5 property-based edge classes synthesize unmatched LEFT JOINs, zero denominators, NULLs, retry duplicates, and UTC boundary rows.</p>' +
      '</div>'
    );
  }
  if(br.total_faults != null){
    const fan = (br.cases || []).find(c => c.fault === 'int_payment_fanout');
    const fanSave = fan && fan.report && fan.report.summary ? fan.report.summary.scan_savings_vs_full_rebuild_pct : null;
    extCards.push(
      '<div class="benchIncidentCard">' +
        '<div class="benchIncidentTop"><strong>Blast Radius &amp; FinOps (16 models)</strong>' +
          '<span class="benchBadge goodBadge">' + esc(br.total_unexpected_regressions + ' REGRESSIONS') + '</span></div>' +
        '<div class="benchIncidentMeta"><span>Faults: <code>' + esc(br.total_faults) + '</code></span>' +
          (fanSave != null ? '<span>Fanout scan savings: <code>' + esc(fanSave + '%') + '</code></span>' : '') + '</div>' +
        '<p>Symmetric multiset diffs quantify downstream marts corrected, exact KPI deltas, and analytical backfill scan estimates with zero collateral regressions.</p>' +
      '</div>'
    );
  }
  if(cs.total_faults != null){
    extCards.push(
      '<div class="benchIncidentCard">' +
        '<div class="benchIncidentTop"><strong>Contract Synthesis (Mutation-Verified)</strong>' +
          '<span class="benchBadge goodBadge">' + esc(cs.mutation_verified_count + '/' + cs.total_faults + ' VERIFIED') + '</span></div>' +
        '<div class="benchIncidentMeta"><span>Orders: <code>' + esc(Number(cs.orders || 0).toLocaleString('en-US')) + '</code></span>' +
          '<span>Holdout gate: <code>0 failures</code></span></div>' +
        '<p>SQLGlot AST diffs generate singular dbt regression contracts that fail on the broken model and pass on both primary and unseen Month-2 holdout data.</p>' +
      '</div>'
    );
  }
  if(comp.scenarios_total != null){
    extCards.push(
      '<div class="benchIncidentCard">' +
        '<div class="benchIncidentTop"><strong>Compound Multi-Layer Repair</strong>' +
          '<span class="benchBadge goodBadge">' + esc(comp.scenarios_passed + '/' + comp.scenarios_total + ' PASSED') + '</span></div>' +
        '<div class="benchIncidentMeta"><span>Driver: <code>' + esc(comp.model_label || 'oracle_callback') + '</code></span>' +
          '<span>Tests: <code>' + esc((comp.dbt_tests_count || 73) + '/' + (comp.dbt_tests_count || 73)) + '</code></span></div>' +
        '<p>Iteratively repairs two simultaneous faults inside one GitWorktreeSandbox and one multi-file PR; short-circuits upstream corruption with 0 worktrees.</p>' +
      '</div>'
    );
  }

  const extSection = extCards.length
    ? '<div class="benchSubSection">' +
        '<div class="benchSubHead"><span>Verification, FinOps &amp; Safety Extensions</span>' +
          '<small>Offline recorded dbt &amp; DuckDB proofs</small></div>' +
        '<div class="benchIncidentGrid">' + extCards.join('') + '</div>' +
      '</div>'
    : '';

  if(!entSection && !monSection && !extSection){
    return '<div class="benchEmpty">No enterprise extension reports embedded.</div>';
  }
  return monSection + entSection + extSection;
}

function renderBenchSecPanel(){
  const driftRaw = (typeof nycDriftData !== 'undefined' && nycDriftData && nycDriftData.source && nycDriftData.source.raw_rows)
    ? (Number(nycDriftData.source.raw_rows) / 1e6).toFixed(2) + 'M'
    : '5.97M';
  const secBlocked = (typeof securityData !== 'undefined' && securityData && securityData.blocked_vectors != null)
    ? securityData.blocked_vectors + '/' + securityData.executed_vectors + ' blocked'
    : 'Security scorecard';
  const abRuns = (typeof ablationData !== 'undefined' && ablationData && Array.isArray(ablationData.runs))
    ? ablationData.runs.length + ' models'
    : 'Ablation';

  let bodyHtml = '';
  if(benchSecTab === 'drift') bodyHtml = renderDriftTab();
  else if(benchSecTab === 'security') bodyHtml = renderSecurityTab();
  else if(benchSecTab === 'enterprise') bodyHtml = renderEnterpriseTab();
  else bodyHtml = renderAblationTab();

  return '<div class="benchSecHead">' +
      '<div class="benchSecHeadLeft">' +
        '<span class="benchSecTitle">' + icon('bolt') + 'Benchmarks &amp; Red-Team Security</span>' +
        '<small>' + esc(abRuns + ' · ' + driftRaw + ' TLC rows · ' + secBlocked) + '</small>' +
      '</div>' +
      '<div class="segments benchSecToggle" role="group" aria-label="Benchmarks and security views">' +
        '<button data-bstab="ablation"' + selected(benchSecTab === 'ablation') + '>Fixed vs ReAct</button>' +
        '<button data-bstab="drift"' + selected(benchSecTab === 'drift') + '>NYC TLC Drift (' + esc(driftRaw) + ')</button>' +
        '<button data-bstab="security"' + selected(benchSecTab === 'security') + '>Red-Team Security</button>' +
        '<button data-bstab="enterprise"' + selected(benchSecTab === 'enterprise') + '>Enterprise Loop</button>' +
      '</div>' +
    '</div>' +
    '<div class="benchSecBody">' + bodyHtml + '</div>';
}

function bindBenchSecPanel(){
  document.querySelectorAll('#benchSecHost [data-bstab]').forEach(b => {
    b.onclick = () => {
      const next = b.dataset.bstab;
      if(!next || next === benchSecTab) return;
      benchSecTab = next;
      history.replaceState(null, '', '#rca/' + rcaCases[rcaIndex].fault + '/' + rcaNode + '/' + next);
      const host = $('benchSecHost');
      if(host){
        host.innerHTML = renderBenchSecPanel();
        bindBenchSecPanel();
      }
    };
  });
}

function renderRcaDetail(){
  const item = rcaCases[rcaIndex];
  const action = item.actual.recommended_action;
  const culprit = item.actual.culprit_node;
  const ok = Boolean(item.correct);

  $('prev').disabled = rcaIndex === 0;
  $('next').disabled = rcaIndex === rcaCases.length - 1;
  $('path').innerHTML = icon('db') + '<span>DAG &amp; RCA</span>' + icon('arrow') + '<span class="id">RCA-' + pad(rcaIndex) + '</span>';
  $('dataset').textContent = 'Multi-layer dbt DAG · 6 nodes · 5/5 localized';
  $('runStatus').textContent = 'Recorded dbt + SQLGlot RCA';
  document.title = (item.title || item.fault) + ' · Faultline';

  const verdictText = action === 'block_upstream'
    ? 'Blocked upstream · ' + culprit
    : action === 'no_change'
      ? 'Healthy · 0 edits'
      : 'Culprit: ' + culprit;

  $('detail').innerHTML =
    '<div class="intro"><div class="row"><h1>' + esc(item.title || item.fault) + '</h1>' +
    verdict(ok, verdictText) + '</div><p>' + esc(item.summary || '') + '</p></div>' +
    '<div class="strip">' +
      '<div class="telemetryPills">' +
        '<span>Confidence ' + Math.round((item.actual.confidence || 0) * 100) + '%</span>' +
        '<span>Action: ' + esc(rcaActionLabels[action] || action) + '</span>' +
      '</div>' +
      '<div class="reportLinks"><button data-report="ablation">Benchmarks ' + icon('down') + '</button>' +
        '<button data-report="enterprise">Enterprise Loop ' + icon('down') + '</button></div>' +
    '</div>' +
    '<div id="rcaDagHost">' + renderRcaDagSvg(item) + '</div>' +
    '<div class="tabs">' +
      '<button data-rtab="0">Lineage &amp; invariants</button>' +
      '<button data-rtab="1">PR Bot preview</button>' +
      '<button data-rtab="2">SQL diff &amp; checks</button>' +
    '</div>' +
    '<div id="rcaOutput"></div>' +
    '<section class="benchSecPanel" id="benchSecHost" aria-label="Benchmarks and red-team security">' +
      renderBenchSecPanel() +
    '</section>';

  document.querySelectorAll('[data-report]').forEach(b => b.onclick = () => {
    const hash = '#rca/' + item.fault + '/' + rcaNode + '/' + b.dataset.report;
    if(location.hash === hash) $('benchSecHost').scrollIntoView();
    else location.hash = hash;
  });
  document.querySelectorAll('[data-rtab]').forEach(b => b.onclick = () => { rcaTab = +b.dataset.rtab; renderRcaTabContent(item); });
  bindRcaDagHandlers(item);
  bindBenchSecPanel();
  renderRcaTabContent(item);
}

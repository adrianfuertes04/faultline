// Interactive multi-layer dbt DAG & Root Cause Analysis explorer (offline recorded snapshot).
const rcaCases = (typeof rcaDemo !== 'undefined' && rcaDemo && Array.isArray(rcaDemo.cases))
  ? rcaDemo.cases
  : [];

let rcaIndex = 0, rcaNode = null, rcaTab = 0;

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

function chooseRca(i, nodeId){
  if(!rcaCases.length) return;
  const idx = Math.max(0, Math.min(rcaCases.length - 1, i));
  const fault = rcaCases[idx].fault;
  const hash = nodeId ? '#rca/' + fault + '/' + nodeId : '#rca/' + fault;
  if(location.hash === hash) route();
  else location.hash = hash;
}

function openRca(faultId, nodeId){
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
  renderRcaSidebar();
  renderRcaDetail();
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

  const colHeaders = [
    ['RAW SEEDS', 16 + boxW / 2],
    ['STAGING', 206 + boxW / 2],
    ['INTERMEDIATE', 396 + boxW / 2],
    ['MART', 586 + boxW / 2],
  ].map(([label, cx]) =>
    '<text x="' + cx + '" y="22" text-anchor="middle" fill="#898b95" font-size="10" font-family="GeistMono,monospace" letter-spacing="0.8">' + label + '</text>'
  ).join('');

  const edgesSvg = edges.map(e => {
    const srcPos = rcaNodeCoords[e.source];
    const dstPos = rcaNodeCoords[e.target];
    if(!srcPos || !dstPos) return '';
    const x1 = srcPos.x + boxW;
    const y1 = srcPos.y + boxH / 2;
    const x2 = dstPos.x;
    const y2 = dstPos.y + boxH / 2;
    const mx = (x1 + x2) / 2;
    const srcSt = (nodeMap[e.source] || {}).status || 'healthy';
    const dstSt = (nodeMap[e.target] || {}).status || 'healthy';
    const hot = (srcSt === 'culprit' || srcSt === 'source_corrupted' || srcSt === 'downstream_impacted') && dstSt === 'downstream_impacted';
    const stroke = hot ? (srcSt === 'source_corrupted' ? '#fa8579' : '#ff8552') : '#3e4047';
    const marker = hot ? (srcSt === 'source_corrupted' ? 'url(#rcaArrowBad)' : 'url(#rcaArrowHot)') : 'url(#rcaArrow)';
    return '<path d="M' + x1 + ' ' + y1 + ' C ' + mx + ' ' + y1 + ', ' + mx + ' ' + y2 + ', ' + (x2 - 3) + ' ' + y2 + '" fill="none" stroke="' + stroke + '" stroke-width="' + (hot ? '2' : '1.5') + '" marker-end="' + marker + '"/>';
  }).join('');

  const nodesSvg = nodes.map(n => {
    const pos = rcaNodeCoords[n.id] || { x: 16, y: 44 };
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
      '<svg class="rcaDag" viewBox="0 0 760 220" role="img" aria-label="dbt DAG for ' + esc(item.title || item.fault) + '">' +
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
    const lines = diff(item.source_sql.trim().split('\n'), item.fixed_sql.trim().split('\n'));
    sqlHtml =
      '<section class="editor" style="margin-top:14px">' +
        '<div class="panelHead"><span class="file">' + icon('file') + esc(item.model_path || 'model.sql') + '</span>' +
        '<small>Localized repair diff</small></div>' +
        '<div class="source">' + lines.map(([type, line, old, n]) =>
          '<div class="codeLine ' + type + '"><span class="num old">' + old + '</span><span class="num">' + n +
          '</span><span class="sign">' + (type === 'ins' ? '+' : type === 'del' ? '−' : '') + '</span><code>' +
          highlight(line) + '</code></div>'
        ).join('') + '</div>' +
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

  const casePills = rcaCases.map((c, idx) =>
    '<button data-rcasepill="' + idx + '"' + selected(idx === rcaIndex) + '>' + esc(c.fault) + '</button>'
  ).join('');

  $('detail').innerHTML =
    '<div class="intro"><div class="row"><h1>' + esc(item.title || item.fault) + '</h1>' +
    verdict(ok, verdictText) + '</div><p>' + esc(item.summary || '') + '</p></div>' +
    '<div class="strip">' +
      '<div class="segments suiteSegments">' + casePills + '</div>' +
      '<div class="telemetryPills">' +
        '<span>Confidence ' + Math.round((item.actual.confidence || 0) * 100) + '%</span>' +
        '<span>Action: ' + esc(rcaActionLabels[action] || action) + '</span>' +
      '</div>' +
    '</div>' +
    '<div id="rcaDagHost">' + renderRcaDagSvg(item) + '</div>' +
    '<div class="tabs">' +
      '<button data-rtab="0">Lineage &amp; invariants</button>' +
      '<button data-rtab="1">PR Bot preview</button>' +
      '<button data-rtab="2">SQL diff &amp; checks</button>' +
    '</div>' +
    '<div id="rcaOutput"></div>';

  document.querySelectorAll('[data-rcasepill]').forEach(b => b.onclick = () => chooseRca(+b.dataset.rcasepill));
  document.querySelectorAll('[data-rtab]').forEach(b => b.onclick = () => { rcaTab = +b.dataset.rtab; renderRcaTabContent(item); });
  bindRcaDagHandlers(item);
  renderRcaTabContent(item);
}

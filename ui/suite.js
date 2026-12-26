// Multi-scenario dbt evaluation suite explorer (offline recorded A/B comparison).
let suiteIndex = 0, suiteStrategy = 1, suiteMode = 0, suiteTab = 0;
const suiteLabels = {review:'Verified', no_change:'No change', blocked:'Blocked', failed:'Failed'};

function suiteMatch(item){
  return item.status === item.expected_status;
}

function chooseSuite(i, s = suiteStrategy){
  const list = suites[s].scenarios;
  const hash = '#suite/' + list[i].scenario + '/' + (s ? 'diagnosed' : 'baseline');
  if(location.hash === hash) route();
  else location.hash = hash;
}

function openSuite(id, strat){
  suiteStrategy = strat === 'baseline' ? 0 : 1;
  const list = suites[suiteStrategy].scenarios;
  suiteIndex = list.findIndex(item => item.scenario === id);
  if(suiteIndex < 0) suiteIndex = 1; // Default to late_arrivals (clear A->B win)
  suiteMode = 0;
  suiteTab = 0;
  renderSuiteSidebar();
  renderSuiteDetail();
}

function renderSuiteSidebar(){
  const list = suites[suiteStrategy].scenarios;
  $('rail').innerHTML =
    '<div class="heading"><h2>dbt Eval Suite</h2><button id="hideRail" aria-label="Close list">' + icon('x') + '</button></div>' +
    '<div class="caseGrid labels"><span>Scenario</span><span title="Baseline prompt">A</span><span title="AST + cardinality">B</span></div>' +
    '<div id="suiteList"></div><div class="summary"><div id="suiteScores"></div></div>';
  $('hideRail').onclick = () => $('rail').classList.remove('open');
  list.forEach((item, i) => {
    const b = document.createElement('button');
    b.className = 'case caseGrid' + (suiteIndex === i ? ' selected' : '');
    b.setAttribute('aria-pressed', String(suiteIndex === i));
    b.innerHTML = '<span class="id">' + pad(i) + '</span><span class="name">' + esc(item.title) + '</span>' +
      suites.map(st => mark(suiteMatch(st.scenarios[i]))).join('');
    b.onclick = () => chooseSuite(i);
    b.querySelectorAll('.mark').forEach((el, s) => {
      el.title = (s ? 'Diagnosed' : 'Baseline') + ': ' + suiteLabels[suites[s].scenarios[i].status];
      if(s === suiteStrategy) el.classList.add('picked');
      el.onclick = ev => { ev.stopPropagation(); chooseSuite(i, s); };
    });
    $('suiteList').append(b);
  });
  suites.forEach((st, s) => {
    const sc = st.scorecard;
    const passedTotal = sc.repairs_verified + sc.controls_safe;
    $('suiteScores').insertAdjacentHTML('beforeend',
      '<button class="score" data-sscore="' + s + '">' +
      (s ? 'B · Diagnosed' : 'A · Baseline') +
      '<small>' + sc.repairs_verified + '/' + sc.repairs_total + ' · ' + sc.false_edits + ' false</small></button>' +
      '<div class="meter suiteMeter ' + (s === suiteStrategy ? 'active' : '') + '">' +
      st.scenarios.map((_, i) => '<span class="' + (i < passedTotal ? 'filled' : '') + '"></span>').join('') + '</div>');
  });
  document.querySelectorAll('[data-sscore]').forEach(b => b.onclick = () => chooseSuite(suiteIndex, +b.dataset.sscore));
}

function renderSuiteSource(item){
  const attempts = item.attempts || [];
  const last = attempts.at(-1);
  const proposed = last ? (last.candidate || last.proposal.sql) : item.source_sql;
  const before = item.source_sql.trim().split('\n');
  const after = proposed.trim().split('\n');
  const hasEdit = attempts.length > 0;
  const plain = !hasEdit || suiteMode === 1;
  const lines = plain ? after.map((line, i) => ['', line, '', i + 1]) : diff(before, after);
  $('suiteSource').className = 'source' + (plain ? ' plain' : '');
  $('suiteSource').innerHTML = lines.map(([type, line, old, n]) =>
    '<div class="codeLine ' + type + '"><span class="num old">' + old + '</span><span class="num">' + n +
    '</span><span class="sign">' + (type === 'ins' ? '+' : type === 'del' ? '−' : '') + '</span><code>' +
    highlight(line) + '</code></div>'
  ).join('');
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
  const list = suites[suiteStrategy].scenarios;
  const item = list[suiteIndex];
  const sc = suites[suiteStrategy].scorecard;
  const t = item.telemetry;
  const ok = suiteMatch(item);
  $('prev').disabled = suiteIndex === 0;
  $('next').disabled = suiteIndex === list.length - 1;
  $('path').innerHTML = icon('db') + '<span>dbt Eval Suite</span>' + icon('arrow') + '<span class="id">SC-' + pad(suiteIndex) + '</span>';
  $('dataset').textContent = 'Frozen prompt ' + sc.prompt_version + ' · 6 scenarios · 0 false edits';
  $('runStatus').textContent = 'RTX 4070 GPU recording';
  document.title = item.title + ' · Faultline';

  const findings = (item.before && item.before.findings) || [];
  const findingsHtml = findings.length
    ? '<div class="diagBox"><strong>Automated AST &amp; cardinality diagnosis</strong><ul>' +
      findings.map(f => '<li>' + esc(f) + '</li>').join('') + '</ul></div>'
    : '';
  const hasEdit = (item.attempts || []).length > 0;
  const modelFile = item.scenario === 'late_arrivals' ? 'daily_settlements.sql'
    : item.scenario === 'incremental_backfill' ? 'daily_gmv.sql'
    : item.scenario === 'refund_leakage' ? 'net_revenue.sql' : 'channel_revenue.sql';

  $('detail').innerHTML =
    '<div class="intro"><div class="row"><h1>' + esc(item.title) + '</h1>' +
    verdict(ok, suiteLabels[item.status] + (item.category === 'repair' ? '' : ' · safe control')) +
    '</div><p>' + esc(item.summary) + '</p></div>' +
    '<div class="strip">' +
      '<div class="segments">' +
        '<button data-sstrat="0"' + selected(!suiteStrategy) + '>A · Baseline (' + suites[0].scorecard.repairs_verified + '/4)</button>' +
        '<button data-sstrat="1"' + selected(suiteStrategy) + '>B · AST + cardinality (' + suites[1].scorecard.repairs_verified + '/4)</button>' +
      '</div>' +
      '<div class="telemetryPills">' +
        '<span>' + t.prompt_tokens + ' in / ' + t.completion_tokens + ' out tok</span>' +
        '<span>' + (t.decoding_ms / 1000).toFixed(2) + ' s decode</span>' +
        '<span>' + (t.duration_ms / 1000).toFixed(1) + ' s wall</span>' +
      '</div>' +
    '</div>' +
    findingsHtml +
    '<section class="editor"><div class="panelHead"><span class="file">' + icon('file') + modelFile + '</span><div class="mode">' +
    (hasEdit ? '<button data-smode="0">Diff</button><button data-smode="1">SQL</button>' : '') +
    '<button id="suiteCopy" aria-label="Copy SQL" title="Copy SQL"><i>' + icon('copy') + '</i></button></div></div>' +
    '<div id="suiteSource"></div><div class="editorFoot"><span>' + icon('bolt') +
    (hasEdit ? t.attempts + (t.attempts === 1 ? ' attempt' : ' attempts') + ' · ' + t.total_tokens + ' tokens' : '0 LLM calls · 0 tokens') +
    '</span><span>' + icon('clock') + (t.duration_ms / 1000).toFixed(2) + ' s</span><span class="right">Expected: ' + esc(item.expected_status) + '</span></div></section>' +
    '<div class="tabs"><button data-stab="0">dbt checks</button><button data-stab="1">Attempts &amp; SQL</button><button data-stab="2">Git patch</button></div>' +
    '<div id="suiteOutput"></div>';

  document.querySelectorAll('[data-sstrat]').forEach(b => b.onclick = () => chooseSuite(suiteIndex, +b.dataset.sstrat));
  document.querySelectorAll('[data-smode]').forEach(b => b.onclick = () => { suiteMode = +b.dataset.smode; renderSuiteSource(item); });
  document.querySelectorAll('[data-stab]').forEach(b => b.onclick = () => { suiteTab = +b.dataset.stab; renderSuiteOutput(item); });
  $('suiteCopy').onclick = () => {
    const last = (item.attempts || []).at(-1);
    copy(last ? (last.candidate || last.proposal.sql) : item.source_sql, 'SQL copied');
  };
  renderSuiteSource(item);
  renderSuiteOutput(item);
}

const $ = id => document.getElementById(id);
const paths = {
  code:'m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16',
  alert:'M10 4 2 18q-1 2 2 2h16q3 0 2-2L14 4q-2-3-4 0M12 9v4m0 3v.2',
  suite:'M9 5h12M9 12h12M9 19h12M2 5l1 1 2-3M2 12l1 1 2-3M2 19l1 1 2-3',
  graph:'M9 2h6v5H9zM2 17h6v5H2zm14 0h6v5h-6zM12 7v5m-7 5v-5h14v5',
  pulse:'M2 12h5l3-9 4 18 3-9h5',
  split:'M3 4h18v16H3zM12 4v16', unified:'M3 4h18v16H3zM3 12h18',
  terminal:'m4 6 6 6-6 6m9 0h7',
  layers:'m2 7 10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',
  check:'m5 12 4 4L19 6',
  up:'m6 15 6-6 6 6', down:'m6 9 6 6 6-6', x:'M6 6l12 12M6 18 18 6',
  external:'M6 18 18 6M6 6h12v12', arrow:'m9 6 6 6-6 6',
  book:'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
  github:'M9 22v-3c-4 1-4-2-6-2m12 5v-4c0-1-.3-1.6-.9-2 3.2-.4 6.4-1.6 6.4-7a5.6 5.6 0 0 0-1.5-4c.3-1 .3-2 0-3-1 0-2.6.4-4 1.5a15 15 0 0 0-6 0C7.6 2.4 6 2 5 2c-.3 1-.3 2 0 3a5.6 5.6 0 0 0-1.5 4c0 5.4 3.2 6.6 6.4 7-.6.4-.9 1-.9 2v3',
  chip:'M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3m7 4h-3m3 6h-3M9 19v3m6-3v3M5 9H2m3 6H2',
  link:'M10 13a5 5 0 0 0 7 0l4-4a5 5 0 0 0-7-7l-2 2M14 11a5 5 0 0 0-7 0l-4 4a5 5 0 0 0 7 7l2-2',
  list:'M3 5h2m4 0h12M3 12h2m4 0h12M3 19h2m4 0h12',
  clock:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM12 6v6l4 2',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6',
  db:'M3 6c0-5 18-5 18 0S3 11 3 6Zm0 0v12c0 5 18 5 18 0V6M3 12c0 5 18 5 18 0',
  file:'M6 2h8l5 5v15H5V2ZM14 2v6h5M8 13h8m-8 4h5',
  copy:'M8 8h13v13H8zM15 5V3H3v12h2',
  download:'M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5',
  pass:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM8 12l3 3 5-6',
  fail:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM9 9l6 6m-6 0 6-6',
  bolt:'M13 2 4 14h7l-1 8 10-13h-8z'
};
function icon(name){
  return '<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="'+paths[name]+'"/></svg>';
}
document.querySelectorAll('[data-icon]').forEach(n=>n.innerHTML=icon(n.dataset.icon));
const esc = s => String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const pad = i => String(i+1).padStart(2,'0');
const selected = yes => ' aria-pressed="'+Boolean(yes)+'"';
const mark = ok => '<i class="mark '+(ok?'good':'bad')+'">'+icon(ok?'check':'x')+'</i>';
const verdict = (ok,text) => '<span class="verdict '+(ok?'good':'bad')+'">'+mark(ok)+esc(text || (ok?'Passed':'Failed'))+'</span>';
const names = ['Total charges','Cash trips','Missing rider counts','Destination coverage','Origin vs destination','Refund handling','Distance interval','Tip fraction','Missing values','AND / OR precedence','Tipping share','Fare per mile'];
const fixed = checkout.patch.split('\n').filter(l=>l.startsWith('+')&&!l.startsWith('+++')).map(l=>l.slice(1)).join('\n');
const stages = [
 ['Incident',checkout.before,checkout.source,'Two channels overstate bookings','A split payment and a refund each cause an order to be counted twice. The six orders total 47,500 cents.'],
 ['First proposal',checkout.attempts[0].result,checkout.attempts[0].proposal.sql,'One row per order breaks the report','The first rewrite still double-counts bookings. Grouping by order also creates several rows per channel.'],
 ['Guided repair',checkout.after,fixed,'Aggregate payments before joining','A rule narrows the retry to the payments subquery. Each order now joins to a single total, including refunds. Unpaid orders stay in the report.'],
 ['Holdout',checkout.holdout,fixed,'Verified on a second dataset','The same SQL passes on four new orders, including equal amounts, a refund, three installments and a channel without payments.']
];
let dbt=false, suiteView=false, rcaView=false, index=6, strategy=1, attempt=1, stage=0, tab=0, mode=0, toast;
const current = ()=>runs[strategy].cases[index];
const passed = a=>a.passed && a.holdout;
const testCount = r=>Object.values(r.tests).filter(v=>v===0).length;
function route(){
  const [page,id,s,a]=location.hash.slice(1).split('/');
  const runnerPage=page==='runner'||(!page && localServer);
  suiteView=page==='suite';
  rcaView=page==='rca';
  stopTracking();
  document.body.classList.toggle('runnerPage',runnerPage);
  $('rail').classList.remove('open');
  $('runLink').setAttribute('aria-current',runnerPage?'page':'false');
  $('suiteLink').setAttribute('aria-current',suiteView?'page':'false');
  if($('rcaLink'))$('rcaLink').setAttribute('aria-current',rcaView?'page':'false');
  $('runStatus').textContent='Recorded runs';
  dbt=page==='checkout';
  $('modelName').hidden=suiteView||rcaView||runnerPage;
  document.body.classList.toggle('benchmarkPage',!dbt&&!suiteView&&!rcaView&&!runnerPage);
  if(runnerPage){
    $('benchLink').setAttribute('aria-current','false');
    $('dbtLink').setAttribute('aria-current','false');
    openRunner(id);
    return;
  }
  if(suiteView){
    $('benchLink').setAttribute('aria-current','false');
    $('dbtLink').setAttribute('aria-current','false');
    openSuite(id,s,a);
    return;
  }
  if(rcaView){
    $('benchLink').setAttribute('aria-current','false');
    $('dbtLink').setAttribute('aria-current','false');
    openRca(id,s,a);
    return;
  }
  if(dbt){
    stage=['incident','first','repair','holdout'].indexOf(id);
    if(stage<0)stage=0;
    mode=stage?0:1;
  }else{
    index=runs[0].cases.findIndex(c=>c.id===id);
    if(index<0)index=6;
    strategy=s==='retry'?0:1;
    attempt=Number.isInteger(+a)&&current().attempts[+a-1]?+a-1:current().attempts.length-1;
    mode=0;
  }
  tab=0;
  $('benchLink').setAttribute('aria-current',dbt?'false':'page');
  $('dbtLink').setAttribute('aria-current',dbt?'page':'false');
  $('rail').classList.remove('open');
  sidebar();
  detail();
}
function choose(i,s=strategy,a){
  const hash=dbt?'#checkout/'+['incident','first','repair','holdout'][i]:
    '#benchmark/'+runs[s].cases[i].id+'/'+(s?'profile':'retry')+'/'+(a===undefined?runs[s].cases[i].attempts.length:a+1);
  if(location.hash===hash)route();else location.hash=hash;
}
function move(delta){
  if(document.body.classList.contains('runnerPage'))return;
  if(suiteView){
    const active = typeof suiteRuns !== 'undefined' ? suiteRuns[suiteStrategy] : suites[suiteStrategy];
    const next=suiteIndex+delta;
    if(active&&next>=0&&next<active.scenarios.length)chooseSuite(next);
    return;
  }
  if(rcaView){
    const next=rcaIndex+delta;
    if(typeof rcaCases !== 'undefined' && next>=0 && next<rcaCases.length)chooseRca(next);
    return;
  }
  const i=(dbt?stage:index)+delta;
  if(i>=0&&i<(dbt?stages:names).length)choose(i);
}
function sidebar(){
  $('rail').innerHTML='<div class="heading"><h2>'+(dbt?'Checkout trace':'Test cases <small>'+names.length+'</small>')+'</h2><button id="hideRail" aria-label="Close list">'+icon('x')+'</button></div>';
  $('hideRail').onclick=()=>$('rail').classList.remove('open');
  if(dbt){
    const steps=document.createElement('div');
    steps.innerHTML=stages.map(([label,r],i)=>'<button class="sideStage '+(stage===i?'selected':'')+'"'+selected(stage===i)+'><span class="id">'+pad(i)+'</span><span>'+label+'<small>'+testCount(r)+' of 9 checks passed</small></span>'+mark(testCount(r)===9)+'</button>').join('');
    Array.from(steps.children).forEach((el,i)=>el.onclick=()=>choose(i));
    $('rail').append(steps);
    $('rail').insertAdjacentHTML('beforeend','<div class="summary"><a class="download" download="checkout.patch" href="data:text/plain;charset=utf-8,'+encodeURIComponent(checkout.patch)+'">'+icon('download')+'Download verified patch</a></div>');
    return;
  }
  $('rail').insertAdjacentHTML('beforeend','<label class="search">'+icon('search')+'<input id="filter" type="search" aria-label="Search cases" placeholder="Search cases"><kbd>/</kbd></label><div class="caseGrid labels"><span>Case</span><span title="Retry only">A</span><span title="Profile + rewrite">B</span></div><div id="cases"></div><div class="summary"><div id="scores"></div></div>');
  function filter(){
    const term=$('filter').value.toLowerCase().trim();
    $('cases').replaceChildren();
    names.forEach((name,i)=>{
      if(!(pad(i)+' '+name+' '+runs[0].cases[i].id).toLowerCase().includes(term))return;
      const b=document.createElement('button');
      b.className='case caseGrid'+(index===i?' selected':'');
      b.setAttribute('aria-pressed',String(index===i));
      b.innerHTML='<span class="id">'+pad(i)+'</span><span class="name">'+name+'</span>'+runs.map(r=>mark(r.cases[i].solved)).join('');
      const results=runs.map((r,s)=>(s?'Profile':'Retry')+(r.cases[i].solved?' passed':' failed'));
      b.setAttribute('aria-label',name+', '+results.join(', '));
      b.onclick=()=>choose(i);
      b.querySelectorAll('.mark').forEach((e,s)=>{
        e.title=results[s];
        if(s===strategy)e.classList.add('picked');
        e.onclick=ev=>{ev.stopPropagation();choose(i,s)};
      });
      $('cases').append(b);
    });
    if(!$('cases').children.length)$('cases').innerHTML='<p>No matching cases</p>';
  }
  $('filter').oninput=filter;
  $('filter').onkeydown=e=>{
    if(e.key==='Enter')$('cases').querySelector('button')?.click();
    if(e.key==='Escape'){$('filter').value='';filter();$('filter').blur()}
  };
  filter();
  $('scores').innerHTML='<div class="scoreLabel">Cases solved</div>';
  runs.forEach((r,s)=>{
    const count=r.cases.filter(c=>c.solved).length;
    $('scores').insertAdjacentHTML('beforeend','<button class="score" data-score="'+s+'">'+(s?'B · Profile + rewrite':'A · Retry only')+'<small>'+count+' / 12</small></button><div class="meter '+(s===strategy?'active':'')+'">'+names.map((_,i)=>'<span class="'+(i<count?'filled':'')+'"></span>').join('')+'</div>');
  });
  document.querySelectorAll('[data-score]').forEach(b=>b.onclick=()=>choose(index,+b.dataset.score));
}

// Align lines, then highlight changed spans inside each replacement.
function diff(a,b){
  const costs=Array.from({length:a.length+1},()=>Array(b.length+1).fill(0));
  for(let i=a.length-1;i>=0;i--)
    for(let j=b.length-1;j>=0;j--)
      costs[i][j]=a[i]===b[j]?1+costs[i+1][j+1]:Math.max(costs[i+1][j],costs[i][j+1]);
  const rows=[];
  let i=0,j=0;
  while(i<a.length||j<b.length){
    if(i<a.length&&j<b.length&&a[i]===b[j])rows.push(['',a[i],++i,++j]);
    else if(j===b.length||(i<a.length&&costs[i+1][j]>=costs[i][j+1]))rows.push(['del',a[i],++i,'']);
    else rows.push(['ins',b[j],'',++j]);
  }
  return rows;
}
function format(sql){
  if(dbt)return sql.trim().split('\n');
  return sql.trim().replace(/\s+/g,' ').replace(/ (FROM|WHERE|GROUP BY) /gi,'\n$1 ').split('\n');
}
function highlight(line){
  return line.split(/\b(SELECT|AS|GROUP BY|WHERE|FROM|DISTINCT|AND|OR|IS|BETWEEN|NOT|NULL|IN|CASE|WHEN|THEN|ELSE|END|LEFT JOIN|ON|COUNT|AVG|SUM|COALESCE|ABS|\d+)\b/gi).map((token,i)=>{
    const cls=/^\d/.test(token)?'literal':/^(count|avg|sum|coalesce|abs)$/i.test(token)?'fn':'kw';
    return i%2?'<span class="'+cls+'">'+token+'</span>':esc(token);
  }).join('');
}
function intraline(line,other){
  const parts=s=>s.split(/(\b|\s+|[(),])/).filter(Boolean);
  return diff(parts(line),parts(other)).map(([type,t])=>type==='ins'?'':type==='del'?'<mark>'+highlight(t)+'</mark>':highlight(t)).join('');
}
// Pair removals with additions inside each hunk. Empty cells keep both panes
// aligned even when a long line wraps or a proposal changes the line count.
function pairChanges(lines){
  const rows=[];
  let removed=[],added=[];
  function flush(){
    for(let i=0;i<Math.max(removed.length,added.length);i++)rows.push([removed[i],added[i]]);
    removed=[];added=[];
  }
  for(const line of lines){
    if(line[0]==='del')removed.push(line);
    else if(line[0]==='ins')added.push(line);
    else{flush();rows.push([line,line])}
  }
  flush();
  return rows;
}
const wideDiff=matchMedia('(min-width: 1140px)');
const redrawCode=new WeakMap();
let preferSplit=true;
wideDiff.addEventListener('change',()=>{
  document.querySelectorAll('.source').forEach(el=>redrawCode.get(el)?.());
});
function source(){
  const normalize=dbt&&!mode;
  const before=format(dbt?(normalize?checkout.display[0]:checkout.source):current().broken);
  const after=format(dbt?(normalize?checkout.display[stage]:stages[stage][2]):current().attempts[attempt].sql);
  renderCode($('source'),before,after,Boolean(mode),!dbt);
  document.querySelectorAll('[data-mode]').forEach(b=>b.setAttribute('aria-pressed',String(+b.dataset.mode===mode)));
}
function renderCode(target,before,after,plain,inline=false){
  const lines=plain?after.map((line,i)=>['',line,'',i+1]):diff(before,after);
  const split=!plain&&wideDiff.matches&&preferSplit;
  const pairs=pairChanges(lines);
  function cell(row,other,right){
    if(!row)return '<div class="spacer"></div>';
    const [type,line,old,n]=row;
    const numbers=split?'<span class="num">'+(right?n:old)+'</span>':
      '<span class="num old">'+old+'</span><span class="num">'+n+'</span>';
    const content=inline&&type&&other?intraline(line,other[1]):highlight(line);
    return '<div class="codeLine '+type+'">'+numbers+'<span class="sign">'+
      (type==='ins'?'+':type==='del'?'−':'')+'</span><code>'+content+'</code></div>';
  }
  target.className='source'+(plain?' plain':split?' split':'');
  if(split){
    target.innerHTML='<div class="paneTitle">Original</div><div class="paneTitle">Proposal</div>'+
      pairs.map(([left,right])=>cell(left,right,false)+cell(right,left,true)).join('');
  }else{
    const mates=new Map();
    for(const [left,right] of pairs)if(left&&right){mates.set(left,right);mates.set(right,left)}
    target.innerHTML=lines.map(row=>cell(row,mates.get(row))).join('');
  }
  const editor=target.closest('.editor');
  const layout=editor.querySelector('[data-layout]');
  const stats=editor.querySelector('.stats');
  if(layout){
    const redraw=()=>renderCode(target,before,after,plain,inline);
    redrawCode.set(target,redraw);
    layout.hidden=plain||!wideDiff.matches;
    layout.innerHTML=icon(split?'unified':'split');
    layout.title=split?'Switch to unified diff':'Switch to split diff';
    layout.setAttribute('aria-label',layout.title);
    layout.onclick=()=>{preferSplit=!preferSplit;redraw()};
  }
  if(stats){
    stats.innerHTML=plain?'':'<span class="good">+'+lines.filter(l=>l[0]==='ins').length+
      '</span><span class="bad">−'+lines.filter(l=>l[0]==='del').length+'</span>';
  }
}

function output(){
  const area=$('output');
  const r=stages[stage][1], c=current(), a=c.attempts[attempt];
  document.querySelectorAll('[data-tab]').forEach(b=>b.setAttribute('aria-pressed',String(+b.dataset.tab===tab)));
  function result(label,description,ok){
    return '<div class="resultRow"><span>'+esc(label)+'</span><span>'+esc(description)+'</span>'+verdict(ok)+'</div>';
  }
  if(tab===0){
    if(dbt){
      area.innerHTML=Object.entries(r.tests).sort((a,b)=>b[1]-a[1]).map(([test,n])=>
        result(test.startsWith('relationships')?'Relationship':test.startsWith('unique')?'Unique key':test.startsWith('not_null')?'Required':'Reconciliation',
        (test.startsWith('relationships')?'Payments reference orders':test.replaceAll('_',' '))+(n?' · '+n+' failed rows':''),!n)).join('');
    }else{
      area.innerHTML=result('Original · Jan',c.initial,false)+result('Retry set · Jan',a.feedback,a.passed)+result('Holdout · Feb',a.holdout_report,a.holdout);
    }
    return;
  }
  const pre=document.createElement('pre');
  pre.className='output';
  if(dbt)pre.textContent=tab===2?checkout.patch:stage===0?'Source model\n\n'+checkout.source:checkout.attempts[Math.min(stage,2)-1].proposal.raw;
  else if(tab===1)pre.textContent=a.raw;
  else pre.textContent=(attempt?'Previous test feedback\n'+c.attempts[attempt-1].feedback+'\n\n':'')+(attempt&&strategy?runs[1].context:'No column profile was supplied for this attempt.');
  area.replaceChildren(pre);
}
function detail(){
  const c=current(), a=c.attempts[attempt], [,r,,title,reason]=stages[stage];
  const ok=dbt?testCount(r)===9:passed(a);
  const number=dbt?stage:index;
  $('prev').disabled=number===0;$('next').disabled=number===(dbt?stages:names).length-1;
  $('path').innerHTML=icon('db')+'<span>'+(dbt?'Checkout':'NYC Yellow Taxi')+'</span>'+icon('arrow')+'<span class="id">'+(dbt?'STEP '+pad(stage):'SQL-'+pad(index))+'</span>';
  $('dataset').textContent=dbt?'Synthetic checkout · DuckDB':'Jan–Feb 2024 · 5,972,150 trips';
  const tries=c.attempts.map((v,j)=>'<button data-try="'+j+'"'+selected(j===attempt)+'>'+mark(passed(v))+'Try '+(j+1)+'</button>');
  const controls=dbt?'<div class="values">'+[['Booked',r.booked],['Expected',r.expected_booked],['Paid',r.paid]].map(([label,n],i)=>'<div><span>'+label+' · cents</span><strong class="'+(!i?(r.booked===r.expected_booked?'good':'bad'):'')+'">'+n.toLocaleString('en-US')+'</strong></div>').join('')+'</div>':
    '<div class="segments"><button data-strategy="0"'+selected(!strategy)+'><b>A</b>Retry only</button><button data-strategy="1"'+selected(strategy)+'><b>B</b>Profile + rewrite</button></div>';
  const labels=dbt?['dbt checks',stage?'Model output':'Source','Git patch']:['Verification','Model output','Context'];
  const meta=dbt?(stage===0?'Original model':stage===3?'Unseen inputs':stage===1?'Full model':'Payments subquery'):a.tokens+' output tokens';
  const timing=dbt?(stage===1||stage===2?checkout.attempts[stage-1].proposal.ms:0):a.ms;
  const name=dbt?'channel_revenue.sql':c.id+'.sql';
  const heading=dbt?title:names[index];
  document.title=heading+' · Faultline';
  $('detail').innerHTML='<div class="intro"><div class="brief"><div class="row"><h1>'+heading+'</h1>'+verdict(ok,dbt?testCount(r)+'/9 passed':ok?'Verified':'Failed')+'</div><p>'+esc(dbt?reason:c.contract)+'</p></div></div>'+
    (dbt?controls:'<div class="strip">'+controls+'<div class="tries">'+tries.join('')+'</div></div>')+
    '<section class="editor"><div class="panelHead"><span class="file">'+icon('file')+name+'<span class="stats"></span></span><div class="mode">'+
    (dbt&&!stage?'':'<button data-mode="0">Diff</button><button data-mode="1">SQL</button><button data-layout></button>')+
    '<button id="copy" aria-label="Copy SQL" title="Copy SQL"><i>'+icon('copy')+'</i></button></div></div>'+
    '<div id="source"></div><div class="editorFoot"><span>'+icon('bolt')+meta+'</span>'+
    (timing?'<span>'+icon('clock')+(timing/1000).toFixed(2)+' s</span>':'')+'<span class="right">'+icon('db')+'DuckDB</span></div></section>'+
    '<div class="tabs">'+labels.map((l,i)=>'<button data-tab="'+i+'">'+icon(['suite','terminal','layers'][i])+l+'</button>').join('')+'</div><div id="output"></div>';
  if(!dbt)$('detail').querySelector('.intro').append(taxiSkyline());
  const bind=(attr,fn)=>document.querySelectorAll('[data-'+attr+']').forEach(b=>b.onclick=()=>fn(+b.dataset[attr]));
  bind('strategy',s=>choose(index,s));bind('try',t=>choose(index,strategy,t));
  bind('mode',value=>{mode=value;source()});bind('tab',value=>{tab=value;output()});
  $('copy').onclick=()=>copy(dbt?stages[stage][2]:a.sql,'SQL copied');
  source();output();
}
async function copy(value,success){
  try{await navigator.clipboard.writeText(value);$('notice').textContent=success}
  catch{window.prompt('Copy to clipboard',value);return}
  clearTimeout(toast);toast=setTimeout(()=>$('notice').textContent='',1800);
}
$('info').onclick=()=>$('method').showModal();
$('close').onclick=()=>$('method').close();
$('prev').onclick=()=>move(-1);$('next').onclick=()=>move(1);
$('share').onclick=()=>copy(location.href,'Link copied');
$('browse').onclick=()=>$('rail').classList.add('open');
document.addEventListener('click',e=>{
  if(!e.target.closest('#browse,aside'))$('rail').classList.remove('open');
});
document.addEventListener('keydown',e=>{
  if(e.ctrlKey||e.altKey||e.metaKey||$('method').open||e.target.matches('input'))return;
  if(e.key==='Escape')$('rail').classList.remove('open');
  if(e.key==='j'||e.key==='k')move(e.key==='j'?1:-1);
  if(e.key==='/'&&$('filter')){
    e.preventDefault();
    if(innerWidth<=880)$('rail').classList.add('open');
    $('filter').focus();
  }
});
window.addEventListener('hashchange',()=>{window.scrollTo(0,0);route()});
route();

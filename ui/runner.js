// Static exports only read the bundled recording. The server opts in on the root element.
const localServer = document.documentElement.dataset.local === 'true';
const nodeLabels = {
  diagnose:'Build & diagnose', predict:'Generate SQL', validate:'Parse SQL',
  verify:'Test candidate', guided_retry:'Guided retry', retry:'Retry SQL',
  holdout_check:'Test holdout', review:'Prepare patch', no_change:'No changes',
  blocked:'Blocked (source)', failed:'Failed'
};
const outcomes = {review:'Verified', no_change:'No change', blocked:'Blocked', failed:'Failed', interrupted:'Interrupted', running:'Running'};
let generation=0, refreshTimer, eventSource=null, chosenStep=null, lastRun, selectedScenario='checkout', selectedModel='qwen-1.5b';
function stopTracking(){
  generation++;
  clearTimeout(refreshTimer);
  if(eventSource){
    eventSource.close();
    eventSource=null;
  }
}
window.addEventListener('beforeunload', stopTracking);
function seconds(value){
  return value<1 ? Math.max(0,Math.round(value*1000))+' ms' : value.toFixed(2)+' s';
}
async function request(path, options){
  const res=await fetch('/api/runs'+path,options);
  if(!res.ok){
    const body=await res.json().catch(()=>({}));
    throw new Error(typeof body.detail==='string'?body.detail:'Request failed ('+res.status+')');
  }
  return res.json();
}
function runTitle(row){
  if(row.id==='example')return 'Recorded GPU run';
  const sc=row.scenario&&row.scenario!=='checkout'?row.scenario:'checkout';
  return sc+' · '+row.id.slice(0,6);
}
function historyList(rows, active){
  $('history').innerHTML=rows.map(row=>{
    const time=row.id==='example'?'RTX 4070 Laptop':new Date(row.started*1000).toLocaleString(undefined,{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
    const status=row.status==='running'?'<i class="busy"></i>':mark(['no_change','blocked','review'].includes(row.status));
    return `<a class="sideStage ${row.id===active?'selected':''}" href="#runner/${row.id}">
      ${icon(row.mode==='live'?'chip':'clock')}<span>${esc(runTitle(row))}<small>${esc(time)}</small></span>${status}</a>`;
  }).join('');
}
function controls(caps,busy,scenariosList,modelsList){
  if(!localServer){
    $('launch').innerHTML='<a class="download" href="https://github.com/adrianfuertes04/faultline#run-locally">'+icon('external')+' Run locally</a>';
    return;
  }
  const models=(modelsList&&modelsList.length)
    ? modelsList
    : [{id:'qwen-1.5b',label:'Qwen2.5-Coder 1.5B',cached:Boolean(caps&&caps.weights)}];
  if(!models.some(m=>m.id===selectedModel))selectedModel=models.find(m=>m.id==='qwen-1.5b')?.id||models[0].id;
  const activeModel=models.find(m=>m.id===selectedModel);
  const modelReady=selectedModel==='qwen-1.5b'
    ? Boolean(caps.weights||(activeModel&&activeModel.cached))
    : Boolean(activeModel&&activeModel.cached);
  const live=caps.dbt&&caps.libraries&&modelReady;
  const opts=(scenariosList||[{id:'checkout',title:'Checkout fanout (guided)'}]).map(s=>
    `<option value="${esc(s.id)}" ${s.id===selectedScenario?'selected':''}>${esc(s.title)}</option>`).join('');
  const modelOpts=models.map(m=>{
    const uncached=m.cached===false;
    const label=m.label+(uncached?' (not fetched)':'');
    return `<option value="${esc(m.id)}" ${m.id===selectedModel?'selected':''} ${uncached?'disabled':''}>${esc(label)}</option>`;
  }).join('');
  $('launch').innerHTML=`<div class="row">
    <select id="scenarioPick" class="pick" aria-label="Select scenario" ${busy?'disabled':''}>${opts}</select>
    <select id="modelPick" class="pick" aria-label="Select model" ${busy?'disabled':''}>${modelOpts}</select>
    <button id="replay" class="download" ${busy||!caps.dbt?'disabled':''}>${icon('clock')}Replay SQL</button>
    <button id="infer" class="download" ${busy||!live?'disabled':''}>${icon('bolt')}Run Qwen</button>
    </div><p>${busy?'One run is active.':!caps.dbt?'dbt is missing.':!live?'Install Qwen dependencies and weights for live inference.':'Runs dbt on an isolated temporary project and exports OTLP traces.'}</p>`;
  $('scenarioPick').onchange=e=>{selectedScenario=e.target.value;};
  $('modelPick').onchange=e=>{selectedModel=e.target.value;controls(caps,busy,scenariosList,modelsList);};
  $('infer').onclick=()=>startRun('live');
  $('replay').onclick=()=>startRun('replay');
}
async function startRun(mode){
  const token=generation;
  $('infer').disabled=$('replay').disabled=true;
  try{
    const row=await request('',{method:'POST',headers:{'Content-Type':'application/json','X-Faultline':'local'},body:JSON.stringify({mode,scenario:selectedScenario,model:selectedModel})});
    if(token===generation)location.hash='runner/'+row.id;
  }catch(error){
    if(token===generation)showError(error);
  }
}
function showError(error){
  $('rail').classList.remove('open');
  $('notice').textContent=error.message;
  clearTimeout(toast);
  toast=setTimeout(()=>$('notice').textContent='',4500);
  $('launch').innerHTML='<button class="download" id="retryLoad">Reload runs</button>';
  $('retryLoad').onclick=route;
}
async function openRunner(id){
  const token=generation;
  chosenStep=null;
  lastRun=null;
  document.title='Agent runs · Faultline';
  $('path').innerHTML=icon('db')+'<span>Checkout</span>'+icon('arrow')+'<span class="id">channel_revenue</span>';
  $('dataset').textContent='LangGraph · dbt · DuckDB';
  $('rail').innerHTML=`<div class="heading"><h2>Run history</h2><button id="hideRail" aria-label="Close list">${icon('x')}</button></div>
    <div id="history"></div><div class="summary" id="sideHelp"></div>`;
  $('hideRail').onclick=()=>$('rail').classList.remove('open');
  $('detail').innerHTML=`<div class="runnerIntro"><div><h1>Checkout repair</h1><p id="subtitle">Loading trace…</p></div><div id="launch"></div></div>
    <div id="runView"></div>`;
  let previousState;
  function subscribeStream(key){
    if(eventSource){
      eventSource.close();
      eventSource=null;
    }
    if(!localServer||key==='example'||typeof EventSource==='undefined'){
      refreshTimer=setTimeout(refresh,1000);
      return;
    }
    const es=new EventSource('/api/runs/'+key+'/stream');
    eventSource=es;
    es.onmessage=ev=>{
      if(token!==generation){es.close();return;}
      try{
        const next=JSON.parse(ev.data);
        lastRun=next;
        renderRun(next);
        if(next.status!=='running'){
          es.close();
          if(eventSource===es)eventSource=null;
          refresh();
        }
      }catch{}
    };
    es.onerror=()=>{
      es.close();
      if(eventSource===es)eventSource=null;
      if(token===generation)refreshTimer=setTimeout(refresh,1000);
    };
  }
  async function refresh(){
    try{
      const data=localServer?await request(''):{runs:[],capabilities:{}};
      if(token!==generation)return;
      const key=id||data.runs[0]?.id||'example';
      if(!/^(example|[a-f0-9]{32})$/.test(key)||(!localServer&&key!=='example')){
        throw new Error('This run is not available here.');
      }
      const row=key==='example'?sample:await request('/'+key);
      if(token!==generation)return;
      const busy=data.runs.some(run=>run.status==='running');
      const state=JSON.stringify(data);
      if(state!==previousState){
        historyList([...data.runs,sample],key);
        controls(data.capabilities,busy,data.scenarios,data.models);
        previousState=state;
      }
      if(!lastRun||row.status==='running'||lastRun.status!==row.status||lastRun.events.length!==row.events.length){
        lastRun=row;
        renderRun(row);
      }
      if(row.status==='running'){
        if(!eventSource)subscribeStream(key);
      }else if(busy){
        refreshTimer=setTimeout(refresh,1000);
      }
    }catch(error){
      if(token!==generation)return;
      $('subtitle').textContent='Unable to load run. Check the local server or return to run history.';
      $('history').innerHTML='<a class="download" href="#runner">Run history</a>';
      showError(error);
    }
  }
  await refresh();
}
function spans(row){
  const result=[];
  for(const event of row.events){
    if(event.phase==='started')result.push({node:event.node,start:event.time-row.started});
    else if(result.length)Object.assign(result.at(-1),{end:event.time-row.started,data:event.data});
  }
  return result;
}
function renderRun(row){
  const items=spans(row);
  const duration=row.ended?row.ended-row.started:Math.max(items.at(-1)?.start||0,Date.now()/1000-row.started);
  const ongoing=row.status==='running';
  const ok=row.status==='review';
  const offline=row.id==='example';
  $('runStatus').textContent=offline?'Recorded run':row.mode==='live'?'Local inference':'Local dbt replay';
  $('subtitle').textContent=runTitle(row)+' · '+(offline?'Qwen2.5-Coder 1.5B':row.mode==='live'?'New model proposals':'Saved model proposals');
  const href=offline?'data:text/plain;charset=utf-8,'+encodeURIComponent(row.report.patch):'/api/runs/'+row.id+'/patch';
  const traceLink=offline?'':`<a href="/api/runs/${row.id}/trace" class="download secondary" download="${esc(row.scenario||'checkout')}-trace.json">${icon('download')}OTel trace JSON</a>`;
  $('sideHelp').innerHTML=(ok?`<a href="${href}" class="download" download="${esc(row.scenario||'checkout')}.patch">${icon('download')}Download verified patch</a>`:'')+traceLink;
  const state=ongoing?'<span class="verdict"><i class="busy"></i>Running</span>':verdict(ok||row.status==='no_change'||row.status==='blocked',outcomes[row.status]);
  const result=items.find(v=>v.data?.before)?.data.before;
  const final=items.filter(v=>v.data?.after).at(-1)?.data.after;
  const metric=result&&result.booked!=null?`<span>Booked cents</span><strong>${result.booked.toLocaleString('en-US')}${final&&final.booked!=null?' → '+final.booked.toLocaleString('en-US'):''}</strong>`:'';
  $('runView').innerHTML=`<div class="runMeta">${state} <span id="elapsed">${seconds(duration)}</span>
    <span>${items.length} steps</span><div class="right">${metric}</div></div>
    <div class="waterfall"><div class="spanRow ruler"><span>Execution trace</span><div><span>0 s</span><span>${(duration/2).toFixed(1)} s</span><span>${duration.toFixed(1)} s</span></div><span>Duration</span></div>
    <div id="spans"></div></div>
    <div id="runEvidence"></div>`;
  if(row.error)$('runView').insertAdjacentHTML('afterbegin','<p class="bad">'+esc(row.error)+'</p>');
  const focus=chosenStep??(ongoing?items.length-1:Math.max(0,items.findLastIndex(i=>i.node==='verify')));
  const scale=100/Math.max(.001,duration);
  items.forEach((v,i)=>{
    const tests=v.data?.after?.tests;
    const rejected=tests&&Object.values(tests).some(n=>n>0);
    const kind=rejected?'rejected':['predict','guided_retry','retry'].includes(v.node)?'inference':'';
    const button=document.createElement('button');
    button.className='spanRow '+kind;
    button.setAttribute('aria-pressed',String(i===focus));
    const badge=v.end!=null?mark(!rejected&&v.node!=='failed'):ongoing?'<i class="busy"></i>':mark(false);
    button.innerHTML=`<span>${badge}${nodeLabels[v.node]||esc(v.node)}</span><div class="lane"><div style="left:${v.start*scale}%;width:${Math.max(.25,((v.end??duration)-v.start)*scale)}%"></div></div>
      <span>${v.end!=null?seconds(v.end-v.start):ongoing?'…':'Stopped'}</span>`;
    button.onclick=()=>{
      chosenStep=i;
      Array.from($('spans').children).forEach((el,j)=>el.setAttribute('aria-pressed',String(i===j)));
      evidence(row,v);
    };
    $('spans').append(button);
  });
  if(items.length)evidence(row,items[focus]);
  else $('runEvidence').textContent=ongoing?'Starting LangGraph…':'No step data was recorded.';
}
function evidence(row,item){
  const area=$('runEvidence');
  const data=item.data;
  if(!data){
    area.innerHTML='<p>'+esc(row.status==='running'?'Waiting for '+nodeLabels[item.node].toLowerCase()+'…':'This step did not finish.')+'</p>';
    return;
  }
  const checks=data.before||data.after||data.holdout;
  const sql=data.candidate||data.proposal?.sql;
  const title=nodeLabels[item.node];
  if(checks){
    const entries=Object.entries(checks.tests).sort((a,b)=>b[1]-a[1]);
    area.innerHTML=`<div class="heading"><h2>${title}</h2><small>${testCount(checks)} / ${entries.length} checks passed</small></div>`+
      entries.map(([name,n])=>`<div class="resultRow"><span>${n?'Mismatch':'Match'}</span><span>${esc(name.replaceAll('_',' '))}</span>${verdict(!n,n?n+' rows':'Passed')}</div>`).join('');
  }else if(sql){
    const meta=data.proposal?data.proposal.tokens+' tokens · '+seconds(data.proposal.ms/1000)+' decoding':'Validated SQL';
    area.innerHTML=`<div class="editor"><div class="panelHead"><span class="file">${icon('file')}${title}</span><small>${meta}</small></div><pre class="output">${highlight(sql)}</pre></div>`;
  }else if(item.node==='review'&&row.report){
    area.innerHTML='<h2>Patch for review</h2><pre class="output">'+esc(row.report.patch)+'</pre>';
  }else area.textContent=item.node==='no_change'?'The model passed all checks. No change was required.':'Saving report…';
}

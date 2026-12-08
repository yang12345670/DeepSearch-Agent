/* One memory service backs automatic learning, manual edits and Wiki files. */
(() => {
  'use strict';
  const opener = document.getElementById('preferencesBtn');
  if (!opener) return;
  if(window.DEEPSEARCH_CONFIG?.memoryWikiEnabled===false){
    opener.textContent='我的偏好';
    const css=document.createElement('link');css.rel='stylesheet';css.href='/assets/preferences.css';document.head.append(css);
    const script=document.createElement('script');script.src='/assets/preferences.js';document.head.append(script);
    return;
  }
  const labels = {active:'已生效', candidate:'待核实', disputed:'有冲突', inactive:'已暂停', superseded:'旧版本', deleted:'已忘记'};
  const origins = {user_edit:'手动整理', explicit_user:'对话中明确表达', inferred:'使用中归纳', tool_evidence:'研究证据', legacy:'历史迁入'};
  let catalog, items = [], jobs = [], policies = {}, category = 'preferences', scope = 'global', filter = '', busy = false;
  let timer, cursor = 0, editor = null, loading = false, returnFocus = opener;
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; };
  const btn = (text, action, cls) => { const n = el('button',cls,text); n.type='button'; n.addEventListener('click',action); return n; };
  const dialog=el('dialog','memory-dialog'); dialog.id='memoryDialog'; dialog.setAttribute('aria-labelledby','memoryTitle');
  const head=el('header','memory-head'), heading=el('div');
  const title=el('h2','','我的记忆'); title.id='memoryTitle';
  heading.append(title,el('p','','从日常对话积累，由你随时查看、纠正和管理。'));
  const close=btn('关闭',()=>dialog.close(),'memory-close'); head.append(heading,close);
  const toolbar=el('div','memory-toolbar');
  const refresh=btn('刷新',()=>load(true)), add=btn('添加记忆',()=>openEditor(null),'memory-primary');
  const download=btn('导出 Markdown',exportWiki), globalSwitch=btn('暂停自动学习',()=>togglePolicy('*'));
  toolbar.append(refresh,add,download,globalSwitch);
  const notice=el('p','memory-notice'); notice.setAttribute('role','status'); notice.setAttribute('aria-live','polite');
  const nav=el('nav','memory-categories'); nav.setAttribute('aria-label','记忆类别');
  const layout=el('div','memory-layout'), main=el('main','memory-main');
  const controls=el('div','memory-controls'), scopes=el('nav','memory-scopes'), state=el('select');
  state.setAttribute('aria-label','按状态筛选');
  for (const [value,label] of [['','全部状态'], ...Object.entries(labels)]) {const o=el('option','',label);o.value=value;state.append(o);}
  state.addEventListener('change',()=>{filter=state.value;render();});
  const sceneSwitch=btn('暂停此类学习',()=>togglePolicy(category)); controls.append(scopes,state,sceneSwitch);
  const guide=el('p','memory-guide'), editbox=el('section','memory-editor'); editbox.hidden=true;
  const cards=el('section','memory-cards'); cards.setAttribute('aria-label','记忆内容');
  const activity=el('details','memory-activity'); activity.append(el('summary','','整理进度与最近变化')); const activityBody=el('div');activity.append(activityBody);
  main.append(controls,guide,editbox,cards,activity);layout.append(nav,main);dialog.append(head,toolbar,notice,layout);document.body.append(dialog);
  opener.setAttribute('aria-controls',dialog.id);opener.textContent='我的记忆';
  opener.addEventListener('click',()=>{returnFocus=opener;dialog.showModal();close.focus();load(true);});
  dialog.addEventListener('close',()=>{clearTimeout(timer);timer=null;returnFocus?.focus();});
  window.addEventListener('deepsearch:turn-completed',()=>{if(dialog.open)load();});

  function endpoint(path) {
    const base=window.DEEPSEARCH_CONFIG?.API_BASE;
    if(typeof base!=='string')throw new Error('服务配置未加载，请从后端网址打开页面。');
    return base.replace(/\/+$/,'')+'/memory'+path;
  }
  async function request(path,method='GET',body) {
    const r=await fetch(endpoint(path),{method,cache:'no-store',...(body!==undefined?{headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
    let data;try{data=await r.json();}catch(_){data=null;}
    if(!r.ok){const e=new Error(r.status===409?'此项已更新，草稿已保留。请核对最新内容后再保存。':typeof data?.detail==='string'?data.detail:`读取失败（${r.status}），请稍后重试。`);e.status=r.status;throw e;}
    return data;
  }
  const say=(text,error=false)=>{notice.textContent=text;notice.classList.toggle('memory-error',error);};
  const stamp=v=>{const d=new Date(typeof v==='number'?v*1000:v);return Number.isNaN(d.getTime())?'未记录':d.toLocaleString('zh-CN');};
  const pendingStates=new Set(['pending','running','retry','queued','retrying']);
  const isOpenJob=j=>j.status==='collecting'||pendingStates.has(j.status);
  const turnProgress=j=>j.kind==='consolidate'&&Number.isInteger(j.turn_count)&&j.turn_count>=0
    ?`已累计 ${j.turn_count}${Number.isInteger(j.turn_threshold)&&j.turn_threshold>0?'/'+j.turn_threshold:''} 轮`:'';
  const batchDeadline=j=>j.status==='collecting'&&j.due_at?`最迟 ${stamp(j.due_at)} 进入队列`:'';
  function policyEnabled(key) {const p=policies[key];return p===undefined?true:typeof p==='boolean'?p:p.enabled!==false&&p.enabled!==0;}
  async function load(manual=false) {
    if(loading)return;loading=true;clearTimeout(timer);
    if(manual)say('正在读取最新记忆…');
    try {
      if(!catalog)catalog=await request('/catalog');
      const rows=[];let next=0;
      do {const page=await request('/items?limit=200&cursor='+next);rows.push(...page.items);next=page.next_cursor;}while(next!==null&&next!==undefined);
      const [j,p,a]=await Promise.all([request('/jobs'),request('/policy'),request('/activity?after='+cursor)]);
      const changed=JSON.stringify([items,policies])!==JSON.stringify([rows,p.policy||{}]);
      items=rows;jobs=j.jobs||[];policies=p.policy||{};
      const events=a.events||[];for(const e of events)cursor=Math.max(cursor,Number(e.id)||0);
      if(editor?.item){const latest=items.find(x=>x.id===editor.item.id);if(!latest||latest.revision!==editor.revision){editor.conflict=true;showConflict(latest);}}
      if(changed||!nav.childElementCount)render();renderActivity(events);
      const collecting=jobs.filter(x=>x.status==='collecting');
      const pending=jobs.filter(x=>pendingStates.has(x.status));
      const archiving=pending.filter(x=>x.kind==='archive').length;
      const failed=jobs.filter(x=>['failed','needs_attention'].includes(x.status)).length;
      const messages=[];
      if(failed)messages.push(`${failed} 项记忆任务失败，可展开进度查看。已保存的记忆仍可使用。`);
      if(collecting.length)messages.push(collecting.length===1
        ?['待累计',turnProgress(collecting[0]),batchDeadline(collecting[0])].filter(Boolean).join(' · ')+'。'
        :`${collecting.length} 批对话待累计，可展开进度查看轮次和最迟入队时间。`);
      if(archiving)messages.push(`${archiving} 项研究档案正在排队或存档。`);
      if(pending.length>archiving)messages.push(`${pending.length-archiving} 项记忆任务正在排队或整理；完成后会自动更新。`);
      say(messages.join(' ')||(editor?'已读取最新记忆，未保存的草稿仍保留。':'已同步最新记忆。'),failed>0);
    }catch(e){say(e.message,true);}finally{loading=false;if(dialog.open)timer=setTimeout(()=>load(),(catalog?.poll_seconds||3)*1000);}
  }
  function render() {
    if(!catalog)return;
    nav.replaceChildren();
    for(const c of catalog.categories){const count=items.filter(x=>x.category===c.id&&x.status==='active').length;const n=btn(`${c.label} ${count}`,()=>{category=c.id;render();});n.dataset.category=c.id;n.setAttribute('aria-pressed',String(category===c.id));nav.append(n);}
    scopes.replaceChildren();scopes.hidden=category!=='preferences';
    if(category==='preferences')for(const s of catalog.scopes){const n=btn(s.label,()=>{scope=s.id;render();});n.setAttribute('aria-pressed',String(scope===s.id));scopes.append(n);}
    globalSwitch.textContent=policyEnabled('*')?'暂停自动学习':'恢复自动学习';
    sceneSwitch.textContent=policyEnabled(category)?'暂停此类学习':'恢复此类学习';
    sceneSwitch.disabled=!policyEnabled('*')||!catalog.auto_learning_enabled;
    globalSwitch.disabled=!catalog.auto_learning_enabled;
    guide.textContent=category==='preferences'?'本次要求优先，其次是场景偏好，最后是全局默认。手动修改会锁定当前值。':category==='research'?'这里保存带来源和日期的历史研究摘要。新的财务计算仍会重新获取数据。':'自动归纳的待核实内容会单独标记；只有生效记忆才会用于后续回答。';
    if(!catalog.auto_learning_enabled)guide.textContent+=' 自动学习已在服务配置中关闭。';
    cards.replaceChildren();
    let rows=items.filter(x=>(x.category===category||(category==='interests'&&x.category==='preferences'&&x.key==='research_focus'))&&(!filter?x.status!=='superseded'&&x.status!=='deleted':x.status===filter)&&(category!=='preferences'||x.scope===scope));
    if(category==='preferences'&&!filter){
      for(const f of catalog.fields){
        const matching=rows.filter(x=>x.key===f.key);const own=matching.find(x=>x.status==='active');
        if(own)cards.append(card(own,f));else if(!matching.length)cards.append(emptyPreference(f));
        for(const candidate of matching.filter(x=>x!==own))cards.append(card(candidate,f));
      }
    }else if(rows.length){for(const item of rows)cards.append(card(item));}
    else cards.append(el('div','memory-empty','还没有这类记忆。你可以继续正常对话，让系统逐步整理，也可以手动添加。'));
  }
  function displayValue(item,field) {return field?(field.choices||[]).find(c=>c.value===item.value)?.label??String(item.value):item.content;}
  function emptyPreference(field) {
    const n=el('article','memory-card memory-unset');n.append(el('h3','',field.label),el('p','memory-value','未设置'));
    const global=items.find(x=>x.category==='preferences'&&x.scope==='global'&&x.key===field.key&&x.status==='active');
    n.append(el('p','memory-muted',scope!=='global'&&global?'继承全局：'+displayValue(global,field):'使用系统默认行为。'));
    const deleted=items.filter(x=>x.category==='preferences'&&x.scope===scope&&x.key===field.key&&x.status==='deleted').sort((a,b)=>b.updated_at-a.updated_at)[0];
    n.append(btn('设置',()=>openEditor(deleted||null,field)));return n;
  }
  function card(item,field) {
    const n=el('article','memory-card');n.dataset.itemId=item.id;
    const top=el('div','memory-card-head');top.append(el('h3','',field?.label||item.title||item.key));
    const badge=el('span','memory-badge memory-state-'+item.status,labels[item.status]||item.status);top.append(badge);n.append(top);
    n.append(el('p','memory-value',displayValue(item,field)));
    const context=[origins[item.origin]||item.origin,item.user_locked?'已锁定':'',item.scope!=='global'?catalog.scopes.find(s=>s.id===item.scope)?.label:'',`${item.evidence?.length||0} 条依据`].filter(Boolean).join(' · ');
    n.append(el('p','memory-muted',context));
    if(item.metadata?.reason)n.append(el('p','memory-reason',item.metadata.reason));
    if(item.metadata?.lifecycle_reason)n.append(el('p','memory-reason',item.metadata.lifecycle_reason));
    const details=el('details','memory-evidence');details.append(el('summary','','来源与形成依据'));
    for(const e of item.evidence||[]){const q=el('blockquote','',e.quote||'来源内容已移除');q.append(el('small','',`${e.kind==='user'?'用户表达':e.kind==='archive'?'研究档案':'工具证据'} · ${stamp(e.observed_at)}${e.session_id?' · 对话 '+e.session_id:''}`));details.append(q);}
    if(!item.evidence?.length)details.append(el('p','','手动创建或历史迁入，未附带原始对话依据。'));
    details.append(el('p','memory-muted','最近修改：'+stamp(item.updated_at)));
    if(item.valid_to)details.append(el('p','memory-muted','有效至：'+stamp(item.valid_to)));
    if(item.links?.length){const links=el('div','memory-links');for(const id of item.links){const other=items.find(x=>x.id===id||x.page_id===id);links.append(btn(other?.title||'关联主题',()=>{if(other){category=other.category;scope=other.scope;render();}}));}details.append(links);}
    n.append(details);
    const actions=el('div','memory-actions');
    if(item.status==='deleted'){actions.append(btn('重新记住',()=>action(item,'restore')),btn('彻底清除',()=>action(item,'erase'),'memory-danger'));}
    else{
      actions.append(btn('编辑',()=>openEditor(item,field)));
      if(['candidate','disputed'].includes(item.status))actions.append(btn('确认生效',()=>action(item,'confirm'),'memory-primary'));
      actions.append(btn(item.user_locked?'解除锁定':'锁定',()=>action(item,item.user_locked?'unlock':'lock')));
      actions.append(btn(item.status==='inactive'?'恢复使用':'暂停使用',()=>action(item,item.status==='inactive'?'resume':'pause')));
      actions.append(btn('忘记',()=>action(item,'delete'),'memory-danger'));
    }
    const history=btn('版本与使用记录',()=>showHistory(item,n));actions.append(history);n.append(actions);return n;
  }
  function openEditor(item,field) {
    if(editor&&!window.confirm('放弃当前未保存的草稿？'))return;
    if(!field&&category==='preferences'&&!item)field=catalog.fields[0];
    editor={item,field,revision:item?.revision??null,conflict:false,category:item?.category||category,scope:item?.scope||scope};
    editbox.replaceChildren();editbox.hidden=false;const form=el('form');
    form.append(el('h3','',item?'编辑记忆':'添加记忆'));
    const formField=(label,input,id)=>{const l=el('label','',label);input.id=id;l.htmlFor=id;form.append(l,input);return input;};
    if(!field){const titleInput=formField('标题',el('input'),'memory-edit-title');titleInput.value=item?.title||'';titleInput.maxLength=200;titleInput.required=true;editor.title=titleInput;}
    let input;
    if(field?.choices?.length){input=el('select');for(const c of field.choices){const o=el('option','',c.label);o.value=c.value;input.append(o);}}
    else if(field?.type==='integer'){input=el('input');input.type='number';input.min=field.min;input.max=field.max;input.step=1;}
    else{input=el('textarea');input.rows=3;input.maxLength=field?.max_length||4000;}
    input.value=item?(field?String(item.value):item.content):'';input.required=true;
    formField(field?.label||'内容',input,'memory-edit-content');editor.input=input;
    const validity={};
    if(!field||item&&item.status!=='deleted')for(const [key,label] of [['valid_from','生效时间（本地，可留空）'],['valid_to','到期时间（本地，可留空）']]){
      const control=formField(label,el('input'),'memory-edit-'+key);control.type='datetime-local';
      if(item?.[key]){const d=new Date(item[key]*1000);control.value=new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16);}
      validity[key]=control;
    }
    const why=el('p','memory-muted','保存后会锁定你的修改，后台推断不会覆盖。');
    const status=el('p','memory-editor-status');status.setAttribute('role','status');editor.status=status;
    const actions=el('div','memory-actions'),save=el('button','memory-primary','保存');save.type='submit';editor.save=save;
    actions.append(save,btn('取消',()=>{editor=null;editbox.hidden=true;editbox.replaceChildren();}));
    form.append(why,status,actions);editbox.append(form);
    form.addEventListener('submit',async event=>{
      event.preventDefault();if(busy||editor.conflict||!form.reportValidity())return;
      busy=true;save.disabled=true;status.textContent='正在保存…';
      try{
        const dates=Object.fromEntries(Object.entries(validity).map(([key,control])=>[key,control.value?new Date(control.value).getTime()/1000:null]));
        if(field){const value=field.type==='integer'?Number(input.value):input.value;if(item&&item.status!=='deleted'){await request('/items/'+encodeURIComponent(item.id),'PATCH',{content:field.label+'：'+value,value,expected_revision:editor.revision,...dates});}else{await request('/preferences','PUT',{scope:editor.scope,key:field.key,value,expected_revision:editor.revision});}}
        else if(item){await request('/items/'+encodeURIComponent(item.id),'PATCH',{title:editor.title.value,content:input.value,value:input.value,expected_revision:editor.revision,...dates});}
        else{const key=typeof crypto.randomUUID==='function'?crypto.randomUUID():'note-'+Date.now();await request('/items','POST',{category:editor.category,scope:'global',subject_id:'general',key,title:editor.title.value,content:input.value,value:input.value,...dates});}
        editor=null;editbox.hidden=true;editbox.replaceChildren();await load();say('已保存，将用于之后的相关请求。');
      }catch(e){if(editor){editor.status.textContent=e.message;if(e.status===409){editor.conflict=true;await load();}}}finally{busy=false;if(editor)editor.save.disabled=editor.conflict;}
    });
    input.focus();editbox.scrollIntoView?.({block:'nearest'});
  }
  function showConflict(latest) {
    if(!editor)return;editor.save.disabled=true;editor.status.replaceChildren(el('span','','这条记忆已更新，草稿已保留。'));
    if(latest&&latest.status!=='deleted'){
      editor.status.append(el('span','',' 最新内容：'+latest.content+' '),btn('核对后，保留草稿继续',()=>{editor.revision=latest.revision;editor.conflict=false;editor.save.disabled=false;editor.status.textContent='草稿保留，已基于最新版本继续编辑。';}));
    }else editor.status.append(el('span','','此条已被删除，请取消草稿并检查最新记录。'));
  }
  async function action(item,name) {
    if(busy)return;
    if(['delete','erase'].includes(name)&&!window.confirm(name==='erase'?'彻底清除这条记忆及其修订副本？原始聊天仍保留，需在聊天列表单独删除。':'忘记这条记忆？旧对话不会自动把它重新学回。'))return;
    busy=true;try{await request('/items/'+encodeURIComponent(item.id)+'/actions','POST',{action:name,expected_revision:item.revision});await load();say('已更新。');}catch(e){say(e.message,true);if(e.status===409)await load();}finally{busy=false;}
  }
  async function togglePolicy(key) {
    if(busy)return;busy=true;try{const result=await request('/policy','PUT',{category:key,enabled:!policyEnabled(key)});policies=result.policy;render();say(policyEnabled(key)?'已恢复自动学习。':'已暂停自动学习，手动编辑仍然可用。');}catch(e){say(e.message,true);}finally{busy=false;}
  }
  async function showHistory(item,cardNode) {
    let box=cardNode.querySelector('.memory-history');if(box){box.remove();return;}
    box=el('div','memory-history','正在读取…');cardNode.append(box);
    try{const data=await request('/items/'+encodeURIComponent(item.id)+'/history');box.replaceChildren(el('h4','','版本记录'));
      for(const h of data.history||[]){const fact=h.item||h;box.append(el('p','',`${stamp(fact.updated_at||h.created_at)} · ${labels[fact.status]||'修订'} · ${fact.content||h.content||'内容已移除'}`));}
      if(!data.history?.length)box.append(el('p','','暂无旧版本。'));
      box.append(el('h4','','最近使用'));
      for(const u of data.usage||[])box.append(el('p','',`${stamp(u.created_at||u.used_at)} · 回答 ${u.run_id} · 版本 ${u.revision}`));
      if(!data.usage?.length)box.append(el('p','','尚未用于回答。'));
    }catch(e){box.textContent=e.message;}
  }
  function renderActivity(events) {
    activityBody.replaceChildren();
    const ordered=[...jobs.filter(isOpenJob),...jobs.filter(j=>!isOpenJob(j))];
    for(const j of ordered.slice(0,8)){
      const archive=j.kind==='archive',operation=archive?'存档':j.kind==='consolidate'?'提炼':'整理';
      const complete=archive?'已存档':'已完成';
      const names={collecting:'待累计',pending:'等待'+operation,queued:'等待'+operation,running:'正在'+operation,retry:'等待重试',retrying:'等待重试',complete,completed:complete,done:complete,failed:'失败',invalidated:'来源或学习设置已变更',cancelled:'已取消'};
      const count=j.result?.changed??j.result?.applied;
      const text=[archive?'研究存档':j.kind==='consolidate'?'记忆提炼':'记忆整理',names[j.status]||j.status,
        turnProgress(j),batchDeadline(j),!archive&&count!==undefined?`实际更新 ${count} 项`:'',
        j.result?.through_message_id?`已处理到消息 ${j.result.through_message_id}`:'',j.last_error||j.error_type||'',
        j.usage?.total_tokens?j.usage.total_tokens+' tokens':'',j.status==='retry'&&j.due_at?'下次重试 '+stamp(j.due_at):''].filter(Boolean).join(' · ');
      activityBody.append(el('p','',text));
    }
    if(!jobs.length)activityBody.append(el('p','','目前没有待整理的对话。'));
    for(const e of events.slice(-5))activityBody.append(el('p','memory-muted',(e.event||e.kind||'记忆更新')+' · '+stamp(e.created_at)));
  }
  async function exportWiki() {
    try{const r=await fetch(endpoint('/export'),{cache:'no-store'});if(!r.ok)throw new Error('导出失败，请稍后重试。');const url=URL.createObjectURL(await r.blob());const a=el('a');a.href=url;a.download='我的记忆.md';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){say(e.message,true);}
  }
})();

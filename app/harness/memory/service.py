"""One authority for manual edits, admitted proposals, recall and lifecycle."""
from __future__ import annotations
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from threading import local
from types import SimpleNamespace
from app.harness.memory.models import MemoryItem,MemoryPatch,WikiPage
from app.runtime.storage.wiki_store import WikiStore,WikiConflict,content_hash,decode_page,encode_page
from app.runtime.storage.wiki_index import WikiIndex

class MemoryConflict(WikiConflict): pass
class MemorySuppressed(ValueError): pass

class MemoryService:
    def __init__(self,*,wiki_root,index_path,chat_db_path,config=None):
        self.wiki_root=Path(wiki_root);self.chat_db_path=Path(chat_db_path);self.config=config
        self.index=WikiIndex(index_path,self.wiki_root,self.chat_db_path);self._stores={}
        self._write_diagnostics=local()

    @property
    def last_apply_result(self):
        """Last write result for the calling thread."""
        return getattr(self._write_diagnostics, 'last_apply_result', None)

    def store(self,user_id):
        if not isinstance(user_id,str) or not user_id: raise ValueError('Owner required')
        if user_id not in self._stores: self._stores[user_id]=WikiStore(self.wiki_root,self.chat_db_path,user_id,self.index,self.config)
        return self._stores[user_id]
    def _jobstore(self):
        from app.runtime.storage.memory_jobs import MemoryJobStore
        return MemoryJobStore(self.chat_db_path,config=self.config)
    def _raw_items(self,user_id):
        store=self.store(user_id);store.recover();self._recover_erasures(user_id)
        return [f for page in store.list_pages() for f in page.facts]
    def _project(self,user_id,item):
        store=self.store(user_id);data=item.model_dump();suppressed=store.fact_key(item) in store.suppressions()
        valid=[];removed=False
        for evidence in item.evidence:
            if evidence.session_id and not self._jobstore().source_valid(user_id,evidence.session_id): removed=True
            else: valid.append(evidence)
        if removed:
            data['evidence']=valid;data['metadata']={k:v for k,v in item.metadata.items() if k not in ('source_quote','quote','source_message_id','session_id')}
            data['metadata']['source_removed']=True
            if item.origin != 'user_edit' and not item.user_locked: data['status']='inactive'
        if suppressed: data['status']='deleted'
        from app.harness.memory.lifecycle import lifecycle_status
        defaults={'memory_inference_window_days':30,'memory_inference_min_messages':3,'memory_inference_min_tasks':2,'memory_inference_support_ratio':.8}
        lifecycle_config=SimpleNamespace(**{k:getattr(self.config,k,v) for k,v in defaults.items()})
        state,reason=lifecycle_status(data,lifecycle_config)
        if reason: data['metadata']={**data['metadata'],'lifecycle_reason':reason}
        data['status']=state
        return MemoryItem.model_validate(data)
    def list_items(self,user_id,category=None,status=None):
        out=[self._project(user_id,f) for f in self._raw_items(user_id)]
        if category: out=[f for f in out if f.category==category or (category=='interests' and f.category=='preferences' and f.key=='research_focus')]
        if status: out=[f for f in out if f.status==status]
        return sorted(out,key=lambda f:(-f.updated_at,f.id))
    def get_item(self,user_id,item_id): return next((x for x in self.list_items(user_id) if x.id==item_id),None)
    def _find_raw(self,user_id,item_id): return next((x for x in self._raw_items(user_id) if x.id==item_id),None)
    @staticmethod
    def _page_id(category,scope,subject): return category+'-'+hashlib.sha256(json.dumps([scope,subject]).encode()).hexdigest()[:24]
    @staticmethod
    def _page_title(item):
        labels={'preferences':'交互与分析偏好','background':'用户背景','interests':'研究方向','projects':'项目与长期约束','research':'研究结论与档案','experience':'分析经验与反馈'}
        scopes={'global':'全局','financial_analysis':'财报分析','company_research':'公司研究','concept_explanation':'概念解释'}
        return labels[item.category]+' · '+(scopes[item.scope] if item.subject_id=='general' else item.subject_id)
    def _manual_authority(self,user_id,data,*,previous=None,now=None):
        """A user choosing the current value fences every original seen so far."""
        now=time.time() if now is None else now
        trusted=previous.metadata if previous is not None else {}
        metadata=dict(data.get('metadata') or {})
        session_marks={k:v for k,v in (trusted.get('source_watermarks') or {}).items() if type(v) is int and v>=0}
        marks=[0,trusted.get('chat_watermark',0)]
        for raw in data.get('evidence',[]):
            source=raw.model_dump() if hasattr(raw,'model_dump') else raw
            message_id=source.get('message_id') or 0;session=source.get('session_id')
            marks.append(message_id)
            if session: session_marks[session]=max(session_marks.get(session,0),message_id)
        try:
            with self.store(user_id)._connect() as conn:
                rows=conn.execute("SELECT m.session_id,MAX(m.id) AS watermark FROM chat_messages m JOIN chat_sessions s ON s.session_id=m.session_id WHERE s.user_id=? AND m.role='user' GROUP BY m.session_id",(user_id,)).fetchall()
            for row in rows:
                session_marks[row['session_id']]=max(session_marks.get(row['session_id'],0),row['watermark'] or 0)
                marks.append(row['watermark'] or 0)
        except sqlite3.OperationalError as exc:
            if 'no such table' not in str(exc): raise
        metadata['source_watermarks']=session_marks
        metadata['chat_watermark']=max(v for v in marks if type(v) is int and v>=0)
        data['metadata']=metadata
        data['observed_at']=max(now,previous.observed_at if previous is not None else now)
        data['updated_at']=max(now,previous.updated_at if previous is not None else now)
        return data

    def apply_patch(self,user_id,patch,expected_revision=None,actor='user'):
        patch=MemoryPatch.model_validate(patch);manual=actor in ('user','manual','user_edit')
        if patch.op=='no_change': return self.get_item(user_id,patch.item_id) if patch.item_id else None
        store=self.store(user_id);current=self._find_raw(user_id,patch.item_id) if patch.item_id else None
        if patch.item_id and current is None and patch.op!='create': raise ValueError('Memory not found')
        # Repeating a durable job operation returns its original result rather than reapplying.
        op_id=patch.metadata.get('op_id') or str(uuid.uuid4())
        with store._connect() as conn:
            operation=conn.execute('SELECT state,page_id,result_ids FROM memory_wiki_operations WHERE owner=? AND op_id=?',(user_id,op_id)).fetchone()
        if operation and operation['state']=='applied':
            page=store.read_page(operation['page_id'])
            match=next((f for f in page.facts if f.metadata.get('op_id')==op_id),None)
            if not match:
                result_ids=json.loads(operation['result_ids'])
                match=next((f for f in page.facts if f.id in result_ids),None)
            if match:
                if not manual: self._link_topics(user_id,patch.policy_epochs)
                return self._project(user_id,match)
        if current:
            if manual and expected_revision != current.revision: raise MemoryConflict('Memory changed; reload revision')
            if not manual and expected_revision is not None and expected_revision != current.revision: raise MemoryConflict('Proposal based on stale revision')
            new_explicit=patch.origin=='explicit_user' and patch.metadata.get('explicit') is True
            if not manual and current.user_locked and not new_explicit: raise MemoryConflict('Manual value is locked')
            if not manual and patch.evidence:
                newest=max(e.observed_at for e in patch.evidence)
                watermark=current.metadata.get('chat_watermark',0)
                if newest < current.observed_at or (watermark and all((e.message_id or 0)<=watermark for e in patch.evidence)):
                    raise MemoryConflict('Evidence predates manual revision')
            data=current.model_dump()
        else:
            if expected_revision is not None: raise MemoryConflict('Memory does not exist at expected revision')
            category=patch.category or 'background';scope=patch.scope or 'global';subject=patch.subject_id or 'general'
            natural=[f for f in self._raw_items(user_id) if (f.category,f.scope,f.subject_id,f.key)==(category,scope,subject,patch.key)]
            if natural:
                if store.fact_key(natural[0]) in store.suppressions():
                    if not manual and patch.origin=='explicit_user' and patch.metadata.get('remember') is True:
                        return self.apply_patch(user_id,{**patch.model_dump(exclude_unset=True),'item_id':natural[0].id,'op':'revise'},natural[0].revision,actor)
                    raise MemorySuppressed('Memory is suppressed')
                if not (patch.status in ('candidate','disputed') and patch.metadata.get('conflicts_with') in {f.id for f in natural}):
                    raise MemoryConflict('Fact exists; revise its stable identity')
            data=dict(id=patch.item_id or str(uuid.uuid4()),user_id=user_id,category=category,scope=scope,subject_id=subject,key=patch.key or 'note',page_id=self._page_id(category,scope,subject))
        changes=patch.model_dump(exclude_unset=True)
        for k in ('category','scope','subject_id','key','value','content','title','status','origin','links','valid_from','valid_to'):
            if k in changes: data[k]=changes[k]
        if current and any(data[k]!=getattr(current,k) for k in ('category','scope','subject_id','key')): raise ValueError('Fact identity cannot be changed')
        now=time.time();data.update(updated_at=now,revision=str(uuid.uuid4()))
        data['metadata']={**(current.metadata if current else {}),**patch.metadata,'op_id':op_id}
        data['evidence']=[e.model_dump() for e in patch.evidence] if 'evidence' in patch.model_fields_set else (data.get('evidence',[]))
        if manual:
            data.update(origin='user_edit',user_locked=True,status=patch.status or 'active',observed_at=now)
            data=self._manual_authority(user_id,data,previous=current,now=now)
        else:
            data['origin']=patch.origin or (current.origin if current else 'inferred')
            data['status']=patch.status or (current.status if current else 'candidate')
            if patch.evidence: data['observed_at']=max(e.observed_at for e in patch.evidence)
            if not patch.evidence: raise ValueError('Automatic proposal requires original evidence')
            if patch.policy_epochs is None: raise ValueError('Automatic proposal requires policy epoch snapshot')
            if data['origin']=='explicit_user' and any(e.kind!='user' for e in patch.evidence): raise ValueError('Explicit user fact requires user evidence')
        item=MemoryItem.model_validate(data);key=store.fact_key(item)
        if not manual and store.source_is_suppressed(item.category,patch.evidence,item.metadata,item.origin):
            raise MemorySuppressed('Original evidence was forgotten; a new explicit remember command is required')
        explicit_restore=not manual and patch.origin=='explicit_user' and patch.metadata.get('remember') is True
        manual_restore=manual and current is not None and patch.metadata.get('restore') is True
        restore_keys=[]
        if key in store.suppressions():
            if not (explicit_restore or manual_restore): raise MemorySuppressed('Memory was forgotten; restore explicitly')
            restore_keys=[key]
        page,expected_hash=store.read_snapshot(item.page_id)
        if current and (not page or next((f.revision for f in page.facts if f.id==current.id),None)!=current.revision): raise MemoryConflict('Fact changed during proposal')
        path=store.page_path(item.page_id)
        facts=[f for f in page.facts if f.id!=item.id] if page else []
        facts.append(item)
        facts=self._single_active(item,facts,manual=manual,explicit=patch.origin=='explicit_user' and patch.metadata.get('explicit') is True)
        new_page=WikiPage(page_id=item.page_id,title=page.title if page else self._page_title(item),page_revision=page.page_revision+1 if page else 1,facts=facts,links=page.links if page else [],automatic_links=page.automatic_links if page else [])
        try: result=store.apply_page_patch(op_id,item.page_id,new_page,expected_hash,evidence=patch.evidence if not manual else (),policy_epochs=patch.policy_epochs if not manual else None,restore_keys=restore_keys)
        except WikiConflict as exc: raise MemoryConflict(str(exc)) from exc
        if not manual: self._link_topics(user_id,patch.policy_epochs)
        self._write_diagnostics.last_apply_result=result
        self._activity(user_id,'created' if current is None else 'updated',item,result.index_status)
        return self._project(user_id,item)
    @staticmethod
    def _single_active(item,facts,*,manual,explicit=False):
        if item.status!='active': return facts
        identity=(item.category,item.scope,item.subject_id,item.key);out=[]
        for other in facts:
            same=other.id!=item.id and (other.category,other.scope,other.subject_id,other.key)==identity and other.status=='active'
            if same:
                if not manual:
                    if (other.user_locked or other.origin=='user_edit') and not explicit: raise MemoryConflict('Another manual value owns this fact identity')
                    watermark=other.metadata.get('chat_watermark',0)
                    if item.observed_at<other.observed_at or (watermark and all((e.message_id or 0)<=watermark for e in item.evidence)):
                        raise MemoryConflict('Evidence predates current fact authority')
                other=other.model_copy(update={'status':'superseded','revision':str(uuid.uuid4()),'updated_at':time.time(),'metadata':{**other.metadata,'superseded_by':item.id}})
            out.append(other)
        return out

    @classmethod
    def _relation_keys(cls,item):
        keys=set();meta=item.metadata
        for field in ('ticker','company','entity_id','project_id'):
            value=meta.get(field)
            if isinstance(value,str) and value.strip(): keys.add('entity:'+value.strip().casefold())
        if item.subject_id!='general' and not item.subject_id.startswith(('archive-','topic-')):
            keys.add('subject:'+item.subject_id.casefold())
        for field in ('topics','tags','entity_ids'):
            for value in meta.get(field,[]) if isinstance(meta.get(field),list) else []:
                if isinstance(value,str) and value.strip(): keys.add(('entity:' if field=='entity_ids' else 'topic:')+value.strip().casefold())
        # Tickers are resolved from original source text, not a model's claimed
        # links. Common accounting/API acronyms are deliberately excluded.
        excluded={'SEC','GAAP','IFRS','EBIT','EBITDA','EPS','CFO','DCF','CEO','USD','API','JSON','LLM'}
        for source in item.evidence:
            for ticker in re.findall(r'(?<![A-Za-z0-9])\$?([A-Z]{2,5})(?![A-Za-z0-9])',source.quote):
                if ticker not in excluded: keys.add('entity:'+ticker.casefold())
        return keys

    def _link_topics(self,user_id,policy_epochs):
        """Reconcile only existing related pages; later arrivals resolve edges.

        Every page update is independently journaled/CAS protected. Retrying the
        original job also retries this reconciliation after a partial update.
        """
        store=self.store(user_id);pages=store.list_pages();eligible={}
        for page in pages:
            eligible[page.page_id]=[self._project(user_id,f) for f in page.facts if f.category in ('projects','research','experience','interests')]
            eligible[page.page_id]=[f for f in eligible[page.page_id] if f.status=='active']
        graph={p.page_id:set() for p in pages}
        stop={'project','research','analysis','quality','findings','summary','experience','strong','value','general','role','goal','the','and','for','with','from','this','that','have','use','compare'}
        def related(a,b):
            ka,kb=self._relation_keys(a),self._relation_keys(b)
            if ka & kb: return True
            ea={k for k in ka if k.startswith('entity:')};eb={k for k in kb if k.startswith('entity:')}
            if ea and eb: return False
            ta=self._terms(a.content+' '+str(a.value)+' '+a.title)-stop
            tb=self._terms(b.content+' '+str(b.value)+' '+b.title)-stop
            return len(ta & tb)>=2
        for i,left in enumerate(pages):
            for right in pages[i+1:]:
                if any(related(a,b) for a in eligible[left.page_id] for b in eligible[right.page_id]):
                    graph[left.page_id].add(right.page_id);graph[right.page_id].add(left.page_id)
        for page in pages:
            automatic=sorted(graph[page.page_id]);explicit=set(page.links)-set(page.automatic_links)
            links=sorted(explicit|set(automatic))
            if links==page.links and automatic==page.automatic_links: continue
            current,digest=store.read_snapshot(page.page_id)
            if current.page_revision!=page.page_revision: raise MemoryConflict('Topic page changed during link reconciliation')
            updated=current.model_copy(update={'page_revision':current.page_revision+1,'links':links,'automatic_links':automatic})
            op_id='topic-links-'+hashlib.sha256(json.dumps([page.page_id,digest,links],sort_keys=True).encode()).hexdigest()
            store.apply_page_patch(op_id,page.page_id,updated,digest,policy_epochs=policy_epochs)

    def _activity(self,user_id,event,item,index_status):
        self._jobstore().add_activity(user_id,event,item_id=item.id,revision=item.revision,details={'index_status':index_status})
    def act(self,user_id,item_id,action,expected_revision):
        store=self.store(user_id);item=self._find_raw(user_id,item_id)
        if item is None: raise ValueError('Memory not found')
        if item.revision!=expected_revision: raise MemoryConflict('Memory changed; reload revision')
        actions={'lock','unlock','pause','resume','confirm','delete','erase','restore'}
        if action not in actions: raise ValueError('Unknown memory action')
        key=store.fact_key(item)
        # Suppression commits before the page operation; incomplete deletion stays hidden.
        if action in ('delete','erase','restore'):
            with store._guard(),store.write_lock():
                guarded_page=store.read_page(item.page_id)
                if next((f.revision for f in guarded_page.facts if f.id==item_id),None)!=expected_revision:
                    raise MemoryConflict('Memory changed before suppression action')
                store.set_suppression(key,action!='restore')
                if action in ('delete','erase'): store.suppress_sources(item.category,item.evidence)
                if action=='erase':
                    intents=self._erase_intents(store);intents[item_id]=item.page_id
                    store._atomic(store.root/'.admin'/'erasures.json',json.dumps(intents,sort_keys=True).encode())
        data=item.model_dump();data.update(revision=str(uuid.uuid4()),updated_at=time.time())
        if action in ('lock','unlock'): data['user_locked']=action=='lock'
        if action in ('pause','resume','confirm','restore'): data['status']='inactive' if action=='pause' else 'active'
        if action in ('delete','erase'): data['status']='deleted'
        if action in ('confirm','restore'): data.update(origin='user_edit',user_locked=True)
        if action in ('confirm','restore','resume','lock','pause'): data=self._manual_authority(user_id,data,previous=item)
        if action=='erase': data.update(value=None,content='',title='',evidence=[],metadata={'erased':True})
        updated=MemoryItem.model_validate(data);page,expected_hash=store.read_snapshot(item.page_id);path=store.page_path(item.page_id)
        if next((f.revision for f in page.facts if f.id==item_id),None)!=item.revision: raise MemoryConflict('Fact changed during action')
        action_facts=self._single_active(updated,[updated if f.id==item_id else f for f in page.facts],manual=True)
        new_page=page.model_copy(update={'page_revision':page.page_revision+1,'facts':action_facts})
        result=store.apply_page_patch(str(uuid.uuid4()),item.page_id,new_page,expected_hash)
        self._write_diagnostics.last_apply_result=result
        if action=='erase': self._recover_erasures(user_id)
        self._activity(user_id,action,updated,result.index_status)
        return self._project(user_id,updated)
    def history(self,user_id,item_id):
        item=self._find_raw(user_id,item_id)
        if not item: return []
        store=self.store(user_id);root=store.root/'.history'/item.page_id;out=[]
        if root.is_symlink(): raise ValueError('History symlink forbidden')
        for path in sorted(root.glob('*.md')):
            if path.is_symlink(): raise ValueError('History symlink forbidden')
            page=decode_page(path.read_bytes())
            for f in page.facts:
                if f.id==item_id: out.append(self._project(user_id,f).model_dump())
        out.append(self._project(user_id,item).model_dump());return out
    @staticmethod
    def _erase_intents(store):
        path=store.root/'.admin'/'erasures.json'
        if (store.root/'.admin').is_symlink() or path.is_symlink(): raise ValueError('Wiki symlink forbidden')
        return json.loads(path.read_text()) if path.exists() else {}
    def _recover_erasures(self,user_id):
        store=self.store(user_id)
        for item_id,page_id in list(self._erase_intents(store).items()):
            page,digest=store.read_snapshot(page_id)
            if page:
                target=next((f for f in page.facts if f.id==item_id),None)
                if target and not target.metadata.get('erased'):
                    erased=MemoryItem.model_validate({**target.model_dump(),'status':'deleted','value':None,'content':'','title':'','evidence':[],'metadata':{'erased':True},'revision':str(uuid.uuid4()),'updated_at':time.time()})
                    new=page.model_copy(update={'page_revision':page.page_revision+1,'facts':[erased if f.id==item_id else f for f in page.facts]})
                    store.apply_page_patch(str(uuid.uuid4()),page_id,new,digest)
            self._scrub_snapshots(user_id,item_id)
            with store._guard(),store.write_lock():
                intents=self._erase_intents(store);intents.pop(item_id,None)
                store._atomic(store.root/'.admin'/'erasures.json',json.dumps(intents,sort_keys=True).encode())
    def _scrub_snapshots(self,user_id,item_id,session_id=None):
        store=self.store(user_id)
        with store._guard() as guard_conn,store.write_lock():
            store.cleanup_orphan_temps_locked()
            for path in list((store.root/'.history').glob('*/*.md'))+list((store.root/'.staging').glob('*.md')):
                if path.is_symlink(): raise ValueError('Snapshot symlink forbidden')
                page=decode_page(path.read_bytes());facts=[];changed=False
                for f in page.facts:
                    if f.id==item_id and session_id is None:
                        f=f.model_copy(update=dict(value=None,content='',title='',evidence=[],metadata={'erased':True},status='deleted'));changed=True
                    elif session_id and any(e.session_id==session_id for e in f.evidence):
                        f=self._project(user_id,f);changed=True
                    facts.append(f)
                if changed: store._atomic(path,encode_page(page.model_copy(update={'facts':facts})))
            rows=guard_conn.execute('SELECT op_id,evidence,result_ids,state FROM memory_wiki_operations WHERE owner=?',(user_id,)).fetchall()
            for row in rows:
                observations=json.loads(row['evidence']);belongs=item_id in json.loads(row['result_ids'])
                affected=(belongs and session_id is None) or (session_id and any(e.get('session_id')==session_id for e in observations))
                if affected:
                    filtered=[] if session_id is None else [e for e in observations if e.get('session_id')!=session_id]
                    state='conflict' if row['state']=='prepared' else row['state']
                    guard_conn.execute('UPDATE memory_wiki_operations SET evidence=?,state=? WHERE owner=? AND op_id=?',(json.dumps(filtered),state,user_id,row['op_id']))
        store._refresh_index()
    def cleanup_source(self,user_id,session_id):
        changed=0
        for item in self._raw_items(user_id):
            if not any(e.session_id==session_id for e in item.evidence): continue
            projected=self._project(user_id,item);store=self.store(user_id);page=store.read_page(item.page_id)
            projected=projected.model_copy(update={'revision':str(uuid.uuid4()),'updated_at':time.time()})
            new=page.model_copy(update={'page_revision':page.page_revision+1,'facts':[projected if f.id==item.id else f for f in page.facts]})
            self._write_diagnostics.last_apply_result=store.apply_page_patch(str(uuid.uuid4()),item.page_id,new,content_hash(store.page_path(item.page_id).read_bytes()))
            self._scrub_snapshots(user_id,item.id,session_id);changed+=1
        return {'updated':changed}
    def export(self,user_id):
        lines=['# 我的记忆','']
        for fact in self.list_items(user_id):
            lines += ['## '+json.dumps(fact.title or fact.key,ensure_ascii=False),'',fact.content,'',
                      '- ID: '+fact.id,'- 类别 / 场景: '+fact.category+' / '+fact.scope,
                      '- 状态 / 来源: '+fact.status+' / '+fact.origin,
                      '- 值: '+json.dumps(fact.value,ensure_ascii=False),
                      '- 版本: '+fact.revision,'- 人工锁定: '+str(fact.user_locked),
                      '- 来源证据: '+str(len(fact.evidence)),'']
            for e in fact.evidence:
                lines += ['> '+e.quote.replace('\n','\n> '),'> source: '+e.id,'']
        return '\n'.join(lines)
    @staticmethod
    def _terms(text):
        terms=set(re.findall(r'[a-z0-9_]+',text.lower()))
        for phrase in re.findall(r'[\u4e00-\u9fff]+',text):
            terms.update(phrase[i:i+2] for i in range(max(1,len(phrase)-1)))
        return terms
    def recall(self,user_id,query,scope='global',limit=8,exclude_categories=()):
        from app.harness.memory.temporal import decay_factor
        now=time.time();items=[f for f in self.list_items(user_id,status='active') if f.category not in exclude_categories and f.scope in ('global',scope) and (f.valid_from is None or f.valid_from<=now) and (f.valid_to is None or f.valid_to>=now)]
        terms=self._terms(query)
        def score(f):
            overlap=len(terms & self._terms(f.title+' '+f.content+' '+str(f.value)+' '+f.key+' '+f.subject_id))
            factor=1.0
            if self.config is not None and self.config.memory_temporal_enabled: factor=decay_factor(created_at=f.observed_at,now=now,
                half_life_days=self.config.memory_archive_half_life_days if f.category=='research' else self.config.memory_direction_half_life_days,
                blend=self.config.memory_time_blend,
                evergreen=f.category!='research' and (f.user_locked or f.origin in ('user_edit','explicit_user')))
            return (overlap*factor,f.observed_at)
        matched=[f for f in items if score(f)[0]>0]
        matched_pages={f.page_id for f in matched}
        linked={link for f in matched for link in f.links}
        linked.update(link for page in self.store(user_id).list_pages() if page.page_id in matched_pages for link in page.links)
        relevant=[f for f in items if score(f)[0]>0 or f.page_id in linked or (f.category in ('preferences','background') and f.scope=='global')]
        relevant.sort(key=score,reverse=True)
        return relevant[:max(0,limit)]
    def active_profile(self,user_id,scope='global'):
        now=time.time()
        items=[f for f in self.list_items(user_id,category='preferences',status='active') if f.scope in ('global',scope) and (f.valid_from is None or f.valid_from<=now) and (f.valid_to is None or f.valid_to>=now)]
        items.sort(key=lambda f:(f.scope!='global',f.updated_at))
        return {f.key:f.value for f in items}
    def record_usage(self,user_id,items,run_id):
        with self.store(user_id)._connect() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS memory_wiki_usage(owner TEXT,item_id TEXT,revision TEXT,run_id TEXT,used_at REAL,PRIMARY KEY(owner,item_id,revision,run_id))')
            conn.executemany('INSERT OR IGNORE INTO memory_wiki_usage VALUES (?,?,?,?,?)',[(user_id,f.id,f.revision,run_id,time.time()) for f in items])
    def usages(self,user_id,item_id):
        with self.store(user_id)._connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_wiki_usage'").fetchone(): return []
            return [dict(row) for row in conn.execute('SELECT item_id,revision,run_id,used_at FROM memory_wiki_usage WHERE owner=? AND item_id=? ORDER BY used_at DESC',(user_id,item_id))]

    def import_page(self,user_id,page_id,document,expected_page_hash,*,maintenance=False):
        """Validate an externally edited draft while automatic writes are paused.

        Accept bytes rather than an arbitrary path. CAS always refers to the
        current canonical page, so an editor cannot silently replace newer data.
        """
        if not maintenance: raise ValueError('External import requires maintenance mode')
        store=self.store(user_id);page=decode_page(document.encode() if isinstance(document,str) else document)
        if page.page_id!=page_id or any(f.user_id!=user_id for f in page.facts): raise ValueError('Foreign imported page')
        current,digest=store.read_snapshot(page_id)
        if digest!=expected_page_hash: raise MemoryConflict('Page changed since draft export')
        if current and {f.id for f in current.facts}!={f.id for f in page.facts}: raise ValueError('Use memory actions to add or delete facts')
        if current is None: raise ValueError('Create pages through the memory service')
        originals={f.id:f for f in current.facts};facts=[];now=time.time()
        for f in page.facts:
            old=originals[f.id]
            identity_fields=('id','user_id','page_id','category','scope','subject_id','key')
            if any(getattr(f,k)!=getattr(old,k) for k in identity_fields): raise ValueError('Fact identity cannot change during import')
            if f.status!=old.status: raise ValueError('Use memory actions for lifecycle transitions')
            if old.status=='deleted' and any(getattr(f,k)!=getattr(old,k) for k in ('value','content','title')): raise MemorySuppressed('Restore a forgotten fact explicitly')
            if f.evidence!=old.evidence: raise ValueError('Original evidence cannot be edited during import')
            metadata=dict(old.metadata)
            for field in ('notes','tags'):
                if field in f.metadata: metadata[field]=f.metadata[field]
            watermark=max([metadata.get('chat_watermark',0)]+[e.message_id or 0 for e in old.evidence])
            metadata['chat_watermark']=watermark
            per_session=dict(metadata.get('source_watermarks') or {})
            for e in old.evidence:
                if e.session_id: per_session[e.session_id]=max(per_session.get(e.session_id,0),e.message_id or 0)
            metadata['source_watermarks']=per_session
            imported={**f.model_dump(),'revision':str(uuid.uuid4()),'origin':'user_edit','user_locked':True,'created_at':old.created_at,'metadata':metadata}
            facts.append(MemoryItem.model_validate(self._manual_authority(user_id,imported,previous=old,now=now)))
        page=page.model_copy(update={'page_revision':current.page_revision+1 if current else 1,'facts':facts})
        result=store.apply_page_patch(str(uuid.uuid4()),page_id,page,expected_page_hash)
        self._write_diagnostics.last_apply_result=result
        return result

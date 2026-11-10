"""Canonical Markdown pages and a recoverable single-page commit protocol.

JSON frontmatter is a deliberately strict YAML-compatible subset. The readable
body is derived and checked exactly; editing facts requires updating both.
"""
from __future__ import annotations
import fcntl
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from app.harness.memory.models import WikiPage, MemoryItem, ApplyResult

class WikiConflict(ValueError): pass


def content_hash(data): return hashlib.sha256(data).hexdigest() if data is not None else None

def _unique(pairs):
    out={}
    for k,v in pairs:
        if k in out: raise ValueError('Duplicate frontmatter key')
        out[k]=v
    return out

def _text(value):
    return html.escape(str(value),quote=False).replace('\n','  \n')

def _link(page_id):
    category=next((x for x in ('preferences','background','interests','projects','research','experience') if page_id.startswith(x+'-')),'pages')
    return '../'+category+'/'+page_id+'.md'

def render_body(page):
    lines=['# '+_text(page.title),'']
    for fact in page.facts:
        lines += ['## '+_text(fact.title or fact.key),'','<!-- fact: '+fact.id+' -->','',
                  _text(fact.content),'', '**值**：'+_text(json.dumps(fact.value,ensure_ascii=False)), '',
                  '- 状态：'+fact.status+'；来源：'+fact.origin+'；人工锁定：'+str(fact.user_locked),
                  '- 场景：'+fact.scope+'；实体：'+_text(fact.subject_id),
                  '- 有效期：'+str(fact.valid_from)+' — '+str(fact.valid_to),
                  '- 版本：'+fact.revision,'']
        if fact.evidence:
            lines += ['### 来源','']
            for evidence in fact.evidence:
                lines += ['- '+_text(evidence.id)+'（'+evidence.kind+'；'+str(evidence.observed_at)+'）',
                          '  > '+_text(evidence.quote).replace('\n','\n  > '),'']
        if fact.links: lines += ['关联：'+', '.join('['+target+']('+_link(target)+')' for target in fact.links),'']
    if page.links: lines += ['## 关联主题','']+['- ['+target+']('+_link(target)+')' for target in page.links]+['']
    return '\n'.join(lines)

def encode_page(page):
    return ('---\n'+json.dumps(page.model_dump(),ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)+'\n---\n'+render_body(page)).encode('utf-8')

def decode_page(data):
    text=data.decode('utf-8')
    if not text.startswith('---\n') or '\n---\n' not in text[4:]: raise ValueError('Invalid Wiki frontmatter')
    head,body=text[4:].split('\n---\n',1)
    payload=json.loads(head,object_pairs_hook=_unique,parse_constant=lambda x: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
    page=WikiPage.model_validate(payload)
    if body != render_body(page): raise ValueError('Wiki body conflicts with structured facts')
    return page

class WikiStore:
    def __init__(self, root, chat_db_path, owner='default', index=None, config=None):
        self.base=Path(root).absolute(); self.owner=owner
        self.root=self.base/hashlib.sha256(owner.encode()).hexdigest()[:32]
        self.db_path=Path(chat_db_path); self.db_path.parent.mkdir(parents=True,exist_ok=True)
        self.index=index; self.config=config; self._lock=threading.RLock()
        if self.base.is_symlink() or self.root.is_symlink(): raise ValueError('Wiki symlink forbidden')
        self.root.mkdir(parents=True,exist_ok=True)
        for name in ('.staging','.history','.admin'):
            target=self.root/name
            if target.is_symlink(): raise ValueError('Wiki symlink forbidden')
            target.mkdir(exist_ok=True)
        with self._connect() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS memory_wiki_operations (owner TEXT, op_id TEXT, page_id TEXT, old_hash TEXT, new_hash TEXT, expected_revision INT, staging TEXT, evidence TEXT, policy_epochs TEXT, state TEXT, index_status TEXT, error TEXT, created_at REAL, PRIMARY KEY(owner,op_id))')
            if 'result_ids' not in {r[1] for r in conn.execute('PRAGMA table_info(memory_wiki_operations)')}:
                conn.execute("ALTER TABLE memory_wiki_operations ADD COLUMN result_ids TEXT NOT NULL DEFAULT '[]'")
            if 'restore_keys' not in {r[1] for r in conn.execute('PRAGMA table_info(memory_wiki_operations)')}:
                conn.execute("ALTER TABLE memory_wiki_operations ADD COLUMN restore_keys TEXT NOT NULL DEFAULT '[]'")

    @contextmanager
    def _connect(self):
        conn=sqlite3.connect(str(self.db_path),timeout=30);conn.row_factory=sqlite3.Row
        try:
            with conn: yield conn
        finally: conn.close()

    @contextmanager
    def _guard(self,evidence=(),policy_epochs=None):
        from app.runtime.storage.memory_jobs import MemoryJobStore
        with MemoryJobStore(self.db_path,config=self.config).commit_guard(self.owner,[e.model_dump() if hasattr(e,'model_dump') else e for e in evidence],policy_epochs) as conn: yield conn

    @contextmanager
    def write_lock(self):
        with self._lock:
            if self.root.is_symlink() or (self.root/'.admin').is_symlink(): raise ValueError('Wiki symlink forbidden')
            lock=self.root/'.admin'/'write.lock'
            if lock.is_symlink(): raise ValueError('Wiki symlink forbidden')
            with lock.open('a') as stream:
                fcntl.flock(stream,fcntl.LOCK_EX)
                try: yield
                finally: fcntl.flock(stream,fcntl.LOCK_UN)

    def page_path(self,page_id):
        if self.root.is_symlink() or self.base.is_symlink(): raise ValueError('Wiki symlink forbidden')
        if not isinstance(page_id,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}',page_id): raise ValueError('Unsafe page ID')
        category=next((x for x in ('preferences','background','interests','projects','research','experience') if page_id.startswith(x+'-')),'pages')
        directory=self.root/category
        if directory.is_symlink(): raise ValueError('Wiki symlink forbidden')
        directory.mkdir(exist_ok=True)
        path=directory/(page_id+'.md')
        if path.is_symlink() or path.resolve().parent.parent != self.root.resolve(): raise ValueError('Wiki path escape')
        return path

    def read_snapshot(self,page_id):
        path=self.page_path(page_id)
        data=path.read_bytes() if path.exists() else None
        return (decode_page(data),content_hash(data)) if data is not None else (None,None)

    def read_page(self,page_id): return self.read_snapshot(page_id)[0]

    def list_pages(self):
        pages=[]; fact_ids=set()
        paths=[]
        for category in ('preferences','background','interests','projects','research','experience','pages'):
            directory=self.root/category
            if directory.is_symlink(): raise ValueError('Wiki symlink forbidden')
            paths.extend(directory.glob('*.md'))
        for path in sorted(paths):
            if path.name == 'INDEX.md': continue
            page=self.read_page(path.stem)
            if page.page_id != path.stem: raise ValueError('Page filename mismatch')
            for fact in page.facts:
                if fact.user_id != self.owner or fact.id in fact_ids: raise ValueError('Duplicate or foreign Wiki fact')
                fact_ids.add(fact.id)
            pages.append(page)
        return pages

    def _atomic(self,path,data):
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != self.base and self.base in parent.parents): raise ValueError('Wiki symlink forbidden')
        if self.root.resolve() not in path.resolve().parents: raise ValueError('Wiki path escape')
        tmp=path.with_name(path.name+'.tmp-'+os.urandom(8).hex())
        with tmp.open('xb') as stream: stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(tmp,path);self._fsync_dir(path.parent)

    @staticmethod
    def _fsync_dir(path):
        fd=os.open(str(path),os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)

    def suppressions(self):
        if self.root.is_symlink() or (self.root/'.admin').is_symlink(): raise ValueError('Wiki symlink forbidden')
        path=self.root/'.admin'/'suppressions.json'
        if path.is_symlink(): raise ValueError('Wiki symlink forbidden')
        return json.loads(path.read_text(),object_pairs_hook=_unique) if path.exists() else {}

    def set_suppression(self,key,enabled=True):
        # Caller holds commit_guard then Wiki write lock. This is persisted first.
        data=self.suppressions()
        if enabled: data[key]={'suppressed_at':time.time()}
        else: data.pop(key,None)
        self._atomic(self.root/'.admin'/'suppressions.json',json.dumps(data,sort_keys=True).encode())

    @staticmethod
    def evidence_fingerprint(category,raw):
        item=raw.model_dump() if hasattr(raw,'model_dump') else raw
        # Original source identity only, never quotes, values, or model keys.
        source=[category,item.get('kind'),item.get('session_id'),item.get('message_id') if item.get('kind')=='user' else item.get('id')]
        return hashlib.sha256(json.dumps(source,separators=(',',':')).encode()).hexdigest()

    def source_suppressions(self):
        path=self.root/'.admin'/'source-suppressions.json'
        if (self.root/'.admin').is_symlink() or path.is_symlink(): raise ValueError('Wiki symlink forbidden')
        return json.loads(path.read_text(),object_pairs_hook=_unique) if path.exists() else {}

    def suppress_sources(self,category,evidence):
        data=self.source_suppressions();now=time.time()
        for raw in evidence: data[self.evidence_fingerprint(category,raw)]={'suppressed_at':now}
        self._atomic(self.root/'.admin'/'source-suppressions.json',json.dumps(data,sort_keys=True).encode())

    def source_is_suppressed(self,category,evidence,metadata=None,origin=None):
        fences=self.source_suppressions();sources=[e.model_dump() if hasattr(e,'model_dump') else e for e in evidence]
        hits=[fences[self.evidence_fingerprint(category,e)]['suppressed_at'] for e in sources if self.evidence_fingerprint(category,e) in fences]
        if not hits: return False
        meta=metadata or {}
        # A new original user command may renew learning; replaying an old
        # command with an invented remember flag cannot clear this fence.
        renewed=origin=='explicit_user' and meta.get('explicit') is True and meta.get('remember') is True and any(e.get('kind')=='user' and e.get('observed_at',0)>max(hits) and self.evidence_fingerprint(category,e) not in fences for e in sources)
        return not renewed

    def cleanup_orphan_temps_locked(self):
        # Atomic-write drafts have never become canonical or a prepared stage.
        # Under the owner lock no writer can still be using one of these files.
        directories=[self.root,self.root/'.staging']
        directories += [self.root/c for c in ('preferences','background','interests','projects','research','experience','pages')]
        history=self.root/'.history'
        if history.is_symlink(): raise ValueError('Wiki symlink forbidden')
        directories += [p for p in history.iterdir() if p.is_dir()]
        for directory in directories:
            if directory.is_symlink(): raise ValueError('Wiki symlink forbidden')
            for path in directory.glob('*.md.tmp-*'):
                if path.is_symlink(): raise ValueError('Wiki symlink forbidden')
                path.unlink();self._fsync_dir(directory)

    def _links_valid(self,page):
        for target in set(page.links+[link for fact in page.facts for link in fact.links]):
            if target != page.page_id and not self.page_path(target).exists(): raise ValueError('Linked Wiki page does not exist')

    def apply_page_patch(self,op_id,page_id,patches,expected_page_hash,*,evidence=(),policy_epochs=None,restore_keys=()):
        if not isinstance(op_id,str) or not op_id: raise ValueError('Stable operation ID required')
        self.recover(page_id)
        path=self.page_path(page_id)
        with self._guard(evidence,policy_epochs) as conn, self.write_lock():
            existing=conn.execute('SELECT * FROM memory_wiki_operations WHERE owner=? AND op_id=?',(self.owner,op_id)).fetchone()
            if existing:
                if existing['page_id'] != page_id: raise WikiConflict('Operation identity reused')
                if existing['state']=='applied': return self._result(page_id,existing['index_status'])
                raise WikiConflict('Operation needs recovery')
            old=path.read_bytes() if path.exists() else None
            if content_hash(old) != expected_page_hash: raise WikiConflict('Page hash changed')
            current=decode_page(old) if old else None
            if isinstance(patches,WikiPage): page=patches
            elif isinstance(patches,dict) and 'facts' in patches: page=WikiPage.model_validate(patches)
            else:
                facts={f.id:f for f in current.facts} if current else {}
                for patch in patches:
                    fact=patch if isinstance(patch,MemoryItem) else MemoryItem.model_validate(patch)
                    facts[fact.id]=fact
                page=WikiPage(page_id=page_id,title=current.title if current else page_id,page_revision=(current.page_revision+1 if current else 1),facts=list(facts.values()))
            if page.page_id != page_id or any(f.user_id != self.owner for f in page.facts): raise ValueError('Foreign page')
            if page.page_revision != (current.page_revision+1 if current else 1): raise WikiConflict('Page revision must advance exactly once')
            self._links_valid(page)
            other_ids={f.id for other in self.list_pages() if other.page_id!=page_id for f in other.facts}
            if any(f.id in other_ids for f in page.facts): raise ValueError('Duplicate fact ID across pages')
            new=encode_page(page);stage=self.root/'.staging'/(hashlib.sha256(op_id.encode()).hexdigest()+'.md')
            self._atomic(stage,new)
            conn.execute('INSERT INTO memory_wiki_operations (owner,op_id,page_id,old_hash,new_hash,expected_revision,staging,evidence,policy_epochs,state,index_status,error,created_at,result_ids,restore_keys) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(self.owner,op_id,page_id,content_hash(old),content_hash(new),current.page_revision if current else 0,str(stage),json.dumps([e.model_dump() if hasattr(e,'model_dump') else e for e in evidence]),json.dumps(policy_epochs), 'prepared','pending',None,time.time(),json.dumps([f.id for f in page.facts if f.metadata.get('op_id')==op_id] or [f.id for f in page.facts]),json.dumps(list(restore_keys))))
        # Prepared transaction is durable before any canonical file is replaced.
        self._finish(op_id)
        return self._result(page_id,self._refresh_index())

    def _finish(self,op_id):
        with self._connect() as conn:
            row=conn.execute('SELECT * FROM memory_wiki_operations WHERE owner=? AND op_id=?',(self.owner,op_id)).fetchone()
        if not row or row['state']!='prepared': return
        evidence=json.loads(row['evidence']);epochs=json.loads(row['policy_epochs'])
        try:
            with self._guard(evidence,epochs) as conn, self.write_lock():
                if epochs is not None:
                    staged=Path(row['staging'])
                    if staged.parent != self.root/'.staging' or staged.is_symlink(): raise ValueError('Invalid staging path')
                    guard_data=staged.read_bytes() if staged.exists() else (self.page_path(row['page_id']).read_bytes() if self.page_path(row['page_id']).exists() else None)
                    if guard_data is not None:
                        guarded_page=decode_page(guard_data)
                        changed=set(json.loads(row['result_ids']))
                        for fact in guarded_page.facts:
                            if fact.id in changed and self.source_is_suppressed(fact.category,evidence,fact.metadata,fact.origin):
                                raise WikiConflict('Original evidence is suppressed')
                path=self.page_path(row['page_id']); old=path.read_bytes() if path.exists() else None; actual=content_hash(old)
                if actual == row['new_hash']:
                    for key in json.loads(row['restore_keys']): self.set_suppression(key,False)
                    conn.execute("UPDATE memory_wiki_operations SET state='applied',evidence='[]' WHERE owner=? AND op_id=?",(self.owner,op_id)); return
                if actual != row['old_hash']: raise WikiConflict('Recovery found external edit')
                stage=Path(row['staging'])
                if stage.parent != self.root/'.staging' or stage.is_symlink(): raise ValueError('Invalid staging path')
                data=stage.read_bytes()
                if content_hash(data)!=row['new_hash']: raise WikiConflict('Staging hash changed')
                page=decode_page(data)
                # Suppressed facts cannot return through replay or crash recovery.
                suppressed=self.suppressions()
                for fact in page.facts:
                    if self.fact_key(fact) in suppressed and self.fact_key(fact) not in json.loads(row['restore_keys']) and fact.status not in ('deleted','inactive','superseded'):
                        raise WikiConflict('Fact suppressed during commit')
                if old:
                    if (self.root/'.history').is_symlink(): raise ValueError('History symlink forbidden')
                    history=self.root/'.history'/row['page_id'];history.mkdir(exist_ok=True)
                    if history.is_symlink(): raise ValueError('History symlink forbidden')
                    self._atomic(history/(str(row['expected_revision'])+'-'+row['old_hash']+'.md'),old)
                os.replace(stage,path);self._fsync_dir(path.parent)
                for key in json.loads(row['restore_keys']): self.set_suppression(key,False)
                conn.execute("UPDATE memory_wiki_operations SET state='applied',evidence='[]' WHERE owner=? AND op_id=?",(self.owner,op_id))
        except (PermissionError,WikiConflict) as exc:
            with self._connect() as conn: conn.execute("UPDATE memory_wiki_operations SET state='conflict',error=? WHERE owner=? AND op_id=?",(str(exc),self.owner,op_id))
            raise

    def recover(self,page_id=None):
        with self._guard(),self.write_lock(): self.cleanup_orphan_temps_locked()
        with self._connect() as conn:
            rows=conn.execute("SELECT op_id FROM memory_wiki_operations WHERE owner=? AND state='prepared'"+(' AND page_id=?' if page_id else ''),(self.owner,page_id) if page_id else (self.owner,)).fetchall()
        for row in rows: self._finish(row['op_id'])
        if self.index is not None:
            with self._connect() as conn:
                pending=conn.execute("SELECT 1 FROM memory_wiki_operations WHERE owner=? AND state='applied' AND index_status='pending' LIMIT 1",(self.owner,)).fetchone()
            if pending: self._refresh_index()

    def _refresh_index(self):
        if self.index is None: return 'pending'
        try: self.index.rebuild(self.owner);state='current'
        except Exception: state='pending'
        with self._connect() as conn: conn.execute("UPDATE memory_wiki_operations SET index_status=? WHERE owner=? AND state='applied'",(state,self.owner))
        return state

    def _result(self,page_id,index_status):
        page=self.read_page(page_id)
        return ApplyResult(page_id=page_id,page_revision=page.page_revision,content_hash=content_hash(self.page_path(page_id).read_bytes()),fact_ids=[f.id for f in page.facts],revisions={f.id:f.revision for f in page.facts},index_status=index_status)

    @staticmethod
    def fact_key(fact): return json.dumps([fact.category,fact.scope,fact.subject_id,fact.key],ensure_ascii=False,separators=(',',':'))

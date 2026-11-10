"""Explicit offline migration: immutable legacy snapshot -> verified Wiki tree.

Call only after old UI/worker writes are paused and drained. No startup backfill.
The legacy database is opened read-only and copied to an exclusive backup; the
old authority is never modified. Repeated snapshots cannot replace new facts.
"""
from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import time
from app.harness.memory.models import MemoryItem,MemoryObservation,WikiPage
from app.runtime.storage.wiki_store import content_hash,encode_page,decode_page


def _convert(record,service):
    metadata=dict(record.get('metadata') or {});source=metadata.get('source');key=metadata.get('memory_key');kind=record.get('memory_type')
    category='preferences' if key else {'research_direction':'interests','task_conclusion':'research','user_preference':'background'}.get(kind,'background')
    now=record.get('timestamp') or metadata.get('observed_at') or time.time()
    observed=metadata.get('observed_at') or now
    deleted=metadata.get('deleted') is True
    owner=record.get('user_id') or metadata.get('user_id') or 'default'
    quote=metadata.get('source_quote');message_id=metadata.get('source_message_id')
    explicit=(metadata.get('explicit') is True and source in ('explicit_user','llm_extraction')
              and isinstance(metadata.get('session_id'),str) and bool(metadata['session_id'])
              and type(message_id) is int and message_id>0 and isinstance(quote,str) and bool(quote.strip())
              and metadata.get('user_id',owner)==owner and type(observed) in (int,float) and math.isfinite(observed) and observed>0)
    verified_evidence=[]
    if explicit:
        observation=MemoryObservation(id='message:'+str(message_id),session_id=metadata['session_id'],message_id=message_id,task_id='legacy-session:'+metadata['session_id'],kind='user',quote=quote,observed_at=observed)
        try:
            with service._jobstore().commit_guard(owner,[observation]): pass
            verified_evidence=[observation]
        except (PermissionError,sqlite3.Error,ValueError): explicit=False
    if source in ('explicit_user','llm_extraction') and not explicit: metadata['legacy_source_unverified']=True
    origin='user_edit' if source=='explicit_ui' else ('explicit_user' if explicit else 'legacy')
    status='deleted' if deleted else ('superseded' if metadata.get('active') is False else ('active' if origin in ('user_edit','explicit_user') else 'candidate'))
    evidence=verified_evidence
    owner=record.get('user_id') or metadata.get('user_id') or 'default'
    scope=metadata.get('scope','global');subject=metadata.get('subject_id','general');key=key or 'legacy:'+record['memory_id']
    from app.harness.memory.service import MemoryService
    return MemoryItem(id=record['memory_id'],revision=metadata.get('revision') or record['memory_id'],user_id=owner,category=category,scope=scope,subject_id=subject,key=key,value=metadata.get('value'),content=record.get('content',''),title=metadata.get('title',''),status=status,origin=origin,user_locked=source=='explicit_ui',created_at=now,updated_at=metadata.get('updated_at') or now,observed_at=observed,evidence=evidence,metadata={**metadata,'legacy_memory_type':kind,'migration':True},page_id=MemoryService._page_id(category,scope,subject))


def migrate_records(records,service,snapshot_id):
    records=list(records)
    base=service.wiki_root
    if base.is_symlink(): raise ValueError('Wiki symlink forbidden')
    base.mkdir(parents=True,exist_ok=True)
    global_manifest=base/'.migration.json'
    if global_manifest.is_symlink(): raise ValueError('Migration manifest symlink forbidden')
    if global_manifest.exists():
        previous=json.loads(global_manifest.read_text())
        if previous['snapshot_id']!=snapshot_id: raise ValueError('Wiki already migrated; refusing another legacy snapshot')
        return {'imported':0,'snapshot_id':snapshot_id,'owners':previous['owners']}
    ids=[r['memory_id'] for r in records]
    if len(ids)!=len(set(ids)): raise ValueError('Duplicate legacy memory ID')
    converted=[_convert(r,service) for r in records]  # Validate whole snapshot before any page write.
    owners=sorted({f.user_id for f in converted});count=0
    for owner in owners:
        store=service.store(owner);manifest=store.root/'.admin'/'migration.json'
        if manifest.exists():
            prior=json.loads(manifest.read_text())
            if prior['snapshot_id']!=snapshot_id: raise ValueError('Wiki already migrated; refusing another legacy snapshot')
            continue
        existing={f.id:f for f in service._raw_items(owner)}
        # Resume permits identical already-imported IDs, never overrides Wiki edits.
        for fact in converted:
            if fact.user_id!=owner: continue
            if fact.id in existing:
                if existing[fact.id].model_dump()!=fact.model_dump(): raise ValueError('Legacy migration would overwrite Wiki fact')
                continue
            page=store.read_page(fact.page_id);path=store.page_path(fact.page_id)
            facts=page.facts+[fact] if page else [fact]
            new=WikiPage(page_id=fact.page_id,title=page.title if page else fact.subject_id,page_revision=page.page_revision+1 if page else 1,facts=facts)
            if fact.status=='deleted':
                with store._guard(),store.write_lock(): store.set_suppression(store.fact_key(fact))
            store.apply_page_patch('migration:'+snapshot_id+':'+fact.id,fact.page_id,new,content_hash(path.read_bytes()) if path.exists() else None)
            if decode_page(encode_page(new)).model_dump()!=new.model_dump(): raise ValueError('Migration round-trip mismatch')
            count+=1
        with store._guard(),store.write_lock(): store._atomic(manifest,json.dumps({'version':1,'snapshot_id':snapshot_id,'ids':sorted(f.id for f in converted if f.user_id==owner)},sort_keys=True).encode())
        store._refresh_index()
    payload=json.dumps({'version':1,'snapshot_id':snapshot_id,'owners':owners,'ids':sorted(ids)},sort_keys=True).encode()
    temporary=base/('.migration-'+os.urandom(8).hex()+'.tmp')
    with temporary.open('xb') as stream: stream.write(payload);stream.flush();os.fsync(stream.fileno())
    os.replace(temporary,global_manifest)
    from app.runtime.storage.wiki_store import WikiStore
    WikiStore._fsync_dir(base)
    return {'imported':count,'snapshot_id':snapshot_id,'owners':owners}


def migrate_database(*,legacy_db,backup_path,wiki_root,index_path,chat_db_path,writes_paused=False):
    if not writes_paused: raise ValueError('Pause and drain legacy writers before migration')
    source=Path(legacy_db).absolute();backup=Path(backup_path).absolute();target=Path(wiki_root).absolute()
    if target.exists() and any(target.iterdir()): raise ValueError('Target Wiki must be empty; refusing overwrite')
    if backup.exists(): raise ValueError('Backup must be a new path')
    backup.parent.mkdir(parents=True,exist_ok=True)
    with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as reader:
        # SQLite backup includes WAL contents and obtains one consistent snapshot.
        with sqlite3.connect(backup) as out: reader.backup(out)
    os.chmod(backup,0o400)
    with sqlite3.connect(backup.as_uri()+'?mode=ro',uri=True) as reader:
        records=[json.loads(row[0]) for row in reader.execute('SELECT payload FROM memory_records ORDER BY position')]
    digest=hashlib.sha256(backup.read_bytes()).hexdigest()
    stage=target.with_name(target.name+'.migrating-'+digest[:12])
    if stage.exists(): raise ValueError('Migration staging already exists; inspect or resume explicitly')
    from app.harness.memory.service import MemoryService
    service=MemoryService(wiki_root=stage,index_path=index_path,chat_db_path=chat_db_path)
    result=migrate_records(records,service,digest)
    actual=[f for owner in result['owners'] for f in service._raw_items(owner)]
    if sorted(f.id for f in actual)!=sorted(r['memory_id'] for r in records): raise ValueError('Migration ID/count validation failed')
    if target.exists(): target.rmdir()
    target.parent.mkdir(parents=True,exist_ok=True);os.replace(stage,target)
    from app.runtime.storage.wiki_store import WikiStore
    WikiStore._fsync_dir(target.parent)
    # Rebuild after rename so no projection retains a staging location.
    final=MemoryService(wiki_root=target,index_path=index_path,chat_db_path=chat_db_path)
    for owner in result['owners']: final.index.rebuild(owner)
    return {**result,'backup_path':str(backup),'wiki_root':str(target),'configuration_switch_required':True}

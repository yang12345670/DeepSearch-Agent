"""Disposable page/fact projections, never a second authoritative memory body."""
from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from app.runtime.storage.wiki_store import WikiStore,content_hash

class WikiIndex:
    def __init__(self,path,wiki_root,chat_db_path):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.wiki_root=wiki_root;self.chat_db_path=chat_db_path
        with self._connect() as conn: self.ensure_schema(conn)
    @staticmethod
    def ensure_schema(conn):
            conn.execute('CREATE TABLE IF NOT EXISTS wiki_fact_index(owner TEXT,id TEXT,page_id TEXT,page_revision INT,content_hash TEXT,category TEXT,scope TEXT,status TEXT,search_text TEXT,PRIMARY KEY(owner,id))')
            conn.execute('CREATE TABLE IF NOT EXISTS wiki_link_index(owner TEXT,page_id TEXT,target TEXT,PRIMARY KEY(owner,page_id,target))')
    @contextmanager
    def _connect(self):
        conn=sqlite3.connect(str(self.path),timeout=30)
        try:
            with conn: yield conn
        finally: conn.close()
    def rebuild(self,owner):
        store=WikiStore(self.wiki_root,self.chat_db_path,owner)
        pages=store.list_pages(); rows=[];links=[]
        for page in pages:
            digest=content_hash(store.page_path(page.page_id).read_bytes())
            for f in page.facts:
                rows.append((owner,f.id,page.page_id,page.page_revision,digest,f.category,f.scope,f.status,' '.join([f.title,f.content,str(f.value),f.key])))
            links.extend((owner,page.page_id,target) for target in set(page.links+[x for f in page.facts for x in f.links]))
        with self._connect() as conn:
            self.ensure_schema(conn)
            conn.execute('BEGIN IMMEDIATE');conn.execute('DELETE FROM wiki_fact_index WHERE owner=?',(owner,));conn.execute('DELETE FROM wiki_link_index WHERE owner=?',(owner,))
            conn.executemany('INSERT INTO wiki_fact_index VALUES (?,?,?,?,?,?,?,?,?)',rows)
            conn.executemany('INSERT INTO wiki_link_index VALUES (?,?,?)',links)
        lines=['# 我的记忆','', '按主题组织的长期记忆。事实与来源保存在对应主题页。','']
        for page in pages:
            path=store.page_path(page.page_id).relative_to(store.root).as_posix()
            lines.append('- ['+page.title.replace('[','').replace(']','')+']('+path+')')
        with store.write_lock(): store._atomic(store.root/'INDEX.md','\n'.join(lines).encode())
        return len(rows)
    def list_items(self,owner):
        store=WikiStore(self.wiki_root,self.chat_db_path,owner);out=[]
        with self._connect() as conn: rows=conn.execute('SELECT id,page_id,content_hash FROM wiki_fact_index WHERE owner=?',(owner,)).fetchall()
        for identity,page_id,digest in rows:
            path=store.page_path(page_id)
            if not path.exists() or content_hash(path.read_bytes()) != digest: continue
            page=store.read_page(page_id)
            out.extend(f for f in page.facts if f.id==identity and store.fact_key(f) not in store.suppressions())
        return out

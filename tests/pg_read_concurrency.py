"""Measured native page reads and permission changes on a disposable release-test DB."""
import concurrent.futures
import json
import os
from pathlib import Path
import statistics
import sys
import time
from sqlalchemy import text
sys.path.insert(0,str(Path(__file__).resolve().parent))
import test_e2e as original
from app import db
def run():
    assert os.environ['WIKIHUB_STORE']=='postgres' and os.environ.get('WIKIHUB_STAGE')!='1'
    app=original.setup()
    client=app.test_client()
    key=original.test_agent_account_creation(client)
    headers={'Authorization':'Bearer '+key}
    paths=[]
    for name in ('first','second'):
        assert client.post('/api/v1/wikis',json={'slug':name,'title':name},headers=headers).status_code==201
        wiki='/api/v1/wikis/agent1/'+name+'/pages'
        assert client.post(wiki,json={'path':'outside/probe.md','content':'Synthetic public measurement','visibility':'public'},headers=headers).status_code==201
        paths.append(wiki+'/outside/probe.md')
    def read(i):
        viewer=app.test_client()
        start=time.monotonic()
        res=viewer.get(paths[i%len(paths)])
        assert res.status_code==200 and 'Synthetic public measurement' in res.get_json()['content']
        return (time.monotonic()-start)*1000
    with app.app_context(), db.engine.connect() as writer, db.engine.connect().execution_options(isolation_level='REPEATABLE READ') as slow:
        assert writer.execute(text("SELECT current_database()")).scalar_one()=='wikihub_test'
        writer.execute(text('SELECT pg_advisory_xact_lock(713596421)'))
        slow.execute(text('SET TRANSACTION READ ONLY'))
        before=slow.execute(text("SELECT count(*) FROM pages WHERE path='outside/probe.md' AND visibility='public'")).scalar_one()
        assert before==2
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            times=sorted(pool.map(read,range(24)))
        writer.rollback()
        assert client.post(paths[0]+'/visibility',json={'visibility':'private'},headers=headers).status_code==200
        assert slow.execute(text("SELECT count(*) FROM pages WHERE path='outside/probe.md' AND visibility='public'")).scalar_one()==before
        denied=app.test_client().get(paths[0])
        assert denied.status_code==401 and denied.get_json()["error"]=="authentication_required"
        assert b"Synthetic public measurement" not in denied.data
        assert denied.headers["Cache-Control"]=="no-store"
        assert app.test_client().get(paths[1]).status_code==200
    print(json.dumps({'reads':len(times),'concurrent_clients':4,'repos':2,'median_ms':round(statistics.median(times),2),'p95_ms':round(times[22],2),'max_ms':round(max(times),2),'revocation_seen':True,'other_repo_still_readable':True}))


if __name__ == "__main__":
    run()

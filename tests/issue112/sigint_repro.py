#!/usr/bin/env python3
"""Real first-SIGINT fast-stop and restart regressions, adapted from the investigation."""
import argparse, json, os, signal, sqlite3, subprocess, sys, threading, time, urllib.request
from contextlib import closing
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('repo',type=Path);p.add_argument('out',type=Path)
p.add_argument('--case', choices=['legacy-decode','legacy-prepare-notes','profile-no-autosave',
                                 'profile-decode','profile-prepare-notes']);a=p.parse_args()
repo=a.repo.resolve();out=a.out.resolve();out.mkdir(parents=True,exist_ok=True)
sys.path.insert(0,str(repo))
from ctxproxy.fake_engine import FakeEngine
from ctxproxy.core import NOTES_MARK_EN
from tests.test_proxy import history,tool_round
results=[]

def wait_for(fn, timeout=10):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if fn():return
        time.sleep(.01)
    raise AssertionError('barrier timed out')


def run(name,profiles,autosave,phase):
    folder=out/name;folder.mkdir()
    entered=threading.Event();release=threading.Event();client_result={}
    def policy(body):
        notes=str(body['messages'][-1].get('content','')).startswith(NOTES_MARK_EN)
        seed = any(m.get('content') == 'PERSISTED_ISSUE112_SENTINEL' for m in body['messages'])
        if not seed and body.get('max_tokens') != 1 and notes == (phase=='notes'):
            entered.set()
            if not release.wait(20): raise AssertionError('harness did not release upstream')
        return {'role':'assistant','content':'synthetic notes' if notes else 'ok'}
    eng=FakeEngine(policy);url=eng.start()
    cfg={'engine':'strata','auto_config':False,'window':131072,'mask_enabled':False,
         'slot_save':True,'seal_experimental':False,'autosave':autosave,'autorestore':True,
         'autosave_poll_s':1,'autosave_idle_s':180,'kv_archive':False,'prompt_language':'en',
         'slot_dir':str(folder/'slots')}
    if phase=='notes':cfg.update(window=18000,reserve=4000,default_response=2000,response_floor=2000,
        notes_max_tokens=1000,tail_max=6000)
    # Match the engine-reported window; setup does not rescale away the intended freeze.
    eng.n_ctx=cfg['window']
    if profiles:cfg['profiles']={'m':{}}
    config=folder/'config.json';config.write_text(json.dumps(cfg))
    port=folder/'port.json';env={**os.environ,'PORT_FILE':str(port),'PYTHONDONTWRITEBYTECODE':'1'}
    cmd=[sys.executable,str(Path(__file__).with_name('server_observed.py')),str(repo),
         '--host','127.0.0.1','--port','0','--upstream',url,'--data',str(folder/'data'),'--config',str(config)]
    log=(folder/'process.log').open('w');proc=subprocess.Popen(cmd,stdout=log,stderr=log,env=env,start_new_session=True)
    client=None
    try:
        wait_for(lambda:port.exists() or proc.poll() is not None)
        assert proc.poll() is None, (folder/'process.log').read_text()
        addr=json.loads(port.read_text());base='http://127.0.0.1:'+str(addr[1])
        seed_body={'model':'m','messages':[{'role':'user','content':'PERSISTED_ISSUE112_SENTINEL'}], 'max_tokens':10}
        seed_req=urllib.request.Request(base+'/v1/chat/completions',data=json.dumps(seed_body).encode(),headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(seed_req,timeout=5) as r:
            assert r.status==200
            r.read()
        persisted=[]
        for dbpath in (folder/'data').rglob('archive.sqlite'):
            with closing(sqlite3.connect(dbpath)) as db:
                rows=db.execute("SELECT rid,conv,idx,role,content FROM archive WHERE content=?",('PERSISTED_ISSUE112_SENTINEL',)).fetchall()
            if rows:persisted.append((str(dbpath),rows))
        assert persisted, 'seed must be committed before SIGINT'
        if phase=='notes':
            h=history(1)
            h += [{'role':'assistant','content':'step done'},{'role':'user','content':'go on'}]
            for k in range(1,6):h+=tool_round(k,10000)
        else:h=[{'role':'user','content':'slow synthetic request'}]
        body={'model':'m','messages':h,'stream':phase=='notes','max_tokens':2000}
        def request():
            try:
                req=urllib.request.Request(base+'/v1/chat/completions',data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=20) as r:client_result.update(status=r.status,bytes=len(r.read()))
            except Exception as e:client_result['error']=type(e).__name__+': '+str(e)
        client=threading.Thread(target=request,daemon=True);client.start()
        wait_for(entered.is_set)
        # Allow the real profile-autosave worker to reach d.lock while request owns it.
        time.sleep(1.3)
        proc.send_signal(signal.SIGUSR1);time.sleep(.05)
        t0=time.monotonic();proc.send_signal(signal.SIGINT)
        blocked=False
        try:proc.wait(timeout=1.2)
        except subprocess.TimeoutExpired:blocked=True
        first_ms=round((time.monotonic()-t0)*1000,2)
        upstream_blocked_at_first_observation = not release.is_set()
        if blocked:
            proc.send_signal(signal.SIGUSR1);time.sleep(.05)
        total_ms=round((time.monotonic()-t0)*1000,2)
        assert not blocked,(name,'first SIGINT must exit within 1.2s while upstream remains blocked')
        rc=proc.returncode
        assert rc==0,rc
        assert not release.is_set()
        log.flush()
        assert 'closed database' not in (folder/'process.log').read_text().lower()
        for dbpath, rows in persisted:
            with closing(sqlite3.connect(dbpath)) as db:
                assert db.execute('PRAGMA integrity_check').fetchone()==('ok',)
                assert db.execute("SELECT rid,conv,idx,role,content FROM archive WHERE content=?",('PERSISTED_ISSUE112_SENTINEL',)).fetchall()==rows
        # A real server restart on the same data directory proves lock release and application reads.
        release.set()
        if client:client.join(3)
        port.unlink()
        restart_log=(folder/'restart.log').open('w')
        restart=subprocess.Popen(cmd,stdout=restart_log,stderr=restart_log,env=env,start_new_session=True)
        try:
            wait_for(lambda:port.exists() or restart.poll() is not None)
            assert restart.poll() is None
            restart_base='http://127.0.0.1:'+str(json.loads(port.read_text())[1])
            for _, rows in persisted:
                for row in rows:
                    with urllib.request.urlopen(restart_base+'/v1/strata/archive/'+row[0],timeout=5) as r:
                        assert json.loads(r.read())['content']==row[4]
            restart.send_signal(signal.SIGINT)
            restart.wait(timeout=1.2)
            assert restart.returncode==0
        finally:
            if restart.poll() is None:restart.kill();restart.wait()
            restart_log.close()
        assert 'closed database' not in (folder/'restart.log').read_text().lower()
        results.append({'name':name,'profiles':profiles,'autosave':autosave,'phase':phase,
            'first_sigint_exited_within_1_2s':not blocked,'first_observation_ms':first_ms,
            'signals_for_initial_exit':1,'exit_ms_after_first':total_ms,'returncode':rc,
            'persisted_rows_verified_after_restart':sum(len(rows) for _, rows in persisted),
            'upstream_still_blocked_at_first_observation':upstream_blocked_at_first_observation,
            'command':cmd,'port':addr[1],'client':client_result})
        (out/'results.json').write_text(json.dumps(results,indent=2))
    finally:
        if proc.poll() is None:proc.kill();proc.wait()
        release.set()
        if client:client.join(3)
        eng.stop();log.close()

for spec in [('legacy-decode',False,True,'decode'),
             ('legacy-prepare-notes',False,True,'notes'),
             ('profile-no-autosave',True,False,'decode'),
             ('profile-decode',True,True,'decode'),
             ('profile-prepare-notes',True,True,'notes')]:
    if not a.case or spec[0] == a.case:
        run(*spec)
(out/'results.json').write_text(json.dumps(results,indent=2))
for r in results:print(json.dumps(r))
print(str(len(results))+' first-SIGINT and restart scenarios passed')

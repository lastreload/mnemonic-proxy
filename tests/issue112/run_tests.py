#!/usr/bin/env python3
"""One-command CPU regression runner, adapted from the investigation's run_tests.py.

Usage: python3 tests/issue112/run_tests.py NEW_OUTPUT_DIRECTORY
The canonical suite includes both reused harnesses via test_issue112_process.
"""
import datetime, hashlib, json, os, platform, re, subprocess, sys, time
from pathlib import Path
root=Path(__file__).resolve().parents[2]
out=(Path(sys.argv[1]).resolve() if len(sys.argv)>1 else root.parent/('run-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S')))
out.mkdir(parents=True,exist_ok=False)
env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','ISSUE112_EVIDENCE':str(out/'regressions')}
scratch=out/'scratch';scratch.mkdir();env['TMPDIR']=str(scratch)
receipts=[]


def git(*cmd):
    return subprocess.check_output(['git','-C',str(root),*cmd],text=True).strip()


def run(name,cmd,cwd):
    print(name,flush=True)
    t=time.monotonic()
    with (out/(name+'.log')).open('wb') as log:
        r=subprocess.run(cmd,cwd=cwd,env=env,stdout=log,stderr=subprocess.STDOUT,timeout=1800)
    receipts.append({'name':name,'command':cmd,'cwd':str(cwd),'returncode':r.returncode,'seconds':round(time.monotonic()-t,3)})
    (out/'commands.json').write_text(json.dumps(receipts,indent=2))
    if r.returncode:raise SystemExit('Failed: '+str(out/(name+'.log')))


# Include untracked source tests during development, not ignored runtime files.
files=sorted(set(git('ls-files').splitlines()+git('ls-files','--others','--exclude-standard').splitlines()))
manifest={p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in files if (root/p).is_file()}
head=git('rev-parse','HEAD');status=git('status','--porcelain')
(out/'source-before.json').write_text(json.dumps(manifest,indent=2))
(out/'runtime.json').write_text(json.dumps({'python':sys.version,'platform':platform.platform(),
    'head':head,'status':status,'TMPDIR':str(scratch)},indent=2))
run('full-suite',[sys.executable,'-m','unittest','discover','-s','tests','-t','.','-v'],root)
text=(out/'full-suite.log').read_text()
summary=re.search(r'Ran (\d+) tests in ([\d.]+)s\s+OK(?: \(skipped=(\d+)\))?\s*$',text)
assert summary, 'successful exit without a complete unittest summary is not a passing suite'
(out/'summary.json').write_text(json.dumps({'tests':int(summary[1]),'seconds':float(summary[2]),
    'skipped':int(summary[3] or 0),'failures':0,'errors':0},indent=2))
assert git('rev-parse','HEAD')==head
assert git('status','--porcelain')==status
assert manifest=={p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in manifest}
(out/'integrity.json').write_text(json.dumps({'source_files_unchanged':len(manifest),'status_unchanged':True},indent=2))
print('All commands passed; evidence in '+str(out),flush=True)

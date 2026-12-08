"""Selected, freshly revalidated recovery. Never delete source or history by size alone."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import time
import git_integration


def free_bytes():
    return shutil.disk_usage('/System/Volumes/Data').free


def unused(path):
    result = subprocess.run(['/usr/sbin/lsof', '-t', '+D' if Path(path).is_dir() else '--', str(path)], capture_output=True, timeout=30)
    if result.returncode != 1 or result.stdout or result.stderr:
        raise ValueError('사용 중이거나 열린 파일 검사가 불완전해 보존합니다.')


def fingerprint(path):
    path = Path(path)
    if path.is_symlink() or not path.exists():
        raise ValueError('경로 별칭 또는 사라진 항목을 보존합니다.')
    rows = [path]
    if path.is_dir():
        for base, dirs, files in os.walk(path, followlinks=False):
            rows.extend(Path(base)/name for name in dirs+files)
    h = hashlib.sha256()
    for item in sorted(set(rows)):
        s = item.lstat()
        h.update(json.dumps([str(item.relative_to(path)),s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,os.readlink(item) if item.is_symlink() else None]).encode())
    return h.hexdigest()


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(4*1024*1024), b''): h.update(block)
    return h.hexdigest()


def cache_candidates(home=None):
    home = Path(home or Path.home()).resolve()
    found = []
    updates = home/'Library/Caches/com.openai.codex/org.sparkle-project.Sparkle/Installation'
    versions = []
    if updates.is_dir() and not any(p.is_symlink() for p in [updates, *updates.parents] if p != home):
        for folder in updates.iterdir():
            if folder.is_symlink() or not folder.is_dir(): continue
            apps = list(folder.glob('*/*.app/Contents/Info.plist'))
            if len(apps) != 1: continue
            try:
                info = plistlib.loads(apps[0].read_bytes())
                if info.get('CFBundleIdentifier') == 'com.openai.codex':
                    versions.append((int(info['CFBundleVersion']), folder))
            except (OSError, ValueError, KeyError, plistlib.InvalidFileException): continue
    if len(versions) > 1:
        newest = max(v for v,_ in versions)
        for version, folder in versions:
            if version < newest:
                found.append({'kind':'superseded-codex-update','path':str(folder),'version':version,'preservedVersion':newest})
    downloads = home/'Library/Caches/electron'
    preserved = {}
    if downloads.is_dir() and not downloads.is_symlink():
        for p in sorted(downloads.rglob('electron-*.zip'), key=lambda p:(len(p.parts),str(p))):
            if p.is_symlink() or not p.is_file() or any(x.is_symlink() for x in p.parents if x != home): continue
            digest = sha256(p)
            if digest in preserved:
                found.append({'kind':'duplicate-download','path':str(p),'preservedPath':str(preserved[digest]),'sha256':digest})
            else: preserved[digest] = p
    return found


def canonical_anchor(repo, home=None):
    # Checkpoints can name an old primary checkout; compare against custody's live canonical HEAD.
    registry=Path(home or Path.home())/'.codex/workflow/source-custody/registry.json'
    if not registry.is_file(): return repo
    common=git_integration.git(repo,'rev-parse','--path-format=absolute','--git-common-dir').stdout.strip()
    matches=set()
    for entry in json.loads(registry.read_text()).get('repositories',[]):
        path=entry.get('path','')
        if not isinstance(path,str) or not Path(path).is_dir() or Path(path).is_symlink(): continue
        result=git_integration.git(path,'rev-parse','--path-format=absolute','--git-common-dir',check=False)
        if result.returncode==0 and result.stdout.strip()==common: matches.add(path)
    if len(matches)>1: raise ValueError('동일 저장소의 정본 경로가 충돌해 보존합니다.')
    return next(iter(matches)) if matches else repo


def discover(tasks, home=None):
    if tasks.get('status')!='ok': raise ValueError('작업 기록을 읽지 못해 원본을 보존합니다.')
    home=Path(home or Path.home()); registry=home/'.codex/workflow/source-custody/registry.json'
    registered=json.loads(registry.read_text()).get('repositories',[]) if registry.is_file() else []
    registered.sort(key=lambda x:'Oasis' not in x.get('product',''))
    paths=[x.get('path','') for x in registered]+[x.get('repo','') for x in tasks.get('items',[])]
    seen_paths,seen_common,items=set(),set(),[]; errors=[]; deadline=time.monotonic()+20; incomplete=False
    for path in paths:
        if time.monotonic()>deadline: incomplete=True; break
        if not isinstance(path,str) or not path.startswith('/') or path in seen_paths: continue
        seen_paths.add(path)
        if not Path(path).is_dir() or Path(path).is_symlink(): continue
        git_marker=Path(path)/'.git'
        if git_marker.is_symlink():
            errors.append({'path':path,'error':'Git metadata path is a symlink; preserving it for review.'}); incomplete=True; continue
        if not git_marker.exists(): continue
        try:
            common=subprocess.run(['/usr/bin/git','-C',path,'rev-parse','--path-format=absolute','--git-common-dir'],capture_output=True,text=True,timeout=5)
            if common.returncode:
                errors.append({'path':path,'error':common.stderr.strip()[:300]}); incomplete=True; continue
            common_path=Path(common.stdout.strip()).resolve()
            if str(common_path) in seen_common: continue
            seen_common.add(str(common_path))
            listing_result=subprocess.run(['/usr/bin/git','-C',path,'worktree','list','--porcelain'],capture_output=True,text=True,timeout=5)
            if listing_result.returncode: raise ValueError(listing_result.stderr.strip()[:300])
            listing=listing_result.stdout
            # Enumerate each repository immediately; never spend the whole budget collecting anchors.
            for block in listing.strip().split('\n\n'):
                fields=dict(line.split(' ',1) for line in block.splitlines() if ' ' in line)
                source=fields.get('worktree')
                if source and source!=path and Path(source).resolve()!=common_path and not any(x in ('locked','prunable') for x in block.splitlines()):
                    items.append({'repo':path,'path':source,'branch':fields.get('branch',''),'head':fields.get('HEAD','')})
        except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
            errors.append({'path':path,'error':str(exc)[:300]}); incomplete=True
            if isinstance(exc,subprocess.TimeoutExpired): break
    return {'status':'ok','items':items,'incomplete':incomplete,'repoCount':len(seen_common),'errors':errors[:20],'observedAt':datetime.datetime.now().astimezone().isoformat()}


def preview(worktrees, tasks, target_gb, home=None):
    if not isinstance(target_gb,(int,float)) or isinstance(target_gb,bool) or not 1 <= target_gb <= 10000:
        raise ValueError('목표 여유 공간은1~10000GB 숫자가 필요합니다.')
    free = free_bytes()
    if free>=target_gb*1e9:
        return {'createdAt':time.time(),'targetBytes':int(target_gb*1e9),'freeBeforeBytes':free,'goalMet':True,'candidates':[],'preserved':[],'note':'실측으로 목표가 충족되어 추가 정리를 중단했습니다.'}
    if tasks.get('status') != 'ok': raise ValueError('작업 소유권 목록을 읽지 못해 실행 계획을 만들지 않습니다.')
    protected = [x.get('repo','') for x in tasks.get('items',[])]
    candidates, preserved = [], []
    anchors = {}
    deadline = time.monotonic()+60
    incomplete = worktrees.get('incomplete',False)
    # Cached lists only nominate paths; Git, leases and open files are freshly checked.
    for item in worktrees.get('items',[]):
        if time.monotonic()>deadline:
            incomplete=True; break
        if item.get('path') == item.get('repo'): continue
        try:
            if item['repo'] not in anchors: anchors[item['repo']]=canonical_anchor(item['repo'], home)
            anchor=anchors[item['repo']]
            item=dict(item,repo=anchor)
            if item['path']==anchor: continue
            plan = git_integration.retirement_preview(item, protected)
            candidates.append({'kind':'integrated-checkout','path':item['path'],'repo':item['repo'],'gitPlan':plan,'displayBytes':item.get('logicalBytes',0)})
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            preserved.append({'path':item.get('path'),'reason':str(exc)[:250]})
    for candidate in cache_candidates(home):
        try:
            unused(candidate['path']); candidate['fingerprint'] = fingerprint(candidate['path']); candidates.append(candidate)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            preserved.append({'path':candidate['path'],'reason':str(exc)[:250]})
    for item in candidates:
        item['id'] = hashlib.sha256(json.dumps(item,sort_keys=True).encode()).hexdigest()[:24]
    free = free_bytes()
    return {'createdAt':time.time(),'targetBytes':int(target_gb*1e9),'freeBeforeBytes':free,'goalMet':free>=target_gb*1e9,'candidates':candidates,'preserved':preserved,'inspectionIncomplete':incomplete,'inspectionErrors':worktrees.get('errors',[]),'note':('일부 저장소만 검사했습니다. ' if incomplete else '') + (str(worktrees.get('errors',[{}])[0].get('error',''))+' ' if worktrees.get('errors') else '') + str(len(candidates))+'개 검토 가능 · '+str(len(preserved))+'개 보존. 폴더 표시 크기는 실제 회수량이 아닙니다. 한 항목씩 확인 후 실행하고 목표가 충족되면 추가 정리를 중단합니다.'}


def apply(plan, candidate_id, tasks, confirmed=False, home=None):
    if not confirmed or not 0 <= time.time()-plan.get('createdAt',0) <= 600:
        raise ValueError('10분 이내 계획과 선택한 한 항목의 명시적 확인이 필요합니다.')
    if tasks.get('status') != 'ok': raise ValueError('작업 소유권을 확인하지 못해 보존합니다.')
    before = free_bytes()
    if before >= plan['targetBytes']:
        return {'status':'goal-already-met','freeBeforeBytes':before,'freeAfterBytes':before,'targetBytes':plan['targetBytes'],'goalMet':True}
    selected = next((x for x in plan.get('candidates',[]) if x.get('id') == candidate_id),None)
    if selected is None: raise ValueError('현재 계획에서 선택된 항목이 없습니다.')
    if selected['kind'] == 'integrated-checkout':
        protected = [x.get('repo','') for x in tasks.get('items',[])]
        detail = git_integration.retire(selected,selected['gitPlan'],protected,True)
    else:
        # Re-enumerate the allowlisted caches, preserving newest update / one identical download.
        current = next((x for x in cache_candidates(home) if x == {k:v for k,v in selected.items() if k not in ('id','fingerprint')}),None)
        if current is None: raise ValueError('캐시의 버전·보존 사본·내용이 바뀌어 보존합니다.')
        path = Path(selected['path']); unused(path)
        if fingerprint(path) != selected['fingerprint']: raise ValueError('선택 이후 경로가 바뀌어 보존합니다.')
        if path.is_dir(): shutil.rmtree(path)
        else: path.unlink()
        detail = {'path':str(path),'preservedPath':selected.get('preservedPath'),'preservedVersion':selected.get('preservedVersion')}
    after = free_bytes()
    return {'status':'recovered','kind':selected['kind'],'detail':detail,'freeBeforeBytes':before,'freeAfterBytes':after,'volumeDeltaBytes':after-before,'targetBytes':plan['targetBytes'],'goalMet':after>=plan['targetBytes'],'note':'볼륨 전체 변화이며 동시 쓰기와APFS 공유 블록의 영향을 포함합니다.'}

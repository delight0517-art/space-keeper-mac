"""Local lossless cold storage. Explicit opt-in: Codex requires restore before reading."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import plistlib
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import verified_recovery


def sync_file(path):
    with Path(path).open('rb') as f: os.fsync(f.fileno())

def sync_dir(path):
    fd=os.open(str(path),os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)

def atomic(path, data):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp = tempfile.mkstemp(prefix='.archive-manifest-',dir=path.parent)
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'w') as f:
            json.dump(data,f,indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path); sync_dir(path.parent)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


class Archive:
    def __init__(self, home=None, state=None):
        self.home=Path(home or Path.home()).resolve()
        self.root=self.home/'.codex/archived_sessions'
        self.database=self.home/'.codex/state_5.sqlite'
        self.state=Path(state or self.home/'Library/Application Support/SpaceSteward/codex-cold-storage')
        self.manifest=self.state/'manifest.json'
        self.zstd=shutil.which('zstd') or '/opt/homebrew/bin/zstd'

    def read(self):
        return json.loads(self.manifest.read_text()) if self.manifest.exists() else {'schema':1,'items':{},'warm':[],'coldStorageEnabled':False}

    @contextlib.contextmanager
    def lock(self):
        if any(p.is_symlink() for p in [self.root,*self.root.parents,self.state,*self.state.parents]):
            raise ValueError('별칭 경로는 변경하지 않습니다.')
        self.state.mkdir(parents=True,exist_ok=True,mode=0o700)
        with (self.state/'lock').open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            yield

    def archived(self,path):
        match=re.search(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})',path.name)
        if not match or path.parent!=self.root or path.is_symlink(): return False
        with contextlib.closing(sqlite3.connect('file:'+str(self.database)+'?mode=ro',uri=True,timeout=2)) as c:
            row=c.execute('SELECT archived,rollout_path FROM threads WHERE id=?',(match.group(1),)).fetchone()
        return bool(row and row[0] and Path(row[1])==path)

    def decoded(self,path):
        h=hashlib.sha256(); count=0
        with subprocess.Popen([self.zstd,'-q','-d','-c',str(path)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as p:
            for b in iter(lambda:p.stdout.read(4*1024*1024),b''):
                h.update(b); count+=len(b)
            if p.wait()!=0: raise ValueError('압축 원문 검증에 실패했습니다.')
        return h.hexdigest(),count

    def status(self):
        m=self.read()
        allocated=sum(p.stat().st_blocks*512 for p in self.root.iterdir() if p.is_file() and not p.is_symlink())
        prepared=sum(Path(x['packed']).stat().st_blocks*512 for x in m['items'].values() if x['status']=='prepared' and Path(x['packed']).exists())
        removable=sum(x['allocatedBefore'] for x in m['items'].values() if x['status']=='prepared')
        base=m.get('baselineAllocatedBytes',allocated)
        return {'allocatedBytes':allocated,'baselineAllocatedBytes':base,'quarterTargetBytes':base//4,'projectedAllocatedBytes':allocated-removable+prepared,'quarterMet':allocated<=base/4,'coldStorageEnabled':m.get('coldStorageEnabled',False),'items':[{'name':n,'status':x['status'],'rawBytes':x['rawBytes'],'packedBytes':x['packedBytes']} for n,x in m['items'].items()], 'warning':'압축 보관 대화는 Space Keeper에서 원문을 복원한 뒤 Codex에서 열어야 합니다. 대화 내용은 삭제·요약하지 않습니다.'}

    def prepare(self):
        with self.lock():
            m=self.read()
            if 'baselineAllocatedBytes' not in m:
                m['baselineAllocatedBytes']=self.status()['allocatedBytes']
            if 'accountedNames' not in m:
                m['accountedNames']=sorted({p.name[:-4] if p.name.endswith('.zst') else p.name for p in self.root.iterdir() if p.is_file()})
                atomic(self.manifest,m)
            for source in sorted(self.root.glob('*.jsonl')):
                if source.name in m.get('warm',[]): continue
                prior=m['items'].get(source.name)
                if prior and prior['status']=='prepared' and Path(prior['packed']).exists(): continue
                if not self.archived(source): continue
                verified_recovery.unused(source)
                identity=verified_recovery.fingerprint(source); original=verified_recovery.sha256(source); st=source.stat()
                if source.name not in m['accountedNames']:
                    m['baselineAllocatedBytes']+=st.st_blocks*512; m['accountedNames'].append(source.name)
                with tempfile.TemporaryDirectory(prefix='.prepare-',dir=self.state) as d:
                    packed=Path(d)/'packed.zst'
                    subprocess.run([self.zstd,'-q','-6','--long=27','-T1',str(source),'-o',str(packed)],check=True)
                    decoded,size=self.decoded(packed)
                    if (decoded,size)!=(original,st.st_size): raise ValueError('원문 SHA256 또는 길이가 다릅니다. 원본은 보존했습니다.')
                    if verified_recovery.fingerprint(source)!=identity: raise ValueError('검증 중 원본이 변경되어 보존합니다.')
                    target=self.state/(source.name+'.zst')
                    if target.exists(): raise ValueError('기존 압축 사본이 있어 덮어쓰지 않습니다.')
                    os.chmod(packed,0o600); sync_file(packed); os.replace(packed,target); sync_dir(target.parent)
                m['items'][source.name]={'status':'prepared','sha256':original,'rawBytes':st.st_size,'allocatedBefore':st.st_blocks*512,'packed':str(target),'packedBytes':target.stat().st_size,'packedSha256':verified_recovery.sha256(target),'sourceFingerprint':identity,'mode':st.st_mode & 0o777,'mtimeNs':st.st_mtime_ns,'atimeNs':st.st_atime_ns}
                atomic(self.manifest,m)
            return self.status()

    def repack_legacy(self):
        # Existing .zst files keep the same path, format and decoded bytes.
        with self.lock():
            receipts=[]
            for source in sorted(self.root.glob('*.jsonl.zst'),key=lambda p:p.stat().st_size,reverse=True):
                if source.stat().st_size<100_000_000: continue
                verified_recovery.unused(source)
                identity=verified_recovery.fingerprint(source); before=source.stat(); old_digest,size=self.decoded(source)
                with tempfile.TemporaryDirectory(prefix='.repack-',dir=self.state) as d:
                    target=Path(d)/'repacked.zst'
                    with subprocess.Popen([self.zstd,'-q','-d','-c',str(source)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as decoder:
                        result=subprocess.run([self.zstd,'-q','-6','--long=27','-T1','-o',str(target)],stdin=decoder.stdout,stderr=subprocess.PIPE)
                        decoder.stdout.close()
                        if decoder.wait()!=0 or result.returncode!=0: raise ValueError('기존 압축본 재압축에 실패해 보존합니다.')
                    if self.decoded(target)!=(old_digest,size): raise ValueError('기존 압축본의 원문 해시가 다릅니다.')
                    if target.stat().st_size>=before.st_size: continue
                    if verified_recovery.fingerprint(source)!=identity: raise ValueError('재압축 중 파일이 변경되어 보존합니다.')
                    verified_recovery.unused(source)
                    os.chmod(target,before.st_mode & 0o777); os.utime(target,ns=(before.st_atime_ns,before.st_mtime_ns))
                    row={'name':source.name,'beforeBytes':before.st_size,'afterBytes':target.stat().st_size,'decodedSha256':old_digest,'decodedBytes':size}
                    sync_file(target); os.replace(target,source); sync_dir(source.parent); receipts.append(row)
                # The measured quarter goal includes already prepared cold copies.
                if self.status()['projectedAllocatedBytes']<=self.status()['quarterTargetBytes']: break
            atomic(self.state/'legacy-repack-receipt.json',receipts)
            return self.status()

    def activate(self,confirmed=False):
        if not confirmed: raise ValueError('복원 후 Codex에서 여는 압축 보관 방식의 명시적 동의가 필요합니다.')
        with self.lock():
            m=self.read()
            for name,item in m['items'].items():
                if item['status']=='archive-published':
                    source=self.root/name; packed=Path(item['packed'])
                    if packed!=self.root/(name+'.zst') or packed.is_symlink() or not self.archived(source):
                        raise ValueError('중단된 작업의 보관 상태가 바뀌어 사본을 보존합니다.')
                    if verified_recovery.sha256(packed)!=item['packedSha256'] or self.decoded(packed)!=(item['sha256'],item['rawBytes']):
                        raise ValueError('중단된 압축 사본 검증에 실패해 보존합니다.')
                    if source.exists():
                        verified_recovery.unused(source)
                        if verified_recovery.fingerprint(source)!=item['sourceFingerprint']:
                            raise ValueError('중단 이후 원문이 바뀌어 양쪽 사본을 보존합니다.')
                        source.unlink(); sync_dir(self.root)
                    item['status']='cold'; atomic(self.manifest,m)
                    continue
                if item['status']!='prepared': continue
                source=self.root/name; packed=Path(item['packed']); target=self.root/(name+'.zst')
                if Path(name).name!=name or packed!=self.state/(name+'.zst') or packed.is_symlink(): raise ValueError('검증된 준비본 경로가 아니어서 보존합니다.')
                if target.exists() or not self.archived(source): raise ValueError('보관 상태 또는 대상이 바뀌어 원본을 보존합니다.')
                verified_recovery.unused(source)
                if verified_recovery.fingerprint(source)!=item['sourceFingerprint'] or verified_recovery.sha256(source)!=item['sha256']: raise ValueError('원본이 바뀌어 보존합니다.')
                if verified_recovery.sha256(packed)!=item['packedSha256'] or self.decoded(packed)!=(item['sha256'],item['rawBytes']): raise ValueError('복원 검증에 실패해 원본을 보존합니다.')
                # Publish verified archive before removing raw; the manifest makes interruption recoverable.
                sync_file(packed); os.replace(packed,target); sync_dir(self.root); item['packed']=str(target); item['status']='archive-published'; atomic(self.manifest,m)
                if verified_recovery.fingerprint(source)!=item['sourceFingerprint'] or not self.archived(source): raise ValueError('원본이 바뀌어 원문과 압축본을 모두 보존합니다.')
                verified_recovery.unused(source); source.unlink(); sync_dir(self.root); item['status']='cold'; atomic(self.manifest,m)
            m['coldStorageEnabled']=True; atomic(self.manifest,m)
            return self.status()

    def restore(self,name):
        if Path(name).name!=name: raise ValueError('파일 이름만 선택하세요.')
        with self.lock():
            m=self.read(); item=m['items'].get(name)
            if not item or item['status']!='cold': raise ValueError('검증된 압축 보관 항목을 선택하세요.')
            dest=self.root/name; packed=Path(item['packed'])
            if dest.exists(): raise ValueError('기존 원문을 덮어쓰지 않습니다.')
            if verified_recovery.sha256(packed)!=item['packedSha256']: raise ValueError('압축 사본의 해시가 다릅니다.')
            with tempfile.TemporaryDirectory(prefix='.restore-',dir=self.state) as d:
                temp=Path(d)/name
                subprocess.run([self.zstd,'-q','-d',str(packed),'-o',str(temp)],check=True)
                if verified_recovery.sha256(temp)!=item['sha256'] or temp.stat().st_size!=item['rawBytes']: raise ValueError('복원 해시 검증에 실패했습니다.')
                os.chmod(temp,item['mode']); os.utime(temp,ns=(item['atimeNs'],item['mtimeNs']))
                # Hard link is no-overwrite publication; scratch link is removed by context cleanup.
                sync_file(temp); os.link(temp,dest); sync_dir(self.root)
            item['status']='restored'; m.setdefault('warm',[]).append(name); atomic(self.manifest,m)
            # Keep the sole compressed recovery copy; automatic re-compression skips restored/warm chats.
            return {'restoredPath':str(dest),'sha256':item['sha256'],'warmProtected':True,'rawBytes':item['rawBytes']}

def install_maintenance(archive):
    if not archive.read().get('coldStorageEnabled'): raise ValueError('압축 보관 방식 동의 후 자동 유지를 켤 수 있습니다.')
    installed=archive.home/'Applications/Space Keeper.app/Contents/Resources/codex_archive.py'
    if not installed.is_file(): raise ValueError('설치된 Space Keeper 모듈을 확인하지 못했습니다.')
    label='com.rogan.spacekeeper-codex-cold-storage'
    path=archive.home/'Library/LaunchAgents'/ (label+'.plist')
    spec={'Label':label,'ProgramArguments':[str(archive.home/'bin/storage-guard'),'run','--task','codex-archive-events','--peak-gib','12','--target',str(archive.root),'--','/usr/bin/python3','-B',str(installed),'maintain'],'WatchPaths':[str(archive.root)],'RunAtLoad':False,'ThrottleInterval':60,'StandardOutPath':'/dev/null','StandardErrorPath':'/dev/null'}
    path.parent.mkdir(parents=True,exist_ok=True); path.write_bytes(plistlib.dumps(spec)); os.chmod(path,0o600)
    domain='gui/'+str(os.getuid())
    check=subprocess.run(['/bin/launchctl','print',domain+'/'+label],capture_output=True)
    if check.returncode:
        subprocess.run(['/bin/launchctl','bootstrap',domain,str(path)],check=True,capture_output=True)
    result=subprocess.run(['/bin/launchctl','print',domain+'/'+label],check=True,capture_output=True,text=True)
    return {'label':label,'loaded':True,'eventOnly':True,'intervalPolling':False,'restoredConversationsWarmProtected':True}


def maintain(archive):
    if not archive.read().get('coldStorageEnabled'): return {'status':'disabled'}
    archive.prepare()
    return archive.activate(True)


if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('action',choices=['status','prepare','repack_legacy','activate','restore','maintain','install_maintenance']); p.add_argument('--confirmed',action='store_true'); p.add_argument('--name'); a=p.parse_args(); archive=Archive()
    try:
        result=archive.activate(a.confirmed) if a.action=='activate' else archive.restore(a.name) if a.action=='restore' else maintain(archive) if a.action=='maintain' else install_maintenance(archive) if a.action=='install_maintenance' else getattr(archive,a.action)()
        print(json.dumps(result))
    except Exception as exc:
        atomic(archive.state/'last-error.json',{'error':str(exc)[:500],'action':a.action})
        print(json.dumps({'error':str(exc)})); raise SystemExit(1)

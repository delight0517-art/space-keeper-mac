"""Build a merge candidate without touching either checkout or deleting history."""
import contextlib
import datetime
import json
import shutil
import re
from pathlib import Path
import subprocess
import time
import uuid

COORD = Path.home() / '.codex/bin/agent-coord'


def retirement_state(item, protected_paths=()):
    repo, source = str(Path(item['repo']).resolve()), str(Path(item['path']).resolve())
    if repo == source or Path(item['path']).is_symlink() or source != item['path']:
        raise ValueError('기준 소스 또는 별칭 작업트리는 회수하지 않습니다.')
    for path in protected_paths:
        protected = Path(path)
        if protected.is_absolute() and (protected == Path(source) or Path(source) in protected.parents):
            raise ValueError('열린 작업 체크포인트가 이 작업트리를 참조합니다.')
    listing = git(repo, 'worktree', 'list', '--porcelain').stdout
    block = next((b for b in listing.split('\n\n') if b.splitlines() and b.splitlines()[0] == 'worktree ' + source), None)
    if block is None or any(line.startswith(('locked', 'prunable')) for line in block.splitlines()):
        raise ValueError('정상 등록된 잠금 없는 작업트리만 회수합니다.')
    common = git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
    if git(source, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip() != common:
        raise ValueError('서로 다른 저장소는 회수하지 않습니다.')
    if git(source, 'status', '--porcelain', '--untracked-files=all').stdout:
        raise ValueError('미커밋 또는 미추적 변경이 있어 보존합니다.')
    if git(source, 'ls-files', '--others', '--ignored', '--exclude-standard').stdout:
        raise ValueError('Git 제외 파일이 있어 유일한 출력인지 먼저 확인해야 합니다.')
    head, target = git(source, 'rev-parse', 'HEAD').stdout.strip(), git(repo, 'rev-parse', 'HEAD').stdout.strip()
    if git(repo, 'merge-base', '--is-ancestor', head, target, check=False).returncode != 0:
        raise ValueError('기준 소스에 통합되지 않은 커밋이 있어 보존합니다.')
    branch = git(source, 'symbolic-ref', '--quiet', 'HEAD').stdout.strip()
    import generated_cleanup
    opened = generated_cleanup.open_files()
    if any(path == source or path.startswith(source + '/') for path in opened):
        raise ValueError('현재 열린 파일이나 작업 경로가 있어 보존합니다.')
    return {'repo': repo, 'path': source, 'head': head, 'targetHead': target, 'branch': branch}


def retirement_preview(item, protected_paths=()):
    with ownership(str(Path(item['repo']).resolve())):
        return dict(retirement_state(item, protected_paths), createdAt=time.time(), status='ready')


def retire(item, plan, protected_paths=(), confirmed=False):
    if not confirmed or plan.get('status') != 'ready' or not 0 <= time.time() - plan.get('createdAt', 0) <= 600:
        raise ValueError('10분 이내 미리보기와 이번 작업트리 회수 승인이 필요합니다.')
    with ownership(str(Path(item['repo']).resolve())):
        state = retirement_state(item, protected_paths)
        if any(plan.get(key) != value for key, value in state.items()):
            raise ValueError('미리보기 후 변경되어 회수하지 않았습니다.')
        recovery_ref = 'refs/tags/spacekeeper/recovery/' + uuid.uuid4().hex
        git(state['repo'], 'update-ref', recovery_ref, state['head'], '0' * 40)
        if git(state['repo'], 'rev-parse', recovery_ref).stdout.strip() != state['head']:
            raise ValueError('복구 참조 검증에 실패해 작업트리를 보존합니다.')
        before = shutil.disk_usage('/System/Volumes/Data').free
        git(state['repo'], 'worktree', 'remove', state['path'])
        if Path(state['path']).exists() or git(state['repo'], 'rev-parse', state['branch']).stdout.strip() != state['head']:
            raise ValueError('회수 후 경로 또는 보존 브랜치 확인에 실패했습니다. 재실행하지 마세요.')
        return dict(state, at=datetime.datetime.now().astimezone().isoformat(), status='retired', recoveryRef=recovery_ref,
                    freeBefore=before, freeAfter=shutil.disk_usage('/System/Volumes/Data').free,
                    note='통합된 중복 체크아웃만 회수했습니다. 기준 소스·브랜치·커밋은 보존합니다. 용량 변화는 볼륨 전체 관측값입니다.')


def git(repo, *args, check=True, input=None):
    result = subprocess.run(['/usr/bin/git', '-C', str(repo), *args], input=input,
                            capture_output=True, text=True, timeout=120)
    if check and result.returncode:
        raise ValueError(result.stderr.strip()[:1500] or 'Git 명령을 완료하지 못했습니다.')
    return result


@contextlib.contextmanager
def ownership(repo):
    claim = subprocess.run([str(COORD), 'claim', '--mode', 'integrate', '--repo', repo,
                            '--task', 'space-steward-merge-candidate', '--lease-minutes', '5'],
                           capture_output=True, text=True, timeout=15)
    if claim.returncode:
        raise ValueError('다른 작업이 사용 중이거나 소유권을 확보할 수 없어 보존했습니다.')
    lease = json.loads(claim.stdout)['lease_id']
    try:
        yield
    finally:
        subprocess.run([str(COORD), 'release', lease], capture_output=True, timeout=15, check=True)


def current(item):
    repo, source = str(Path(item['repo']).resolve()), str(Path(item['path']).resolve())
    if repo == source:
        raise ValueError('서로 다른 등록 작업트리가 필요합니다.')
    state = {'repo': repo, 'path': source}
    common = None
    for label, path in [('target', repo), ('source', source)]:
        if git(path, 'rev-parse', '--show-toplevel').stdout.strip() != path:
            raise ValueError('작업트리 경로가 변경됐습니다.')
        found = str(Path(git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()).resolve())
        if common is not None and common != found:
            raise ValueError('같은 Git 저장소의 작업트리만 통합할 수 있습니다.')
        common = found
        if git(path, 'status', '--porcelain', '--untracked-files=all').stdout:
            raise ValueError('미커밋 변경이 있어 보존했습니다. 작업 소유자가 먼저 변경을 검토하고 커밋해야 합니다.')
        for marker in ['MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply']:
            if Path(git(path, 'rev-parse', '--path-format=absolute', '--git-path', marker).stdout.strip()).exists():
                raise ValueError('진행 중인 Git 작업이 있어 보존했습니다.')
        state[label + 'Ref'] = git(path, 'symbolic-ref', '--quiet', 'HEAD').stdout.strip()
        state[label + 'Head'] = git(path, 'rev-parse', '--verify', 'HEAD^{commit}').stdout.strip()
    if state['sourceRef'] == state['targetRef']:
        raise ValueError('동일 브랜치는 통합하지 않습니다.')
    if git(repo, 'merge-base', '--is-ancestor', state['sourceHead'], state['targetHead'], check=False).returncode == 0:
        raise ValueError('원본 커밋이 이미 기준 브랜치에 포함되어 있습니다.')
    return state


def preview(item):
    with ownership(str(Path(item['repo']).resolve())):
        state = current(item)
        result = git(state['repo'], 'merge-tree', '--write-tree', state['targetHead'], state['sourceHead'], check=False)
        if result.returncode not in (0, 1):
            raise ValueError(result.stderr.strip()[:1500] or 'Git 충돌 검사를 지원하지 않거나 공통 이력이 없습니다.')
        state.update(status='ready' if result.returncode == 0 else 'conflict',
                     createdAt=time.time(), id=uuid.uuid4().hex,
                     tree=result.stdout.splitlines()[0] if result.stdout else '',
                     details=(result.stdout + result.stderr)[:12000],
                     summary=git(state['repo'], 'diff', '--stat', state['targetHead'], result.stdout.splitlines()[0]).stdout[:12000]
                     if result.returncode == 0 else '')
        return state


def apply(item, plan):
    if plan.get('status') != 'ready' or not 0 <= time.time() - plan.get('createdAt', 0) <= 1800:
        raise ValueError('유효한 충돌 없는 미리보기가 필요합니다. 다시 비교하세요.')
    if not re.fullmatch(r'[0-9a-f]{32}', str(plan.get('id', ''))):
        raise ValueError('미리보기 식별자가 유효하지 않습니다.')
    with ownership(str(Path(item['repo']).resolve())):
        state = current(item)
        if any(plan.get(k) != value for k, value in state.items()):
            raise ValueError('미리보기 이후 경로나 커밋이 변경됐습니다. 다시 비교하세요.')
        repo = state['repo']
        result = git(repo, 'merge-tree', '--write-tree', state['targetHead'], state['sourceHead'])
        if result.stdout.splitlines()[0] != plan['tree']:
            raise ValueError('병합 결과가 달라져 중단했습니다.')
        if git(repo, 'config', '--bool', '--get', 'commit.gpgsign', check=False).stdout.strip() == 'true':
            raise ValueError('서명 필수 저장소입니다. 소유 작업의 서명된 통합 절차를 사용하세요.')
        message = 'Space Steward: integrate ' + state['sourceRef'].removeprefix('refs/heads/')
        commit = git(repo, 'commit-tree', plan['tree'], '-p', state['targetHead'], '-p', state['sourceHead'], '-m', message).stdout.strip()
        branch = 'space-steward/integration-' + plan['id']
        # Verify both tips atomically; never overwrite an existing branch or move main.
        transaction = ('start\nverify ' + state['targetRef'] + ' ' + state['targetHead'] +
                       '\nverify ' + state['sourceRef'] + ' ' + state['sourceHead'] +
                       '\ncreate refs/heads/' + branch + ' ' + commit + '\nprepare\ncommit\n')
        git(repo, 'update-ref', '--stdin', input=transaction)
        verified = git(repo, 'rev-parse', 'refs/heads/' + branch).stdout.strip()
        if verified != commit:
            raise ValueError('통합 브랜치 읽기 검증 실패. 원본은 보존했습니다.')
        return dict(state, status='ok', branch=branch, mergedCommit=commit,
                    createdAt=datetime.datetime.now().astimezone().isoformat(),
                    worktreeRemoved=False, branchRemoved=False,
                    note='통합 후보 생성 완료. 원본 이력과 작업트리는 보존했습니다. 빌드·테스트·기준 브랜치 적용은 별도 검증이 필요합니다.')

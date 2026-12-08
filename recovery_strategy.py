"""Read-only recovery planning. Never grants deletion authority or runs commands."""
import datetime
import math
import posixpath
import re


def number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else 0.0


DEFAULT_FRESH_MAX_AGE_SECONDS = 1800
CACHED_PATH_REVIEW_MAX_AGE_SECONDS = 21600


def fresh(report, now, max_age_seconds=DEFAULT_FRESH_MAX_AGE_SECONDS):
    try:
        stamp = datetime.datetime.fromisoformat(report['observedAt'])
        return stamp.tzinfo is not None and 0 <= (now - stamp).total_seconds() <= max_age_seconds
    except (KeyError, TypeError, ValueError):
        return False


def plan_recovery(data, measurement=None, now=None):
    measurement = measurement or data
    now = now or datetime.datetime.now(datetime.timezone.utc)
    free_value = measurement.get('freeGB')
    goal_value = measurement.get('requestGoalGB')
    if goal_value is None:
        goal_value = measurement.get('goalGB')
    for value in (free_value, goal_value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError('Recovery planning requires verified free space and a numeric target')
    free = number(free_value)
    requested = number(goal_value)
    incremental = measurement.get('requestGoalMeaning') == 'incremental recovery amount'
    target = free + requested if incremental else requested
    needed = max(0, target - free)
    review = data.get('generatedReview') or {}
    candidates = review.get('items', []) if fresh(review, now) else []
    # Exclude shared/unknown blocks from the coverage estimate; even the remaining
    # allocated estimate is not a promise of reclaimable APFS space.
    eligible = sum(number(x.get('allocatedBytes')) for x in candidates if not x.get('sharedBlocksPossible')) / 1e9
    inventory_ok = fresh(review, now) and (data.get('taskCheckpoints') or {}).get('status') == 'ok' and not (review.get('inventory') or {}).get('incomplete', False)
    samples = [number(x['freeGB']) for x in data.get('samples', [])[-3:] if isinstance(x, dict) and 'freeGB' in x]
    shrinking = len(samples) == 3 and samples[0] - samples[-1] >= 1 and samples[0] >= samples[1] >= samples[2]
    mode = 'goal-met' if needed == 0 else ('review-large-causes' if not inventory_ok or eligible < needed or shrinking else 'review-candidates')
    paths = data.get('paths') or {}
    leads = []
    if (paths.get('status') == 'ok'
            and not paths.get('stale', False)
            and fresh(paths, now, max_age_seconds=CACHED_PATH_REVIEW_MAX_AGE_SECONDS)
            and not paths.get('incomplete', False)):
        worktrees = {x.get('path') for x in (data.get('worktrees') or {}).get('items', [])}
        seen = set()
        for row in sorted(paths.get('items', []), key=lambda x: (x.get('path') in worktrees, number(x.get('logicalBytes'))), reverse=True):
            raw = row.get('path')
            if not isinstance(raw, str) or not raw.startswith('/') or '..' in raw.split('/'):
                continue
            p = posixpath.normpath(raw)
            if p in seen or number(row.get('logicalBytes')) < 1e9:
                continue
            seen.add(p)
            leads.append({'path': p, 'logicalBytes': number(row.get('logicalBytes')),
                          'kind': 'source-checkout-review' if p in worktrees else 'directory-drilldown',
                          'readOnly': True, 'cleanupAuthorized': False,
                          'requiredChecks': ['fresh branch/commit and dirty-source inspection', 'preserve uncommitted source and original branch refs', 'verify live tasks, leases and open files', 'separate regenerable builds, dependencies, personal data and reusable plugins', 'explicit scoped retirement or backup decision; verify readback before removal']})
            if len(leads) == 5:
                break
    # Group only Git's registered siblings; names alone never prove duplicate source.
    tree_report = data.get('worktrees') or {}
    groups = {}
    if fresh(tree_report, now) and tree_report.get('status') == 'ok' and not tree_report.get('incomplete', False):
        for row in tree_report.get('items', []):
            repo, path = row.get('repo'), row.get('path')
            if isinstance(repo, str) and isinstance(path, str) and repo.startswith('/') and path.startswith('/'):
                groups.setdefault(repo, set()).add(path)
    source_groups = [{'repo': repo, 'paths': sorted(paths), 'readOnly': True, 'cleanupAuthorized': False,
                      'nextStep': '작업트리별 변경을 커밋·복구 참조로 보존하고 통합 여부를 검증한 뒤, 비활성 중복 체크아웃만 별도 승인으로 축소하세요.'}
                     for repo, paths in sorted(groups.items()) if len(paths) > 1]
    build_leads = [x for x in leads if posixpath.basename(x['path']) in {'target', 'build', 'dist', 'DerivedData', 'node_modules'}]
    prevention = {'sourceGroups': source_groups[:10], 'buildOutputLeads': build_leads,
                  'beforeNextBuild': '기존 체크아웃 재사용, 추가 생성량 추정, 20 GiB 잔여 공간을 확보하는 storage-guard 사용, 검증된 현재 산출물과 필요한 롤백 1개만 보존',
                  'aiAgentDirective': 'AI 작업 시작 전 20 GiB 최소 안전 마진 확인 필수, 임시 검증 디렉터리(/tmp) 작업 종료 시 자동 삭제(Zero-Dangling), 중복 worktree/체크아웃 생성 금지, 빌드 산출물은 CodexManagedArtifacts에 등록하여 수명주기 관리',
                  'note': '커밋만으로 빌드 파일이나 체크아웃 용량이 줄지는 않습니다. 복구 확인 뒤 별도 정리해야 하며, 위 목록은 삭제 승인이 아닙니다.'}
    next_step = ('현재 목표는 실측으로 충족됐습니다. 추가 정리는 별도 필요성을 확인하세요.' if needed == 0 else
                 '현재 후보를 항목별로 검토하고 실행 전후 실제 여유 공간을 확인하세요.' if mode == 'review-candidates' else
                 '작은 캐시 반복 정리보다 큰 경로를 먼저 읽기 전용으로 조사하세요. 소스는 커밋·복구 참조로 보존하는 정리안과 백업안을 구분해 제시하고, 승인 없이 삭제하지 마세요.')
    if shrinking:
        next_step += ' 여유 공간 감소는 동시 쓰기나 지연 회수 가능성도 확인하되 다른 작업을 임의로 중단하지 마세요.'
    if mode == 'review-large-causes' and leads:
        names = ', '.join(posixpath.basename(x['path']) + ' (표시 %.2f GB)' % (x['logicalBytes'] / 1e9) for x in leads[:2])
        next_step = '우선 읽기 전용 확인: ' + names + '. ' + next_step
    return {'mode': mode, 'evaluatedTargetGB': target, 'requiredRecoveryGB': needed,
            'eligibleCandidateEstimateGB': eligible, 'candidateCoverageInsufficient': eligible < needed,
            'inventoryVerified': inventory_ok, 'volumeStillShrinking': shrinking,
            'largePathScanRequired': not leads and needed > 0,
            'largePathLeads': leads, 'leadSizesAreNotAdditiveOrReclaimGuarantees': True,
            'nextStep': next_step, 'preventionReview': prevention, 'automaticDeletionAllowed': False}


def apply_recovery_strategy(answer, data, measurement, now=None):
    result = dict(answer)
    strategy = plan_recovery(data, measurement, now=now)
    result['recoveryStrategy'] = strategy
    question = measurement.get('question', '')
    if not isinstance(question, str) or not re.search(r'확보|정리|용량|공간|후보|백업|회수|storage|space|reclaim|clean.?up|backup', question, re.I):
        return result
    strategy['answerBound'] = True
    if strategy['mode'] == 'goal-met':
        result['summary'] = '현재 실측 여유 공간은 %.2f GB로 요청한 목표 %.2f GB를 충족합니다. 추정 회수량으로 완료를 판단한 것이 아닙니다.' % (number(measurement.get('freeGB')), strategy['evaluatedTargetGB'])
        result['nextStep'] = strategy['nextStep']
        result['generatedRecommendations'] = []
        result['applicationRecommendations'] = [x for x in result.get('applicationRecommendations', []) if x.get('action') == 'keep']
    elif strategy['mode'] == 'review-candidates':
        result['summary'] = '현재 실측에서 목표까지 %.2f GB가 부족합니다. 검토 후보의 할당 추정은 %.2f GB이며 실제 회수량은 실행 후 별도로 확인해야 합니다.' % (strategy['requiredRecoveryGB'], strategy['eligibleCandidateEstimateGB'])
        result['nextStep'] = strategy['nextStep']
    elif strategy['mode'] == 'review-large-causes':
        result['summary'] = ('현재 실측에서 목표까지 %.2f GB가 부족합니다. 현재 검토 후보의 할당 추정은 %.2f GB이며 실제 회수량은 보장되지 않습니다. 작은 캐시 반복 정리만으로 목표 달성을 약속할 수 없어 큰 원인·소스 보존·백업 검토로 전환합니다.' %
                             (strategy['requiredRecoveryGB'], strategy['eligibleCandidateEstimateGB']))
        result['nextStep'] = strategy['nextStep']
        result['supervisoryDirective'] = '목표 미달입니다. 큰 경로는 읽기 전용 검토 대상이며 삭제 승인이 아닙니다. 소스 보존과 복구 확인 없이 정리하지 마세요.'
        result['generatedRecommendations'] = []  # Manual eligible cards remain visible in the app.
    return result

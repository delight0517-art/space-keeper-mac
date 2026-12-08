"""Pure fixtures only: no temporary files, scans, subprocesses or deletion."""
import datetime
import unittest
from recovery_strategy import plan_recovery, apply_recovery_strategy

NOW = datetime.datetime(2026, 10, 30, 13, tzinfo=datetime.timezone.utc)


def fixture():
    return {'freeGB': 18, 'goalGB': 60, 'capturedAt': NOW.isoformat(),
            'generatedReview': {'observedAt': NOW.isoformat(), 'inventory': {'incomplete': False},
                                'items': [{'allocatedBytes': 1_200_000_000, 'sharedBlocksPossible': False}]},
            'taskCheckpoints': {'status': 'ok', 'items': [{'repo': '/projects/moasis', 'state': 'active'}]},
            'paths': {'status': 'ok', 'observedAt': NOW.isoformat(), 'incomplete': False,
                      'items': [{'path': '/projects', 'logicalBytes': 100_000_000_000},
                                {'path': '/projects/moasis', 'logicalBytes': 8_000_000_000}]},
            'worktrees': {'items': [{'path': '/projects/moasis', 'dirty': True}]}, 'samples': []}


class RecoveryStrategyTests(unittest.TestCase):
    def test_registered_siblings_get_commit_preserving_plan_even_when_space_goal_met(self):
        d = fixture(); d['freeGB'] = 70
        d['worktrees'] = {'status': 'ok', 'observedAt': NOW.isoformat(), 'incomplete': False,
                         'items': [{'repo': '/projects/moasis', 'path': '/projects/moasis'},
                                   {'repo': '/projects/moasis', 'path': '/projects/oauth'}]}
        p = plan_recovery(d, now=NOW)
        self.assertEqual(p['mode'], 'goal-met')
        group = p['preventionReview']['sourceGroups'][0]
        self.assertEqual(len(group['paths']), 2)
        self.assertFalse(group['cleanupAuthorized'])
        self.assertIn('커밋만으로', p['preventionReview']['note'])
        d['worktrees']['incomplete'] = True
        self.assertEqual(plan_recovery(d, now=NOW)['preventionReview']['sourceGroups'], [])

    def test_large_shortfall_escalates_before_small_cache_loop(self):
        p = plan_recovery(fixture(), now=NOW)
        self.assertEqual(p['requiredRecoveryGB'], 42)
        self.assertEqual(p['eligibleCandidateEstimateGB'], 1.2)
        self.assertEqual(p['mode'], 'review-large-causes')
        self.assertFalse(p['automaticDeletionAllowed'])

    def test_unfinished_source_is_a_preservation_review_not_erased_from_planning(self):
        p = plan_recovery(fixture(), now=NOW)
        lead = p['largePathLeads'][0]
        self.assertEqual(lead['path'], '/projects/moasis')
        self.assertEqual(lead['kind'], 'source-checkout-review')
        self.assertFalse(lead['cleanupAuthorized'])
        self.assertTrue(lead['readOnly'])
        self.assertIn('moasis', p['nextStep'])
        self.assertTrue(p['leadSizesAreNotAdditiveOrReclaimGuarantees'])

    def test_stale_or_incomplete_paths_are_not_live_leads(self):
        for change in [
            {'observedAt': (NOW - datetime.timedelta(hours=6, seconds=1)).isoformat()},
            {'stale': True},
            {'incomplete': True},
        ]:
            d = fixture(); d['paths'].update(change)
            p = plan_recovery(d, now=NOW)
            self.assertEqual(p['largePathLeads'], [])
            self.assertTrue(p['largePathScanRequired'])

    def test_one_hour_cached_paths_supply_read_only_leads_without_weakening_generated_review_guard(self):
        one_hour_ago = (NOW - datetime.timedelta(seconds=3646)).isoformat()
        d = fixture()
        d['paths']['observedAt'] = one_hour_ago
        p = plan_recovery(d, now=NOW)
        self.assertEqual(d['paths']['observedAt'], one_hour_ago)
        self.assertEqual(p['mode'], 'review-large-causes')
        self.assertFalse(p['largePathScanRequired'])
        self.assertFalse(p['automaticDeletionAllowed'])
        self.assertEqual(len(p['largePathLeads']), 2)
        self.assertEqual(p['largePathLeads'][0]['path'], '/projects/moasis')
        for lead in p['largePathLeads']:
            self.assertTrue(lead['readOnly'])
            self.assertFalse(lead['cleanupAuthorized'])
        # Generated review still obeys its 30-minute guard even when 1-hour paths cache is usable.
        d['generatedReview']['observedAt'] = (NOW - datetime.timedelta(seconds=1801)).isoformat()
        stale_gen = plan_recovery(d, now=NOW)
        self.assertEqual(stale_gen['eligibleCandidateEstimateGB'], 0)
        self.assertFalse(stale_gen['inventoryVerified'])
        self.assertEqual(len(stale_gen['largePathLeads']), 2)

    def test_stale_candidates_and_shared_blocks_do_not_cover_goal(self):
        d = fixture(); d['generatedReview']['observedAt'] = (NOW-datetime.timedelta(seconds=1801)).isoformat()
        self.assertEqual(plan_recovery(d, now=NOW)['eligibleCandidateEstimateGB'], 0)
        self.assertFalse(plan_recovery(d, now=NOW)['inventoryVerified'])
        d = fixture(); d['generatedReview']['items'][0].update(allocatedBytes=100_000_000_000, sharedBlocksPossible=True)
        self.assertEqual(plan_recovery(d, now=NOW)['eligibleCandidateEstimateGB'], 0)

    def test_incremental_goal_is_bound_to_exact_request(self):
        d = fixture(); m = dict(d, requestGoalGB=5, requestGoalMeaning='incremental recovery amount')
        p = plan_recovery(d, m, now=NOW)
        self.assertEqual(p['evaluatedTargetGB'], 23)
        self.assertEqual(p['requiredRecoveryGB'], 5)

    def test_potential_recovery_does_not_mean_goal_met(self):
        d = fixture(); d['goalGB'] = 19
        p = plan_recovery(d, now=NOW)
        self.assertEqual(p['mode'], 'review-candidates')
        self.assertEqual(p['requiredRecoveryGB'], 1)

    def test_goal_met_requires_actual_free_space(self):
        d = fixture(); d['freeGB'] = 60
        self.assertEqual(plan_recovery(d, now=NOW)['mode'], 'goal-met')
        d['freeGB'] = None
        with self.assertRaises(ValueError): plan_recovery(d, now=NOW)

    def test_shrinking_volume_escalates_without_blame_or_kill_permission(self):
        d = fixture(); d['goalGB'] = 19; d['samples'] = [{'freeGB': n} for n in [23, 21, 18]]
        p = plan_recovery(d, now=NOW)
        self.assertTrue(p['volumeStillShrinking'])
        self.assertEqual(p['mode'], 'review-large-causes')
        self.assertIn('임의로 중단하지', p['nextStep'])

    def test_deterministic_answer_overrides_infeasible_model_success(self):
        d = fixture(); m = dict(d, question='60GB 공간 확보해줘')
        p = apply_recovery_strategy({'summary': '완료', 'generatedRecommendations': [{'candidateId': 'old'}]}, d, m, now=NOW)
        self.assertNotEqual(p['summary'], '완료')
        self.assertIn('42.00', p['summary'])
        self.assertEqual(p['generatedRecommendations'], [])
        self.assertTrue(p['recoveryStrategy']['answerBound'])

    def test_non_recovery_answer_is_not_replaced(self):
        d = fixture(); p = apply_recovery_strategy({'summary': '설명'}, d, dict(d, question='안녕하세요'), now=NOW)
        self.assertEqual(p['summary'], '설명')
        self.assertNotIn('answerBound', p['recoveryStrategy'])

    def test_requested_goal_overrides_saved_goal_and_stops_unneeded_reviews(self):
        d = fixture(); m = dict(d, freeGB=30, requestGoalGB=20, question='20GB 공간 목표')
        p = apply_recovery_strategy({'summary': '60GB 부족', 'applicationRecommendations': [{'action': 'review'}]}, d, m, now=NOW)
        self.assertEqual(p['recoveryStrategy']['mode'], 'goal-met')
        self.assertEqual(p['applicationRecommendations'], [])


if __name__ == '__main__': unittest.main()

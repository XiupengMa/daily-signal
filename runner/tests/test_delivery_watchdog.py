"""Delivery failures must not spend twice, orphan work or mask an absent edition."""
import datetime as dt
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from daily_signal.__main__ import main, reconcile_retry
from daily_signal.core import Budget
from daily_signal.editor import Editor, Selection
from daily_signal.publish import Publisher
from daily_signal.watchdog import plan, recovery_owner
from test_publish import DeliveryCase


DAY = '2026-12-02'
NOW = dt.datetime(2026, 12, 2, 17, tzinfo=dt.timezone.utc)
JOB = dict(date=DAY, state='failed', runId='123', retryable=True, apiUsd=1.25,
           pendingUsd=.25, approved=2, durable=True, startedAt=(NOW-dt.timedelta(minutes=30)).isoformat())
OWNER = dict(status='completed', head_branch='main', path='.github/workflows/daily.yml', conclusion='failure')


def reply(status, body):
    return httpx.Response(status, json=body, request=httpx.Request('GET','https://example.org'))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.site = Mock()
        self.owner = self.enterContext(patch('daily_signal.watchdog.github_run', return_value=OWNER))
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY':'unused', 'BRIEFING_PUBLISH_TOKEN':'test',
                            'GITHUB_RUN_ID':'123'}, clear=True))

    def test_interrupted_terminal_owner_charges_reservation_and_preserves_progress(self):
        self.assertEqual(recovery_owner(self.site,dict(JOB,state='rendering'),DAY,NOW),'123')
        self.site.status.assert_called_once_with(DAY,'123','failed',1.5,
            'Terminal worker, outstanding spend retained',retryable=True)
        self.assertEqual(self.site.approved,2)

    def test_failed_retry_requires_durable_ledger_and_only_one_automatic_attempt(self):
        self.assertEqual(recovery_owner(self.site,JOB,DAY,NOW),'123')
        self.assertEqual(recovery_owner(self.site,dict(date=DAY,state='not_started'),DAY,NOW),'')
        for change in [dict(retryable=False), dict(durable=False), dict(automaticAttempts=1),
                       dict(apiUsd=4.8), dict(state='published'), dict(date='2000-01-01'),
                       dict(state='generating',updatedAt=NOW.isoformat())]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                recovery_owner(self.site,dict(JOB,**change),DAY,NOW)
        self.site.status.assert_not_called()

    def test_recent_or_nonterminal_worker_cannot_be_taken_over(self):
        for change in [dict(status='in_progress'),dict(head_branch='dev'),dict(path='other.yml'),
                       dict(conclusion='success')]:
            self.owner.return_value = dict(OWNER,**change)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                recovery_owner(self.site,dict(JOB,state='rendering'),DAY,NOW)
        self.site.status.assert_not_called()

    def test_retry_interrupted_failure_write_reconciles_only_current_owner(self):
        self.site.get.return_value = reply(200,dict(JOB,state='rendering'))
        reconcile_retry(self.site,DAY,'123',1.25)
        self.assertEqual(self.site.status.call_args.args[3],1.5)
        for row in [JOB,dict(JOB,state='published'),dict(JOB,runId='456')]:
            self.site.get.return_value = reply(200,row)
            if row == JOB:
                reconcile_retry(self.site,DAY,'123',1.25)
            else:
                with self.assertRaises(RuntimeError):
                    reconcile_retry(self.site,DAY,'123',1.25)
        self.site.status.assert_called_once()

    def test_no_model_request_when_reservation_is_not_persisted(self):
        budget = Budget(self.work/'cost.json')
        budget.before_request = Mock(side_effect=httpx.ReadTimeout('unavailable'))
        with patch('daily_signal.editor.httpx.post') as send, self.assertRaises(httpx.ReadTimeout):
            Editor(budget).ask('selection','select',{},Selection)
        send.assert_not_called()
        self.assertEqual(budget.spent,0)

    def test_missing_checkpoint_does_not_replace_job_owner(self):
        with patch.dict(os.environ,dict(RESUME_RUN_ID='100',CHECKPOINT_ONLY='true',RECOVERY_DIR=str(self.work))), \
             patch('sys.argv',['daily_signal','--work',str(self.work)]), \
             patch('daily_signal.__main__.Publisher',return_value=self.site):
            self.site.get.return_value = reply(404, {})
            self.site.restore_checkpoint.return_value = False
            with self.assertRaisesRegex(RuntimeError,'before claim'):
                main()
            self.site.claim.assert_not_called()

    def test_failed_status_write_does_not_suppress_retry_marker(self):
        with patch('sys.argv',['daily_signal','--work',str(self.work)]), \
             patch('daily_signal.__main__.dates',return_value=(DAY,'2026-12-01')), \
             patch('daily_signal.__main__.Publisher',return_value=self.site), \
             patch('daily_signal.__main__.generate',side_effect=httpx.ReadTimeout('timeout')):
            self.site.get.return_value = reply(404, {})
            self.site.claim.return_value = 0
            self.site.status.side_effect = httpx.ReadTimeout('timeout')
            with self.assertRaises(httpx.ReadTimeout):
                main()
            self.assertTrue((self.work/DAY/'transient-recovery.json').is_file())

    def test_unhealthy_or_unavailable_site_never_starts_generation(self):
        with patch.dict(os.environ,dict(DELIVERY_CHECK='true')), \
             patch('daily_signal.watchdog.subprocess.run') as verify, \
             patch('daily_signal.watchdog.Publisher') as publisher:
            for code in [1,3,4]:
                verify.return_value.returncode = code
                with self.assertRaises(RuntimeError):
                    plan()
            publisher.assert_not_called()

    def test_publication_reconciles_lost_status_without_reclaim(self):
        with patch.dict(os.environ,dict(DELIVERY_CHECK='true')), \
             patch('daily_signal.watchdog.dates',return_value=(DAY,'2026-12-01')), \
             patch('daily_signal.watchdog.subprocess.run',return_value=Mock(returncode=0)), \
             patch('daily_signal.watchdog.Publisher',return_value=self.site):
            self.site.get.return_value = reply(200,JOB)
            self.assertEqual(plan(),('verified',''))
            self.assertEqual(self.site.status.call_args.args[:4],(DAY,'123','published',1.5))
            self.site.claim.assert_not_called()


class PublicationTests(unittest.TestCase):
    def test_lost_claim_reply_requires_exact_owner_and_carries_checkpoint_only_flag(self):
        p = Publisher.__new__(Publisher)
        p.client = Mock()
        p.client.post.side_effect = httpx.ReadTimeout('lost')
        p.client.get.return_value = reply(200,dict(JOB,state='generating',resumeOf='100',checkpointOnly=True))
        self.assertEqual(p.claim(DAY,'123','100',automatic=True),1.5)
        self.assertTrue(p.durable and p.checkpoint_only)
        with self.assertRaises(httpx.ReadTimeout):
            p.claim(DAY,'999','100')

    def test_remote_checkpoint_refuses_unexpected_paths_or_wrong_owner(self):
        p = Publisher.__new__(Publisher)
        p.client = Mock()
        with tempfile.TemporaryDirectory() as directory:
            for name, owner in [('../bad.json','123'),('cost-ledger.json','123'),('selected.json','999')]:
                files = {'sources.json':{'newsDate':'2026-12-01'},name:[]}
                p.client.get.return_value = reply(200,dict(date=DAY,runId=owner,files=files))
                with self.assertRaises(RuntimeError):
                    p.restore_checkpoint(DAY,'123',Path(directory),'2026-12-01')
                self.assertEqual(list(Path(directory).iterdir()),[])

    def test_reconciles_lost_commit_and_verifies_published_hash(self):
        case = DeliveryCase(self)
        p = case.publisher
        p.durable = True
        with patch.object(p.client,'post',side_effect=httpx.ReadTimeout('lost')) as post:
            p.publish(case.edition,case.folder)
            post.assert_called_once()
        p.probe_media(case.edition)
        key = case.edition['media']['zh']['audio']
        case.remote[key] = b'x'*2500
        with self.assertRaisesRegex(RuntimeError,'differs'):
            p.probe_media(case.edition)

    @patch('daily_signal.publish.time.sleep')
    def test_transient_read_backoff_and_one_byte_rejection(self,sleep):
        case = DeliveryCase(self)
        p = case.publisher
        for track in case.edition['media'].values():
            case.remote[track['audio']] = b'x'*2500
        send = p.client.send
        calls = []
        def intermittent(request,**kwargs):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(503,request=request)
            return send(request,**kwargs)
        with patch.object(p.client,'send',side_effect=intermittent):
            p.probe_media(case.edition)
        sleep.assert_called_once()
        case.remote[case.edition['media']['en']['audio']] = b'x'
        with self.assertRaisesRegex(RuntimeError,'too few'):
            p.probe_media(case.edition)

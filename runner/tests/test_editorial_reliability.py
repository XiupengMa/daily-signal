import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from daily_signal.chapters import ChapterEdits, edit_edition, verify_story
from daily_signal.core import Budget, BudgetExceeded, save
from daily_signal.editor import (Chapter, Choice, Claim, Editor, EditorialUnavailable,
                                 QuoteList, Review, Selection, claim_supported, dated_evidence)
from daily_signal.sources import SourceUnavailable, collect, discussion


DAY = '2025-01-08'


def response(status, body=None, **headers):
    request = httpx.Request('POST', 'https://example.org/responses')
    return httpx.Response(status, json=body or {}, headers=headers, request=request)


def complete():
    return response(200, {'status':'completed', 'usage':{'input_tokens':10,'output_tokens':20},
                          'output':[{'content':[{'type':'output_text','text':'{"quotes":["fact"]}'}]}]})


def choice(index):
    return {'source_id':f's{index}', 'importance':index, 'event_key':f'event {index}',
            'event_date':DAY, 'date_evidence':'New release', 'reason':'Announcement'}


def chapter(key):
    return Chapter(source_id=key, title='Title', summary='News', script='One fact.',
                   claims=[Claim(claim=t, quote=t, source_id=key) for t in ('one','two','three')])


class EditorialReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY='unused'))
        self.editor = Editor(Budget(self.folder / 'cost-ledger.json'))
        self.post = self.enterContext(patch('daily_signal.editor.httpx.post',
                                            side_effect=AssertionError('Unexpected model call')))
        self.sleep = self.enterContext(patch('daily_signal.editor.time.sleep'))
        self.review = Review(fidelity=95, accuracy=96, terminology=94, fluency=96, coverage=93,
                             critical_errors=[], corrections=[])
        self.evidence = {'newsDate':DAY, 'articles':[
            {'id':f's{i}', 'text':'New release one two three', 'points':0,'comments':0,'publishedAt':DAY}
            for i in range(1,11)]}

    def ask(self):
        return self.editor.ask('quote-check', 'Find evidence', {}, QuoteList, 100)

    def test_surplus_invalid_and_duplicate_choices_normalize_before_checkpoint(self):
        nominations = [choice(i) for i in range(1,10)]
        nominations.extend([choice(100), {'incomplete':True}, dict(choice(4), event_key='other', importance=0),
                            dict(choice(10), event_key='EVENT 9', importance=0)])
        with patch.object(self.editor, 'ask', return_value=Selection(stories=nominations)):
            selected = self.editor.select(self.evidence)
        self.assertEqual([s['id'] for s in selected], [f's{i}' for i in range(9,1,-1)])
        audit = self.folder / 'selection-audit.json'
        self.assertEqual(len(json.loads(audit.read_text())['stories']), 8)
        save(audit, {'stories':nominations})
        self.assertEqual(self.editor.select(self.evidence, resume=True), selected)
        save(self.folder/'selected.json', [*selected,selected[0]])
        with patch('daily_signal.editor.discussion', side_effect=AssertionError('Fetched cached discussion')):
            self.assertEqual(self.editor.select(self.evidence, resume=True), selected)

    def test_selection_rejects_stale_reshare_but_accepts_dated_update_and_pacific_midnight(self):
        c = Choice(**choice(1))
        article = {'text':'New release', 'publishedAt':'2019-11-12', 'hnPostedAt':DAY}
        self.assertFalse(dated_evidence(article, c, DAY))
        article['text'] += ' January 8, 2025'
        c.date_evidence = article['text']
        self.assertTrue(dated_evidence(article, c, DAY))
        article.update(text='New release', publishedAt='2025-01-09T07:59:00Z')
        self.assertTrue(dated_evidence(article, Choice(**choice(1)), DAY))
        article['publishedAt'] = '2025-01-09T08:00:00Z'
        self.assertFalse(dated_evidence(article, Choice(**choice(1)), DAY))

    def test_too_large_selection_retries_with_excerpts_but_keeps_the_full_original(self):
        self.evidence['articles'][0]['text'] += 'x' * 9000
        too_large = response(400, {'error':{'code':'context_length_exceeded'}})
        selection = Selection(stories=[choice(1)])
        with self.assertRaises(httpx.HTTPStatusError) as raised:
            too_large.raise_for_status()
        with patch.object(self.editor, 'ask', side_effect=[raised.exception, selection]) as ask:
            selected = self.editor.select(self.evidence)
        self.assertEqual(len(ask.call_args.args[2]['articles'][0]['text']), 4000)
        self.assertEqual(selected[0]['text'], self.evidence['articles'][0]['text'])

    def test_comment_requires_attribution_in_both_languages(self):
        story = {'id':'s1','text':'Announcement','discussion':{'sample':[{'id':7,'text':'The bug is fixed'}]}}
        claim = Claim(claim='The bug is fixed', quote='The bug is fixed', source_id='s1:hn:7')
        self.assertFalse(claim_supported(claim, story))
        for text in ('A staff member said the bug is fixed.', '一位员工表示，漏洞已修复。'):
            claim.claim = text
            self.assertTrue(claim_supported(claim, story))

    def test_each_request_has_fresh_retries_and_reservations(self):
        self.post.side_effect = [response(503, **{'Retry-After':'7'}), complete(), httpx.ReadTimeout(''), complete()]
        for _ in range(2):
            self.assertEqual(self.ask().quotes, ['fact'])
        self.assertEqual([e['state'] for e in self.editor.budget.entries],
                         ['reserved','metered','reserved','metered'])
        self.assertEqual(self.sleep.call_args_list[0].args, (7,))
        self.assertEqual(self.editor.stats['modelRequests'], 4)
        self.assertEqual(self.editor.stats['requestRetries'], 2)

    def test_retries_incomplete_and_invalid_output_with_their_own_cost(self):
        incomplete = response(200, {'status':'incomplete','incomplete_details':{'reason':'max_output_tokens'},
                                    'usage':{'input_tokens':500,'output_tokens':100}})
        self.post.side_effect = [incomplete, response(200, {'status':'completed','output':[]}), complete()]
        self.assertEqual(self.ask().quotes, ['fact'])
        self.assertEqual(self.post.call_args.kwargs['json']['max_output_tokens'], 200)
        self.assertEqual([v['state'] for v in self.editor.budget.entries], ['metered','reserved','metered'])

    def test_retry_stops_at_deadline_and_never_borrows_from_tomorrow(self):
        self.editor.deadline = 0
        with self.assertRaises(EditorialUnavailable):
            self.ask()
        self.post.assert_not_called()
        self.editor.deadline = None
        def spend_remaining(*args, **kwargs):
            self.editor.budget.limit = self.editor.budget.spent
            return response(503)
        self.post.side_effect = spend_remaining
        with self.assertRaises(BudgetExceeded):
            self.ask()
        self.assertEqual(self.post.call_count, 1)

    def test_no_retries_on_authentication_quota_or_unreasonable_retry_delay(self):
        self.post.side_effect = [response(401), response(429, {'error':{'code':'insufficient_quota'}}),
                                 response(503, **{'Retry-After':'600'})]
        for failure in (httpx.HTTPStatusError, httpx.HTTPStatusError, EditorialUnavailable, EditorialUnavailable):
            with self.assertRaises(failure):
                self.ask()
        self.sleep.assert_not_called()
        self.assertEqual(self.post.call_count, 3)

    def test_exhausted_requests_keep_pairs_and_skip_half_a_story(self):
        def verify(editor, story, seed, day, language, target, folder):
            if story['id'] == 's2' and language == 'zh':
                response(503).raise_for_status()
            if story['id'] == 's4':
                raise EditorialUnavailable('generation interrupted')
            return chapter(story['id']), self.review

        report = Mock()
        with patch('daily_signal.chapters.verify_story', side_effect=verify):
            stories, drafts, _ = edit_edition(self.editor, self.evidence['articles'][:4], DAY, self.folder,
                                              on_pair=report)
        self.assertEqual([s['id'] for s in stories], ['s1','s3'])
        for lang in ('en','zh'):
            self.assertEqual([c.source_id for c in drafts[lang].chapters], ['s1','s3'])
        self.assertEqual([c.args[0] for c in report.call_args_list], [1,2])
        saved = json.loads((self.folder/'chapter-selection.json').read_text())
        self.assertEqual(saved['deferred'], ['s2','s4'])

    def test_outage_without_verified_pairs_remains_recoverable(self):
        self.editor.deadline = 0
        with self.assertRaises(EditorialUnavailable):
            edit_edition(self.editor, self.evidence['articles'][:2], DAY, self.folder)
        self.post.assert_not_called()

    def test_optional_refinement_needs_fresh_facts_and_keeps_approved_fallback(self):
        story = self.evidence['articles'][0]
        weak = self.review.model_copy(update={'coverage':81, 'corrections':['Explain the impact']})
        patch_text = ChapterEdits(passages=[{'field':'script','before':'One fact.','after':'Two facts.'}], claims=[])
        for mode in ('accept', 'contradiction', 'unavailable'):
            with self.subTest(mode=mode):
                folder = self.folder / mode
                folder.mkdir()
                answers = [weak, patch_text, self.review]
                if mode == 'unavailable':
                    answers[1] = EditorialUnavailable('temporarily unavailable')
                facts = [[], ['unsupported edit'] if mode == 'contradiction' else []]
                with patch.object(self.editor, 'ask', side_effect=answers), \
                     patch.object(self.editor, 'fact_errors', side_effect=facts) as checks:
                    result = verify_story(self.editor, story, chapter('s1'), DAY, 'en', 300, folder)
                self.assertEqual(checks.call_count, 1 if mode == 'unavailable' else 2)
                self.assertEqual(result[0].script, 'Two facts.' if mode == 'accept' else 'One fact.')
        self.assertEqual(self.editor.stats['refinementAttempts'], 3)
        self.assertEqual(self.editor.stats['refinementsAccepted'], 1)


class SourceReliabilityTests(unittest.TestCase):
    def test_earlier_good_comments_survive_a_missing_reply(self):
        def read(url):
            if url.endswith('/1.json'):
                return {'kids':[2,3,4],'score':22,'descendants':3}
            if url.endswith('/3.json'):
                raise SourceUnavailable()
            return {'text':'Comment'}

        with patch('daily_signal.sources.read_json', side_effect=read), patch('daily_signal.sources.time.sleep'):
            result = discussion({'hnId':'1'})
        self.assertEqual([c['id'] for c in result['sample']], [2,4])
        self.assertEqual(result['points'],22)

    def test_hn_misses_a_page_then_recovers_and_total_outage_is_transient(self):
        good = {'hits':[{'url':'https://example.org/article','objectID':'123'}], 'nbPages':2}
        with patch('daily_signal.sources.FEEDS',{}), patch('daily_signal.sources.time.sleep'), \
             patch('daily_signal.sources.read_json', side_effect=[httpx.ReadTimeout('')]*2 + [good]) as reader, \
             patch('daily_signal.sources.article',side_effect=lambda s:{**s,'text':'Article'}):
            evidence = collect(DAY)
            self.assertEqual(evidence['articles'][0]['hnId'], '123')
            self.assertEqual(reader.call_count, 3)
            reader.side_effect = httpx.ReadTimeout('')
            with self.assertRaises(SourceUnavailable):
                collect(DAY)

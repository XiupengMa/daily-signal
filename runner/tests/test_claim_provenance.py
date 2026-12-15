import unittest
from unittest.mock import Mock

from daily_signal.editor import Chapter, Claim, Draft, Editor, QuoteList, claim_supported


class ClaimProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.story = {'id':'s1', 'text':'Orchard A opened a new shed.', 'discussion':{'sample':[
            {'id':15,'text':'I liked the old shed.'}, {'id':16,'text':'The new shed looks sunny.'}]}}
        self.editor = Editor.__new__(Editor)
        self.editor.ask = Mock(side_effect=AssertionError('unexpected model call'))

    def claim(self, key, quote, text='A commenter preferred the old shed.'):
        return Claim(claim=text,source_id=key,quote=quote)

    def draft(self, claim):
        ch = Chapter(source_id='s1',title='Shed',summary='A new shed',script='Reporting.',claims=[claim])
        return Draft(title='Brief',description='',intro='',closing='',takeaways=[],glossary=[],chapters=[ch])

    def test_comment_evidence_must_match_the_exact_sample_in_the_same_story(self):
        quote = 'liked the old shed'
        self.assertTrue(claim_supported(self.claim('s1:hn:15',quote),self.story))
        for key in ('s1','s2:hn:15','s1:hn:99','s1:hn:16'):
            self.assertFalse(claim_supported(self.claim(key,quote),self.story))
        self.assertFalse(claim_supported(self.claim('s1:hn:15','Orchard A opened'),self.story))

    def test_legacy_attributed_comment_is_rebound_without_changing_narration(self):
        d = self.draft(self.claim('s1','I liked the old shed.','一条抽样评论称更喜欢原先的棚子。'))
        repaired = self.editor.repair_evidence(d,[self.story],'zh',1)
        c = repaired.chapters[0].claims[0]
        self.assertEqual(c.source_id,'s1:hn:15')
        self.assertEqual(d.chapters[0].claims[0].source_id,'s1')
        self.assertEqual(repaired.chapters[0].script,d.chapters[0].script)
        self.assertTrue(claim_supported(c,self.story))

    def test_unattributed_claim_cannot_borrow_sampled_comment(self):
        c = self.claim('s1','liked the old shed','The old shed was universally popular.')
        self.editor.ask = Mock(return_value=QuoteList(quotes=['liked the old shed']))
        self.assertIsNone(self.editor.repair_evidence(self.draft(c),[self.story],'en',1))
        self.assertNotIn('sampled_comments',self.editor.ask.call_args.args[2])

    def test_targeted_comment_repair_uses_only_permitted_sample(self):
        claim = self.claim('s1:hn:15','The old shed was lovely')
        self.editor.ask = Mock(return_value=QuoteList(quotes=['looks sunny']))
        self.assertIsNone(self.editor.repair_evidence(self.draft(claim),[self.story],'en',1))
        self.assertEqual(set(self.editor.ask.call_args.args[2]['sampled_comments']),{'s1:hn:15'})

    def test_ambiguous_legacy_comment_is_not_assigned_to_an_arbitrary_author(self):
        self.story['discussion']['sample'][1]['text'] += ' I liked the old shed.'
        self.editor.ask = Mock(return_value=QuoteList(quotes=['liked the old shed']))
        self.assertIsNone(self.editor.repair_evidence(self.draft(self.claim('s1','liked the old shed')),
                                                     [self.story],'en',1))

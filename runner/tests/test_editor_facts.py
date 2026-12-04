import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from daily_signal.editor import Chapter, Draft, Editor, FactCheck, QuoteList, Review, findings


class EditorialFactTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY='unused'))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.editor = Editor(None)
        self.stories = [{'id':'a', 'text':'A sent funds to B. The report was released\nin October.'}]
        self.review = Review(fidelity=96, accuracy=96, terminology=96, fluency=96, coverage=96,
                             critical_errors=[], corrections=[])
        chapter = Chapter(source_id='a', title='Payments', summary='A received the funds.',
                          script='word ' * 350,
                          claims=[{'source_id':'a', 'claim':q, 'quote':q}
                                  for q in ('sent funds', 'to B', 'released in October')])
        self.draft = Draft(title='Brief', description='', intro='', chapters=[chapter],
                           closing='', takeaways=[], glossary=[])

    def report(self, errors):
        return FactCheck(chapters=[{'source_id':'a','critical_errors':errors}], edition_errors=[])

    def write(self):
        return self.editor.write(self.stories, '2026-12-02', 'en', self.folder)

    def test_citation_repair_preserves_public_copy_and_still_blocks_reversed_payment(self):
        fixed = self.draft.model_copy(deep=True)
        fixed.chapters[0].summary = 'A sent the funds.'
        fixed.chapters[0].claims[-1].quote = 'released\nin October'
        with patch.object(self.editor, 'ask', side_effect=[
                self.draft, self.review, self.review, self.report(['A sent the funds, not received.']),
                fixed, self.review, self.report([])]) as ask:
            self.assertEqual(self.write(), (fixed, self.review))
        labels = [c.args[0] for c in ask.call_args_list]
        self.assertEqual(labels, ['en-draft-1','en-review-1','en-review-2','en-facts-2',
                                  'en-draft-3','en-review-3','en-facts-3'])
        second = Draft.model_validate_json((self.folder/'en-draft-2.json').read_text())
        self.assertEqual(second.chapters[0].summary, self.draft.chapters[0].summary)
        self.assertEqual(findings(second,self.stories,'en'), [])
        self.assertTrue(ask.call_args_list[4].args[2]['critical_findings_from_prior_attempts'])
        with patch.object(self.editor, 'ask', side_effect=AssertionError('unexpected paid call')):
            self.assertEqual(self.write(), (fixed, self.review))
        # A different original invalidates the cached factual verdict.
        self.stories[0]['text'] += ' Additional reporting.'
        with patch.object(self.editor, 'ask', side_effect=[self.report(['Direction incorrect']),self.report([])]) as ask:
            self.assertEqual(self.write(), (fixed, self.review))
            self.assertEqual(ask.call_count, 2)

    def test_legacy_approved_draft_must_pass_factual_verification(self):
        self.draft.chapters[0].claims[-1].quote = 'October'
        for name, obj in [('en-approved',self.draft),('en-draft-10',self.draft),('en-review-10',self.review)]:
            (self.folder/f'{name}.json').write_text(obj.model_dump_json())
        with patch.object(self.editor, 'ask', return_value=FactCheck(chapters=[],edition_errors=[])) as ask:
            with self.assertRaisesRegex(RuntimeError,'no source-checked draft'):
                self.write()
        self.assertEqual(ask.call_count, 1)

    def test_substantive_mismatch_requires_supporting_excerpt(self):
        self.draft.chapters[0].claims[-1].quote = 'released in February'
        with patch.object(self.editor, 'ask', return_value=QuoteList(quotes=['released in March'])):
            self.assertIsNone(self.editor.repair_evidence(self.draft,self.stories,'en',2))
        with patch.object(self.editor, 'ask', return_value=QuoteList(quotes=['released\nin October'])):
            repaired = self.editor.repair_evidence(self.draft,self.stories,'en',2)
        self.assertEqual(findings(repaired,self.stories,'en'), [])
        self.assertEqual(repaired.chapters[0].script,self.draft.chapters[0].script)

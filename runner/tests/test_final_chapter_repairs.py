import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from daily_signal.chapters import ChapterEdits, apply_chapter_edits, check_chapter, edit_edition
from daily_signal.editor import Chapter, NoEligibleDraft, Review


class FinalChapterRepairTests(unittest.TestCase):
    def setUp(self):
        self.chapter = Chapter(source_id='a', title='A', summary='The plan changed.', script='One fact. Another fact.',
            claims=[{'claim':t,'quote':t,'source_id':'a'} for t in ('apples','oranges','lemons')])
        self.story = {'id':'a','text':'apples oranges lemons pears'}
        self.review = Review(fidelity=95,accuracy=95,fluency=95,coverage=95,terminology=95,
                             critical_errors=[],corrections=[])
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_private_evidence_patch_keeps_all_public_text_and_receives_fresh_review(self):
        editor = Mock()
        edits = ChapterEdits(passages=[], claims=[{'index':1,'replacements':[
            {'claim':'pears','quote':'pears','source_id':'a'}]}])
        editor.ask.side_effect = [edits,self.review]
        revised,_ = check_chapter(editor,self.story,self.chapter,'2026-01-02','en',300,self.folder,
                                  feedback=['a: the second quote does not support the claim'])
        self.assertEqual(revised.claims[1].quote,'pears')
        self.assertEqual(revised.model_dump(exclude={'claims'}),self.chapter.model_dump(exclude={'claims'}))
        self.assertEqual(editor.ask.call_count,2)

    def test_ambiguous_or_overlapping_patch_is_atomic(self):
        for before,other in [('fact','One fact.'),('One','One fact.'),('missing','One fact.')]:
            edits=ChapterEdits(passages=[{'field':'script','before':text,'after':'Revised'} for text in (before,other)],
                               claims=[])
            self.assertIsNone(apply_chapter_edits(self.chapter,edits))
            self.assertEqual(self.chapter.script, 'One fact. Another fact.')

    def simulated_final_reviews(self,errors):
        editor = Mock()
        editor.write.side_effect=NoEligibleDraft()
        def review(candidate,stories,day,lang,folder):
            return [errors.pop(0)] if lang=='zh' and errors else []
        editor.fact_errors.side_effect=review
        repair = Mock(return_value=(self.chapter,self.review))
        with patch('daily_signal.chapters.check_chapter',repair):
            try:
                stories,_,_ = edit_edition(editor,[self.story],'2026-01-02',self.folder)
            except NoEligibleDraft:
                stories = []
        return len(stories), sum(bool(c.kwargs.get('feedback')) for c in repair.call_args_list)

    def test_new_finding_after_successful_repair_can_retain_the_story(self):
        self.assertEqual(self.simulated_final_reviews(['a: date','a: attribution']), (1,2))

    def test_repeated_issue_and_paraphrased_issues_are_bounded(self):
        self.assertEqual(self.simulated_final_reviews(['a: date']*9), (0,2))
        self.assertEqual(self.simulated_final_reviews([f'a: issue {i}' for i in range(9)]), (0,4))

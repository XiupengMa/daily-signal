from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from daily_signal.chapters import assemble, check_chapter, edit_edition
from daily_signal.editor import Chapter, NoEligibleDraft, Review


def chapter(key):
    return Chapter(source_id=key,title=key,summary='A fact',script='A fact. '*100,
                   claims=[{'claim':s,'quote':s,'source_id':key} for s in ('alpha','beta','gamma')])


class ChapterRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.review = Review(fidelity=94,accuracy=96,terminology=95,fluency=93,coverage=93,critical_errors=[],corrections=[])
        self.stories = [{'id':s,'text':'alpha beta gamma'} for s in ('one','two','three')]
        self.editor = Mock()

    def test_persist_approved_chapter_and_edit_only_rejected_one(self):
        c=chapter('one')
        self.editor.ask.side_effect=[self.review.model_copy(update={'accuracy':79}),c,self.review]
        args=(self.editor,self.stories[0],c,'2026-01-02','en',350,self.folder)
        self.assertEqual(check_chapter(*args),(c,self.review))
        self.assertEqual(check_chapter(*args),(c,self.review))
        self.assertEqual(self.editor.ask.call_count,3)
        self.assertEqual(self.editor.ask.call_args_list[1].args[1][:21],'Edit this one chapter')

    def test_common_story_set_bookends_and_final_review(self):
        en,_=assemble([(chapter(s['id']),self.review) for s in self.stories],'en','2026-01-02')
        self.editor.write.side_effect=[(en,self.review),NoEligibleDraft()]
        self.editor.fact_errors.side_effect=lambda candidate,stories,day,lang,folder: ['three: material contradiction'] if stories[0]['id']=='three' and lang=='zh' else []
        def verify(editor,story,*args,**kwargs):
            return None if story['id']=='two' or kwargs.get('feedback') else (chapter(story['id']),self.review)
        with patch('daily_signal.chapters.check_chapter',side_effect=verify):
            stories,drafts,_=edit_edition(self.editor,self.stories,'2026-01-02',self.folder)
        self.assertEqual([s['id'] for s in stories],['one'])
        for lang in ('en','zh'):
            self.assertEqual([c.source_id for c in drafts[lang].chapters],['one'])
            self.assertEqual(drafts[lang].takeaways,['A fact'])
        self.assertEqual(self.editor.fact_errors.call_count,4)

    def test_repaired_quote_passes_language_check_and_gets_fresh_review(self):
        from daily_signal.editor import Editor
        c = chapter('one')
        c.claims[0].quote = 'alpha beta'
        story = {'id':'one','text':'alpha\nbeta gamma'}
        self.editor.repair_evidence.side_effect = lambda *args: Editor.repair_evidence(self.editor,*args)
        self.editor.ask.return_value = self.review
        saved,_ = check_chapter(self.editor,story,c,'2026-01-02','en',350,self.folder)
        self.assertEqual(saved.claims[0].quote, 'alpha\nbeta')
        self.assertEqual(self.editor.ask.call_count,1)

    def test_english_prose_in_mandarin_checkpoint_cannot_be_approved(self):
        from daily_signal.chapters import material_issues
        self.assertTrue(material_issues(chapter('one'),self.stories[0],'zh'))
        c = chapter('one')
        c.script = '这是一篇根据原始报道撰写的中文科技新闻。' * 12
        self.assertFalse(material_issues(c,self.stories[0],'zh'))

    def test_two_approved_languages_required_and_ranked_reserves_fill_five_slots(self):
        candidates = [{'id':str(i),'text':'alpha beta gamma'} for i in range(8)]
        def verify(editor,story,seed,day,lang,target,folder):
            if story['id']=='1' and lang=='zh':
                return None
            return chapter(story['id']),self.review
        with patch('daily_signal.chapters.verify_story',side_effect=verify) as check:
            stories,drafts,_ = edit_edition(self.editor,candidates,'2026-01-02',self.folder)
        ids = ['0','2','3','4','5']
        self.assertEqual([s['id'] for s in stories],ids)
        for draft in drafts.values():
            self.assertEqual([c.source_id for c in draft.chapters],ids)
        self.assertEqual(check.call_count,12)
        self.editor.write.assert_not_called()

    def test_zero_surviving_stories_fails_closed(self):
        self.editor.write.side_effect=NoEligibleDraft()
        with patch('daily_signal.chapters.check_chapter',return_value=None):
            with self.assertRaisesRegex(NoEligibleDraft,'No stories'):
                edit_edition(self.editor,self.stories,'2026-01-02',self.folder)

    def test_unresolved_edition_finding_cannot_approve_draft(self):
        self.editor.write.side_effect=NoEligibleDraft()
        self.editor.fact_errors.return_value=['Unsupported edition title']
        with patch('daily_signal.chapters.check_chapter',side_effect=lambda e,s,*args,**kwargs:(chapter(s['id']),self.review)):
            with self.assertRaisesRegex(NoEligibleDraft,'No stories'):
                edit_edition(self.editor,self.stories,'2026-01-02',self.folder)

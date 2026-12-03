import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from daily_signal.editor import Chapter, Draft, Editor, MAX_DRAFTS, Review, ScriptEdit


class EditorRetryTests(unittest.TestCase):
    def setUp(self):
        # These cases isolate revision selection; separate tests exercise the factual gate.
        self.fact_errors = self.enterContext(patch.object(Editor, 'fact_errors', return_value=[]))

    def test_missing_chapter_is_retried_before_independent_review(self):
        stories = [{'id': 'a', 'text': 'abc'}]
        chapter = Chapter(source_id='a', title='A', summary='A', script='word ' * 350,
                          claims=[{'claim': ch, 'quote': ch, 'source_id': 'a'} for ch in 'abc'])
        bad = Draft(title='Brief', description='', intro='', chapters=[], closing='', takeaways=[], glossary=[])
        good = bad.model_copy(update={'chapters': [chapter]})
        review = Review(fidelity=95, accuracy=95, terminology=95, fluency=95, coverage=95,
                        critical_errors=[], corrections=[])
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', OPENAI_API_KEY='test'):
            editor = Editor(None)
            with patch.object(editor, 'ask', side_effect=[bad, good, review]) as ask:
                draft, result = editor.write(stories, '2026-11-20', 'en', Path(tmp))
            self.assertEqual((draft, result), (good, review))
            self.assertEqual([c.args[0] for c in ask.call_args_list], ['en-draft-1', 'en-draft-2', 'en-review-2'])
            correction = ask.call_args_list[1].args[2]
            self.assertEqual(correction['required_chapter_ids'], ['a'])
            self.assertTrue(correction['review_corrections'])

    def test_repeated_missing_chapters_stop_at_existing_limit(self):
        bad = Draft(title='Brief', description='', intro='', chapters=[], closing='', takeaways=[], glossary=[])
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', OPENAI_API_KEY='test'):
            editor = Editor(None)
            with patch.object(editor, 'ask', return_value=bad) as ask:
                with self.assertRaisesRegex(RuntimeError, 'failed quality threshold'):
                    editor.write([{'id': 'a'}], '2026-11-20', 'en', Path(tmp))
            self.assertEqual(ask.call_count, MAX_DRAFTS)
            self.assertFalse((Path(tmp) / 'en-approved.json').exists())

    def test_small_overrun_revises_one_chapter_then_reviews_full_draft(self):
        stories = [{'id': key, 'text': 'abc'} for key in ('a', 'b')]
        chapters = [Chapter(source_id=s['id'], title='Title', summary='Summary', script='word ' * count,
                            claims=[{'claim': ch, 'quote': ch, 'source_id': s['id']} for ch in 'abc'])
                    for s, count in zip(stories, (600, 445))]
        long = Draft(title='Brief', description='', intro='', chapters=chapters, closing='', takeaways=[], glossary=[])
        review = Review(fidelity=95, accuracy=95, terminology=95, fluency=95, coverage=95,
                        critical_errors=[], corrections=[])
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', OPENAI_API_KEY='test'):
            editor = Editor(None)
            with patch.object(editor, 'ask', side_effect=[long, review, ScriptEdit(script='word ' * 500), review]) as ask:
                draft, _ = editor.write(stories, '2026-11-20', 'en', Path(tmp))
            self.assertEqual([c.args[0] for c in ask.call_args_list],
                             ['en-draft-1', 'en-review-1', 'en-trim-2', 'en-review-2'])
            self.assertEqual(draft.chapters[1], long.chapters[1])
            self.assertEqual(ask.call_args_list[-1].args[2]['draft'], draft.model_dump())

    def test_ten_attempts_keep_best_eligible_and_resume_without_paid_calls(self):
        stories = [{'id':'a', 'text':'abc'}]
        chapter = Chapter(source_id='a', title='A', summary='A', script='word ' * 350,
                          claims=[{'claim':ch,'quote':ch,'source_id':'a'} for ch in 'abc'])
        template = Draft(title='Brief', description='', intro='', chapters=[chapter],
                         closing='', takeaways=[], glossary=[])
        good = Review(fidelity=94, accuracy=94, terminology=92, fluency=88,
                      coverage=92, critical_errors=[], corrections=['Smooth the opening'])
        answers = []
        for attempt in range(1, 11):
            draft = template.model_copy(update={'title':f'Attempt {attempt}'})
            if attempt == 10:
                review = good.model_copy(update={'fluency':99, 'critical_errors':['Unsupported date']})
            else:
                review = good if attempt == 4 else good.model_copy(update={'fluency':82})
            answers.extend([draft, review])
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', OPENAI_API_KEY='test'):
            editor, folder = Editor(None), Path(tmp)
            with patch.object(editor, 'ask', side_effect=answers) as ask:
                draft, review = editor.write(stories, '2026-11-20', 'en', folder)
            self.assertEqual(ask.call_count, 20)
            self.assertEqual((draft.title, review), ('Attempt 4', good))
            for call in ask.call_args_list[8::2]:
                self.assertEqual(call.args[2]['previous_same_language_draft']['title'], 'Attempt 4')
            with patch.object(editor, 'ask', side_effect=AssertionError('unexpected API call')):
                self.assertEqual(editor.write(stories, '2026-11-20', 'en', folder), (draft, review))
                (folder/'en-approved.json').unlink()
                self.assertEqual(editor.write(stories, '2026-11-20', 'en', folder), (draft, review))

    def test_interrupted_tenth_review_is_completed_without_an_eleventh_draft(self):
        stories = [{'id':'a', 'text':'abc'}]
        chapter = Chapter(source_id='a', title='A', summary='A', script='word ' * 350,
                          claims=[{'claim':ch,'quote':ch,'source_id':'a'} for ch in 'abc'])
        draft = Draft(title='Brief',description='',intro='',chapters=[chapter],closing='',takeaways=[],glossary=[])
        review = Review(fidelity=92,accuracy=93,terminology=94,fluency=95,coverage=96,critical_errors=[],corrections=[])
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', OPENAI_API_KEY='test'):
            editor, folder = Editor(None), Path(tmp)
            (folder/'en-draft-10.json').write_text(draft.model_dump_json())
            with patch.object(editor, 'ask', return_value=review) as ask:
                self.assertEqual(editor.write(stories, '2026-11-20', 'en', folder), (draft, review))
            self.assertEqual([c.args[0] for c in ask.call_args_list], ['en-review-10'])

    def test_recovery_uses_only_independently_dated_stories_from_saved_selection(self):
        from daily_signal.core import Budget, save
        from daily_signal.editor import script_limits
        day = '2026-11-26'
        evidence = {'newsDate':day, 'articles':[
            {'id':key, 'text':'New release on Thursday.', 'points':0, 'comments':0}
            for key in ('a', 'b', 'c')]}
        choices = [{'source_id':key, 'event_date':day, 'date_evidence':'New release',
                    'importance':70, 'reason':'Release', 'event_key':key} for key in ('a','b','c')]
        choices[2]['event_date'] = '2026-11-25'
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', OPENAI_API_KEY='test'):
            root = Path(tmp)
            editor = Editor(Budget(root/'ledger.json'))
            with patch.object(editor,'ask',side_effect=AssertionError('duplicate selection call')), \
                 patch('daily_signal.editor.discussion',return_value={'sampleSize':0}):
                save(root/'selection-audit.json', {'stories':choices})
                self.assertEqual([s['id'] for s in editor.select(evidence,resume=True)], ['a','b'])
                save(root/'selection-audit.json', {'stories':choices[2:]})
                with self.assertRaisesRegex(RuntimeError,'No independently dated stories'):
                    editor.select(evidence,resume=True)
        self.assertEqual(script_limits(2,'en'), (300,1000))
        self.assertEqual(script_limits(2,'zh'), (500,1800))
        self.assertEqual(script_limits(4,'en'), (2350,2850))
        self.assertEqual(script_limits(8,'zh'), (4200,5500))

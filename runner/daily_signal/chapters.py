"""Recover independently checked bilingual chapters from incomplete edition drafts."""
import json
from .core import LANGUAGES, digest, save, units
from .editor import Candidate, Chapter, Draft, NoEligibleDraft, Review, findings, language_issue

MAX_CHAPTER_REPAIRS = 2
SCORES = ('accuracy', 'fidelity', 'fluency', 'coverage', 'terminology')


def material_issues(chapter, story, language):
    if chapter.source_id != story['id'] or not all(x.strip() for x in (chapter.title, chapter.summary, chapter.script)):
        return ['Return the requested source ID and complete title, summary and script.']
    issue = language_issue(chapter,language)
    if issue:
        return [issue]
    if len(chapter.claims) < 3:
        return ['Provide at least three supported claims.']
    return [f'Replace the evidence for {c.claim!r} with an exact supporting span.'
            for c in chapter.claims if c.source_id != story['id'] or not c.quote.strip() or c.quote not in story['text']]


def read_seed(folder, language, stories):
    # A previous failure in the first language may have prevented the other editor
    # from rebuilding its best marker. Rank the saved same-language evidence directly.
    best = None
    for path in folder.glob(f'{language}-draft-*.json'):
        attempt = int(path.stem.rsplit('-',1)[1])
        draft = Draft.model_validate_json(path.read_text())
        review_path = folder/f'{language}-review-{attempt}.json'
        review = Review.model_validate_json(review_path.read_text()) if review_path.exists() else None
        candidate = Candidate(attempt,draft,review,findings(draft,stories,language))
        if best is None or (candidate.rank,-attempt) > (best.rank,-best.attempt):
            best = candidate
    return {c.source_id:c for c in best.draft.chapters} if best else {}


def check_chapter(editor, story, seed, day, language, target, folder, feedback=()):
    output_language = '简体中文。标题、摘要和正文必须直接根据原文用自然的普通话撰写。仅证据引文保留原文。' if language=='zh' else 'English. Write the title, summary and narration in English.'
    identity = digest(['chapter-v2', story, day, language, target, seed.model_dump() if seed else None, list(feedback)])
    path = folder / f'chapter-{identity}.json'
    saved = json.loads(path.read_text()) if path.exists() else {}
    if saved.get('status') == 'omitted':
        return None
    if saved.get('status') == 'approved':
        chapter = Chapter.model_validate(saved['chapter'])
        review = Review.model_validate(saved['review'])
        if not material_issues(chapter, story, language) and not review.critical_errors and min(review.accuracy,review.fidelity)>=90:
            return chapter, review
        raise RuntimeError('Invalid approved chapter checkpoint')
    chapter = Chapter.model_validate(saved['chapter']) if saved.get('chapter') else seed
    issues = saved.get('issues', list(feedback))
    first = saved.get('next', 0)
    for revision in range(first, MAX_CHAPTER_REPAIRS + 1):
        if chapter is None or revision or feedback:
            chapter = editor.ask(f'{language}-chapter-edit-{story["id"]}-{revision}',
                f'Edit this one chapter directly from the original reporting. Output language: {output_language} Preserve correct public '
                f'passages and fix each listed issue in all fields. Aim for {target} spoken units. Explain what '
                'was newly disclosed, attribution and why it matters. Never infer a year from a month or reverse '
                'actor and recipient. Omit an ambiguous claim. Paraphrase naturally. Include 3-6 supported claims '
                'with exact original-language excerpts. Mention community reactions only from sampled comments.',
                {'day':day,'source':story,'chapter':chapter.model_dump() if chapter else None,'issues':issues}, Chapter, 5000)
        issues = material_issues(chapter, story, language)
        if issues and all(issue.startswith('Replace the evidence') for issue in issues):
            shell = Draft(title='',description='',intro='',closing='',takeaways=[],glossary=[],chapters=[chapter])
            repaired = editor.repair_evidence(shell,[story],language,revision)
            if repaired:
                chapter = repaired.chapters[0]
                issues = material_issues(chapter,story,language)
        if not issues:
            review = editor.ask(f'{language}-chapter-check-{story["id"]}-{revision}',
                'Evaluate this chapter against its original source, without reference to any other review. '
                'Read the headline, summary, spoken text and claim evidence. Verify publication versus event dates, '
                'actor and recipient, direction, quantities, technical terminology and attributed opinion. '
                'Report consequential unsupported claims as critical errors with the specific phrase and correction. '
                'Only assert a source contradiction when the original supports your reading. Score each dimension 0–100.',
                {'day':day,'language':language,'source':story,'chapter':chapter.model_dump()}, Review, 2200)
            if not review.critical_errors and min(review.fidelity, review.accuracy) >= 90:
                save(path, {'status':'approved','chapter':chapter.model_dump(),'review':review.model_dump()})
                return chapter,review
            issues = review.critical_errors + review.corrections or ['Correct source fidelity and factual accuracy.']
        save(path, {'status':'editing','next':revision+1,'chapter':chapter.model_dump(),'issues':issues})
    save(path, {'status':'omitted','issues':issues})
    return None


def assemble(checked, language, day, *, simple=False):
    chapters = [pair[0] for pair in checked]
    zh = language == 'zh'
    title = ('科技简报：' if zh else 'Daily brief — ') + chapters[0].title
    draft = Draft(title=title[:300], description=chapters[0].summary[:1500], chapters=chapters,
        intro=(f'欢迎收听科技简报。今天回顾的是{day}的科技新闻。' if zh else
               f'Welcome to the Daily Signal. Here is the technology news for {day}.'),
        closing='以上是本期科技简报。感谢收听。' if zh else 'That concludes this edition. Thank you for listening.',
        takeaways=[c.summary for c in chapters], glossary=[])
    review = Review(**{name:min(getattr(pair[1],name) for pair in checked) for name in SCORES},
                    critical_errors=[],corrections=[])
    if simple:
        draft.title = '每日科技简报' if zh else 'Daily technology brief'
        draft.description = f'本期收录{len(chapters)}篇科技报道。' if zh else f'This edition covers {len(chapters)} technology stories.'
        draft.takeaways = []
    return draft,review


def edit_edition(editor, stories, day, folder):
    drafts, reviews = {}, {}
    for language in LANGUAGES:
        try:
            drafts[language],reviews[language] = editor.write(stories,day,language,folder,recover_chapters=True)
        except NoEligibleDraft:
            break
    else:
        return stories,drafts,reviews

    complete = set(drafts)
    seeds = {lang:read_seed(folder,lang,stories) for lang in LANGUAGES}
    checked = {lang:{} for lang in LANGUAGES}
    retained = []
    for story in stories:
        sid = story['id']
        for lang in LANGUAGES:
            target = (4550 if lang=='zh' else 2550)//len(stories) if len(stories)>=4 else (650 if lang=='zh' else 350)
            if lang in complete:
                result = (next(c for c in drafts[lang].chapters if c.source_id==sid), reviews[lang])
            else:
                result = check_chapter(editor,story,seeds[lang].get(sid),day,lang,target,folder)
            if result is None:
                break
            checked[lang][sid] = result
        else:
            retained.append(story)

    # An additional blind review checks the assembled edition. Only remove a story if
    # a material issue is attributable to that chapter, in either language.
    repaired = set()
    while retained:
        drop = set()
        changed = False
        for lang in LANGUAGES:
            if lang in complete and retained == stories:
                continue
            pairs = [checked[lang][s['id']] for s in retained]
            cache = folder / ('assembly-'+digest([day,lang,[s['id'] for s in retained]])[:24])
            cache.mkdir(exist_ok=True)
            for simple in (False, True):
                draft,review = assemble(pairs,lang,day,simple=simple)
                size = units(' '.join([draft.intro, *(c.script for c in draft.chapters),draft.closing]),lang)
                if size > (5500 if lang=='zh' else 2850):
                    drop.add(retained[-1]['id'])
                    break
                errors = editor.fact_errors(Candidate(1+int(simple),draft,review,[]),retained,day,lang,cache)
                chapter_errors = {}
                for story in retained:
                    sid = story['id']
                    relevant = [error for error in errors if error.startswith(sid+':')]
                    if relevant:
                        chapter_errors[sid] = relevant
                if chapter_errors:
                    for story in retained:
                        sid = story['id']
                        if sid not in chapter_errors:
                            continue
                        if (lang,sid) in repaired:
                            drop.add(sid)
                            continue
                        repaired.add((lang,sid))
                        target = units(checked[lang][sid][0].script,lang)
                        result = check_chapter(editor,story,checked[lang][sid][0],day,lang,target,folder,
                                               feedback=chapter_errors[sid])
                        if result is None:
                            drop.add(sid)
                        else:
                            checked[lang][sid] = result
                            changed = True
                    break
                if not errors:
                    drafts[lang],reviews[lang] = draft,review
                    break
                if simple:
                    raise NoEligibleDraft(f'{lang} assembled edition has an unresolved edition-level finding')
        if changed and not drop:
            continue
        if not drop:
            save(folder/'chapter-selection.json',{'retained':[s['id'] for s in retained],
                 'omitted':[s['id'] for s in stories if s not in retained]})
            return retained,drafts,reviews
        retained = [s for s in retained if s['id'] not in drop]
    raise NoEligibleDraft('No stories passed factual review in both languages')

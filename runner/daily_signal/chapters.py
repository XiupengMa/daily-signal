"""Recover independently checked bilingual chapters from incomplete edition drafts."""
import json
from .core import LANGUAGES, digest, save, units
from .editor import Candidate, Chapter, Draft, NoEligibleDraft, Review

MAX_CHAPTER_REPAIRS = 2
SCORES = ('accuracy', 'fidelity', 'fluency', 'coverage', 'terminology')


def material_issues(chapter, story):
    if chapter.source_id != story['id'] or not all(x.strip() for x in (chapter.title, chapter.summary, chapter.script)):
        return ['Return the requested source ID and complete title, summary and script.']
    if len(chapter.claims) < 3:
        return ['Provide at least three supported claims.']
    return [f'Replace the evidence for {c.claim!r} with an exact supporting span.'
            for c in chapter.claims if c.source_id != story['id'] or not c.quote.strip() or c.quote not in story['text']]


def read_seed(folder, language):
    best = folder / f'{language}-best.json'
    if not best.exists():
        return {}
    attempt = int(json.loads(best.read_text())['attempt'])
    draft = Draft.model_validate_json((folder / f'{language}-draft-{attempt}.json').read_text())
    return {c.source_id:c for c in draft.chapters}


def check_chapter(editor, story, seed, day, language, target, folder, feedback=()):
    identity = digest(['chapter-v1', story, day, language, target, seed.model_dump() if seed else None, list(feedback)])
    path = folder / f'chapter-{identity}.json'
    saved = json.loads(path.read_text()) if path.exists() else {}
    if saved.get('status') == 'omitted':
        return None
    if saved.get('status') == 'approved':
        chapter = Chapter.model_validate(saved['chapter'])
        review = Review.model_validate(saved['review'])
        if not material_issues(chapter, story) and not review.critical_errors and min(review.accuracy,review.fidelity)>=90:
            return chapter, review
        raise RuntimeError('Invalid approved chapter checkpoint')
    chapter = Chapter.model_validate(saved['chapter']) if saved.get('chapter') else seed
    issues = saved.get('issues', list(feedback))
    first = saved.get('next', 0)
    for revision in range(first, MAX_CHAPTER_REPAIRS + 1):
        if chapter is None or revision or feedback:
            chapter = editor.ask(f'{language}-chapter-edit-{story["id"]}-{revision}',
                f'Edit this one chapter directly from the original reporting in {language}. Preserve correct public '
                f'passages and fix each listed issue in all fields. Aim for {target} spoken units. Explain what '
                'was newly disclosed, attribution and why it matters. Never infer a year from a month or reverse '
                'actor and recipient. Omit an ambiguous claim. Paraphrase naturally. Include 3-6 supported claims '
                'with exact original-language excerpts. Mention community reactions only from sampled comments.',
                {'day':day,'source':story,'chapter':chapter.model_dump() if chapter else None,'issues':issues}, Chapter, 5000)
        issues = material_issues(chapter, story)
        if issues and all(issue.startswith('Replace the evidence') for issue in issues):
            shell = Draft(title='',description='',intro='',closing='',takeaways=[],glossary=[],chapters=[chapter])
            repaired = editor.repair_evidence(shell,[story],language,revision)
            if repaired:
                chapter = repaired.chapters[0]
                issues = material_issues(chapter,story)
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


def assemble(checked, language, day):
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
    seeds = {lang:read_seed(folder,lang) for lang in LANGUAGES}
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
    while retained:
        drop = set()
        for lang in LANGUAGES:
            if lang in complete and retained == stories:
                continue
            pairs = [checked[lang][s['id']] for s in retained]
            draft,review = assemble(pairs,lang,day)
            size = units(' '.join([draft.intro, *(c.script for c in draft.chapters),draft.closing]),lang)
            if size > (5500 if lang=='zh' else 2850):
                drop.add(retained[-1]['id'])
                break
            cache = folder / ('assembly-'+digest([day,lang,[s['id'] for s in retained]])[:24])
            cache.mkdir(exist_ok=True)
            errors = editor.fact_errors(Candidate(1,draft,review,[]),retained,day,lang,cache)
            for error in errors:
                sid = error.partition(':')[0]
                if sid not in {s['id'] for s in retained}:
                    raise NoEligibleDraft(f'{lang} assembled edition has an unresolved edition-level finding')
                drop.add(sid)
            drafts[lang],reviews[lang] = draft,review
        if not drop:
            save(folder/'chapter-selection.json',{'retained':[s['id'] for s in retained],
                 'omitted':[s['id'] for s in stories if s not in retained]})
            return retained,drafts,reviews
        retained = [s for s in retained if s['id'] not in drop]
    raise NoEligibleDraft('No stories passed factual review in both languages')

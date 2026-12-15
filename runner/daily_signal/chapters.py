"""Recover independently checked bilingual chapters from incomplete edition drafts."""
import json
from typing import Literal
import httpx
from .core import BudgetExceeded, LANGUAGES, digest, save, units
from .editor import (Candidate, Chapter, Claim, Draft, EditorialUnavailable, InvalidModelOutput,
                     NoEligibleDraft, Review, Strict, claim_supported, findings, language_issue,
                     passes, retryable_status)

MAX_CHAPTER_REPAIRS = 2
MAX_FINAL_REPAIR_ROUNDS = 4
MAX_REPAIRS_PER_FINDING = 2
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
            for c in chapter.claims if not claim_supported(c, story)]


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


class PassageEdit(Strict):
    field: Literal['title','summary','script']
    before: str
    after: str


class ClaimEdit(Strict):
    index: int
    replacements: list[Claim]


class ChapterEdits(Strict):
    passages: list[PassageEdit]
    claims: list[ClaimEdit]


def apply_chapter_edits(chapter, edits):
    """Apply all edits against the same source version, or reject the patch as a whole."""
    revised = chapter.model_copy(deep=True)
    for field in ('title', 'summary', 'script'):
        original = getattr(chapter, field)
        spans = []
        for edit in edits.passages:
            if edit.field != field:
                continue
            if not edit.before or original.count(edit.before) != 1:
                return None
            start = original.index(edit.before)
            spans.append((start, start+len(edit.before), edit.after))
        end = len(original)
        text = original
        for start, stop, after in sorted(spans, reverse=True):
            if stop > end:
                return None
            text = text[:start]+after+text[stop:]
            end = start
        setattr(revised, field, text)
    indices = [c.index for c in edits.claims]
    if len(set(indices)) != len(indices) or any(i < 0 or i >= len(chapter.claims) for i in indices):
        return None
    for edit in sorted(edits.claims, key=lambda item:item.index, reverse=True):
        revised.claims[edit.index:edit.index+1] = edit.replacements
    return revised if revised != chapter else None


def check_chapter(editor, story, seed, day, language, target, folder, feedback=(), *, max_repairs=MAX_CHAPTER_REPAIRS):
    output_language = '简体中文。标题、摘要和正文必须直接根据原文用自然的普通话撰写。仅证据引文保留原文。' if language=='zh' else 'English. Write the title, summary and narration in English.'
    inputs = [story, day, language, target, seed.model_dump() if seed else None, list(feedback)]
    path = folder / ('chapter-' + digest(['chapter-v3', *inputs]) + '.json')
    saved = json.loads(path.read_text()) if path.exists() else {}
    if not saved:
        previous = folder / ('chapter-' + digest(['chapter-v2', *inputs]) + '.json')
        if previous.exists():
            old = json.loads(previous.read_text())
            if old.get('status') == 'approved':
                old_chapter = Chapter.model_validate(old['chapter'])
                if not material_issues(old_chapter, story, language):
                    saved = old
    if saved.get('status') == 'omitted':
        return None
    if saved.get('status') == 'approved':
        chapter = Chapter.model_validate(saved['chapter'])
        review = Review.model_validate(saved['review'])
        if not material_issues(chapter, story, language) and not review.critical_errors and min(review.accuracy,review.fidelity)>=90:
            return chapter, review
        # An earlier policy may have approved an unqualified reaction as a fact.
        # Send it back through editing and both reviews before reusing it.
        saved = {'chapter':saved['chapter'], 'issues':material_issues(chapter, story, language)
                 or ['Correct unsupported assertions and review the original reporting.'], 'next':1}
    chapter = Chapter.model_validate(saved['chapter']) if saved.get('chapter') else seed
    issues = saved.get('issues', list(feedback))
    first = saved.get('next', 0)
    for revision in range(first, max_repairs + 1):
        if feedback and chapter is not None:
            edits = editor.ask(f'{language}-chapter-patch-{story["id"]}-{revision}',
                f'Correct the listed findings in the supplied {output_language} chapter. Return the smallest '
                'necessary edits. For a private evidence issue, split a compound claim into separately supported '
                'claims with exact quotes. If a community reaction has no supporting comment, remove the reaction and its private claim. Preserve supported public prose. If a public assertion goes beyond '
                'the reporting, narrow it in each affected field or remove it. Identify each changed passage '
                'by an exact unique substring of the original field; indexed claim replacements use zero-based '
                'positions in the original list. Keep at least three source-supported claims.',
                {'day':day,'source':story,'chapter':chapter.model_dump(),'issues':issues}, ChapterEdits,3500)
            patched = apply_chapter_edits(chapter, edits)
            if patched is None:
                issues = [*issues, 'The previous patch was empty, overlapping or did not match. Copy exact original spans and claim indices.']
                save(path, {'status':'editing','next':revision+1,'chapter':chapter.model_dump(),'issues':issues})
                continue
            chapter = patched
        elif chapter is None or revision:
            chapter = editor.ask(f'{language}-chapter-edit-{story["id"]}-{revision}',
                f'Edit this one chapter directly from the original reporting. Output language: {output_language} Preserve correct public '
                f'passages and fix each listed issue in all fields. Aim for {target} spoken units. Explain what '
                'was newly disclosed, attribution and why it matters. Never infer a year from a month or reverse '
                'actor and recipient. Omit an ambiguous claim. Paraphrase naturally. Include 3-6 supported claims '
                'with exact original-language excerpts. Article facts cite the article ID. Attribute each reaction '
                'in the narration and in its private claim as "one HN commenter" or "一位 HN 评论者", citing '
                'the specific comment as <article-id>:hn:<comment-id>. Omit unsupported optional reactions. '
                'Explain unfamiliar terms, retain product names, and use established Mandarin terminology in '
                'Chinese. Include important limitations and context without padding. Keep editorial instructions, '
                'source IDs and URLs out of the public text.',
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
                'Verify reported facts against the article and attributed HN reactions against the cited sampled comments. '
                'Read the headline, summary, spoken text and claim evidence. Verify publication versus event dates, '
                'actor and recipient, direction, quantities, technical terminology and attributed opinion. '
                'Confirm what was first disclosed on the requested day, including any dated update. '
                'Report a stale reshare or unsupported date as a critical error. For scores under 90 give '
                'specific source-grounded corrections, including missing context and established names. '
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


MAX_EDITION_STORIES = 5


def factual_check(editor, story, result, day, language, folder):
    draft, _ = assemble([result], language, day)
    cache = folder / ('assembly-' + digest([day, language, draft.model_dump()])[:24])
    cache.mkdir(exist_ok=True)
    cached = (cache / f'{language}-facts-1.json').exists()
    errors = editor.fact_errors(Candidate(1, draft, result[1], []), [story], day, language, cache)
    return errors, cached


def polish(editor, story, original, day, language, target, folder, cached):
    """Try a single focused revision only after a factually safe fallback exists."""
    chapter, review = original
    if passes(review):
        return original
    weak = [name for name in SCORES if getattr(review, name) < 90]
    feedback = ['Improve ' + ', '.join(weak) + ' using only the original reporting. Preserve facts, names, '
                'attribution and length. Avoid filler.', *review.corrections]
    inputs = [story, day, language, target, chapter.model_dump(), feedback]
    checkpoint = folder / ('chapter-' + digest(['chapter-v3', *inputs]) + '.json')
    if not checkpoint.exists():
        if cached or not editor.refine or editor.remaining() < 60:
            return original
        editor.stats['refinementAttempts'] += 1
    try:
        revised = check_chapter(editor, story, chapter, day, language, target, folder,
                                feedback=feedback, max_repairs=0)
        if not revised:
            return original
        updated, scores = revised
        if (any(getattr(scores, name) < getattr(review, name) for name in SCORES)
                or not any(getattr(scores, name) > getattr(review, name) for name in weak)
                or units(updated.script, language) > max(target, units(chapter.script, language))):
            return original
        errors, was_checked = factual_check(editor, story, revised, day, language, folder)
        if errors:
            return original
        if not was_checked:
            editor.stats['refinementsAccepted'] += 1
        return revised
    except (BudgetExceeded, InvalidModelOutput, httpx.TransportError, TimeoutError):
        return original
    except httpx.HTTPStatusError as exc:
        if not retryable_status(exc.response):
            raise
        return original


def verify_story(editor, story, seed, day, language, target, folder):
    """Freeze a chapter only after both its editorial and independent factual checks."""
    result = check_chapter(editor, story, seed, day, language, target, folder)
    counts = {}
    for attempt in range(MAX_FINAL_REPAIR_ROUNDS + 1):
        if result is None:
            return None
        chapter, review = result
        # These are the exact chapter title, summary, narration and takeaway used in the release.
        # Source-independent bookends are built deterministically when the edition is assembled.
        errors, cached = factual_check(editor, story, result, day, language, folder)
        if not errors:
            return polish(editor, story, result, day, language, target, folder, cached)
        keys = {' '.join(error.casefold().split()) for error in errors}
        if attempt == MAX_FINAL_REPAIR_ROUNDS or any(counts.get(k, 0) >= MAX_REPAIRS_PER_FINDING for k in keys):
            return None
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
        result = check_chapter(editor, story, chapter, day, language, target, folder, feedback=errors)
    return None


def edit_edition(editor, stories, day, folder, *, on_pair=None):
    """Process the ranked shortlist until enough verified bilingual stories are ready."""
    seeds = {lang:read_seed(folder,lang,stories) for lang in LANGUAGES}
    retained, omitted = [], []
    deferred = []
    checked = {lang:[] for lang in LANGUAGES}
    planned = min(len(stories), MAX_EDITION_STORIES)

    def checkpoint():
        save(folder/'chapter-selection.json', {'retained':[s['id'] for s in retained],
                                               'omitted':omitted, 'deferred':deferred})

    for story in stories:
        pair = {}
        try:
            for lang in LANGUAGES:
                target = (4550 if lang=='zh' else 2550)//planned if planned >= 4 else (650 if lang=='zh' else 350)
                seed = seeds[lang].get(story['id'])
                # Pre-cap editions allocated a smaller chapter budget across the full shortlist.
                # Reuse a matching historical checkpoint without rewriting its approved text.
                if len(stories) > planned:
                    old_target = (4550 if lang=='zh' else 2550)//len(stories)
                    values = [story,day,lang,old_target,seed.model_dump() if seed else None,[]]
                    if any((folder / ('chapter-'+digest([version,*values])+'.json')).exists()
                           for version in ('chapter-v2','chapter-v3')):
                        target = old_target
                result = verify_story(editor, story, seed, day, lang, target, folder)
                if result is None:
                    break
                pair[lang] = result
        except BudgetExceeded:
            if not retained:
                raise
            break
        except InvalidModelOutput:
            omitted.append(story['id'])
            continue
        except (httpx.TransportError, httpx.HTTPStatusError, TimeoutError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and not retryable_status(exc.response):
                raise
            deferred.append(story['id'])
            checkpoint()
            print(f"Deferred {story['id']} after {type(exc).__name__}; {len(retained)} verified bilingual stories", flush=True)
            continue
        if len(pair) != len(LANGUAGES):
            omitted.append(story['id'])
            continue
        # Respect the recording ceiling without displacing a higher-ranked accepted story.
        fits = True
        for lang in LANGUAGES:
            candidate,_ = assemble(checked[lang] + [pair[lang]],lang,day)
            total = units(' '.join([candidate.intro, *(c.script for c in candidate.chapters),candidate.closing]),lang)
            if total > (5500 if lang=='zh' else 2850):
                fits = False
                break
        if not fits:
            omitted.append(story['id'])
            continue
        retained.append(story)
        for lang in LANGUAGES:
            checked[lang].append(pair[lang])
        checkpoint()
        if on_pair is not None:
            on_pair(len(retained))
        if len(retained) == MAX_EDITION_STORIES:
            break
    checkpoint()
    if not retained:
        if deferred:
            raise EditorialUnavailable('No complete bilingual story before editorial requests were deferred')
        raise NoEligibleDraft('No stories passed factual review in both languages')
    drafts, reviews = {}, {}
    for lang in LANGUAGES:
        drafts[lang], reviews[lang] = assemble(checked[lang],lang,day)
    return retained,drafts,reviews

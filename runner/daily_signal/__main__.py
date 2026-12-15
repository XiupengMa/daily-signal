import argparse
import datetime as dt
import json
import os
import httpx
import uuid
import time
from pathlib import Path
from .chapters import edit_edition
from .edge_speech import EdgeUnavailable
from .core import Budget,dates,save,LANGUAGES,digest,scheduled_due
from .sources import collect
from .editor import Editor,passes,retryable_status
from .recovery import restore_editorial,restore_media
from .media import render
from .publish import Publisher
from .core import TZ


def reconcile_retry(publisher, date, run_id, spent):
    """A lost failure PATCH must not make a same-worker retry lose its claim."""
    job = publisher.get('/api/jobs?date='+date).raise_for_status().json()
    if job.get('runId') != run_id or job.get('date') != date:
        raise RuntimeError('Retry no longer owns this date')
    if job.get('state') == 'failed':
        return
    if job.get('state') not in ('generating','rendering'):
        raise RuntimeError('Job cannot be retried')
    publisher.stage = 'interrupted'
    publisher.approved = job.get('approved', 0)
    charged = max(spent, job['apiUsd'] + job.get('pendingUsd', 0))
    publisher.status(date,run_id,'failed',charged,'Reconciled interrupted worker',retryable=True)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--include-video', action='store_true', help='Also render captioned MP4s; daily delivery defaults to MP3 and transcript')
    p.add_argument('--collect-only',action='store_true')
    p.add_argument('--scheduled',action='store_true',help='Safe automatic catch-up; never resume an existing claim')
    p.add_argument('--retry-transient', action='store_true', help='Resume once inside the same workflow after a recorded transient failure')
    p.add_argument('--news-date')
    p.add_argument('--work',type=Path,default=Path('work'))
    args=p.parse_args(); date,day=dates()
    if args.news_date:
        if not args.collect_only: raise RuntimeError('Paid backfills are disabled to preserve daily cap')
        day=args.news_date
    if args.scheduled and not scheduled_due():
        print('Outside 08:00–12:00 Pacific; scheduled generation skipped');return
    folder=args.work/date;folder.mkdir(parents=True,exist_ok=True)
    if args.collect_only:
        result=collect(day);save(folder/'sources.json',result)
        print(json.dumps({'articles':len(result['articles']),'sourceFailures':len(result['failures']),'newsDate':day}));return
    if not os.environ.get('OPENAI_API_KEY') or not os.environ.get('BRIEFING_PUBLISH_TOKEN'):
        raise RuntimeError('Required encrypted secrets are not configured')
    publisher=Publisher(); run_id=os.environ.get('GITHUB_RUN_ID') or str(uuid.uuid4())
    existing=publisher.get('/api/editions?date='+date)
    if existing.status_code==200 and existing.json().get('quality',{}).get('policy')=='source-first-v1':
        publisher.probe_media(existing.json())
        print('Published edition and both media tracks verified; no paid work');return
    if existing.status_code != 404: raise RuntimeError('Cannot verify publication state')
    if args.scheduled:
        job=publisher.get('/api/jobs?date='+date)
        job.raise_for_status()
        if job.json().get('state') == 'failed':
            raise RuntimeError('Morning delivery check: today is unpublished and the last attempt failed')
        if job.json().get('state') != 'not_started':
            print('Today already has a job; automatic catch-up will not retry paid work');return
    retry_marker = folder/'transient-recovery.json'
    resume_of = os.environ.get('RESUME_RUN_ID') or None
    if args.retry_transient:
        if not retry_marker.exists() or json.loads(retry_marker.read_text()) != {'runId':run_id,'date':date}:
            raise RuntimeError('No matching transient failure for this workflow')
        resume_of = run_id
    automatic = os.environ.get('AUTOMATIC_RECOVERY') == 'true' and not args.retry_transient
    budget = Budget(folder/'cost-ledger.json')
    external = float(os.environ.get('PRIOR_SPEND_USD','0')) if os.environ.get('PRIOR_SPEND_DATE')==date else 0
    publisher.checkpoint_only = os.environ.get('CHECKPOINT_ONLY') == 'true'
    if args.retry_transient:
        reconcile_retry(publisher,date,run_id,budget.spent)
        retry_marker.unlink()
    elif publisher.checkpoint_only:
        if not resume_of:
            raise RuntimeError('A named recovery is required')
        source = Path(os.environ.get('RECOVERY_DIR','recovery'))/date
        if not restore_editorial(source,folder,day) and not publisher.restore_checkpoint(date,resume_of,folder,day):
            raise RuntimeError('An approved checkpoint is required before claim')
    prior = publisher.claim(date, run_id, resume_of, automatic=automatic)
    try:
        carry = max(prior,external)-budget.spent
        if carry > 0:
            budget.reserve('prior-runs-and-verification',carry)
        if publisher.durable:
            # Persist the outstanding reservation before every send. The next reservation
            # supplies the actual settled total. An abandoned reservation stays charged.
            budget.before_request = lambda spent, amount: publisher.status(
                date,run_id,'generating',spent,pending=amount)
        generate(args, date, day, run_id, resume_of, publisher, budget, folder)
    except Exception as exc:
        transient = isinstance(exc,(httpx.TransportError,EdgeUnavailable,TimeoutError)) or (
            isinstance(exc,httpx.HTTPStatusError) and retryable_status(exc.response))
        message = f'{publisher.stage}: {type(exc).__name__}'
        if isinstance(exc,httpx.HTTPStatusError):
            message += f' HTTP {exc.response.status_code}'
        if transient and not args.retry_transient:
            save(retry_marker,{'runId':run_id,'date':date})
        try:
            publisher.status(date,run_id,'failed',max(prior,budget.spent),message,retryable=transient)
        except Exception as status_error:
            print('Could not record failure:',type(status_error).__name__,flush=True)
        raise


def generate(args, date, day, run_id, resume_of, publisher, budget, folder):
    publisher.stage = 'recovery'
    recovered = args.retry_transient and (folder/'sources.json').is_file()
    if resume_of and not args.retry_transient:
        source = Path(os.environ.get('RECOVERY_DIR','recovery'))/date
        recovered = restore_editorial(source,folder,day)
        if recovered:
            restore_media(source,folder)
        elif publisher.durable:
            recovered = publisher.restore_checkpoint(date,resume_of,folder,day)
        elif not (source/'cost-ledger.json').exists():
            raise RuntimeError('Recovery checkpoint for this date is missing')
    if publisher.checkpoint_only and not recovered:
        raise RuntimeError('An approved checkpoint is required')
    publisher.stage = 'discovery'
    print(('Restoring original sources for ' if recovered else 'Collecting original sources for ')+day,flush=True)
    evidence = json.loads((folder/'sources.json').read_text()) if recovered else collect(day)
    save(folder/'sources.json',evidence)
    editor = Editor(budget)
    # Leave room for both recordings. Allow a full editing window for a late recovery.
    now = dt.datetime.now(TZ)
    cutoff = now.replace(hour=8,minute=30,second=0,microsecond=0)
    seconds = (cutoff-now).total_seconds()
    editor.deadline = time.monotonic() + (max(300,seconds) if 0 < seconds < 1800 else 1200)
    if publisher.checkpoint_only:
        editor.deadline = 0
        editor.refine = False

    publisher.stage = 'selection'
    stories = editor.select(evidence,resume=recovered)
    save(folder/'selected.json',stories)
    selected_count = len(stories)
    publisher.stage = 'bilingual review'

    def record_progress(count):
        publisher.approved = count
        if publisher.durable:
            publisher.checkpoint(date,folder)
            publisher.status(date,run_id,'generating',budget.spent,f'{count} approved pairs')

    record_progress(0)
    stories,drafts,reviews = edit_edition(editor,stories,day,folder,on_pair=record_progress)
    reduced = len(stories) < selected_count
    print(f'{len(stories)} of {selected_count} stories passed bilingual editorial review',flush=True)
    media, starts = {}, {}
    media_prefix = date+'/'+digest([date,run_id])[:12]
    for lang in LANGUAGES:
        publisher.stage = lang+' narration'
        publisher.status(date,run_id,'rendering',budget.spent)
        media[lang],starts[lang] = render(
            date,lang,drafts[lang],stories,budget,folder,media_prefix,
            lambda message: publisher.status(date,run_id,'rendering',budget.spent,message),
            reduced=reduced or not args.include_video,include_video=args.include_video)
        print(lang+' media passed validation',flush=True)
    publisher.stage = 'publication'
    edition = make_edition(date,day,stories,drafts,reviews,media,starts,budget.spent,evidence['failures'])
    if publisher.durable:
        edition['quality'].update(process='bilingual-chapters-v1',stats=editor.stats)
    else:
        edition['quality']['maxDrafts'] = 3
    if reduced:
        edition['coverageNotes'] += f' {selected_count-len(stories)} additional candidates were outside the final bilingual edition.'
        edition['coverageNotesZh'] += f' 最终双语简报未收录{selected_count-len(stories)}篇候选报道。'
    save(folder/'edition.json',edition)
    publisher.publish(edition,folder)
    save(folder/'edition.json',edition)
    publisher.status(date,run_id,'published',budget.spent)
    print(json.dumps({'published':date,'apiUsd':round(budget.spent,4),'duration':{l:media[l]['duration'] for l in LANGUAGES}}))


def make_edition(date,day,stories,drafts,reviews,media,starts,cost,failures):
    en,zh=drafts['en'],drafts['zh'];items=[]
    for i,s in enumerate(stories):
        links=[{'label':s['publisher'],'url':s['url']}]
        if s.get('hnId'):links.append({'label':'Hacker News discussion','url':'https://news.ycombinator.com/item?id='+s['hnId']})
        d=s['discussion']
        items.append({'id':s['id'],'title':en.chapters[i].title,'titleZh':zh.chapters[i].title,'category':'Technology','summary':en.chapters[i].summary,'summaryZh':zh.chapters[i].summary,'sources':links,'community':{'points':d.get('points',s['points']),'comments':d.get('comments',s['comments']),'sampleSize':d['sampleSize'],'observedAt':d.get('observedAt',s['retrievedAt'])},'rankScore':s['rankScore']})
    chapter_ids=['intro']+[s['id'] for s in stories]+['closing']
    chapters=[]
    for i,cid in enumerate(chapter_ids):
        c={'id':cid,'title':'Introduction' if i==0 else 'Takeaways' if i==len(chapter_ids)-1 else en.chapters[i-1].title,'titleZh':'开场' if i==0 else '总结' if i==len(chapter_ids)-1 else zh.chapters[i-1].title,'start':{l:starts[l][cid] for l in LANGUAGES},'script':{l:([drafts[l].intro]+[c.script for c in drafts[l].chapters]+[drafts[l].closing])[i] for l in LANGUAGES}}
        if cid not in ('intro','closing'):c['storyId']=cid
        chapters.append(c)
    below_target = [lang for lang in LANGUAGES if not passes(reviews[lang])]
    note_en = note_zh = ''
    if below_target:
        labels = {'coverage':'覆盖度','terminology':'术语','fluency':'流畅度'}
        weak = {lang:[k for k in labels if getattr(reviews[lang],k)<90] for lang in below_target}
        note_en = ' Below the 90-point target after factual checks: ' + '; '.join(
            f"{lang.upper()} {', '.join(weak[lang])}" for lang in below_target) + '.'
        note_zh = ' 事实核查已通过，以下项目低于90分目标：' + '，'.join(
            ('中文' if lang=='zh' else '英文') + '、'.join(labels[k] for k in weak[lang]) for lang in below_target) + '。'
    return {'date':date,'newsDate':day,'timezone':'America/Los_Angeles','title':en.title,'titleZh':zh.title,'description':en.description,'descriptionZh':zh.description,'items':items,'takeaways':en.takeaways,'takeawaysZh':zh.takeaways,
      'coverageNotes':f'Original sources independently summarized in both languages. Ranking: 70% editorial significance, 30% log-scaled HN engagement. HN comments are a small non-representative sample. {len(failures)} source fetches were unavailable. AI-generated narration; chapter timestamps follow the rendered audio.'+note_en,
      'coverageNotesZh':f'两种语言分别依据原始报道撰写。排序：新闻重要性占 70%，经对数处理的 HN 参与度占 30%。社区反应来自少量评论抽样，不代表全体意见。{len(failures)} 个来源未能获取。语音由 AI 合成；章节时间戳按实际录音同步。'+note_zh,
      'media':media,'narration':{l:'\n\n'.join(c['script'][l] for c in chapters) for l in LANGUAGES},'chapters':chapters,
      'quality':{'policy':'source-first-v1','threshold':90,'scores':{l:{k:v for k,v in reviews[l].model_dump().items() if isinstance(v,int)} for l in LANGUAGES},'apiUsd':round(cost,6)},'updatedAt':dt.datetime.now(dt.timezone.utc).isoformat()}

if __name__=='__main__':main()

"""Public RSS + HN discovery; bounded article extraction and explicit source failures."""
import concurrent.futures
import datetime as dt
import ipaddress
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
import feedparser
import httpx
import trafilatura
from .core import window, engagement

FEEDS = {
 'Ars Technica':'https://feeds.arstechnica.com/arstechnica/index',
 'The Verge':'https://www.theverge.com/rss/index.xml',
 'TechCrunch':'https://techcrunch.com/feed/',
 'MIT Technology Review':'https://www.technologyreview.com/feed/',
 'Wired':'https://www.wired.com/feed/rss',
}
class FragmentText(HTMLParser):
    def __init__(self):super().__init__(convert_charrefs=True);self.parts=[]
    def handle_data(self,data):self.parts.append(data)

def comment_text(fragment):
    parser=FragmentText();parser.feed(fragment)
    return ' '.join(' '.join(parser.parts).split())

HEADERS={'User-Agent':'DailySignal/1.0 (personal news digest; source links retained)'}

def canonical(url):
    p=urlsplit(url)
    return urlunsplit((p.scheme,p.netloc.lower(),p.path.rstrip('/'),urlencode([(k,v) for k,v in parse_qsl(p.query) if not k.startswith('utm_')]),''))

def safe_url(url):
    p=urlsplit(url)
    if p.scheme != 'https' or not p.hostname or p.username or p.password or p.port not in (None,443):
        raise ValueError('Only public HTTPS sources accepted')
    for info in socket.getaddrinfo(p.hostname,443,type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(info[4][0]).is_global: raise ValueError('Non-public source address')
    return url

class SourceUnavailable(TimeoutError):
    """The source could not be reached within the discovery retry allowance."""


def read_source(reader, *args):
    """Retry idempotent public reads once. Leave long backoffs for a later run."""
    for attempt in range(2):
        delay = 1
        try:
            return reader(*args)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (408, 429, 500, 502, 503, 504):
                raise
            retry = exc.response.headers.get('Retry-After', '1')
            if not retry.isdigit() or int(retry) > 5:
                raise SourceUnavailable('Source requested a later retry') from exc
            delay = max(1, int(retry))
        except (socket.gaierror, httpx.TransportError, TimeoutError):
            pass
        if attempt:
            raise SourceUnavailable('Source unavailable after retry')
        time.sleep(delay)


def read_json(url):
    return httpx.get(url, timeout=10).raise_for_status().json()


def fetch(url, limit=2_000_000):
    return read_source(fetch_once, url, limit)


def fetch_once(url, limit):
    for _ in range(5):
        safe_url(url)
        with httpx.stream('GET',url,headers=HEADERS,timeout=15,follow_redirects=False) as r:
            if r.is_redirect:
                url=urljoin(url,r.headers['location']); continue
            r.raise_for_status(); data=bytearray()
            for chunk in r.iter_bytes():
                data.extend(chunk)
                if len(data)>limit: raise ValueError('Source too large')
            return bytes(data),url
    raise ValueError('Too many source redirects')

def article(candidate):
    try:
        raw,url=fetch(candidate['url'])
        import json
        extracted=trafilatura.extract(raw,output_format='json',with_metadata=True,include_comments=False,include_tables=False)
        metadata=json.loads(extracted) if extracted else {}
        text=metadata.get('text','')
        if len(text)<600: raise ValueError('Full article unavailable; title/snippet alone excluded')
        return {**candidate,'url':url,'publishedAt':candidate.get('publishedAt') or metadata.get('date'),'text':text[:18000],'retrievedAt':dt.datetime.now(dt.timezone.utc).isoformat()}
    except Exception as e:
        return {**candidate,'error':type(e).__name__,'text':''}

def collect(day):
    start,end=window(day); candidates={}; failures=[]
    def add(c):
        key=canonical(c['url'])
        if key in candidates:
            old=candidates[key]
            if c.get('publishedAt') and not old.get('publishedAt'):
                old.update(publisher=c['publisher'], publishedAt=c['publishedAt'])
            for k in ('hnId','points','comments','hnPostedAt'):
                if c.get(k): old[k]=c[k]
        else: candidates[key]=c
    # HN submission date is discovery only. Editorial gate independently verifies event date.
    for page in range(4):
        url=f'https://hn.algolia.com/api/v1/search?tags=story&numericFilters=created_at_i>={int(start.timestamp())},created_at_i<{int(end.timestamp())}&hitsPerPage=100&page={page}'
        try:
            data=read_source(read_json, url)
            for h in data['hits']:
                if not isinstance(h, dict) or not str(h.get('url')).startswith('https://'):
                    continue
                if not str(h.get('objectID')).isdigit():
                    continue
                try:
                    add({'title':h.get('title') or '', 'url':h['url'], 'publisher':'HN-linked source',
                         'publishedAt':None, 'hnPostedAt':h.get('created_at'), 'hnId':str(h['objectID']),
                         'points':int(h.get('points') or 0), 'comments':int(h.get('num_comments') or 0)})
                except (ValueError, TypeError):
                    continue
            if page+1>=data['nbPages']: break
        except Exception as e:
            failures.append({'source':'HN','page':page,'error':type(e).__name__})
    for name,url in FEEDS.items():
        try:
            raw,_=fetch(url); feed=feedparser.parse(raw)
            if not feed.entries: raise ValueError('Empty feed')
            for e in feed.entries:
                stamp=e.get('published_parsed') or e.get('updated_parsed')
                if not stamp: continue
                published=dt.datetime(*stamp[:6],tzinfo=dt.timezone.utc)
                if start<=published<end and e.get('link','').startswith('https://'):
                    add({'title':e.get('title',''),'url':e.link,'publisher':name,'publishedAt':published.isoformat(),'hnId':None,'points':0,'comments':0})
        except Exception as e: failures.append({'source':name,'error':type(e).__name__})
    # Diversity before ranking: 30 HN + up to 4 from each publisher.
    selected=sorted([c for c in candidates.values() if c.get('hnId')],key=lambda c:engagement(c['points'],c['comments']),reverse=True)[:30]
    for name in FEEDS:
        selected.extend([c for c in candidates.values() if c['publisher']==name][:4])
    selected=list({canonical(c['url']):c for c in selected}.values())
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool: articles=list(pool.map(article,selected))
    usable=[{**c,'id':f's{i+1}'} for i,c in enumerate(articles) if c['text']]
    failures.extend({'source':c['url'],'error':c['error']} for c in articles if not c['text'])
    if not usable:
        if any(item['error'] == 'SourceUnavailable' for item in failures):
            raise SourceUnavailable('Discovery interrupted before any original article was available')
        raise RuntimeError('No usable original articles for this edition')
    return {'newsDate':day,'articles':usable,'failures':failures,'collectedAt':dt.datetime.now(dt.timezone.utc).isoformat()}

def read_comment(cid):
    if not str(cid).isdigit():
        return None
    try:
        comment = read_source(read_json, f'https://hacker-news.firebaseio.com/v0/item/{cid}.json')
        if (isinstance(comment, dict) and not comment.get('deleted') and not comment.get('dead')
                and isinstance(comment.get('text'), str)):
            text = comment_text(comment['text'])[:1800]
            if text:
                return {'id':cid, 'text':text}
    except (httpx.HTTPError, TimeoutError, ValueError):
        pass
    return None


def discussion(story):
    if not story.get('hnId'): return {'sample':[], 'sampleSize':0,'note':'No matched HN thread'}
    try:
        root = read_source(read_json, 'https://hacker-news.firebaseio.com/v0/item/'+story['hnId']+'.json')
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            sample = [item for item in pool.map(read_comment, (root.get('kids') or [])[:8]) if item]
        return {'sample':sample, 'sampleSize':len(sample), 'points':int(root.get('score',0)),
                'comments':int(root.get('descendants',0)), 'observedAt':dt.datetime.now(dt.timezone.utc).isoformat(),
                'note':'Small top-level sample, not a representative community poll'}
    except Exception as e:
        return {'sample':[], 'sampleSize':0, 'note':'Discussion unavailable: '+type(e).__name__}

"""Authenticated data-only publication. No redirects with credentials; no secrets in logs."""
import time
import hashlib
import json
import math
import re
import os
import httpx
from urllib.parse import urlsplit
from .sources import safe_url
from .core import LANGUAGES, save
from .media import chunks

def publication_origin(value):
    """Require an explicit public HTTPS origin before attaching credentials."""
    if not value or value != value.strip():
        raise ValueError('Set BRIEFING_SITE_URL to your HTTPS origin')
    parsed = urlsplit(value)
    if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('BRIEFING_SITE_URL must be an origin, without a path or query')
    safe_url(value)  # Reject private addresses, userinfo and nonstandard ports.
    return value.rstrip('/')

def validate_delivery(edition, folder, uploaded):
    chapters = edition.get('chapters') or []
    stories = [item['id'] for item in edition['items']]
    ids = [chapter['id'] for chapter in chapters]
    if (not stories or len(set(ids)) != len(ids) or ids != ['intro', *stories, 'closing']
            or [chapter.get('storyId') for chapter in chapters] != [None, *stories, None]):
        raise RuntimeError('Chapter order differs from the selected stories')
    hashes = {}
    for lang in LANGUAGES:
        track = edition['media'].get(lang, {})
        if not track.get('audio') or not track['audio'].endswith('/'+lang+'.mp3'):
            raise RuntimeError(f'{lang} MP3 is required')
        duration = track['duration']
        starts = {chapter['id']:chapter['start'][lang] for chapter in chapters}
        times = list(starts.values())
        if (not math.isfinite(duration) or times[0] != 0
                or not all(a < b for a, b in zip(times, times[1:] + [duration]))):
            raise RuntimeError(f'{lang} chapter timings are outside the recording')
        scripts = [chapter['script'][lang] for chapter in chapters]
        if not all(text.strip() for text in scripts) or '\n\n'.join(scripts) != edition['narration'][lang]:
            raise RuntimeError(f'{lang} full transcript differs from chapter scripts')
        if lang in uploaded:
            saved = json.loads((folder/lang/'timings.json').read_text())
            expected = [(i, text) for i, script in enumerate(scripts, 1)
                        for text in chunks(script, 160 if lang == 'zh' else 260)]
            cues = saved['cues']
            actual = [(cue['chapter'],cue['text']) for cue in cues]
            first_cues = [cue['start'] for i,cue in enumerate(cues)
                          if i == 0 or cues[i-1]['chapter'] != cue['chapter']]
            if (actual != expected or first_cues != times or starts != saved['starts']
                    or not math.isclose(saved['duration'], duration, abs_tol=.6)):
                raise RuntimeError(f'{lang} transcript or chapter timings differ from the rendered recording')
            hashes[lang] = saved['fileHashes']['mp3']
    return hashes


CHECKPOINT = re.compile(r'(?:sources|selected|selection-audit|chapter-selection|chapter-[a-f0-9]{64}|assembly-[a-f0-9]{24}/(?:en|zh)-facts-1)\.json')
TRANSIENT = {408, 429, 500, 502, 503, 504}


def retry_io(operation):
    """Retry idempotent I/O. Keep provider HTTP status available to the caller."""
    for delay in (2, 6, None):
        try:
            return operation()
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if delay is None:
                raise
            if isinstance(exc, httpx.HTTPStatusError):
                if exc.response.status_code not in TRANSIENT:
                    raise
                wait = exc.response.headers.get('Retry-After', '')
                if wait.isdecimal():
                    if int(wait) > 90:
                        raise
                    delay = max(delay, int(wait))
            time.sleep(delay)


class Publisher:
    durable = False
    checkpoint_only = False
    run_id = None
    approved = 0
    stage = 'starting'

    def __init__(self):
        self.client=httpx.Client(base_url=publication_origin(os.environ.get('BRIEFING_SITE_URL','')),headers={'Authorization':'Bearer '+os.environ['BRIEFING_PUBLISH_TOKEN']},timeout=180,follow_redirects=False,trust_env=False)
    def get(self, path):
        def read():
            response = self.client.get(path)
            if response.status_code in TRANSIENT:
                response.raise_for_status()
            return response
        return retry_io(read)

    def claim(self, date, run_id, resume_of=None, *, automatic=False):
        data = {'date':date, 'runId':run_id, 'durable':True, 'automatic':automatic}
        if self.checkpoint_only:
            data['checkpointOnly'] = True
        if resume_of:
            data['resumeOf'] = resume_of
        self.run_id = run_id
        try:
            r = self.client.post('/api/jobs', json=data)
            if r.status_code == 409:
                raise RuntimeError('Date already claimed or recovery denied')
            r.raise_for_status()
        except (httpx.TransportError, httpx.HTTPStatusError):
            # Only continue if our exact claim was committed despite a lost response.
            status = self.get('/api/jobs?date='+date).raise_for_status().json()
            if (status.get('runId') != run_id or status.get('state') != 'generating'
                    or status.get('resumeOf') != resume_of or not status.get('durable')):
                raise
            self.durable = True
            self.checkpoint_only = self.checkpoint_only or bool(status.get('checkpointOnly'))
            return status['apiUsd'] + status.get('pendingUsd', 0)
        self.checkpoint_only = self.checkpoint_only or bool(r.json().get('checkpointOnly'))
        self.durable = r.json().get('checkpointVersion') == 1
        return r.json().get('priorApiUsd', 0)

    def status(self, date, run_id, state, cost=0, message='', *, pending=0, retryable=False):
        data = {'date':date, 'runId':run_id, 'state':state, 'apiUsd':cost,
                'pendingUsd':pending, 'message':message[:240], 'stage':self.stage,
                'approved':self.approved, 'retryable':retryable}
        retry_io(lambda: self.client.patch('/api/jobs', json=data).raise_for_status())

    def checkpoint(self, date, folder):
        if not self.durable:
            return
        files = {}
        for pattern in ('sources.json', 'selected.json', 'selection-audit.json',
                        'chapter-*.json', 'assembly-*/*-facts-1.json'):
            for path in folder.glob(pattern):
                name = path.relative_to(folder).as_posix()
                if path.is_file() and not path.is_symlink() and CHECKPOINT.fullmatch(name):
                    files[name] = json.loads(path.read_text())
        data = {'date':date, 'runId':self.run_id, 'files':files}
        retry_io(lambda: self.client.put('/api/checkpoints', json=data).raise_for_status())

    def restore_checkpoint(self, date, prior_run, folder, news_day):
        response = self.get('/api/checkpoints?date='+date)
        if response.status_code == 404:
            return False
        record = response.raise_for_status().json()
        files = record['files']
        if (record['date'] != date or record['runId'] != prior_run
                or files['sources.json']['newsDate'] != news_day
                or not all(CHECKPOINT.fullmatch(name) for name in files)):
            raise RuntimeError('Invalid remote checkpoint')
        for name, value in files.items():
            save(folder/name, value)
        return True

    def publish(self,edition,folder,languages=None):
        uploaded = set(LANGUAGES if languages is None else languages)
        hashes = validate_delivery(edition, folder, uploaded)
        headers = {'X-Briefing-Run-Id':self.run_id} if self.run_id else {}
        expected = {}
        for lang in LANGUAGES:
            if lang not in uploaded:
                continue
            track = edition['media'][lang]
            for kind,ext,ctype in [('audio','mp3','audio/mpeg'),('video','mp4','video/mp4'),('poster','jpg','image/jpeg')]:
                if not track.get(kind):
                    continue
                data = (folder/f'{lang}.{ext}').read_bytes()
                checksum = hashlib.sha256(data).hexdigest()
                if kind == 'audio' and checksum != hashes[lang]:
                    raise RuntimeError(f'{lang} MP3 differs from the rendered recording')
                if kind == 'audio' and self.durable:
                    track.update(bytes=len(data), sha256=checksum)
                upload_headers = {**headers, 'Content-Type':ctype, 'X-Briefing-SHA256':checksum}
                r = retry_io(lambda: self.client.put('/api/upload', params={'key':track[kind]},
                                                    content=data, headers=upload_headers).raise_for_status())
                if r.json().get('size')!=len(data): raise RuntimeError('Media upload byte count mismatch')
                expected[track[kind]] = (len(data), checksum)
        self.probe_media(edition, expected)
        def commit():
            try:
                self.client.post('/api/update', json=edition, headers=headers).raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError):
                current = self.get('/api/editions?date='+edition['date'])
                if current.status_code == 200:
                    if current.json() != edition:
                        raise RuntimeError('Another edition was already committed')
                    return
                raise
        retry_io(commit)
        saved=self.get('/api/editions?date='+edition['date']);saved.raise_for_status()
        if saved.json()!=edition: raise RuntimeError('Published metadata differs from source')

    def _read_range(self, key, start, end, label, checksum):
        request = self.client.build_request('GET','/api/media/'+key,headers={'Range':f'bytes={start}-{end}'})
        request.headers.pop('Authorization',None)
        response = self.client.send(request, stream=True, auth=None)
        try:
            if response.status_code in TRANSIENT:
                response.raise_for_status()
            match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range',''))
            if response.status_code != 206 or not match:
                raise RuntimeError(f'{label} byte-range playback failed')
            left,right,total = map(int, match.groups())
            if total <= start or left != start or right != min(end,total-1):
                raise RuntimeError(f'{label} returned the wrong byte range')
            count = 0
            for block in response.iter_bytes():
                count += len(block)
                if count > right-left+1:
                    raise RuntimeError(f'{label} playback probe exceeded its range')
                checksum.update(block)
            if count != right-left+1:
                raise RuntimeError(f'{label} playback probe was truncated')
            return total
        finally:
            response.close()

    def probe_media(self,edition,expected=None):
        """Confirm anonymous range playback. Hash complete files once when first uploaded."""
        for lang in LANGUAGES:
            track = edition['media'][lang]
            for kind in ('audio', 'video'):
                if kind == 'video' and not track.get('video'):
                    continue
                key = track[kind]
                label = f'{lang} {kind}'
                integrity = (expected or {}).get(key)
                if not integrity and kind == 'audio' and track.get('sha256'):
                    integrity = (track['bytes'], track['sha256'])

                def probe():
                    checksum = hashlib.sha256()
                    size = self._read_range(key,0,1023,label,checksum)
                    if size < 1024:
                        raise RuntimeError(f'{label} returned too few bytes for playback')
                    if not integrity:
                        return
                    original_size, original_hash = integrity
                    if size != original_size:
                        raise RuntimeError(f'{label} size differs from uploaded media')
                    if size > 1024 and self._read_range(key,1024,size-1,label,checksum) != size:
                        raise RuntimeError(f'{label} size changed during playback')
                    if checksum.hexdigest() != original_hash:
                        raise RuntimeError(f'{label} content differs from uploaded media')
                retry_io(probe)

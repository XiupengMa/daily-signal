"""Check the public bilingual issue without credentials, runner dependencies or writes."""
import argparse
from datetime import date, datetime, timedelta
import hashlib
from http.client import HTTPException
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo


LANGUAGES = ('en', 'zh')
MAX_MP3_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 1024 * 1024
EXIT_CODES = {'verified': 0, 'missing': 2, 'unhealthy': 3, 'unavailable': 4}


class DeliveryError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(condition, message):
    if not condition:
        raise DeliveryError('unhealthy', message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        # Reserve exit 2 exclusively for a confirmed missing edition.
        print(json.dumps({'status': 'unavailable', 'error': 'Expected --site URL and optional --date YYYY-MM-DD'}))
        self.exit(EXIT_CODES['unavailable'])


def public_origin(value):
    try:
        parsed = urlsplit(value)
        if (not value or value != value.strip() or parsed.scheme != 'https' or not parsed.hostname
                or parsed.username is not None or parsed.password is not None or parsed.port not in (443, None)
                or '?' in value or '#' in value or parsed.path not in ('', '/')):
            raise ValueError
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
            raise ValueError
    except (ValueError, OSError) as exc:
        raise DeliveryError('unavailable', 'A reachable public HTTPS origin is required') from exc
    return value.rstrip('/')


def fetch(url, limit, *, byte_range=None, edition=False):
    headers = {'Cache-Control': 'no-cache', 'Accept-Encoding': 'identity',
               'User-Agent': 'DailySignal-DeliveryAudit/1.0'}
    if byte_range:
        headers['Range'] = 'bytes=%d-%d' % byte_range
    request = Request(url, headers=headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    for attempt in range(3):
        try:
            with opener.open(request, timeout=25) as response:
                data = response.read(limit + 1)
                require(len(data) <= limit, 'Response exceeds the expected size')
                # Some R2 adapters supply a full-object range even without a Range header.
                if not byte_range and response.status == 206 and response.headers.get_content_type() == 'audio/mpeg':
                    require(response.headers.get('Content-Range') == f'bytes 0-{len(data)-1}/{len(data)}',
                            'Incomplete recording returned for full playback')
                else:
                    require(response.status == (206 if byte_range else 200), 'Incorrect HTTP playback status')
                return data, response.headers
        except HTTPError as error:
            with error:
                if edition and error.code == 404:
                    # Only the application's exact missing-edition response permits recovery.
                    try:
                        if (error.headers.get_content_type() == 'application/json'
                                and json.loads(error.read(4096)) == {'error': 'Edition not found'}):
                            raise DeliveryError('missing', 'Edition has not been published')
                    except (ValueError, HTTPException, OSError):
                        pass
                    raise DeliveryError('unavailable', 'Unrecognized edition endpoint 404')
                if error.code in (404, 416):
                    raise DeliveryError('unhealthy', f'Archive or audio returned HTTP {error.code}')
                detail = f'Site returned HTTP {error.code}'
                if error.code not in (408, 429, 500, 502, 503, 504):
                    raise DeliveryError('unavailable', detail)
        except (URLError, OSError, HTTPException) as error:
            detail = f'Site request failed ({type(error).__name__})'
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise DeliveryError('unavailable', detail)


def read_json(url, *, edition=False):
    data, headers = fetch(url, MAX_JSON_BYTES, edition=edition)
    if headers.get_content_type() != 'application/json':
        raise DeliveryError('unavailable', 'Expected a public JSON endpoint')
    result = json.loads(data)
    require(isinstance(result, dict), 'Invalid public JSON response')
    return result


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_edition(edition, day):
    require(edition['date'] == day.isoformat() and edition['newsDate'] == (day - timedelta(days=1)).isoformat(),
            'Edition or coverage date mismatch')
    quality = edition['quality']
    require(quality['policy'] == 'source-first-v1' and quality['threshold'] == 90, 'Unknown review policy')
    stories = [item['id'] for item in edition['items']]
    chapters = edition['chapters']
    ids = [chapter['id'] for chapter in chapters]
    require(stories and all(isinstance(key, str) and key.strip() for key in stories)
            and ids == ['intro', *stories, 'closing'] and len(set(ids)) == len(ids)
            and [chapter.get('storyId') for chapter in chapters] == [None, *stories, None],
            'Chapter order or story IDs do not match')
    for lang in LANGUAGES:
        scores = quality['scores'][lang]
        for name in ('accuracy', 'fidelity', 'coverage', 'terminology', 'fluency'):
            minimum = 90 if name in ('accuracy', 'fidelity') else 0
            require(finite(scores[name]) and minimum <= scores[name] <= 100, f'{lang} invalid {name} score')
        scripts = [chapter['script'][lang] for chapter in chapters]
        require(all(isinstance(script, str) and script.strip() for script in scripts)
                and '\n\n'.join(scripts) == edition['narration'][lang], f'{lang} chapter transcript mismatch')
        track = edition['media'][lang]
        if quality.get('process') == 'bilingual-chapters-v1':
            require('bytes' in track and 'sha256' in track, f'{lang} missing recording integrity data')
        require(re.fullmatch(rf'{day}/(?:[0-9a-f]{{12}}/)?{lang}\.mp3', track['audio']),
                f'{lang} incorrect media key')
        times = [chapter['start'][lang] for chapter in chapters] + [track['duration']]
        require(all(finite(t) for t in times) and times[0] == 0 and times[-1] <= 1500
                and all(a < b for a, b in zip(times, times[1:])), f'{lang} invalid chapter timeline')
    require(edition['narration']['en'] != edition['narration']['zh'], 'Both transcripts are identical')
    return len(stories)


def decode_duration(data, lang):
    # Decode every frame. A parseable MP3 header alone cannot prove the tail exists.
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'pipe',
             '-f', 'mp3', '-i', 'pipe:0', '-map', '0:a:0', '-progress', 'pipe:1', '-f', 'null', '-'],
            input=data, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeliveryError('unavailable', 'FFmpeg unavailable or timed out') from exc
    times = re.findall(rb'^out_time_us=(\d+)', result.stdout, flags=re.MULTILINE)
    require(result.returncode == 0 and times and b'progress=end' in result.stdout, f'{lang} MP3 decode failed')
    return int(times[-1]) / 1_000_000


def verify_track(site, track, lang):
    url = site + '/api/media/' + track['audio']
    data, headers = fetch(url, MAX_MP3_BYTES)
    size = len(data)
    require(headers.get_content_type() == 'audio/mpeg' and size >= 2048, f'{lang} missing or invalid MP3')
    checksum = hashlib.sha256(data).hexdigest()
    if 'bytes' in track or 'sha256' in track:
        require(track.get('bytes') == size and track.get('sha256') == checksum, f'{lang} recording integrity mismatch')
    for start in (0, size // 2):
        end = start + 1023
        part, headers = fetch(url, 1024, byte_range=(start, end))
        require(headers.get('Content-Range') == f'bytes {start}-{end}/{size}'
                and part == data[start:end + 1], f'{lang} playback range mismatch')
    duration = decode_duration(data, lang)
    require(duration > 0 and abs(duration - track['duration']) <= .6, f'{lang} decoded duration mismatch')
    return {'bytes': size, 'sha256': checksum, 'duration': round(duration, 3),
            'integrity': 'published' if 'sha256' in track else 'legacy'}


def verify(site, day):
    edition = read_json(f'{site}/api/editions?date={day}', edition=True)
    count = validate_edition(edition, day)
    archive = read_json(site + '/api/editions')
    require(isinstance(archive['dates'], list) and day.isoformat() in archive['dates'], 'Edition missing from archive')
    media = {lang: verify_track(site, edition['media'][lang], lang) for lang in LANGUAGES}
    return {'status': 'verified', 'stories': count, 'media': media}


def main(argv=None):
    parser = Arguments(description=__doc__)
    parser.add_argument('--site', default=os.environ.get('BRIEFING_SITE_URL', ''))
    parser.add_argument('--date', default=datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat())
    args = parser.parse_args(argv)
    try:
        try:
            day = date.fromisoformat(args.date)
            if day.isoformat() != args.date:
                raise ValueError
        except ValueError as exc:
            raise DeliveryError('unavailable', 'Expected --date YYYY-MM-DD') from exc
        report = verify(public_origin(args.site), day)
    except DeliveryError as error:
        report = {'status': error.status, 'error': str(error)}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        report = {'status': 'unhealthy', 'error': 'Malformed public edition metadata'}
    print(json.dumps({'date': args.date, **report}, allow_nan=False))
    return EXIT_CODES[report['status']]


if __name__ == '__main__':
    sys.exit(main())

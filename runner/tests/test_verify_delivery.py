from contextlib import redirect_stdout
from email.message import Message
import hashlib
from io import BytesIO, StringIO
import json
import shutil
import subprocess
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from scripts import verify_delivery as verifier


DAY = '2026-12-15'
SITE = 'https://example.org'


def response(data, content_type='application/json', content_range=None):
    stream = BytesIO(data)
    stream.headers = Message()
    stream.headers['Content-Type'] = content_type
    stream.status = 200
    if content_range:
        stream.status = 206
        stream.headers['Content-Range'] = content_range
    return stream


def error(code, body=b'{}'):
    data = response(body)
    return HTTPError(SITE, code, 'error', data.headers, data)


class DeliveryChecks(unittest.TestCase):
    def setUp(self):
        self.data = {lang:lang.encode() * 2500 for lang in verifier.LANGUAGES}
        self.dates = [DAY]
        chapters = [
            {'id': key, 'start': {'en': i, 'zh': i}, 'script': {'en': 'English '+key, 'zh': '中文'+key}}
            for i, key in enumerate(('intro', 'first', 'closing'))
        ]
        chapters[1]['storyId'] = 'first'
        self.edition = {
            'date': DAY, 'newsDate': '2026-12-14', 'items': [{'id':'first'}], 'chapters': chapters,
            'quality': {'policy': 'source-first-v1', 'threshold': 90, 'process': 'bilingual-chapters-v1',
                        'scores': {lang: {'accuracy': 95, 'fidelity': 90, 'coverage': 88, 'fluency': 96,
                                          'terminology': 91} for lang in self.data}},
            'narration': {lang: '\n\n'.join(c['script'][lang] for c in chapters) for lang in self.data},
            'media': {lang: {'audio': f'{DAY}/{lang}.mp3', 'duration': 3, 'bytes': len(data),
                             'sha256': hashlib.sha256(data).hexdigest()} for lang, data in self.data.items()},
        }
        self.enterContext(patch('scripts.verify_delivery.socket.getaddrinfo',
                                return_value=[(0, 0, 0, '', ('93.184.216.34', 443))]))
        self.enterContext(patch('scripts.verify_delivery.time.sleep'))
        self.opener = self.enterContext(patch('scripts.verify_delivery.build_opener')).return_value
        self.opener.open.side_effect = self.serve
        self.decode = self.enterContext(patch('scripts.verify_delivery.decode_duration',return_value=3.02))

    def serve(self, request, timeout):
        self.assertFalse(request.has_header('Authorization'))
        self.assertEqual(request.get_method(), 'GET')
        self.assertTrue(request.get_header('User-agent').startswith('DailySignal-'))
        if request.full_url == SITE + '/api/editions?date=' + DAY:
            return response(json.dumps(self.edition).encode())
        if request.full_url == SITE + '/api/editions':
            return response(json.dumps({'dates': self.dates}).encode())
        lang = request.full_url[-6:-4]
        self.assertEqual(request.full_url, f'{SITE}/api/media/{DAY}/{lang}.mp3')
        data = self.data[lang]
        if request.has_header('Range'):
            start, end = map(int, request.get_header('Range')[6:].split('-'))
            return response(data[start:end+1], 'audio/mpeg', f'bytes {start}-{end}/{len(data)}')
        return response(data, 'audio/mpeg')

    def check(self, status):
        with redirect_stdout(StringIO()) as output:
            code = verifier.main(['--site', SITE, '--date', DAY])
        report = json.loads(output.getvalue())
        self.assertEqual(report['status'], status, report)
        self.assertEqual(code, verifier.EXIT_CODES[status])
        return report

    def test_direct_archive_and_anonymous_playback(self):
        report = self.check('verified')
        self.assertEqual(report['stories'], 1)
        self.assertEqual(self.decode.call_count, 2)
        self.assertEqual(report['media']['en']['sha256'], self.edition['media']['en']['sha256'])
        ranges = [call.args[0].get_header('Range') for call in self.opener.open.call_args_list]
        self.assertEqual(ranges.count('bytes=0-1023'), 2)
        self.assertEqual(ranges.count('bytes=2500-3523'), 2)

    def test_only_exact_full_range_is_accepted_for_a_whole_recording(self):
        self.opener.open.side_effect = [response(b'abc', 'audio/mpeg', 'bytes 0-2/3'),
                                        response(b'abc', 'audio/mpeg', 'bytes 0-2/10')]
        self.assertEqual(verifier.fetch(SITE, 10)[0], b'abc')
        with self.assertRaisesRegex(verifier.DeliveryError, 'Incomplete recording'):
            verifier.fetch(SITE, 10)

    def test_only_explicit_edition_404_is_missing(self):
        self.opener.open.side_effect = error(404, b'{"error":"Edition not found"}')
        self.check('missing')
        for causes in ([error(404)], [error(403)], [error(503) for _ in range(3)], URLError('timeout')):
            self.opener.open.side_effect = causes
            self.check('unavailable')

    def test_invalid_config_does_not_look_like_a_missing_edition(self):
        with redirect_stdout(StringIO()) as output, self.assertRaises(SystemExit) as exit_code:
            verifier.main(['--unknown'])
        self.assertEqual(exit_code.exception.code, 4)
        self.assertEqual(json.loads(output.getvalue())['status'], 'unavailable')
        for origin in ('http://example.org', 'https://example.org/?token=foo', 'https://user:secret@example.org'):
            with self.assertRaises(verifier.DeliveryError):
                verifier.public_origin(origin)
        self.opener.open.assert_not_called()

    def test_unhealthy_edition_fields_and_archive(self):
        mutations = [
            (self.edition, 'date', '2026-12-14'), (self.edition, 'newsDate', DAY),
            (self.edition['quality'], 'policy', 'unchecked'),
            (self.edition['quality']['scores']['zh'], 'accuracy', 89),
            (self.edition['quality']['scores']['en'], 'fidelity', 89),
            (self.edition['chapters'][1], 'storyId', 'different'),
            (self.edition['chapters'][1]['start'], 'zh', 2),
            (self.edition['chapters'][1]['start'], 'en', float('nan')),
            (self.edition['narration'], 'en', 'truncated'),
            (self.edition['media']['zh'], 'audio', DAY+'/en.mp3'),
            (self.edition['media']['en'], 'sha256', '0'*64),
            (self.edition['media']['zh'], 'bytes', 1),
        ]
        for obj, key, value in mutations:
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                self.check('unhealthy')
        self.dates.clear()
        self.check('unhealthy')

    def test_truncated_ranges_and_missing_audio_are_unhealthy(self):
        def broken(request, timeout):
            if request.has_header('Range') and request.full_url.endswith('zh.mp3'):
                if case == 'missing':
                    raise error(404)
                return response(b'z'*1023, 'audio/mpeg', 'bytes 0-1023/5000')
            return self.serve(request, timeout)
        self.opener.open.side_effect = broken
        for case in ('missing', 'truncated'):
            self.check('unhealthy')

    def test_legacy_tracks_still_require_decode_and_duration(self):
        for track in self.edition['media'].values():
            del track['bytes'], track['sha256']
        self.check('unhealthy')
        del self.edition['quality']['process']
        self.assertEqual(self.check('verified')['media']['zh']['integrity'], 'legacy')
        self.decode.return_value = 1
        self.check('unhealthy')


@unittest.skipUnless(shutil.which('ffmpeg'), 'Requires FFmpeg')
class DecoderTests(unittest.TestCase):
    def test_full_mp3_decode_rejects_invalid_bytes(self):
        mp3 = subprocess.check_output([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
            '-c:a', 'libmp3lame', '-f', 'mp3', 'pipe:1'])
        self.assertAlmostEqual(verifier.decode_duration(mp3, 'en'), 2, delta=.1)
        with self.assertRaisesRegex(verifier.DeliveryError, 'decode failed'):
            verifier.decode_duration(b'bad audio' * 500, 'zh')

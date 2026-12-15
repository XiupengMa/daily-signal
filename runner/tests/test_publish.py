import socket
import unittest
from unittest.mock import patch
from daily_signal.publish import publication_origin, Publisher

PUBLIC=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('93.184.216.34',443))]
class PublisherTests(unittest.TestCase):
    @patch('daily_signal.sources.socket.getaddrinfo',return_value=PUBLIC)
    def test_explicit_origin_only(self,resolve):
        self.assertEqual(publication_origin('https://example.com/'),'https://example.com')
        for value in ['', ' https://example.com','http://example.com','https://a:b@example.com',
                      'https://example.com/path','https://example.com/?token=hidden',
                      'https://example.com/#fragment','https://example.com:8080']:
            with self.subTest(value=value),self.assertRaises(ValueError):publication_origin(value)
    @patch('daily_signal.sources.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))])
    def test_private_destination_rejected(self,resolve):
        with self.assertRaises(ValueError):publication_origin('https://internal.example.com')
    @patch('daily_signal.sources.socket.getaddrinfo',return_value=PUBLIC)
    @patch.dict('os.environ',{'BRIEFING_SITE_URL':'https://example.com','BRIEFING_PUBLISH_TOKEN':'test-only'})
    def test_no_redirects_or_environment_proxy(self,resolve):
        with patch('daily_signal.publish.httpx.Client') as client:
            Publisher()
            self.assertFalse(client.call_args.kwargs['follow_redirects'])
            self.assertFalse(client.call_args.kwargs['trust_env'])

    def test_readback_checks_both_audio_and_optional_video(self):
        for include_video in (False,True):
            with self.subTest(include_video=include_video):
                case = DeliveryCase(self,include_video)
                case.publisher.publish(case.edition,case.folder)
                expected = {key for track in case.edition['media'].values()
                            for k,key in track.items() if k in ('audio','video')}
                self.assertEqual(set(case.reads),expected)
                self.assertTrue(all(requests == [(0,1023),(1024,2499)] for requests in case.reads.values()))
                self.assertEqual(case.commits,1)

    def test_bad_transcript_timing_or_audio_cannot_commit(self):
        from copy import deepcopy
        case = DeliveryCase(self)
        mutations = [
            lambda e:e['media']['zh'].pop('audio'),
            lambda e:e['narration'].update(zh='unrelated transcript'),
            lambda e:e['chapters'][1]['start'].update(en=22),
            lambda e:e['chapters'][1].update(storyId='unselected'),
            lambda e:e['chapters'][2]['start'].update(en=99),
        ]
        for mutate in mutations:
            e = deepcopy(case.edition)
            mutate(e)
            with self.assertRaises(RuntimeError):
                case.publisher.publish(e,case.folder)
        # Internally consistent public text must also match what the renderer spoke.
        e = deepcopy(case.edition)
        e['chapters'][0]['script']['zh'] = 'changed'
        e['narration']['zh'] = '\n\n'.join(c['script']['zh'] for c in e['chapters'])
        with self.assertRaisesRegex(RuntimeError,'rendered recording'):
            case.publisher.publish(e,case.folder)
        (case.folder/'en.mp3').write_bytes(b'corrupt')
        with self.assertRaisesRegex(RuntimeError,'MP3 differs'):
            case.publisher.publish(case.edition,case.folder)
        self.assertEqual(case.commits,0)

    def test_truncated_and_substituted_audio_block_metadata(self):
        for error in ('short','altered'):
            with self.subTest(error=error):
                case = DeliveryCase(self)
                case.error = error
                with self.assertRaisesRegex(RuntimeError,'zh audio'):
                    case.publisher.publish(case.edition,case.folder)
                self.assertEqual(case.commits,0)

    def test_existing_legacy_playback_skips_new_transcript_and_local_checks(self):
        case = DeliveryCase(self,True)
        for track in case.edition['media'].values():
            for kind in ('audio','video'):
                case.remote[track[kind]] = b'x'*2500
        case.publisher.probe_media({'media':case.edition['media']})
        self.assertTrue(all(requests == [(0,1023)] for requests in case.reads.values()))
        self.assertEqual(len(case.reads),4)


class DeliveryCase:
    def __init__(self, test, include_video=False):
        import hashlib
        import httpx
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        self.folder = Path(test.enterContext(TemporaryDirectory()))
        self.remote = {}
        self.reads = {}
        self.commits = 0
        self.error = None
        media = {}
        chapters = []
        for i,key in enumerate(('intro','sample','closing')):
            chapter = {'id':key,'start':{'en':10*i,'zh':10*i},'script':{'en':'English '+key,'zh':'中文'+key}}
            if key == 'sample':
                chapter['storyId'] = key
            chapters.append(chapter)
        for lang in ('en','zh'):
            data = lang.encode()*1250
            (self.folder/f'{lang}.mp3').write_bytes(data)
            media[lang] = {'audio':f'2026-12-02/{lang}.mp3','duration':30}
            if include_video:
                for kind,ext in [('video','mp4'),('poster','jpg')]:
                    media[lang][kind] = f'2026-12-02/{lang}.{ext}'
                    (self.folder/f'{lang}.{ext}').write_bytes(data)
            (self.folder/lang).mkdir()
            timings = {'starts':{c['id']:c['start'][lang] for c in chapters}, 'duration':30,
                       'cues':[{'chapter':i,'text':c['script'][lang],'start':c['start'][lang]} for i,c in enumerate(chapters,1)],
                       'fileHashes':{'mp3':hashlib.sha256(data).hexdigest()}}
            (self.folder/lang/'timings.json').write_text(json.dumps(timings))
        self.edition = {'date':'2026-12-02','media':media,'chapters':chapters,'items':[{'id':'sample'}],
                        'narration':{l:'\n\n'.join(c['script'][l] for c in chapters) for l in media}}
        def handler(request):
            if request.url.path == '/api/upload':
                self.remote[request.url.params['key']] = request.content
                return httpx.Response(200,json={'size':len(request.content)})
            if request.url.path == '/api/update':
                self.commits += 1
                return httpx.Response(200)
            if request.url.path == '/api/editions':
                return httpx.Response(200,json=self.edition)
            test.assertNotIn('Authorization',request.headers)
            key = request.url.path.removeprefix('/api/media/')
            data = self.remote[key]
            start,end = map(int,request.headers['Range'].removeprefix('bytes=').split('-'))
            end = min(end,len(data)-1)
            self.reads.setdefault(key,[]).append((start,end))
            content = data[start:end+1]
            if key.endswith('zh.mp3') and start:
                if self.error == 'short':
                    content = content[:-1]
                if self.error == 'altered':
                    content = b'!' + content[1:]
            return httpx.Response(206,headers={'Content-Range':f'bytes {start}-{end}/{len(data)}'},content=content)
        self.publisher = Publisher.__new__(Publisher)
        self.publisher.client = test.enterContext(httpx.Client(base_url='https://example.org',
            headers={'Authorization':'Bearer test-only'},transport=httpx.MockTransport(handler)))

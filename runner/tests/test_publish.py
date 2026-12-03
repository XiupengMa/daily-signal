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

    def test_readback_checks_both_audio_and_video_and_detects_truncation(self):
        import httpx
        from pathlib import Path
        from tempfile import TemporaryDirectory
        edition = {'date':'2026-12-02', 'media':{lang:{'audio':lang+'.mp3','video':lang+'.mp4','poster':lang+'.jpg'}
                                                for lang in ('en','zh')}}
        paths = []
        commits = []
        broken = False
        def handler(request):
            if request.url.path == '/api/upload':
                return httpx.Response(200,json={'size':len(request.content)})
            if request.url.path == '/api/update':
                commits.append(len(paths))
                return httpx.Response(200)
            if request.url.path == '/api/editions':
                return httpx.Response(200,json=edition)
            paths.append(request.url.path)
            self.assertEqual(request.headers['range'],'bytes=0-1023')
            size = 10 if broken and request.url.path.endswith('zh.mp3') else 1024
            return httpx.Response(206,headers={'Content-Range':'bytes 0-1023/2500'},content=bytes(size))
        publisher = Publisher.__new__(Publisher)
        with TemporaryDirectory() as tmp, httpx.Client(base_url='https://example.com',transport=httpx.MockTransport(handler)) as client:
            publisher.client = client
            folder = Path(tmp)
            for track in edition['media'].values():
                for filename in track.values():
                    (folder/filename).write_bytes(b'media')
            publisher.publish(edition,folder)
            self.assertEqual(paths,['/api/media/en.mp3','/api/media/en.mp4','/api/media/zh.mp3','/api/media/zh.mp4'])
            broken = True
            with self.assertRaisesRegex(RuntimeError,'zh audio playback probe was truncated'):
                publisher.publish(edition,folder)
            self.assertEqual(commits, [4])

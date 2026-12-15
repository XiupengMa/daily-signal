import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from daily_signal.media import RATE, render
from daily_signal.recovery import restore_media


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg')
class AudioFirstTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root/'edition'
        self.folder.mkdir()
        self.budget = SimpleNamespace(spent=0.0)
        self.draft = SimpleNamespace(intro='Introduction.', closing='Closing.',
                                     chapters=[SimpleNamespace(source_id='s1', title='Title',script='Chapter one.')])
        self.stories = [{'id':'s1','url':'https://example.com/a'}]

    def render(self, folder, **options):
        return render('2026-01-05','en',self.draft,self.stories,self.budget,folder,**options)

    def synthesize(self, text, *args):
        return bytes(RATE),text,1.

    def test_audio_only_survives_optional_video_failure_and_restores_from_checkpoint(self):
        with patch('daily_signal.media.verified_speech',side_effect=self.synthesize) as speech, \
             patch('daily_signal.media.frame',side_effect=AssertionError('video should be optional')):
            track,starts = self.render(self.folder)
            self.assertEqual(set(track),{'audio','duration'})
            self.assertEqual(list(starts),['intro','s1','closing'])
            self.assertTrue(0 < starts['s1'] < starts['closing'] < track['duration'])
            self.assertFalse((self.folder/'en.mp4').exists())
            self.assertEqual(speech.call_count,3)
            with self.assertRaisesRegex(AssertionError,'optional'):
                self.render(self.folder,include_video=True)
            self.assertEqual(speech.call_count,3)

        restored = self.root/'restored'
        restore_media(self.folder,restored)
        with patch('daily_signal.media.cached_speech',side_effect=AssertionError('re-synthesized existing audio')):
            self.assertEqual(self.render(restored),(track,starts))
            def make_frame(path,*args):
                Image.new('RGB',(320,180)).save(path)
            with patch('daily_signal.media.frame',side_effect=make_frame):
                video_track,video_starts = self.render(restored,include_video=True)
            self.assertEqual(video_track['audio'],track['audio'])
            self.assertEqual(video_starts,starts)
            self.assertEqual(set(video_track),{'audio','video','poster','duration'})
            (restored/'en.mp4').unlink()
            self.assertEqual(self.render(restored),(track,starts))

    def test_recovery_rebuilds_bad_timings_and_mp3_from_validated_chunks(self):
        with patch('daily_signal.media.verified_speech',side_effect=self.synthesize):
            original = self.render(self.folder)
        path = self.folder/'en'/'timings.json'
        timing = json.loads(path.read_text())
        timing['starts']['s1'] += .01
        path.write_text(json.dumps(timing))
        with patch('daily_signal.media.verified_speech', side_effect=AssertionError('unnecessary new speech')):
            self.assertEqual(self.render(self.folder), original)
            self.assertEqual(json.loads(path.read_text())['starts'], original[1])
            (self.folder/'en.mp3').write_bytes(b'bad file')
            self.assertEqual(self.render(self.folder), original)
            self.assertGreater((self.folder/'en.mp3').stat().st_size, 100)

    def test_validated_legacy_english_track_survives_default_voice_change(self):
        with patch('daily_signal.media.verified_speech',side_effect=self.synthesize):
            original = self.render(self.folder, voice_profile={'voice':'en-US-AndrewNeural'})
        with patch('daily_signal.media.render_audio', side_effect=AssertionError('unnecessary new speech')):
            self.assertEqual(self.render(self.folder), original)

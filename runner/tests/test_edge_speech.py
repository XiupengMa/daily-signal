import asyncio

import aiohttp
from edge_tts.exceptions import NoAudioReceived
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from daily_signal.edge_speech import EdgeUnavailable, collect, synthesize_edge
from daily_signal.media import render, verified_speech, NarrationMismatch, effective_profile


class EdgeSpeechTests(unittest.TestCase):
    def test_default_male_voices_do_not_spend_or_call_openai(self):
        for lang, voice in [('en', 'en-US-AndrewNeural'), ('zh', 'zh-CN-YunyangNeural')]:
            budget = Mock()
            with tempfile.TemporaryDirectory() as root, \
                 patch('daily_signal.media.synthesize_edge', return_value=(b'pcm', 'Test.',  )) as edge, \
                 patch('daily_signal.media.synthesize', side_effect=AssertionError('Paid fallback')):
                self.assertEqual(verified_speech('Test.', lang, budget, Path(root), 0), (b'pcm', 'Test.', 1.0))
                edge.assert_called_once_with('Test.', voice, '+0%')
                self.assertEqual(budget.mock_calls, [])

    def test_edge_failure_never_falls_back_to_paid_voice(self):
        with tempfile.TemporaryDirectory() as root, \
             patch('daily_signal.media.synthesize_edge', side_effect=TimeoutError), \
             patch('daily_signal.media.synthesize', side_effect=AssertionError('Paid fallback')):
            with self.assertRaises(TimeoutError):
                verified_speech('Test.', 'en', Mock(), Path(root), 0)

    def test_missing_text_fails_fidelity_gate(self):
        with tempfile.TemporaryDirectory() as root, \
             patch('daily_signal.media.synthesize_edge', return_value=(b'pcm', 'Wrong words')):
            with self.assertRaises(NarrationMismatch):
                verified_speech('The approved sentence.', 'en', Mock(), Path(root), 0)

    def test_incomplete_audio_fails_even_if_boundaries_exist(self):
        async def response(*args): return b'mp3', 'Test.', 20
        with patch('daily_signal.edge_speech.collect', side_effect=response), \
             patch('daily_signal.edge_speech.subprocess.run', return_value=Mock(stdout=bytes(48000))):
            with self.assertRaisesRegex(RuntimeError, 'completeness'):
                synthesize_edge('Test.', 'en-US-AndrewNeural')

    def test_audio_without_boundaries_is_rejected(self):
        async def stream(): yield {'type':'audio', 'data':b'mp3'}
        with patch('daily_signal.edge_speech.edge_tts.Communicate') as client:
            client.return_value.stream = stream
            with self.assertRaisesRegex(RuntimeError, 'boundaries'):
                asyncio.run(collect('Test.', 'en-US-AndrewNeural', '+0%'))

    def test_explicit_model_selects_openai_and_is_not_an_edge_cache_hit(self):
        profile = effective_profile('en', {'model':'gpt-realtime-2.1-mini','voice':'marin'})
        self.assertEqual(profile['provider'], 'openai')
        self.assertNotEqual(profile, effective_profile('en'))

    def test_empty_response_retries_same_segment_then_validates_audio(self):
        with patch('daily_signal.edge_speech.collect', side_effect=[NoAudioReceived('empty'), (b'mp3', 'Test', 1)]) as call, \
             patch('daily_signal.edge_speech.time.sleep') as sleep, \
             patch('daily_signal.edge_speech.subprocess.run', return_value=Mock(stdout=bytes(48000))):
            pcm, spoken = synthesize_edge('Test', 'en-US-AndrewNeural')
            self.assertEqual((len(pcm), spoken), (48000, 'Test'))
            self.assertEqual(call.call_args_list[0], call.call_args_list[1])
            sleep.assert_called_once_with(3)

    def test_permanent_service_rejection_is_not_retried(self):
        with patch('daily_signal.edge_speech.collect', side_effect=aiohttp.ClientResponseError(None, (), status=401)), \
             patch('daily_signal.edge_speech.time.sleep') as sleep:
            with self.assertRaises(aiohttp.ClientResponseError):
                synthesize_edge('Test', 'en-US-AndrewNeural')
            sleep.assert_not_called()

    def test_transport_retries_are_bounded(self):
        with patch('daily_signal.edge_speech.collect', side_effect=TimeoutError) as request, \
             patch('daily_signal.edge_speech.time.sleep') as sleep:
            with self.assertRaises(EdgeUnavailable):
                synthesize_edge('Test.', 'en-US-AndrewNeural')
            self.assertEqual(request.call_count, 5)
            self.assertEqual([args.args[0] for args in sleep.call_args_list], [3, 10, 30, 60])

    def test_exhausted_voice_restarts_whole_track_and_resumes_same_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch('daily_signal.media.render_track') as track:
            track.side_effect = [EdgeUnavailable(), 'complete', 'restored']
            args = ('2026-11-21', 'en', Mock(), [], Mock(), Path(tmp))
            self.assertEqual(render(*args), 'complete')
            self.assertEqual(render(*args), 'restored')
            self.assertEqual([c.args[-1] for c in track.call_args_list],
                             [None, {'voice': 'en-US-GuyNeural'}, {'voice': 'en-US-GuyNeural'}])

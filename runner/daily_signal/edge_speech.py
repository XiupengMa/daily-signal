"""Credential-free Microsoft Edge narration, with bounded audio and metadata checks."""
import asyncio
import json
import math
import subprocess
import time

import aiohttp
import edge_tts


class EdgeUnavailable(RuntimeError):
    """The service did not deliver a segment within the retry window."""


class InvalidSpeech(RuntimeError):
    pass


class EmptySpeech(InvalidSpeech):
    """The provider omitted either audio or word metadata."""


async def collect(text, voice, rate):
    audio = bytearray()
    words = []
    previous_offset = -1
    final_end = 0
    speech = edge_tts.Communicate(text, voice, rate=rate, boundary='WordBoundary',
                                  connect_timeout=15, receive_timeout=45)
    async for event in speech.stream():
        if event.get('type') == 'audio':
            if not isinstance(event.get('data'), (bytes, bytearray)):
                raise InvalidSpeech('Malformed Edge speech audio')
            audio.extend(event['data'])
            if len(audio) > 2_000_000:
                raise RuntimeError('Edge speech exceeded encoded size limit')
        elif event.get('type') == 'WordBoundary':
            offset, duration = event.get('offset'), event.get('duration')
            if (not isinstance(event.get('text'), str) or not event['text'].strip()
                    or not isinstance(offset, int) or not isinstance(duration, int)
                    or offset < 0 or offset < previous_offset or duration <= 0
                    or offset + duration > 750_000_000):
                raise InvalidSpeech('Invalid Edge speech boundary timing')
            previous_offset = offset
            final_end = max(final_end, (offset + duration) / 10_000_000)
            words.append(event['text'])
    if not audio or not words:
        raise EmptySpeech('Missing Edge audio or speech boundaries')
    return bytes(audio), ' '.join(words), final_end


def decode_segment(encoded, final_end):
    result = subprocess.run(
        ['ffmpeg', '-v', 'error', '-xerror', '-f', 'mp3', '-i', 'pipe:0', '-f', 's16le',
         '-acodec', 'pcm_s16le', '-ac', '1', '-ar', '24000', 'pipe:1'],
        input=encoded, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True)
    pcm = result.stdout
    seconds = len(pcm) / 48000
    if (len(pcm) % 2 or not 0 < seconds <= 75 or not math.isfinite(final_end)
            or not 0 < final_end <= seconds + .5 or seconds - final_end > 3):
        raise InvalidSpeech('Edge audio failed duration/completeness check')
    return pcm


def synthesize_edge(text, voice, rate='+0%'):
    async def bounded():
        return await asyncio.wait_for(collect(text, voice, rate), timeout=120)
    # A complete response includes usable audio and word timings. Retry the
    # affected segment when the wire response or the MP3 itself is truncated.
    delays = (3, 10, 30, 60)
    for attempt in range(len(delays) + 1):
        try:
            encoded, spoken, final_end = asyncio.run(bounded())
            return decode_segment(encoded, final_end), spoken
        except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError,
                aiohttp.ClientResponseError, edge_tts.exceptions.NoAudioReceived,
                edge_tts.exceptions.WebSocketError, edge_tts.exceptions.UnknownResponse,
                edge_tts.exceptions.UnexpectedResponse, json.JSONDecodeError,
                subprocess.CalledProcessError, subprocess.TimeoutExpired, InvalidSpeech) as exc:
            if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                raise
            if attempt == len(delays):
                raise EdgeUnavailable(f'{voice} speech retries exhausted') from exc
            delay = delays[attempt]
            print(f'Edge speech {type(exc).__name__}; retrying segment in {delay}s', flush=True)
            time.sleep(delay)

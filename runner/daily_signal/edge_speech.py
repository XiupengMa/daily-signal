"""Credential-free Microsoft Edge narration, with bounded audio and metadata checks."""
import asyncio
import subprocess
import time

import aiohttp
import edge_tts


class EdgeUnavailable(RuntimeError):
    """The service did not deliver a segment within the retry window."""


class EmptySpeech(RuntimeError):
    pass


async def collect(text, voice, rate):
    audio = bytearray()
    words = []
    previous_offset = -1
    final_end = 0
    speech = edge_tts.Communicate(text, voice, rate=rate, boundary='WordBoundary',
                                  connect_timeout=15, receive_timeout=45)
    async for event in speech.stream():
        if event['type'] == 'audio':
            audio.extend(event['data'])
            if len(audio) > 2_000_000:
                raise RuntimeError('Edge speech exceeded encoded size limit')
        elif event['type'] == 'WordBoundary':
            offset, duration = event['offset'], event['duration']
            if offset < previous_offset or duration <= 0 or offset + duration > 750_000_000:
                raise RuntimeError('Invalid Edge speech boundary timing')
            previous_offset = offset
            final_end = max(final_end, (offset + duration) / 10_000_000)
            words.append(event['text'])
    if not audio or not words:
        raise EmptySpeech('Missing Edge audio or speech boundaries')
    return bytes(audio), ' '.join(words), final_end


def synthesize_edge(text, voice, rate='+0%'):
    async def bounded():
        return await asyncio.wait_for(collect(text, voice, rate), timeout=120)
    # Edge has no metered API charge. Retry transient empty/transport responses
    # without falling back to a paid provider or relaxing validation.
    delays = (3, 10, 30, 60)
    for attempt in range(len(delays) + 1):
        try:
            encoded, spoken, final_end = asyncio.run(bounded())
            break
        except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, aiohttp.ClientResponseError,
                edge_tts.exceptions.NoAudioReceived, EmptySpeech) as exc:
            if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                raise
            if attempt == len(delays):
                raise EdgeUnavailable(f'{voice} speech retries exhausted') from exc
            delay = delays[attempt]
            print(f'Edge speech {type(exc).__name__}; retrying segment in {delay}s', flush=True)
            time.sleep(delay)
    result = subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'mp3', '-i', 'pipe:0', '-f', 's16le',
         '-acodec', 'pcm_s16le', '-ac', '1', '-ar', '24000', 'pipe:1'],
        input=encoded, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True)
    pcm = result.stdout
    seconds = len(pcm) / 48000
    if len(pcm) % 2 or not 0 < seconds <= 75 or final_end > seconds + .5 or seconds - final_end > 3:
        raise RuntimeError('Edge audio failed duration/completeness check')
    # Boundary text is provider metadata, not independent speech recognition.
    return pcm, spoken

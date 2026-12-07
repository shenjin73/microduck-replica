import asyncio
import array
import base64
import json
import sys
import threading

import websockets

URL = 'wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue'
MODEL = '1.2.6.1'
DEFAULT_VOICE = 'zh_female_vv_jupiter_bigtts'
INSTRUCTIONS = ('你是小鸭子，一只活泼、自信、爱聊天的机器鸭。用简体中文直接回答，每次一到两句、尽量40字以内；'
                '能讲笑话、谜语、冷知识就大方讲，遇到做不到的事用俏皮话带过并给出替代玩法。'
                '不要说自己不会、只会或做不到，不要贬低自己，不要使用 Markdown，不要解释思考过程，'
                '不要声称执行了实体动作，不要编造自己的温度、电压或电量。')
MAX_PCM = 10 * 48000 * 4


def pcm48k_stereo_to_16k_mono(raw):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_PCM or len(raw) % 4:
        raise ValueError('invalid PCM input')
    samples = array.array('h')
    samples.frombytes(raw)
    if sys.byteorder != 'little':
        samples.byteswap()
    right = samples[1::2]
    peak = max((abs(value) for value in right), default=0)
    gain = min(8.0, 18000.0 / peak) if 0 < peak < 18000 else 1.0
    normalized = array.array('h', (max(-32768, min(32767, round(value * gain))) for value in right))
    mono = normalized[::3]
    if sys.byteorder != 'little':
        mono.byteswap()
    return mono.tobytes()


def session_create(voice_id=DEFAULT_VOICE):
    return {
        'type': 'session.create',
        'session': {
            'instructions': INSTRUCTIONS,
            'model': MODEL,
            'audio': {
                'input': {'format': {'type': 'pcm', 'rate': 16000}},
                'output': {'format': {'type': 'pcm', 'rate': 24000},
                           'voice': voice_id, 'speed': 0, 'loudness': 0},
            },
            'tools': [],
        },
        'extension': {'asr': {}, 'tts': {}, 'dialog': {}},
    }


class RealtimeSession:
    def __init__(self, api_key, voice_id=DEFAULT_VOICE, url=URL, connect=None):
        if not isinstance(api_key, str) or not api_key:
            raise ValueError('missing DoubaoVoice API key')
        self.api_key = api_key
        self.voice_id = voice_id
        self.url = url
        self.connect = connect or websockets.connect

    async def _ask(self, pcm, on_audio, on_text, cancel):
        async with self.connect(
                self.url, additional_headers={'X-Api-Key': self.api_key},
                open_timeout=10, close_timeout=1, ping_interval=5, ping_timeout=10,
                max_size=4 * 1024 * 1024) as ws:
            await ws.send(json.dumps(session_create(self.voice_id), ensure_ascii=False))
            deadline = asyncio.get_running_loop().time() + 15
            while True:
                if cancel.is_set():
                    raise TimeoutError('cancelled')
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError('session create timeout')
                try:
                    event = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                except asyncio.TimeoutError:
                    continue
                if event.get('type') == 'session.created':
                    break
                if event.get('type') == 'error':
                    raise RuntimeError(str(event.get('error') or event)[:350])
            for offset in range(0, len(pcm), 640):
                if cancel.is_set():
                    raise TimeoutError('cancelled')
                frame = base64.b64encode(pcm[offset:offset + 640]).decode('ascii')
                await ws.send(json.dumps({'type': 'input_audio_buffer.append', 'audio': frame}))
            await ws.send(json.dumps({'type': 'input_audio_buffer.commit'}))
            while True:
                if cancel.is_set():
                    raise TimeoutError('cancelled')
                try:
                    event = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                except asyncio.TimeoutError:
                    continue
                kind = event.get('type')
                if kind == 'response.output_audio.delta':
                    on_audio(base64.b64decode(event.get('delta') or event.get('audio') or ''))
                elif kind in ('response.output_audio_transcript.delta',
                              'response.output_audio_transcript.done'):
                    text = event.get('delta') or event.get('text') or ''
                    if text:
                        on_text(text)
                elif kind == 'response.done':
                    return
                elif kind == 'session.closed':
                    return
                elif kind == 'error':
                    raise RuntimeError(str(event.get('error') or event)[:350])

    def ask(self, pcm, on_audio, on_text, cancel=None):
        cancel = cancel or threading.Event()
        return asyncio.run(self._ask(pcm, on_audio, on_text, cancel))

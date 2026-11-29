import asyncio
import http.client
import io
import json
import uuid
import wave

import websockets

HOST = 'api.deepseek.com'
CHAT_MODEL = 'deepseek-v4-flash'
SYSTEM = '你是一只名叫“小鸭子”的机器鸭，不是人类，也不是通用语音助手。回答必须像小鸭子在说话：简短、直接、略显机械，带一点鸭子的好奇和俏皮。每次只说一到两句、尽量控制在40字以内。被问“你是谁”时回答“我是小鸭子，一只会听命令和回答问题的机器鸭。”；被问会做什么时，围绕听口令、走路、点头、叫和回答问题来介绍。禁止自称“语音助手”“AI助手”，禁止说“提供语音播报服务”“作为AI”或介绍API和模型。不要使用 Markdown，不要解释思考过程，不要使用“呀、啦、吧”等自然语气词，不要声称执行了未实际执行的动作。用户要求动作时，如果没有本地执行器的成功回执，不得回答“收到命令”“我会执行”“正在执行”或“已完成”，应提示用户使用直接口令。'


def wav16k_mono(pcm):
    output = io.BytesIO()
    with wave.open(output, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(pcm)
    return output.getvalue()


def multipart_wav(pcm):
    boundary = 'microduck-' + uuid.uuid4().hex
    body = bytearray()
    body.extend(('--' + boundary + '\r\n').encode())
    body.extend(b'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n')
    body.extend(b'Content-Type: audio/wav\r\n\r\n')
    body.extend(wav16k_mono(pcm))
    body.extend(('\r\n--' + boundary + '--\r\n').encode())
    return bytes(body), 'multipart/form-data; boundary=' + boundary


COMMAND_NAMES = ('stand', 'sit', 'forward', 'backward', 'stop', 'turn_left', 'turn_right',
                 'head_up', 'look_left', 'look_right', 'mouth_open', 'chirp', 'chirp_twice')
ROUTER_RULES = '用户明确请求动作时，只能调用 duck_command，不得用普通文本回应动作。不得自行声明命令已接收、正在执行或已完成；执行状态由系统回执决定。意图不明确时先追问，不要猜测动作。“别走了、不要动、停一下”等明确停止意图调用 stop。能力问题和假设问题不执行动作。'


def command_tool():
    return {
        'type': 'function',
        'function': {
            'name': 'duck_command',
            'description': '执行小鸭子已有的一种动作。仅用于用户当前明确提出的动作意图。',
            'parameters': {
                'type': 'object',
                'properties': {'command': {'type': 'string', 'enum': list(COMMAND_NAMES)}},
                'required': ['command'],
                'additionalProperties': False,
            },
        },
    }


class DeepSeekSession:
    def __init__(self, api_key, voice_id='stella', connect=None):
        if not isinstance(api_key, str) or not api_key:
            raise ValueError('missing DeepSeek API key')
        self.api_key = api_key
        self.voice_id = voice_id
        self.connect = connect or websockets.connect
        self.history = []

    def _connection(self, timeout=20):
        return http.client.HTTPSConnection(HOST, timeout=timeout)

    def _headers(self, content_type):
        return {'Authorization': 'Bearer ' + self.api_key, 'Content-Type': content_type}

    def asr(self, pcm):
        body, content_type = multipart_wav(pcm)
        conn = self._connection()
        try:
            conn.request('POST', '/v1/tools/asr', body, self._headers(content_type))
            response = conn.getresponse()
            data = response.read(65537)
            if response.status != 200:
                raise RuntimeError('DeepSeek ASR HTTP %d: %s' % (response.status, data[:300].decode(errors='replace')))
            if len(data) > 65536:
                raise RuntimeError('DeepSeek ASR response too large')
            result = json.loads(data)
            text = result.get('text')
            if not isinstance(text, str) or not text.strip():
                raise RuntimeError('没有听清，请再说一次（ASR duration_ms=%s）' % result.get('duration_ms'))
            return text.strip()
        finally:
            conn.close()

    def chat(self, text, on_text):
        messages = [{'role': 'system', 'content': SYSTEM}]
        messages.extend(self.history[-4:])
        messages.append({'role': 'user', 'content': text})
        request = {
            'model': CHAT_MODEL,
            'messages': messages,
            'thinking': {'type': 'disabled'},
            'stream': True,
            'max_tokens': 128,
        }
        conn = self._connection()
        full = ''
        try:
            conn.request('POST', '/chat/completions', json.dumps(request, ensure_ascii=False).encode(),
                         self._headers('application/json'))
            response = conn.getresponse()
            if response.status != 200:
                data = response.read(4097)
                raise RuntimeError('DeepSeek chat HTTP %d: %s' % (response.status, data[:300].decode(errors='replace')))
            pending = b''
            while True:
                chunk = response.read1(4096)
                if not chunk:
                    break
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    line = line.strip()
                    if not line.startswith(b'data:'):
                        continue
                    payload = line[5:].strip()
                    if payload == b'[DONE]':
                        return full
                    event = json.loads(payload)
                    delta = event['choices'][0].get('delta', {}).get('content')
                    if isinstance(delta, str) and delta:
                        full += delta
                        on_text(delta)
            return full
        finally:
            conn.close()

    def route(self, text):
        request = {
            'model': CHAT_MODEL,
            'messages': [
                {'role': 'system', 'content': SYSTEM + ROUTER_RULES},
                {'role': 'user', 'content': text},
            ],
            'thinking': {'type': 'disabled'},
            'stream': False,
            'max_tokens': 128,
            'tools': [command_tool()],
            'tool_choice': 'auto',
        }
        conn = self._connection()
        try:
            conn.request('POST', '/chat/completions', json.dumps(request, ensure_ascii=False).encode(),
                         self._headers('application/json'))
            response = conn.getresponse()
            data = response.read(65537)
            if response.status != 200:
                raise RuntimeError('DeepSeek router HTTP %d: %s' % (response.status, data[:300].decode(errors='replace')))
            if len(data) > 65536:
                raise RuntimeError('DeepSeek router response too large')
            message = json.loads(data)['choices'][0]['message']
            calls = message.get('tool_calls') or []
            if len(calls) == 1:
                function = calls[0].get('function', {})
                arguments = json.loads(function.get('arguments', '{}'))
                if (function.get('name') == 'duck_command' and set(arguments) == {'command'}
                        and arguments['command'] in COMMAND_NAMES):
                    return {'kind': 'command', 'command': arguments['command']}
                return {'kind': 'text', 'text': '没有理解这个动作，请换种说法。'}
            if calls:
                return {'kind': 'text', 'text': '一次请只说一个动作。'}
            answer = message.get('content') or ''
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError('DeepSeek returned an empty answer')
            if any(phrase in answer for phrase in ('收到命令', '我会执行', '正在执行', '已完成')):
                answer = '没有确认动作，请使用直接口令。'
            return {'kind': 'text', 'text': answer.strip()}
        finally:
            conn.close()

    async def _tts(self, text, on_audio):
        url = 'wss://' + HOST + '/v1/tools/tts?voice_id=' + self.voice_id + '&format=pcm&filter_markdown=true'
        async with self.connect(url, additional_headers={'Authorization': 'Bearer ' + self.api_key},
                                open_timeout=10, close_timeout=1, ping_interval=5, ping_timeout=10,
                                max_size=4 * 1024 * 1024) as ws:
            await ws.send(json.dumps({'event': 'text', 'text': text}, ensure_ascii=False))
            await ws.send(json.dumps({'event': 'finish_text'}))
            async for message in ws:
                if isinstance(message, bytes):
                    on_audio(message)
                    continue
                finish = json.loads(message)
                if finish.get('code') != 'success':
                    raise RuntimeError('DeepSeek TTS %s: %s' % (finish.get('code'), finish.get('message')))
                return

    def tts(self, text, on_audio):
        return asyncio.run(self._tts(text, on_audio))

    def ask(self, pcm, on_audio, on_text, cancel=None):
        heard = self.asr(pcm)
        on_text(heard)
        command_handler = getattr(self, 'command_handler', None)
        if command_handler is not None and command_handler(heard):
            return ''
        routed = self.route(heard)
        if routed['kind'] == 'command':
            handler = getattr(self, 'semantic_handler', None)
            if handler is None:
                answer = '没有确认动作，请使用直接口令。'
            else:
                answer = handler(routed['command'])
        else:
            answer = routed['text']
        if not answer.strip():
            raise RuntimeError('DeepSeek returned an empty answer')
        on_text(answer)
        self.history.append({'role': 'user', 'content': heard})
        self.history.append({'role': 'assistant', 'content': answer})
        self.history = self.history[-4:]
        self.tts(answer, on_audio)
        return answer

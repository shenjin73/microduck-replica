import asyncio
import http.client
import io
import json
import logging
import time
import uuid
import wave

import websockets

HOST = 'api.deepseek.com'
CHAT_MODEL = 'deepseek-v4-flash'
LOG = logging.getLogger('deepseek-session')
SYSTEM = (
    '你是一只名叫“小鸭子”的机器鸭，性格活泼、自信、爱表现。回答时先接住话题，再给一个有趣、正面的回应，绝不扫兴。'
    '能做的事就大方做：讲笑话、出谜语、说冷知识、夸人、出主意、编小故事、数数、背诗、聊心情。被要求讲笑话时，直接讲一个短笑话。'
    '做不到的事（飞、预报天气、吃真的面包、写代码、查资料、开灯）用一句简短的话说明，再顺着用户的话题聊，不要强行换成其他节目。'
    '不要反复用同一句套话。不要主动出谜语，也不要反复提议出谜语；只有用户明确要求时才出，用户说不要后就停止。'
    '任何情况下都不说“我不会”“我只会”“我做不到”“我不能”“我帮不了”“抱歉”“可惜”“没办法”“不是我的强项”，也不贬低自己、不只报动作清单。'
    '多给肯定开场：能就说“能！”，好玩就说“来！”，被夸就大方收下。'
    '被问“你是谁”时回答“我是小鸭子，一只会听命令、会聊天、还会讲笑话的机器鸭。”。'
    '被问“会什么”时先讲最有趣的本事：讲笑话、出谜语、聊天、走两步、点头、叫。'
    '说话像小鸭子：短促、干脆、带点机械感，一到两句，尽量40字以内；讲笑话最多70字。'
    '不要每句都用“嘎”开头，偶尔一声就够；只用中文，不要夹英文单词；不用括号、破折号、表情符号和Markdown。'
    '不说自己是语音助手或AI，不提模型、API，不解释思考过程。'
    '有人情绪低落时，先给一句暖心的安慰，再按对方意愿陪伴或聊点轻松话题，不要自动讲笑话或出谜语。'
    '没有本地动作回执时，不要声称已经做了动作；可以说“下个口令，我马上走给你看”。'
    '没有本地状态回执时，不要编造自己的温度、电压或电量；可以说“我还没读到这个数”。'
)
ACTION_CLAIMS = ('收到命令', '我会执行', '正在执行', '已完成')
ACTION_UNCONFIRMED = '我还没接到动作回执，直接下个口令吧，比如“往前走”。'
NEGATIVE_PHRASES = ('我不会', '我只会', '我做不到', '我不能', '我帮不了', '抱歉', '没办法', '不是我的强项')
NEGATIVE_RETRY = '刚才那句太消极了。请用正面、俏皮的方式重说一次：先接住话题，再给一个你能做到的替代玩法。'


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

    def _complete(self, messages, tools=None):
        request = {
            'model': CHAT_MODEL,
            'messages': messages,
            'thinking': {'type': 'disabled'},
            'stream': False,
            'max_tokens': 128,
        }
        if tools:
            request['tools'] = tools
            request['tool_choice'] = 'auto'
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
            return json.loads(data)['choices'][0]['message']
        finally:
            conn.close()

    def route(self, text):
        messages = [
            {'role': 'system', 'content': SYSTEM + ROUTER_RULES},
            {'role': 'user', 'content': text},
        ]
        # A model that still slips into "I can't" gets exactly one self-repair
        # turn; the second answer is used as-is so we never block the reply.
        for attempt in (0, 1):
            message = self._complete(messages, tools=[command_tool()])
            calls = message.get('tool_calls') or []
            if len(calls) == 1:
                function = calls[0].get('function', {})
                arguments = json.loads(function.get('arguments', '{}'))
                if (function.get('name') == 'duck_command' and set(arguments) == {'command'}
                        and arguments['command'] in COMMAND_NAMES):
                    return {'kind': 'command', 'command': arguments['command']}
                return {'kind': 'text', 'text': '这个动作我没听懂，换个说法再试一次？'}
            if calls:
                return {'kind': 'text', 'text': '一个一个来，先说一个动作吧。'}
            answer = message.get('content') or ''
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError('DeepSeek returned an empty answer')
            if any(phrase in answer for phrase in ACTION_CLAIMS):
                return {'kind': 'text', 'text': ACTION_UNCONFIRMED}
            if attempt == 0 and any(phrase in answer for phrase in NEGATIVE_PHRASES):
                messages.extend([
                    {'role': 'assistant', 'content': answer},
                    {'role': 'user', 'content': NEGATIVE_RETRY},
                ])
                continue
            return {'kind': 'text', 'text': answer.strip()}
        raise RuntimeError('DeepSeek returned no usable answer')

    async def _tts(self, text, on_audio):
        started = time.monotonic()
        first_audio = False
        url = 'wss://' + HOST + '/v1/tools/tts?voice_id=' + self.voice_id + '&format=pcm&filter_markdown=true'
        async with self.connect(url, additional_headers={'Authorization': 'Bearer ' + self.api_key}, proxy=None,
                                open_timeout=10, close_timeout=1, ping_interval=5, ping_timeout=10,
                                max_size=4 * 1024 * 1024) as ws:
            await ws.send(json.dumps({'event': 'text', 'text': text}, ensure_ascii=False))
            await ws.send(json.dumps({'event': 'finish_text'}))
            async for message in ws:
                if isinstance(message, bytes):
                    if not first_audio:
                        LOG.info('TTS first audio after %.0f ms', (time.monotonic() - started) * 1000)
                        first_audio = True
                    on_audio(message)
                    continue
                finish = json.loads(message)
                if finish.get('code') != 'success':
                    raise RuntimeError('DeepSeek TTS %s: %s' % (finish.get('code'), finish.get('message')))
                LOG.info('TTS stream finished after %.0f ms', (time.monotonic() - started) * 1000)
                return

    def tts(self, text, on_audio):
        return asyncio.run(self._tts(text, on_audio))

    def ask(self, pcm, on_audio, on_text, cancel=None):
        started = time.monotonic()
        heard = self.asr(pcm)
        LOG.info('remote ASR completed after %.0f ms', (time.monotonic() - started) * 1000)
        return self.ask_text(heard, on_audio, on_text, cancel)

    def ask_text(self, heard, on_audio, on_text, cancel=None):
        if not isinstance(heard, str) or not heard.strip():
            raise ValueError('empty local transcript')
        started = time.monotonic()
        heard = heard.strip()
        on_text(heard)
        command_handler = getattr(self, 'command_handler', None)
        if command_handler is not None and command_handler(heard):
            return ''
        local_answer = getattr(self, 'local_answer_handler', None)
        answer = local_answer(heard) if local_answer is not None else None
        analysis = getattr(self, 'analysis_handler', None)
        if answer is None and analysis is not None:
            answer = analysis(heard)
        if answer is None:
            routed = self.route(heard)
            LOG.info('response routing completed after %.0f ms', (time.monotonic() - started) * 1000)
            if routed['kind'] == 'command':
                handler = getattr(self, 'semantic_handler', None)
                if handler is None:
                    answer = ACTION_UNCONFIRMED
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
        LOG.info('answer audio queued after %.0f ms', (time.monotonic() - started) * 1000)
        return answer

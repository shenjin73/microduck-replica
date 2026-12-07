import io
import json
import unittest
import wave

from deepseek_session import DeepSeekSession, multipart_wav


class FakeResponse:
    def __init__(self, chunks, status=200):
        self.chunks = list(chunks)
        self.status = status

    def read1(self, size):
        return self.chunks.pop(0) if self.chunks else b''

    def read(self, size=-1):
        return b''.join(self.chunks)


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def request(self, method, path, body, headers):
        self.requests.append((method, path, body, headers))

    def getresponse(self):
        return self.response

    def close(self):
        pass


class SequencedConnection(FakeConnection):
    """FakeConnection that serves one response per request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def getresponse(self):
        return self.responses.pop(0)


class FakeWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def send(self, data):
        self.sent.append(json.loads(data))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.messages:
            raise StopAsyncIteration
        return self.messages.pop(0)


class DeepSeekTests(unittest.TestCase):
    def test_multipart_contains_mono_16k_wav(self):
        body, content_type = multipart_wav(b'\x00\x00' * 16)
        start = body.index(b'RIFF')
        with wave.open(io.BytesIO(body[start:]), 'rb') as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getframerate(), 16000)
            self.assertEqual(wav.getsampwidth(), 2)
        self.assertIn('multipart/form-data; boundary=', content_type)

    def test_chat_uses_flash_without_thinking_and_parses_sse(self):
        events = [
            'data: {"choices":[{"delta":{"content":"你好"}}]}\n\n'.encode(),
            'data: {"choices":[{"delta":{"content":"，世界"}}]}\n\n'.encode(),
            b'data: [DONE]\n\n',
        ]
        connection = FakeConnection(FakeResponse(events))
        session = DeepSeekSession('secret')
        session._connection = lambda timeout=20: connection
        text = []
        answer = session.chat('你好', text.append)
        self.assertEqual(answer, '你好，世界')
        self.assertEqual(text, ['你好', '，世界'])
        request = json.loads(connection.requests[0][2])
        self.assertEqual(request['model'], 'deepseek-v4-flash')
        self.assertEqual(request['thinking'], {'type': 'disabled'})
        self.assertTrue(request['stream'])

    def test_tts_uses_pcm_websocket(self):
        ws = FakeWebSocket([b'pcm', json.dumps({'code': 'success'})])
        options = {}
        def connect(*args, **kwargs):
            options.update(kwargs)
            return ws
        session = DeepSeekSession('secret', connect=connect)
        audio = []
        session.tts('你好', audio.append)
        self.assertIsNone(options['proxy'])
        self.assertEqual(audio, [b'pcm'])
        self.assertEqual(ws.sent[0], {'event': 'text', 'text': '你好'})
        self.assertEqual(ws.sent[1], {'event': 'finish_text'})

    def test_asr_command_bypasses_llm_and_tts(self):
        session = DeepSeekSession('secret')
        session.asr = lambda pcm: '站起来'
        session.chat = lambda *args: self.fail('command reached LLM')
        session.route = lambda *args: self.fail('command reached semantic router')
        session.tts = lambda *args: self.fail('command reached TTS')
        session.command_handler = lambda text: text == '站起来'
        self.assertEqual(session.ask(b'pcm', lambda _: None, lambda _: None), '')

    def test_route_accepts_only_structured_command_tool(self):
        message = {'message': {'tool_calls': [{'function': {'name': 'duck_command',
                   'arguments': '{"command":"look_right"}'}}]}}
        connection = FakeConnection(FakeResponse([json.dumps({'choices': [message]}).encode()]))
        session = DeepSeekSession('secret')
        session._connection = lambda timeout=20: connection
        self.assertEqual(session.route('脑袋往右边转一下'), {'kind': 'command', 'command': 'look_right'})
        request = json.loads(connection.requests[0][2])
        self.assertEqual(request['tools'][0]['function']['name'], 'duck_command')
        self.assertFalse(request['stream'])

    def test_negative_answer_is_retried_once(self):
        first = {'message': {'content': '我不会讲笑话，我只会走路和叫。'}}
        second = {'message': {'content': '能！来听个鸭子冷笑话：鸭子为什么过马路？因为它想到对面去！'}}
        connection = SequencedConnection([
            FakeResponse([json.dumps({'choices': [first]}).encode()]),
            FakeResponse([json.dumps({'choices': [second]}).encode()]),
        ])
        session = DeepSeekSession('secret')
        session._connection = lambda timeout=20: connection
        result = session.route('你会讲笑话吗')
        self.assertEqual(result['kind'], 'text')
        self.assertEqual(result['text'], second['message']['content'])
        self.assertEqual(len(connection.requests), 2)
        retry = json.loads(connection.requests[1][2])
        self.assertEqual(retry['messages'][-1]['role'], 'user')
        self.assertIn('消极', retry['messages'][-1]['content'])

    def test_second_negative_answer_is_used_without_extra_request(self):
        answers = [
            {'message': {'content': '我不会讲笑话。'}},
            {'message': {'content': '我只会走路。'}},
        ]
        connection = SequencedConnection([
            FakeResponse([json.dumps({'choices': [item]}).encode()]) for item in answers
        ])
        session = DeepSeekSession('secret')
        session._connection = lambda timeout=20: connection
        result = session.route('讲个笑话')
        self.assertEqual(result['text'], '我只会走路。')
        self.assertEqual(len(connection.requests), 2)

    def test_prose_action_claim_is_not_executed_or_repeated(self):
        message = {'message': {'content': '收到命令，正在执行'}}
        connection = FakeConnection(FakeResponse([json.dumps({'choices': [message]}).encode()]))
        session = DeepSeekSession('secret')
        session._connection = lambda timeout=20: connection
        result = session.route('随便动一下')
        self.assertEqual(result['kind'], 'text')
        self.assertNotIn('正在执行', result['text'])

    def test_semantic_tool_result_uses_local_outcome(self):
        session = DeepSeekSession('secret')
        session.asr = lambda pcm: '脑袋往右边转一下'
        session.route = lambda text: {'kind': 'command', 'command': 'look_right'}
        calls = []
        session.semantic_handler = lambda command: calls.append(command) or '看向右边'
        session.tts = lambda text, on_audio: on_audio(b'audio')
        answer = session.ask(b'pcm', lambda _: None, lambda _: None)
        self.assertEqual(answer, '看向右边')
        self.assertEqual(calls, ['look_right'])

    def test_local_status_answer_bypasses_llm_and_uses_tts(self):
        session = DeepSeekSession('secret')
        session.asr = lambda pcm: '你的电压是多少'
        session.route = lambda *args: self.fail('local status reached the LLM router')
        session.local_answer_handler = lambda text: '我的电池电压现在是 7.6 伏。'
        text, audio = [], []
        session.tts = lambda answer, on_audio: (text.append(answer), on_audio(b'audio'))
        answer = session.ask(b'pcm', audio.append, lambda _: None)
        self.assertEqual(answer, '我的电池电压现在是 7.6 伏。')
        self.assertEqual(text, [answer])
        self.assertEqual(audio, [b'audio'])

    def test_analysis_answer_bypasses_command_router(self):
        session = DeepSeekSession('secret')
        session.asr = lambda pcm: '转动11号舵机'
        session.route = lambda *args: self.fail('analysis reached the action router')
        session.analysis_handler = lambda text: '11 号舵机已恢复原始位置。'
        session.tts = lambda text, on_audio: on_audio(b'audio')
        self.assertEqual(session.ask(b'pcm', lambda _: None, lambda _: None), '11 号舵机已恢复原始位置。')

    def test_local_transcript_skips_remote_asr(self):
        session = DeepSeekSession('secret')
        session.asr = lambda pcm: self.fail('local transcript still reached remote ASR')
        session.route = lambda text: {'kind': 'text', 'text': '因为瑞利散射'}
        session.tts = lambda text, on_audio: on_audio(b'audio')
        audio = []
        answer = session.ask_text('天空为什么是蓝色', audio.append, lambda _: None)
        self.assertEqual(answer, '因为瑞利散射')
        self.assertEqual(audio, [b'audio'])

    def test_full_pipeline_keeps_short_history(self):
        session = DeepSeekSession('secret')
        session.asr = lambda pcm: '天空为什么是蓝色'
        session.route = lambda text: {'kind': 'text', 'text': '因为瑞利散射'}
        session.tts = lambda text, on_audio: on_audio(b'audio')
        text, audio = [], []
        answer = session.ask(b'pcm', audio.append, text.append)
        self.assertEqual(answer, '因为瑞利散射')
        self.assertEqual(audio, [b'audio'])
        self.assertEqual(session.history[-2:], [
            {'role': 'user', 'content': '天空为什么是蓝色'},
            {'role': 'assistant', 'content': '因为瑞利散射'},
        ])


if __name__ == '__main__':
    unittest.main()

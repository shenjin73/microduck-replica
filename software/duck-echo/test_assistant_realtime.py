import array
import base64
import json
import threading
import unittest

from assistant_realtime import RealtimeSession, pcm48k_stereo_to_16k_mono, session_create


class FakeWebSocket:
    def __init__(self, events):
        self.events = list(events)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        if not self.events:
            raise AssertionError('no more fake events')
        return json.dumps(self.events.pop(0))


class AssistantRealtimeTests(unittest.TestCase):
    def test_pcm_conversion_uses_right_channel_and_decimates_by_three(self):
        raw = array.array('h', [100, 1000, 200, 2000, 300, 3000, 400, 4000]).tobytes()
        converted = pcm48k_stereo_to_16k_mono(raw)
        self.assertEqual(array.array('h', converted).tolist(), [4500, 18000])

    def test_realtime_session_uses_one_websocket_and_returns_audio(self):
        events = [
            {'type': 'session.created'},
            {'type': 'response.output_audio_transcript.delta', 'delta': '你好'},
            {'type': 'response.output_audio.delta', 'delta': base64.b64encode(b'pcm').decode()},
            {'type': 'response.done'},
        ]
        ws = FakeWebSocket(events)
        audio, text = [], []
        session = RealtimeSession('secret', connect=lambda *args, **kwargs: ws)
        session.ask(b'\x00' * 1280, audio.append, text.append, threading.Event())
        self.assertEqual(audio, [b'pcm'])
        self.assertEqual(text, ['你好'])
        self.assertEqual(session_create()['session']['tools'], [])
        self.assertEqual(ws.sent[0]['type'], 'session.create')
        self.assertEqual(ws.sent[0]['session']['tools'], [])
        self.assertEqual(ws.sent[-1]['type'], 'input_audio_buffer.commit')
        appends = [item for item in ws.sent if item['type'] == 'input_audio_buffer.append']
        self.assertEqual(len(appends), 2)

    def test_provider_error_is_not_hidden(self):
        ws = FakeWebSocket([{'type': 'error', 'error': {'message': 'denied'}}])
        session = RealtimeSession('secret', connect=lambda *args, **kwargs: ws)
        with self.assertRaises(RuntimeError):
            session.ask(b'', lambda _: None, lambda _: None, threading.Event())


if __name__ == '__main__':
    unittest.main()

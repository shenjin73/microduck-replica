import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import assistantd
from assistant_client import AssistantClient


class FakeSession:
    def __init__(self):
        self.called = threading.Event()

    def ask(self, pcm, on_audio, on_text, cancel):
        on_audio(b'pcm')
        on_text('回答')
        self.called.set()


class FakePlayer:
    def __init__(self, *args, **kwargs):
        self.data = []
        self.closed = False

    def write(self, data):
        self.data.append(data)

    def close(self, drain=False):
        self.closed = True


class AssistantServerTests(unittest.TestCase):
    def test_playback_gain_scales_pcm_without_clipping(self):
        scaled = assistantd.scale_pcm(b'\x00\x10\x00\xf0', 0.5)
        self.assertEqual(scaled, b'\x00\x08\x00\xf8')

    def test_robot_effect_uses_stateful_dsp(self):
        player = assistantd.PcmPlayer(gain=0.25, robot_effect=True)
        self.assertIsNotNone(player.fx)
        self.assertEqual(player.fx.p['bits'], 10)
        self.assertEqual(player.fx.p['hold'], 1)

    def test_command_feedback_uses_actual_result(self):
        self.assertEqual(assistantd.command_result_text('stop', {'accepted': True}), '已停止')
        self.assertEqual(assistantd.command_result_text('stand', {'accepted': True, 'changed': False}), '我已经站着了')
        refused = assistantd.command_result_text('forward', {'accepted': False, 'reason': 'robot is sitting'})
        self.assertIn('robot is sitting', refused)
        self.assertNotEqual(refused, '开始前进')

    def test_server_client_round_trip_without_cloud(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'assistant.sock')
            session = FakeSession()
            playback = []
            server = assistantd.AssistantServer(
                path, {'api_key': 'secret'},
                session_factory=lambda *args, **kwargs: session,
                playback=lambda active: playback.append(active))
            player = FakePlayer()
            with patch.object(assistantd, 'PcmPlayer', return_value=player):
                server.start()
                accepted = threading.Thread(target=lambda: server.handle(server.server.accept()[0]))
                accepted.start()
                client = AssistantClient(path)
                client.submit(b'\x00' * 4)
                self.assertTrue(session.called.wait(2))
                accepted.join(timeout=2)
                client.close()
                server.close()
            self.assertEqual(playback, [True, False])
            self.assertEqual(player.data, [b'pcm'])
            self.assertTrue(player.closed)


if __name__ == '__main__':
    unittest.main()

import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import assistantd
from robot_voice import PRESETS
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
        self.assertEqual(player.fx.preset, 'robot')
        self.assertEqual(player.fx.p['bits'], 8)
        self.assertEqual(player.fx.p['hold'], 2)

    def test_robot_preset_selects_matching_playback_pitch(self):
        player = assistantd.PcmPlayer(gain=0.25, robot_effect=True, robot_preset='duckbot')
        self.assertEqual(player.fx.preset, 'duckbot')
        self.assertEqual(player.rate, round(24000 * PRESETS['duckbot']['pitch']))

    def test_voice_pitch_override_keeps_effect_preset(self):
        player = assistantd.PcmPlayer(gain=0.25, robot_effect=True, voice_pitch=1.0)
        self.assertEqual(player.fx.preset, 'robot')
        self.assertEqual(player.rate, 24000)

    def test_unknown_preset_falls_back_to_robot(self):
        player = assistantd.PcmPlayer(gain=0.25, robot_effect=True, robot_preset='nope')
        self.assertEqual(player.fx.preset, 'robot')

    def test_robot_disabled_keeps_natural_rate(self):
        player = assistantd.PcmPlayer(gain=0.25, robot_effect=False)
        self.assertIsNone(player.fx)
        self.assertEqual(player.rate, 24000)

    def test_player_prebuffers_briefly_then_reuses_one_aplay(self):
        class Pipe:
            closed = False

            def fileno(self):
                return 3

            def close(self):
                self.closed = True

        class Process:
            def __init__(self):
                self.stdin = Pipe()
                self.returncode = None
                self.terminated = False

            def poll(self):
                return self.returncode

            def wait(self, timeout):
                self.returncode = 0
                return 0

            def terminate(self):
                self.terminated = True
                self.returncode = 0

            def kill(self):
                self.returncode = -9

        processes = []

        def spawn(arguments, **kwargs):
            process = Process()
            processes.append((process, arguments, kwargs))
            return process

        writes = []
        with patch.object(assistantd.subprocess, 'Popen', side_effect=spawn), \
                patch.object(assistantd.select, 'select', return_value=([], [True], [])), \
                patch.object(assistantd.os, 'write', side_effect=lambda fd, data: writes.append(bytes(data)) or len(data)):
            player = assistantd.PcmPlayer(gain=1.0)
            player.write(b'\x00\x00' * 480)
            self.assertEqual(processes, [])
            player.write(b'\x00\x00' * 2400)
            player.write(b'\x00\x00' * 480)
            self.assertEqual(len(processes), 1)
            self.assertIn('--buffer-time=200000', processes[0][1])
            self.assertNotIn('stderr', processes[0][2])
            player.close(drain=True)
        self.assertTrue(b''.join(writes))
        self.assertTrue(processes[0][0].stdin.closed)

    def test_short_answer_is_flushed_without_waiting_for_a_full_prebuffer(self):
        process = unittest.mock.Mock()
        process.poll.return_value = None
        process.stdin = unittest.mock.Mock()
        with patch.object(assistantd.subprocess, 'Popen', return_value=process) as spawn, \
                patch.object(assistantd.select, 'select', return_value=([], [True], [])), \
                patch.object(assistantd.os, 'write', side_effect=lambda fd, data: len(data)):
            player = assistantd.PcmPlayer(gain=1.0)
            player.write(b'\x01\x00' * 48)
            spawn.assert_not_called()
            player.close(drain=True)
            spawn.assert_called_once()
            process.stdin.close.assert_called_once()

    def test_command_feedback_uses_actual_result(self):
        self.assertEqual(assistantd.command_result_text('stop', {'accepted': True}), '已停止')
        self.assertEqual(assistantd.command_result_text('stand', {'accepted': True, 'changed': False}), '我已经站着了')
        refused = assistantd.command_result_text('forward', {'accepted': False, 'reason': 'robot is sitting'})
        self.assertIn('robot is sitting', refused)
        self.assertNotEqual(refused, '开始前进')

    def test_status_questions_use_measured_state(self):
        class Status:
            def answer(self, command):
                return {'temperature': '我的主板现在大约 53 摄氏度。',
                        'voltage': '我的电池电压现在是 7.6 伏。'}[command]

        server = assistantd.AssistantServer('/tmp/unused-assistant.sock', {}, status=Status())
        self.assertEqual(server.local_answer('鸭子，你现在多少度呀'), '我的主板现在大约 53 摄氏度。')
        self.assertEqual(server.local_answer('你的电压是多少'), '我的电池电压现在是 7.6 伏。')
        self.assertIsNone(server.local_answer('天空为什么是蓝色的'))

    def test_volume_commands_adjust_bounded_runtime_gain(self):
        server = assistantd.AssistantServer('/tmp/unused-assistant.sock', {'playback_gain': 0.25})
        self.assertEqual(server.local_answer('声音响一点'), '音量已调到 30%。')
        self.assertEqual(server.playback_gain(), 0.3)
        self.assertEqual(server.local_answer('声音轻一点'), '音量已调到 25%。')
        self.assertEqual(server.playback_gain(), 0.25)
        for _ in range(20):
            server.adjust_volume('volume_up')
        self.assertEqual(server.playback_gain(), 1.0)
        self.assertEqual(server.adjust_volume('volume_up'), '已经是最大音量了。')
        for _ in range(20):
            server.adjust_volume('volume_down')
        self.assertEqual(server.playback_gain(), assistantd.MIN_PLAYBACK_GAIN)
        self.assertEqual(server.adjust_volume('volume_down'), '已经是最小音量了。')

    def test_analysis_questions_use_guarded_agent(self):
        class Analyzer:
            def ask(self, text):
                return 'Agent：' + text

        server = assistantd.AssistantServer('/tmp/unused-assistant.sock', {}, status=object(), analyzer=Analyzer())
        self.assertEqual(server.analysis_answer('现在整机状态怎么样'), 'Agent：现在整机状态怎么样')
        self.assertIsNone(server.analysis_answer('天空为什么是蓝色的'))

    def test_volume_query_reads_current_gain_without_changing_it(self):
        server = assistantd.AssistantServer('/tmp/unused-assistant.sock', {'playback_gain': 0.25})
        self.assertEqual(server.local_answer('现在的音量是多少'), '我现在的语音音量是 25%。')
        self.assertEqual(server.playback_gain(), 0.25)

    def test_volume_set_updates_current_gain_and_query(self):
        server = assistantd.AssistantServer('/tmp/unused-assistant.sock', {'playback_gain': 0.25})
        self.assertEqual(server.local_answer('音量调到50%'), '音量已调到 50%。')
        self.assertEqual(server.playback_gain(), 0.5)
        self.assertEqual(server.local_answer('现在的音量是多少'), '我现在的语音音量是 50%。')
        self.assertEqual(server.local_answer('音量调到0%'), '语音音量可以调到 5% 到 100%。')
        self.assertEqual(server.playback_gain(), 0.5)

    def test_wifi_query_reads_current_ssid(self):
        server = assistantd.AssistantServer('/tmp/unused-assistant.sock', {})
        result = unittest.mock.Mock(stdout='no:Other:wlan0\nyes:Eva:wlan0\n')
        with patch.object(assistantd.subprocess, 'run', return_value=result) as run:
            self.assertEqual(server.local_answer('现在连接的WiFi是哪一个'), '当前连接的 Wi-Fi 是 Eva。')
            run.assert_called_once_with(['nmcli', '-t', '-f', 'ACTIVE,SSID,DEVICE', 'dev', 'wifi'],
                                        capture_output=True, text=True, timeout=5, check=False)

    def test_deepseek_server_uses_local_transcript_without_remote_asr(self):
        class TextSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.heard = None

            def ask(self, *args):
                raise AssertionError('PCM unexpectedly went through remote ASR')

            def ask_text(self, heard, on_audio, on_text, cancel):
                self.heard = heard
                on_audio(b'pcm')
                on_text('回答')
                self.called.set()

        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'assistant.sock')
            session = TextSession()
            server = assistantd.AssistantServer(
                path, {'api_key': 'secret', 'provider': 'deepseek'},
                session_factory=lambda *args: session, playback=lambda active: None)
            with patch.object(assistantd, 'PcmPlayer', return_value=FakePlayer()):
                server.start()
                accepted = threading.Thread(target=lambda: server.handle(server.server.accept()[0]))
                accepted.start()
                client = AssistantClient(path)
                client.submit(b'\x00' * 4, text='你的电压是多少')
                self.assertTrue(session.called.wait(2))
                accepted.join(timeout=2)
                client.close()
                server.close()
            self.assertEqual(session.heard, '你的电压是多少')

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

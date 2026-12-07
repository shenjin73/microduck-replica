import argparse
import array
import base64
import json
import logging
import math
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import threading
import time

from assistant_realtime import RealtimeSession, pcm48k_stereo_to_16k_mono
from robot_voice import DEFAULT_PRESET, PRESETS, RobotVoice

from self_status import (SelfStatus, TEMPERATURE, VOLTAGE, VOLUME_DOWN, VOLUME_UP, VOLUME_QUERY, VOLUME_SET,
                         WIFI_QUERY, self_command, volume_percent)
from analyzer_client import AnalyzerClient, should_analyze

LOG = logging.getLogger('assistantd')
MAX_REQUEST = 12 * 1024 * 1024
MIN_PLAYBACK_GAIN = 0.05
VOLUME_STEP = 0.05
PREBUFFER_MS = 100
ALSA_BUFFER_MS = 200


def scale_pcm(data, gain):
    if not 0 < gain <= 1 or len(data) % 2:
        raise ValueError('invalid playback gain or PCM data')
    samples = array.array('h')
    samples.frombytes(data)
    if sys.byteorder != 'little':
        samples.byteswap()
    scaled = array.array('h', (max(-32768, min(32767, round(sample * gain))) for sample in samples))
    if sys.byteorder != 'little':
        scaled.byteswap()
    return scaled.tobytes()


class PcmPlayer:
    def __init__(self, device='plughw:CARD=aic3104,DEV=0', gain=1.0, robot_effect=False,
                 robot_preset=DEFAULT_PRESET, voice_pitch=None,
                 prebuffer_ms=PREBUFFER_MS, buffer_ms=ALSA_BUFFER_MS):
        self.device = device
        self.gain = gain
        self.prebuffer_ms = min(500, max(0, int(prebuffer_ms)))
        self.buffer_ms = min(1000, max(80, int(buffer_ms)))
        preset = None
        if robot_effect:
            preset = robot_preset if isinstance(robot_preset, str) and robot_preset in PRESETS else DEFAULT_PRESET
            self.fx = RobotVoice(preset)
        else:
            self.fx = None
        if voice_pitch is None:
            voice_pitch = PRESETS[preset]['pitch'] if preset else 1.0
        try:
            voice_pitch = float(voice_pitch)
        except (TypeError, ValueError):
            voice_pitch = 1.0
        # aplay gets the same 24 kHz samples at a slightly higher rate: pitch
        # and speed rise together, which is what keeps the voice from sounding
        # like a human reading a line.
        self.voice_pitch = min(1.6, max(0.75, voice_pitch))
        self.rate = int(round(24000 * self.voice_pitch))
        self.prebuffer_bytes = int(self.rate * self.prebuffer_ms / 1000) * 2
        self.proc = None
        self.pending = bytearray()
        self.created_at = time.monotonic()

    def _start(self):
        self.proc = subprocess.Popen([
            'aplay', '-q', '-D', self.device, '-t', 'raw', '-f', 'S16_LE',
            '-c', '1', '-r', str(self.rate),
            f'--buffer-time={self.buffer_ms * 1000}', '--period-time=20000',
        ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        LOG.info('speaker playback started %.0f ms after dispatch; prebuffer=%d ms, alsa_buffer=%d ms',
                 (time.monotonic() - self.created_at) * 1000, self.prebuffer_ms, self.buffer_ms)

    def _write(self, data):
        view = memoryview(data)
        while view:
            if self.proc.poll() is not None:
                raise RuntimeError(f'speaker exited with status {self.proc.returncode}')
            _, ready, _ = select.select([], [self.proc.stdin], [], 1)
            if not ready:
                raise RuntimeError('speaker write timeout')
            count = os.write(self.proc.stdin.fileno(), view[:4096])
            view = view[count:]

    def write(self, data):
        if not data:
            return
        data = scale_pcm(data, self.gain)
        if self.fx is not None:
            data = self.fx.process(data)
        if self.proc is None:
            self.pending.extend(data)
            if len(self.pending) < self.prebuffer_bytes:
                return
            data = bytes(self.pending)
            self.pending.clear()
            self._start()
        self._write(data)

    def close(self, drain=False):
        if self.proc is None and drain and self.pending:
            try:
                data = bytes(self.pending)
                self.pending.clear()
                self._start()
                self._write(data)
            except (OSError, RuntimeError):
                LOG.exception('failed to flush the final audio buffer')
        self.pending.clear()
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if drain:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)


def playback_control(active, path='/run/duck-echo/control.sock'):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1)
        client.connect(path)
        request = {'method': 'playback', 'active': bool(active)}
        client.sendall((json.dumps(request) + '\n').encode())
        response = json.loads(client.recv(8192))
        if response.get('ok') is not True:
            raise RuntimeError(str(response.get('error') or 'playback control refused'))


def voice_command(name, path='/run/duck-echo/control.sock'):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect(path)
        request = {'method': 'command', 'name': name}
        client.sendall((json.dumps(request) + '\n').encode())
        response = json.loads(client.recv(8192))
        if 'result' not in response:
            raise RuntimeError(str(response.get('error') or 'voice command refused'))
        return response['result']


def command_result_text(command, result):
    if result.get('accepted') is not True:
        reason = str(result.get('reason') or '当前状态不允许')[:80]
        return '这次没做成：' + reason
    if command == 'stand':
        return '我已经站着了' if result.get('changed') is False else '正在站起来'
    if command == 'sit':
        return '我已经坐着了' if result.get('changed') is False else '正在坐下'
    return {
        'forward': '开始前进', 'backward': '开始后退', 'stop': '已停止',
        'turn_left': '向左转', 'turn_right': '向右转', 'head_up': '抬头',
        'look_left': '看向左边', 'look_right': '看向右边', 'mouth_open': '张嘴',
        'chirp': '叫一声', 'chirp_twice': '叫两声',
    }.get(command, '动作已执行')


class AssistantServer:
    def __init__(self, path, config, session_factory=None, playback=playback_control, status=None, analyzer=None):
        self.path = Path(path)
        self.config = config
        self.session_factory = session_factory
        self.playback = playback
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.volume_lock = threading.Lock()
        if status is None:
            from voice_commands import RobotClient
            status = SelfStatus(RobotClient())
        self.status = status
        self.analyzer = analyzer or AnalyzerClient()
        self.current_cancel = None
        self.server = None

    def playback_gain(self):
        with self.volume_lock:
            value = self.config.get('playback_gain', 1.0)
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not math.isfinite(value) or not 0 < value <= 1):
                value = 1.0
            return float(value)

    def adjust_volume(self, command):
        with self.volume_lock:
            value = self.config.get('playback_gain', 1.0)
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not math.isfinite(value) or not 0 < value <= 1):
                value = 1.0
            updated = (min(1.0, value + VOLUME_STEP) if command == VOLUME_UP
                       else max(MIN_PLAYBACK_GAIN, value - VOLUME_STEP))
            updated = round(updated, 2)
            if updated == value:
                return '已经是最大音量了。' if command == VOLUME_UP else '已经是最小音量了。'
            self.config['playback_gain'] = updated
            return f'音量已调到 {round(updated * 100)}%。'

    def set_volume(self, text):
        value = volume_percent(text)
        if value is None:
            return '我没听清要调到百分之多少。'
        if not MIN_PLAYBACK_GAIN <= value / 100 <= 1.0:
            return '语音音量可以调到 5% 到 100%。'
        with self.volume_lock:
            self.config['playback_gain'] = value / 100
        return f'音量已调到 {value}%。'

    def current_wifi(self):
        try:
            result = subprocess.run(['nmcli', '-t', '-f', 'ACTIVE,SSID,DEVICE', 'dev', 'wifi'],
                                    capture_output=True, text=True, timeout=5, check=False)
            for line in result.stdout.splitlines():
                if line.startswith('yes:'):
                    ssid, _device = line.split(':', 1)[1].rsplit(':', 1)
                    return f'当前连接的 Wi-Fi 是 {ssid}。'
            return '现在没有连接 Wi-Fi。'
        except (OSError, subprocess.TimeoutExpired):
            return '我现在读不到 Wi-Fi 连接状态。'

    def local_answer(self, heard):
        command = self_command(heard)
        if command in (TEMPERATURE, VOLTAGE):
            answer = self.status.answer(command)
        elif command in (VOLUME_UP, VOLUME_DOWN):
            answer = self.adjust_volume(command)
        elif command == VOLUME_SET:
            answer = self.set_volume(heard)
        elif command == VOLUME_QUERY:
            answer = f'我现在的语音音量是 {round(self.playback_gain() * 100)}%。'
        elif command == WIFI_QUERY:
            answer = self.current_wifi()
        else:
            return None
        LOG.info('local self-status command: %s', command)
        return answer

    def analysis_answer(self, heard):
        if not should_analyze(heard):
            return None
        try:
            return self.analyzer.ask(heard)
        except (OSError, RuntimeError, ValueError) as exc:
            LOG.warning('analyzer unavailable: %s', exc)
            return '排障分析现在不可用，请稍后再试。'

    def cancel(self):
        with self.lock:
            current = self.current_cancel
        if current is not None:
            current.set()

    def _read_request(self, client):
        data = bytearray()
        while b'\n' not in data:
            block = client.recv(min(65536, MAX_REQUEST + 1 - len(data)))
            if not block:
                break
            data.extend(block)
            if len(data) > MAX_REQUEST:
                raise ValueError('request too large')
        request = json.loads(data)
        if not isinstance(request, dict):
            raise ValueError('request must be an object')
        return request

    def _worker(self, client, pcm, transcript=None):
        player = PcmPlayer(gain=self.playback_gain(),
                           robot_effect=self.config.get('robot_effect') is True,
                           robot_preset=self.config.get('robot_preset') or DEFAULT_PRESET,
                           voice_pitch=self.config.get('voice_pitch'),
                           prebuffer_ms=self.config.get('prebuffer_ms', PREBUFFER_MS),
                           buffer_ms=self.config.get('buffer_ms', ALSA_BUFFER_MS))
        playing = False
        try:
            factory = self.session_factory
            if factory is None:
                if self.config.get('provider') == 'deepseek':
                    from deepseek_session import DeepSeekSession
                    factory = DeepSeekSession
                else:
                    factory = RealtimeSession
            voice = self.config.get('voice_id')
            if self.config.get('provider') == 'deepseek':
                session = factory(self.config['api_key'], voice or 'stella')
            else:
                session = factory(self.config['api_key'], voice or 'zh_female_vv_jupiter_bigtts')

            if self.config.get('provider') == 'deepseek':
                def local_command(heard):
                    from voice_commands import parse_command
                    command = parse_command(heard, 1.0)
                    if command is None:
                        return False
                    result = voice_command(command)
                    LOG.info('ASR local command %s accepted=%s', command, result.get('accepted'))
                    client.sendall((json.dumps({'ok': True, 'event': 'command',
                                                'command': command, 'result': result}, ensure_ascii=False) + '\n').encode())
                    return True
                session.command_handler = local_command

                def semantic_command(command):
                    result = voice_command(command)
                    LOG.info('LLM semantic command %s accepted=%s', command, result.get('accepted'))
                    client.sendall((json.dumps({'ok': True, 'event': 'command',
                                                'command': command, 'result': result}, ensure_ascii=False) + '\n').encode())
                    return command_result_text(command, result)
                session.semantic_handler = semantic_command
            session.local_answer_handler = self.local_answer
            session.analysis_handler = self.analysis_answer

            def audio(data):
                nonlocal playing
                player.gain = self.playback_gain()
                if not playing:
                    self.playback(True)
                    playing = True
                player.write(data)

            def text(data):
                client.sendall((json.dumps({'ok': True, 'event': 'transcript', 'text': data}, ensure_ascii=False) + '\n').encode())

            with self.lock:
                cancel = self.current_cancel
            if transcript is not None and self.config.get('provider') == 'deepseek':
                session.ask_text(transcript, audio, text, cancel)
            else:
                session.ask(pcm, audio, text, cancel)
            client.sendall(b'{"ok":true,"event":"done"}\n')
        except Exception as error:
            try:
                client.sendall((json.dumps({'ok': False, 'event': 'error',
                                            'error': str(error)[:350]}, ensure_ascii=False) + '\n').encode())
            except OSError:
                pass
        finally:
            if playing:
                try:
                    self.playback(False)
                except Exception:
                    LOG.exception('failed to resume microphone')
            player.close(drain=playing)
            client.close()

    def handle(self, client):
        try:
            request = self._read_request(client)
            op = request.get('op')
            if op == 'cancel' and set(request) == {'op'}:
                self.cancel()
                client.sendall(b'{"ok":true,"event":"cancelled"}\n')
                client.close()
                return
            if op != 'ask' or not set(request) <= {'op', 'pcm_b64', 'text'} or 'pcm_b64' not in request:
                raise ValueError('expected ask with pcm_b64 and optional text')
            transcript = request.get('text')
            if transcript is not None and (not isinstance(transcript, str)
                                           or not transcript.strip() or len(transcript) > 1000):
                raise ValueError('invalid local transcript')
            pcm = pcm48k_stereo_to_16k_mono(base64.b64decode(request['pcm_b64'], validate=True))
            self.cancel()
            with self.lock:
                self.current_cancel = threading.Event()
            client.sendall(b'{"ok":true,"event":"started"}\n')
            self._worker(client, pcm, transcript)
        except Exception as error:
            try:
                client.sendall((json.dumps({'ok': False, 'event': 'error',
                                            'error': str(error)[:350]}, ensure_ascii=False) + '\n').encode())
            except OSError:
                pass
            client.close()

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.path.unlink()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self.server.listen(4)
        self.server.settimeout(1)

    def run(self):
        self.start()
        while not self.stop.is_set():
            try:
                client, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self.handle, args=(client,), daemon=True)
            thread.start()
        self.cancel()

    def close(self):
        self.stop.set()
        self.cancel()
        if self.server is not None:
            self.server.close()
        self.path.unlink(missing_ok=True)


def load_config(path):
    config = {}
    if path and Path(path).is_file():
        config = json.loads(Path(path).read_text(encoding='utf-8'))
    if not config.get('api_key'):
        if config.get('provider') == 'deepseek':
            config['api_key'] = os.environ.get('DEEPSEEK_API_KEY', '')
        else:
            config['api_key'] = os.environ.get('DOUBAO_VOICE_API_KEY', '')
    return config


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket', default='/run/microduck-assistant/control.sock')
    parser.add_argument('--config', default='/etc/microduck/assistant.json')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    server = AssistantServer(args.socket, load_config(args.config))
    try:
        server.run()
    finally:
        server.close()


if __name__ == '__main__':
    main()

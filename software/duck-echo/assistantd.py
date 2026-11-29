import argparse
import array
import base64
import json
import logging
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import threading

from assistant_realtime import RealtimeSession, pcm48k_stereo_to_16k_mono
from robot_voice import RobotVoice

LOG = logging.getLogger('assistantd')
MAX_REQUEST = 12 * 1024 * 1024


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
    def __init__(self, device='plughw:CARD=aic3104,DEV=0', gain=1.0, robot_effect=False):
        self.device = device
        self.gain = gain
        self.fx = RobotVoice('standard') if robot_effect else None
        self.proc = None

    def write(self, data):
        if not data:
            return
        data = scale_pcm(data, self.gain)
        if self.fx is not None:
            data = self.fx.process(data)
        if self.proc is None:
            self.proc = subprocess.Popen([
                'aplay', '-q', '-D', self.device, '-t', 'raw', '-f', 'S16_LE',
                '-c', '1', '-r', '24000', '--buffer-time=120000', '--period-time=20000',
            ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        view = memoryview(data)
        while view:
            _, ready, _ = select.select([], [self.proc.stdin], [], 1)
            if not ready:
                raise RuntimeError('speaker write timeout')
            count = os.write(self.proc.stdin.fileno(), view[:4096])
            view = view[count:]

    def close(self, drain=False):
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
        return '动作未执行：' + reason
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
    def __init__(self, path, config, session_factory=None, playback=playback_control):
        self.path = Path(path)
        self.config = config
        self.session_factory = session_factory
        self.playback = playback
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.current_cancel = None
        self.server = None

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

    def _worker(self, client, pcm):
        player = PcmPlayer(gain=self.config.get('playback_gain', 1.0),
                           robot_effect=self.config.get('robot_effect') is True)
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

            def audio(data):
                nonlocal playing
                if not playing:
                    self.playback(True)
                    playing = True
                player.write(data)

            def text(data):
                client.sendall((json.dumps({'ok': True, 'event': 'transcript', 'text': data}, ensure_ascii=False) + '\n').encode())

            with self.lock:
                cancel = self.current_cancel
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
            if op != 'ask' or set(request) != {'op', 'pcm_b64'}:
                raise ValueError('expected ask with pcm_b64')
            pcm = pcm48k_stereo_to_16k_mono(base64.b64decode(request['pcm_b64'], validate=True))
            self.cancel()
            with self.lock:
                self.current_cancel = threading.Event()
            client.sendall(b'{"ok":true,"event":"started"}\n')
            self._worker(client, pcm)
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

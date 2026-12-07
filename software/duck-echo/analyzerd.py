import argparse
import json
import logging
import os
from pathlib import Path
import socket
import threading
import time

from analyzer_client import mentioned_servo_ids, servo_action_requested
from analyzer_tools import DuckTools, SERVO_IDS, ToolError, tool_schemas
from deepseek_session import DeepSeekSession


LOG = logging.getLogger('microduck-analyzer')
MAX_REQUEST = 16384
SYSTEM = (
    '你是机器鸭的排障 Agent。只能使用当前提供的白名单工具获取真实状态，不得编造读数或执行结果。'
    '默认只读。只有用户当前明确要求某颗舵机转动时，才调用 nudge_servo_and_restore；'
    '询问状态、原因、是否卡住、不要动或假设性问题都不得调用动作工具。'
    '动作工具只允许指定合法舵机编号和方向，不得自行增加角度、速度或其他参数。'
    '工具拒绝或读取失败时如实说明；结果含 error 时必须带上其中的具体原因。'
    '回答使用简短中文，一到三句，不讲谜语，不使用Markdown。'
    '如果工具结果已经包含足够信息，直接总结，不重复调用相同工具。'
)


class Analyzer:
    def __init__(self, llm, tools=None):
        self.llm = llm
        self.tools = tools or DuckTools()
        self.action_lock = threading.Lock()
        self.action_cache = None

    def ask(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 1000:
            raise ValueError('invalid analysis question')
        allow_action = servo_action_requested(text)
        mentioned = mentioned_servo_ids(text)
        expected_sid = mentioned[0] if len(mentioned) == 1 else None
        if allow_action and expected_sid not in SERVO_IDS:
            return '请指定一颗有效舵机：10到14、20到24或30到34号；一次只能操作一颗。'
        if not allow_action:
            return self._ask(text, False, expected_sid)
        key = (expected_sid, text.strip())
        with self.action_lock:
            now = time.monotonic()
            if self.action_cache is not None:
                cached_key, cached_at, cached_answer = self.action_cache
                if cached_key == key and now - cached_at < 60:
                    LOG.info('duplicate servo action coalesced: %s', expected_sid)
                    return cached_answer
            answer = self._ask(text, True, expected_sid)
            self.action_cache = (key, time.monotonic(), answer)
            return answer

    def _ask(self, text, allow_action, expected_sid):
        action_used = False
        messages = [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': text.strip()}]
        for _ in range(4):
            message = self.llm._complete(messages, tools=tool_schemas())
            if not isinstance(message, dict):
                raise RuntimeError('invalid model message')
            calls = message.get('tool_calls') or []
            if not calls:
                answer = message.get('content')
                if not isinstance(answer, str) or not answer.strip():
                    raise RuntimeError('empty analyzer answer')
                return answer.strip()
            if len(calls) > 2:
                raise ToolError('每轮最多调用两个工具')
            messages.append(message)
            for call in calls:
                function = call.get('function') if isinstance(call, dict) else None
                name = function.get('name') if isinstance(function, dict) else None
                LOG.info('tool call: %s', name)
                try:
                    arguments = json.loads(function.get('arguments', '{}'))
                    if (name in ('get_servo_status', 'nudge_servo_and_restore') and expected_sid is not None
                            and arguments.get('servo_id') != expected_sid):
                        raise ToolError(f'工具编号与用户指定的 {expected_sid} 号不一致，已拒绝')
                    if name == 'nudge_servo_and_restore':
                        if action_used:
                            raise ToolError('一次提问只允许一个舵机动作')
                        action_used = True
                    result = self.tools.execute(name, arguments, allow_action=allow_action)
                except (ToolError, ValueError, TypeError, json.JSONDecodeError) as exc:
                    result = {'ok': False, 'error': str(exc)}
                if isinstance(result, dict) and result.get('error'):
                    LOG.warning('tool %s failed: %s', name, result['error'])
                messages.append({'role': 'tool', 'tool_call_id': str(call.get('id') or ''),
                                 'content': json.dumps(result, ensure_ascii=False)})
        raise ToolError('工具调用超过四轮，已停止')


class AnalyzerServer:
    def __init__(self, path, analyzer):
        self.path = Path(path)
        self.analyzer = analyzer
        self.server = None
        self.stop = threading.Event()

    def handle(self, client):
        try:
            data = bytearray()
            while b'\n' not in data:
                block = client.recv(min(4096, MAX_REQUEST + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
                if len(data) > MAX_REQUEST:
                    raise ValueError('request too large')
            request = json.loads(data)
            if not isinstance(request, dict) or set(request) != {'op', 'text'} or request.get('op') != 'analyze':
                raise ValueError('expected analyze with text')
            answer = self.analyzer.ask(request.get('text'))
            response = {'ok': True, 'text': answer}
        except Exception as exc:
            LOG.warning('analysis request failed: %s', exc)
            response = {'ok': False, 'error': str(exc)[:350]}
        try:
            client.sendall((json.dumps(response, ensure_ascii=False) + '\n').encode())
        finally:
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
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def close(self):
        self.stop.set()
        if self.server is not None:
            self.server.close()
        self.path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket', default='/run/microduck-analyzer/control.sock')
    parser.add_argument('--config', default='/etc/microduck/assistant.json')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    api_key = config.get('api_key') or os.environ.get('DEEPSEEK_API_KEY', '')
    server = AnalyzerServer(args.socket, Analyzer(DeepSeekSession(api_key)))
    try:
        server.run()
    finally:
        server.close()


if __name__ == '__main__':
    main()

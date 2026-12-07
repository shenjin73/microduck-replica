import tempfile
import unittest
from pathlib import Path

from analyzer_client import AnalyzerClient
from analyzerd import Analyzer, AnalyzerServer


def call(name, arguments='{}', call_id='call-1'):
    return {'role': 'assistant', 'content': None,
            'tool_calls': [{'id': call_id, 'type': 'function',
                            'function': {'name': name, 'arguments': arguments}}]}


def answer(text):
    return {'role': 'assistant', 'content': text}


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def _complete(self, messages, tools=None):
        self.requests.append((list(messages), tools))
        return self.replies.pop(0)


class FakeTools:
    def __init__(self):
        self.calls = []

    def execute(self, name, arguments, allow_action=False):
        self.calls.append((name, arguments, allow_action))
        if name == 'nudge_servo_and_restore' and not allow_action:
            return {'ok': False, 'error': '动作已拒绝'}
        return {'ok': True, 'servo_id': arguments.get('servo_id')}


class AnalyzerTests(unittest.TestCase):
    def test_read_tool_result_is_used_for_answer(self):
        llm = FakeLLM([call('get_health'), answer('当前电压 7.4 伏，状态正常。')])
        tools = FakeTools()
        result = Analyzer(llm, tools).ask('电压正常吗')
        self.assertEqual(result, '当前电压 7.4 伏，状态正常。')
        self.assertEqual(tools.calls, [('get_health', {}, False)])

    def test_explicit_servo_action_allows_only_action_tool(self):
        llm = FakeLLM([call('nudge_servo_and_restore', '{"servo_id":11}'), answer('已转动并恢复。')])
        tools = FakeTools()
        result = Analyzer(llm, tools).ask('转动11号舵机')
        self.assertEqual(result, '已转动并恢复。')
        self.assertEqual(tools.calls[0], ('nudge_servo_and_restore', {'servo_id': 11}, True))

    def test_invalid_or_ambiguous_id_never_reaches_model_or_tools(self):
        for text in ('转动1号舵机', '转动11号和12号舵机', '转动舵机'):
            llm = FakeLLM([])
            tools = FakeTools()
            result = Analyzer(llm, tools).ask(text)
            self.assertIn('请指定一颗有效舵机', result)
            self.assertEqual(llm.requests, [])
            self.assertEqual(tools.calls, [])

    def test_model_cannot_change_the_requested_id(self):
        llm = FakeLLM([call('nudge_servo_and_restore', '{"servo_id":10}'), answer('编号不一致，未执行。')])
        tools = FakeTools()
        self.assertEqual(Analyzer(llm, tools).ask('转动11号舵机'), '编号不一致，未执行。')
        self.assertEqual(tools.calls, [])

    def test_chinese_servo_number_is_accepted(self):
        llm = FakeLLM([call('nudge_servo_and_restore', '{"servo_id":11}'), answer('已恢复。')])
        tools = FakeTools()
        self.assertEqual(Analyzer(llm, tools).ask('转动十一号舵机'), '已恢复。')
        self.assertEqual(tools.calls[0][1], {'servo_id': 11})

    def test_negated_action_is_not_allowed(self):
        llm = FakeLLM([call('nudge_servo_and_restore', '{"servo_id":11}'), answer('不会转动。')])
        tools = FakeTools()
        self.assertEqual(Analyzer(llm, tools).ask('不要转动11号舵机'), '不会转动。')
        self.assertFalse(tools.calls[0][2])

    def test_one_question_cannot_execute_two_actions(self):
        llm = FakeLLM([
            call('nudge_servo_and_restore', '{"servo_id":11}', 'a'),
            call('nudge_servo_and_restore', '{"servo_id":12}', 'b'),
            answer('只执行了一次。'),
        ])
        tools = FakeTools()
        self.assertEqual(Analyzer(llm, tools).ask('转动11号舵机'), '只执行了一次。')
        self.assertEqual(len(tools.calls), 1)
        self.assertEqual(tools.calls[0][2], True)


    def test_duplicate_action_request_reuses_first_real_result(self):
        llm = FakeLLM([call('nudge_servo_and_restore', '{"servo_id":11}'), answer('11号已恢复。')])
        tools = FakeTools()
        analyzer = Analyzer(llm, tools)
        self.assertEqual(analyzer.ask('转动11号舵机'), '11号已恢复。')
        self.assertEqual(analyzer.ask('转动11号舵机'), '11号已恢复。')
        self.assertEqual(len(tools.calls), 1)
        self.assertEqual(len(llm.requests), 2)


class ServerTests(unittest.TestCase):
    def test_unix_socket_round_trip(self):
        class FakeAnalyzer:
            def ask(self, text):
                return '分析：' + text

        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'analyzer.sock')
            server = AnalyzerServer(path, FakeAnalyzer())
            server.start()
            import threading
            accepted = threading.Thread(target=lambda: server.handle(server.server.accept()[0]))
            accepted.start()
            try:
                client = AnalyzerClient(path, timeout=2)
                self.assertEqual(client.ask('状态怎么样'), '分析：状态怎么样')
            finally:
                server.close()
                accepted.join(timeout=2)


if __name__ == '__main__':
    unittest.main()

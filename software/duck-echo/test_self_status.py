import unittest

import self_status as status


class SelfCommandTests(unittest.TestCase):
    def test_temperature_questions(self):
        for text in ('鸭子，你现在多少度呀', '你的温度是多少', '主板温度多少', '你现在多热'):
            self.assertEqual(status.self_command(text), status.TEMPERATURE, text)

    def test_voltage_questions(self):
        for text in ('你的电压是多少', '鸭子，电池电压多少呀', '现在电压几伏'):
            self.assertEqual(status.self_command(text), status.VOLTAGE, text)

    def test_volume_commands(self):
        for text in ('声音响一点', '音量大一点', '把声音调高'):
            self.assertEqual(status.self_command(text), status.VOLUME_UP, text)
        for text in ('声音轻一点', '音量小一点', '把音量降低'):
            self.assertEqual(status.self_command(text), status.VOLUME_DOWN, text)

    def test_analysis_questions_are_not_fixed_value_answers(self):
        for text in ('电压正常吗', '电压为什么下降', '主板温度正常吗', '整机状态怎么样'):
            self.assertIsNone(status.self_command(text), text)

    def test_volume_set(self):
        for text in ('音量调到50%', '把声音设为百分之五十', '音量调成50'):
            self.assertEqual(status.self_command(text), status.VOLUME_SET, text)
            self.assertEqual(status.volume_percent(text), 50, text)

    def test_volume_query(self):
        for text in ('现在的音量是多少', '当前音量多少', '声音现在多大'):
            self.assertEqual(status.self_command(text), status.VOLUME_QUERY, text)

    def test_wifi_query(self):
        for text in ('现在连接的WiFi是哪一个', '当前无线网是什么', 'WiFi SSID 是什么'):
            self.assertEqual(status.self_command(text), status.WIFI_QUERY, text)
        self.assertIsNone(status.self_command('WiFi 密码是多少'))

    def test_unrelated_or_negated_speech_is_not_a_self_command(self):
        for text in ('今天多少度', '外面温度多少', '不要调大声音', '你的速度是多少', None):
            self.assertIsNone(status.self_command(text), text)


class FakeRobot:
    def __init__(self, health=None, error=None):
        self.health, self.error = health, error
        self.calls = []

    def call(self, method):
        self.calls.append(method)
        if self.error is not None:
            raise self.error
        return self.health


class StatusAnswerTests(unittest.TestCase):
    def test_temperature_uses_actual_health_value(self):
        robot = FakeRobot({'cpu_temp_c': 52.6})
        self.assertEqual(status.SelfStatus(robot).answer(status.TEMPERATURE),
                         '我的主板现在大约 53 摄氏度。')
        self.assertEqual(robot.calls, ['robot.health'])

    def test_voltage_uses_actual_battery_value(self):
        robot = FakeRobot({'battery': {'volts': 7.64, 'percent': 65}})
        self.assertEqual(status.SelfStatus(robot).answer(status.VOLTAGE),
                         '我的电池电压现在是 7.6 伏。')

    def test_missing_invalid_and_failed_readings_are_honest(self):
        for health in ({}, {'cpu_temp_c': True}, {'cpu_temp_c': float('nan')}):
            answer = status.status_answer(status.TEMPERATURE, health)
            self.assertEqual(answer, '我现在读不到主板温度。')
        for health in ({}, {'battery': {}}, {'battery': {'volts': '7.6'}}):
            answer = status.status_answer(status.VOLTAGE, health)
            self.assertEqual(answer, '我现在读不到电池电压。')
        robot = FakeRobot(error=OSError('offline'))
        self.assertEqual(status.SelfStatus(robot).answer(status.VOLTAGE), '我现在读不到电池电压。')


if __name__ == '__main__':
    unittest.main()

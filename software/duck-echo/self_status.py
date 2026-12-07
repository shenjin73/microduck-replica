"""Local, deterministic answers about the duck's own measured state."""
import math
import re

TEMPERATURE = 'temperature'
VOLTAGE = 'voltage'
VOLUME_UP = 'volume_up'
VOLUME_DOWN = 'volume_down'
VOLUME_QUERY = 'volume_query'
VOLUME_SET = 'volume_set'
WIFI_QUERY = 'wifi_query'


def volume_percent(text):
    if not isinstance(text, str):
        return None
    normalized = re.sub(r'[\s，。！？!?、呀啊呢吧]', '', text)
    match = re.search(r'(?:调到|调成|设为|设置为|改成)(?:百分之)?([0-9]{1,3}|[零一二两三四五六七八九十百]{1,4})',
                      normalized)
    if match is None:
        return None
    value = match.group(1)
    if value.isdigit():
        return int(value)
    if value == '一百':
        return 100
    digits = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
              '六': 6, '七': 7, '八': 8, '九': 9}
    if '十' in value:
        left, right = value.split('十', 1)
        if (left and left not in digits) or (right and right not in digits):
            return None
        return (digits[left] if left else 1) * 10 + (digits[right] if right else 0)
    return digits.get(value)


def self_command(text):
    if not isinstance(text, str) or any(word in text for word in ('不要', '别', '不')):
        return None
    normalized = re.sub(r'[\s，。！？!?、呀啊呢吧]', '', text)
    analysis = any(word in normalized for word in ('正常', '异常', '为什么', '怎么', '掉压', '分析', '状态'))
    if '电压' in normalized and not analysis:
        return VOLTAGE
    own_state = any(word in normalized for word in ('你', '鸭子', '鸭鸭', '主板', '机身', '自己'))
    if ('温度' in normalized and not analysis
            and not any(word in normalized for word in ('天气', '外面', '室外', '气温'))):
        return TEMPERATURE
    if own_state and any(word in normalized for word in ('多少度', '几度', '多热')):
        return TEMPERATURE
    if '声音' in normalized or '音量' in normalized:
        if volume_percent(normalized) is not None:
            return VOLUME_SET
        if any(word in normalized for word in ('响一点', '大一点', '高一点', '调大', '调高', '提高', '增大')):
            return VOLUME_UP
        if any(word in normalized for word in ('轻一点', '小一点', '低一点', '调小', '调低', '降低', '减小')):
            return VOLUME_DOWN
        if any(word in normalized for word in ('多少', '多大', '当前', '现在')):
            return VOLUME_QUERY
    wifi = normalized.lower()
    if (any(word in wifi for word in ('wifi', 'wi-fi', '无线网', '无线网络'))
            and any(word in wifi for word in ('哪个', '什么', 'ssid', '当前', '现在'))):
        return WIFI_QUERY
    return None


def _number(value, low, high):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and low <= value <= high)


def status_answer(command, health):
    if not isinstance(health, dict):
        health = {}
    if command == TEMPERATURE:
        value = health.get('cpu_temp_c')
        if not _number(value, -40, 150):
            return '我现在读不到主板温度。'
        return f'我的主板现在大约 {value:.0f} 摄氏度。'
    if command == VOLTAGE:
        battery = health.get('battery')
        value = battery.get('volts') if isinstance(battery, dict) else None
        if not _number(value, 0, 30):
            return '我现在读不到电池电压。'
        return f'我的电池电压现在是 {value:.1f} 伏。'
    return None


class SelfStatus:
    def __init__(self, robot):
        self.robot = robot

    def answer(self, command):
        if command not in (TEMPERATURE, VOLTAGE):
            return None
        try:
            return status_answer(command, self.robot.call('robot.health'))
        except (OSError, RuntimeError, ValueError):
            return '我现在读不到主板温度。' if command == TEMPERATURE else '我现在读不到电池电压。'

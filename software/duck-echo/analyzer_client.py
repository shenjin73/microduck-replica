import json
import re
import socket


ANALYSIS_WORDS = ('分析', '检查', '怎么样', '正常', '异常', '故障', '为什么', '哪个', '哪颗',
                  '状态', '在线', '最热', '最高', '掉压', '报错', '排障')
STATE_WORDS = ('整机', '整肌', '舵机', '电压', '温度', '服务', '设备', 'imu', '摄像头', 'tof', '主板')
SERVO_ACTION = re.compile(r'转动|转一转|转一下|动一动|动一下|活动一下')


def servo_action_requested(text):
    if not isinstance(text, str) or any(word in text for word in ('不要', '别', '不', '禁止')):
        return False
    return '舵机' in text and SERVO_ACTION.search(text) is not None


def should_analyze(text):
    if not isinstance(text, str):
        return False
    normalized = re.sub(r'\s+', '', text).lower()
    if servo_action_requested(normalized):
        return True
    return (any(word in normalized for word in STATE_WORDS)
            and any(word in normalized for word in ANALYSIS_WORDS))


def mentioned_servo_ids(text):
    if not isinstance(text, str):
        return []
    normalized = text.translate(str.maketrans('０１２３４５６７８９', '0123456789'))
    token = r'([0-9]{1,3}|[零〇一二两三四五六七八九十]{1,4})'
    patterns = (r'(?:第)?' + token + r'\s*号', r'舵机\s*(?:第)?' + token + r'\s*号?',
                r'(?:第)?' + token + r'\s*舵机')
    found = []
    for pattern in patterns:
        for match in re.finditer(pattern, normalized):
            value = match.group(1)
            if value.isdigit():
                number = int(value)
            elif '十' in value:
                left, right = value.split('十', 1)
                digits = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
                          '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
                if (left and left not in digits) or (right and right not in digits):
                    continue
                number = (digits[left] if left else 1) * 10 + (digits[right] if right else 0)
            else:
                number = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
                          '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}.get(value)
            if number is not None and number not in found:
                found.append(number)
    return found


class AnalyzerClient:
    def __init__(self, path='/run/microduck-analyzer/control.sock', timeout=40):
        self.path = path
        self.timeout = timeout

    def ask(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 1000:
            raise ValueError('invalid analysis question')
        request = {'op': 'analyze', 'text': text.strip()}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(self.timeout)
            client.connect(self.path)
            client.sendall((json.dumps(request, ensure_ascii=False) + '\n').encode())
            with client.makefile('rb') as stream:
                line = stream.readline(65537)
        if not line or len(line) > 65536:
            raise RuntimeError('invalid analyzer response')
        response = json.loads(line)
        if response.get('ok') is not True or not isinstance(response.get('text'), str):
            raise RuntimeError(str(response.get('error') or 'analyzer failed'))
        return response['text']

"""TOF obstacle decisions and a small tofd streaming client."""
import json
import socket

TOF_ROWS = 8
TOF_COLS = 8
TOF_ZONES = TOF_ROWS * TOF_COLS
TOF_LINE_LIMIT = 64 * 1024
OBSTACLE_MM = 500
MIN_RANGE_MM = 100
VALID_STATUSES = {5, 9}
NO_TARGET = 255
MIDDLE_ROWS = range(2, 6)
FRONT_COLS = range(3, 5)
LEFT_COLS = range(0, 3)
RIGHT_COLS = range(5, 8)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _region(frame, columns):
    distances = frame['distance_mm']
    statuses = frame['status']
    observed = 0
    nearest = None
    for row in MIDDLE_ROWS:
        for column in columns:
            index = row * TOF_COLS + column
            mm, status = distances[index], statuses[index]
            if status == NO_TARGET:
                observed += 1
            elif status in VALID_STATUSES and mm > 0:
                observed += 1
                if mm >= MIN_RANGE_MM and (nearest is None or mm < nearest):
                    nearest = mm
    return observed, nearest


def avoidance_command(frame, threshold_mm=OBSTACLE_MM):
    if not isinstance(frame, dict) or any(frame.get(key) != TOF_ROWS for key in ('rows', 'cols')):
        raise ValueError('ToF 帧尺寸必须为 8×8')
    distances, statuses = frame.get('distance_mm'), frame.get('status')
    if not isinstance(distances, list) or not isinstance(statuses, list):
        raise ValueError('ToF 帧缺少距离或状态数组')
    if len(distances) != TOF_ZONES or len(statuses) != TOF_ZONES:
        raise ValueError('ToF 帧必须包含 64 个测距区')
    if not all(_integer(value, -32768, 32767) for value in distances):
        raise ValueError('ToF 距离数据无效')
    if not all(_integer(value, 0, 255) for value in statuses):
        raise ValueError('ToF 状态数据无效')

    front_observed, front = _region(frame, FRONT_COLS)
    if front_observed < 2 or (front is not None and front <= threshold_mm):
        return 'stop'
    _, left = _region(frame, LEFT_COLS)
    _, right = _region(frame, RIGHT_COLS)
    left_blocked = left is not None and left <= threshold_mm
    right_blocked = right is not None and right <= threshold_mm
    if left_blocked and right_blocked:
        return 'stop'
    if left_blocked:
        return 'turn_right'
    if right_blocked:
        return 'turn_left'
    return 'forward'


class TofAvoidance:
    def __init__(self, path='/run/tofd/tof.sock', timeout=0.5, opener=None):
        self.path, self.timeout = path, timeout
        self._opener = opener or (lambda: socket.socket(socket.AF_UNIX))
        self._client = None
        self._stream = None

    def _readline(self):
        raw = self._stream.readline(TOF_LINE_LIMIT + 1)
        if not raw or len(raw) > TOF_LINE_LIMIT or not raw.endswith(b'\n'):
            raise RuntimeError('ToF 服务断流或返回了超长数据')
        message = json.loads(raw)
        if not isinstance(message, dict):
            raise ValueError('ToF 服务返回的消息不是对象')
        return message

    def _connect(self):
        self._client = self._opener()
        self._client.settimeout(self.timeout)
        self._client.connect(self.path)
        self._stream = self._client.makefile('rb')
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tof.stream', 'params': {}}
        self._client.sendall((json.dumps(request, separators=(',', ':')) + '\n').encode())
        response = self._readline()
        if response.get('id') != 1 or 'error' in response:
            raise RuntimeError('ToF 订阅被拒绝：' + str(response.get('error') or response))
        result = response.get('result')
        if not isinstance(result, dict) or result.get('accepted') is not True:
            reason = result.get('unavailable') if isinstance(result, dict) else None
            raise RuntimeError('ToF 不可用：' + str(reason or '订阅未被接受'))

    def next_command(self):
        try:
            if self._stream is None:
                self._connect()
            while True:
                message = self._readline()
                if message.get('method') == 'tof.frame' and 'id' not in message:
                    return avoidance_command(message.get('params'))
        except (OSError, ValueError, RuntimeError) as error:
            self.close()
            if isinstance(error, RuntimeError):
                raise
            raise RuntimeError('ToF 数据读取失败：' + str(error)) from error

    def close(self):
        stream, client = self._stream, self._client
        self._stream = self._client = None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        if client is not None:
            try:
                client.close()
            except OSError:
                pass

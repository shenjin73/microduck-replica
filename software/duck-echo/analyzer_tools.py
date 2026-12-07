import json
import logging
import os
import struct
import subprocess
import threading
import time

from voice_commands import RobotClient


SERVOS = {
    10: ('right_hip_yaw', '右髋偏航', -30, 25, -1),
    11: ('right_hip_roll', '右髋横滚', -22, 22, -1),
    12: ('right_hip_pitch', '右髋俯仰', -90, 90, -1),
    13: ('right_knee', '右膝', -90, 90, -1),
    14: ('right_ankle', '右踝', -70, 70, -1),
    20: ('left_hip_yaw', '左髋偏航', -25, 30, -1),
    21: ('left_hip_roll', '左髋横滚', -22, 22, -1),
    22: ('left_hip_pitch', '左髋俯仰', -90, 90, -1),
    23: ('left_knee', '左膝', -90, 90, -1),
    24: ('left_ankle', '左踝', -70, 70, -1),
    30: ('neck_pitch', '颈部俯仰', -90, 70, -1),
    31: ('head_pitch', '头部俯仰', -40, 78, -1),
    32: ('head_yaw', '头部偏航', -86, 86, -1),
    33: ('head_roll', '头部横滚', -20, 20, -1),
    34: ('mouth', '嘴巴', -5, 30, -1),
}
SERVO_IDS = tuple(SERVOS)
SERVICES = ('robotd', 'padd', 'microduck-studio', 'duck-echo', 'microduck-assistant', 'microduck-analyzer')
HELPER = '/usr/local/sbin/microduck-helper'
HELPER_FLAG = '/run/microduck-helper/bus-held'
NUDGE_DEGREES = 5.0
NUDGE_STEPS = round(4096 * NUDGE_DEGREES / 360)
POSITION_TOLERANCE = 24
RESTORE_TOLERANCE = 16
LOG = logging.getLogger('microduck-analyzer-tools')


class ToolError(Exception):
    pass


def servo_id(value):
    if type(value) is not int or value not in SERVOS:
        raise ToolError('舵机编号必须是 10–14、20–24 或 30–34 的整数')
    return value


def tool_schemas():
    sid = {'type': 'integer', 'enum': list(SERVO_IDS)}
    return [
        {'type': 'function', 'function': {
            'name': 'get_health', 'description': '读取整机健康状态，包括电池电压、主板温度、IMU 和最热舵机。',
            'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}}},
        {'type': 'function', 'function': {
            'name': 'get_bus_status', 'description': '读取舵机总线和所有关节的详细状态，只读。',
            'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}}},
        {'type': 'function', 'function': {
            'name': 'get_service_status', 'description': '读取固定名单内机器人服务的运行状态，只读。',
            'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}}},
        {'type': 'function', 'function': {
            'name': 'get_servo_status', 'description': '读取指定编号舵机的位置、电压、温度、电流、负载和错误状态，只读。',
            'parameters': {'type': 'object', 'properties': {'servo_id': sid}, 'required': ['servo_id'],
                           'additionalProperties': False}}},
        {'type': 'function', 'function': {
            'name': 'nudge_servo_and_restore',
            'description': '仅在用户当前明确要求让某颗舵机转动时调用。该舵机小转约5度并恢复原位。整机必须已卸力且策略停止。',
            'parameters': {'type': 'object', 'properties': {
                'servo_id': sid,
                'direction': {'type': 'string', 'enum': ['forward', 'reverse'], 'default': 'forward'}},
                'required': ['servo_id'], 'additionalProperties': False}}},
    ]


class MaintenanceHelper:
    def flag_present(self):
        return os.path.exists(HELPER_FLAG)

    def robotd_active(self):
        result = subprocess.run(['systemctl', 'is-active', '--quiet', 'robotd'], check=False, timeout=3)
        return result.returncode == 0

    def _call(self, verb, payload, timeout):
        proc = subprocess.run(['sudo', '-n', HELPER, verb], input=json.dumps(payload, ensure_ascii=False),
                              capture_output=True, text=True, timeout=timeout, check=False)
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get('step') == 'done':
                detail = event.get('detail') or {}
                if detail.get('exit') == 0:
                    return detail
                raise ToolError(str(detail.get('msg') or detail.get('result') or '维护助手拒绝了操作'))
        detail = proc.stderr.strip() or proc.stdout.strip() or f'exit {proc.returncode}'
        raise ToolError('维护助手调用失败：' + detail[-240:])

    def take(self):
        return self._call('bus-take', {'by': '语音排障 Agent', 'allow_seated': True}, 30)

    def give_back(self):
        return self._call('bus-give-back', {'by': '语音排障 Agent', 'soft': True}, 60)


class ServoMaintenance:
    def __init__(self, robot=None, helper=None, bus_factory=None, clock=time.monotonic, sleep=time.sleep):
        self.robot = robot or RobotClient()
        self.helper = helper or MaintenanceHelper()
        if bus_factory is None:
            from feetech import FeetechBus
            bus_factory = lambda: FeetechBus('/dev/ttyS2')
        self.bus_factory = bus_factory
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()

    def _precheck(self):
        if not self.helper.robotd_active():
            raise ToolError('主程序未运行，无法确认总线是否空闲，未执行动作')
        if self.helper.flag_present():
            raise ToolError('另一个维护会话正在使用舵机总线，未执行动作')
        bus = self.robot.call('robot.busStatus')
        policies = self.robot.call('robot.policies')
        if bus.get('mode') != 'motion' or bus.get('phase') != 'control':
            raise ToolError('当前不是运动控制待机状态，未执行动作')
        enabled = bus.get('policy_motion_enabled', bus.get('policy_enabled'))
        if enabled is not False:
            raise ToolError('控制策略正在运行或状态不明，请先停止并卸力')
        native = bus.get('native') if isinstance(bus.get('native'), dict) else {}
        if native.get('torque_enabled') is not False:
            raise ToolError('请先让整机卸力；站立、坐着保持或扭矩状态不明时不做排障动作')
        if policies.get('sitting') is True:
            return
        return

    @staticmethod
    def _checked_write(bus, sid, addr, data):
        error = bus.write(sid, addr, data)
        if error not in (None, 0):
            raise ToolError(f'{sid} 号舵机写寄存器 {addr} 时报告错误 0x{error:02x}')

    def _write_goal(self, bus, sid, position):
        self._checked_write(bus, sid, 42, struct.pack('<H', position))
        from feetech import sign15
        actual = sign15(bus.read_u16(sid, 42))
        if actual != position:
            raise ToolError(f'{sid} 号舵机目标写入未确认：目标 {position}，回读 {actual}')

    def _wait_position(self, bus, sid, target, timeout=2.0, tolerance=POSITION_TOLERANCE):
        deadline = self.clock() + timeout
        latest = None
        while self.clock() < deadline:
            latest = bus.state(sid)
            if abs(latest['pos'] - target) <= tolerance:
                return latest
            self.sleep(0.03)
        raise ToolError(f'{sid} 号舵机没有按时到位，最后位置 {latest["pos"] if latest else "未知"}')

    def _choose_target(self, sid, start, direction):
        _, _, minimum, maximum, sign = SERVOS[sid]
        start_deg = sign * (start - 2048) * 360 / 4096
        if not minimum - 1 <= start_deg <= maximum + 1:
            raise ToolError(f'{sid} 号舵机当前位置超出软件限位，未执行动作')
        requested = 1 if direction == 'forward' else -1
        for physical_sign in (requested, -requested):
            target_deg = start_deg + physical_sign * NUDGE_DEGREES
            target = round(start + (target_deg - start_deg) * 4096 / 360 * sign)
            if 0 <= target <= 4095 and minimum <= sign * (target - 2048) * 360 / 4096 <= maximum:
                return target
        raise ToolError(f'{sid} 号舵机已靠近两侧软件限位，没有安全测试行程')

    def _restore(self, bus, sid, start, original_acc, original_speed, armed):
        if not armed:
            return None
        self._write_goal(bus, sid, start)
        state = self._wait_position(bus, sid, start, tolerance=RESTORE_TOLERANCE)
        self._checked_write(bus, sid, 40, b'\x00')
        if bus.read_u8(sid, 40) != 0:
            raise ToolError(f'{sid} 号舵机恢复后未能确认卸力')
        self._checked_write(bus, sid, 41, bytes([original_acc]))
        self._checked_write(bus, sid, 46, struct.pack('<H', original_speed))
        return state

    def run(self, sid, direction='forward'):
        sid = servo_id(sid)
        if direction not in ('forward', 'reverse'):
            raise ToolError('方向只能是 forward 或 reverse')
        if not self.lock.acquire(blocking=False):
            raise ToolError('另一颗舵机的排障动作尚未结束')
        taken = False
        bus = None
        armed = False
        start = None
        original_acc = original_speed = None
        result = None
        failure = None
        try:
            self._precheck()
            self.helper.take()
            taken = True
            bus = self.bus_factory()
            torque = bus.sync_read(SERVO_IDS, 40, 1)
            if any(value is None or value[1][0] != 0 for value in torque.values()):
                raise ToolError('接管后未能确认 15 颗舵机全部卸力，未执行动作')
            state = bus.state(sid)
            if state.get('err') or state.get('status'):
                raise ToolError(f'{sid} 号舵机有状态报警，未执行动作')
            if not 0 <= state['pos'] <= 4095:
                raise ToolError(f'{sid} 号舵机位置读数无效')
            if not 6.0 <= state['volt'] <= 9.0:
                raise ToolError(f'{sid} 号舵机电压异常：{state["volt"]:.1f}V，未执行动作')
            if state['temp'] > 60:
                raise ToolError(f'{sid} 号舵机温度偏高：{state["temp"]}°C，未执行动作')
            if abs(state['current_ma']) > 1500:
                raise ToolError(f'{sid} 号舵机电流偏高，未执行动作')
            start = state['pos']
            target = self._choose_target(sid, start, direction)
            LOG.info('servo %s nudge: start=%s target=%s direction=%s', sid, start, target, direction)
            original_acc = bus.read_u8(sid, 41)
            original_speed = bus.read_u16(sid, 46)
            self._checked_write(bus, sid, 48, struct.pack('<H', 1000) + bytes([5, 0]))
            self._checked_write(bus, sid, 41, bytes([30]))
            self._checked_write(bus, sid, 46, struct.pack('<H', 500))
            self._write_goal(bus, sid, start)
            self._checked_write(bus, sid, 40, b'\x01')
            armed = True
            if bus.read_u8(sid, 40) != 1:
                raise ToolError(f'{sid} 号舵机未能确认上力，未执行动作')
            self._write_goal(bus, sid, target)
            moved = self._wait_position(bus, sid, target)
            if abs(moved['pos'] - start) < NUDGE_STEPS // 2:
                raise ToolError(f'{sid} 号舵机没有产生足够的实际位移')
            self.sleep(0.5)
            result = {'ok': True, 'servo_id': sid, 'joint': SERVOS[sid][0], 'name': SERVOS[sid][1],
                      'start_position': start, 'target_position': target, 'moved_position': moved['pos']}
        except Exception as exc:
            failure = exc
        finally:
            if bus is not None:
                try:
                    if start is not None:
                        restored = self._restore(bus, sid, start, original_acc, original_speed, armed)
                        if result is not None:
                            result['restored_position'] = restored['pos']
                            result['restored_error_degrees'] = round(abs(restored['pos'] - start) * 360 / 4096, 2)
                            result['restored'] = True
                            result['torque_restored'] = 'off'
                except Exception as exc:
                    failure = ToolError(f'{sid} 号舵机恢复失败：{exc}')
                try:
                    bus.close()
                except Exception:
                    pass
            if taken:
                try:
                    self.helper.give_back()
                    if result is not None:
                        result['handed_back'] = True
                except Exception as exc:
                    failure = ToolError(f'舵机总线交还主程序失败：{exc}')
            self.lock.release()
        if failure is not None:
            raise ToolError(str(failure))
        return result


class DuckTools:
    def __init__(self, robot=None, maintenance=None):
        self.robot = robot or RobotClient()
        self.maintenance = maintenance or ServoMaintenance(robot=self.robot)

    def get_health(self):
        return self.robot.call('robot.health')

    def get_bus_status(self):
        return self.robot.call('robot.busStatus')

    def get_service_status(self):
        rows = {}
        for name in SERVICES:
            result = subprocess.run(['systemctl', 'show', name, '--property=ActiveState,SubState,MainPID'],
                                    capture_output=True, text=True, timeout=3, check=False)
            values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            rows[name] = {'active': values.get('ActiveState', 'unknown'), 'sub': values.get('SubState', 'unknown'),
                          'main_pid': int(values['MainPID']) if values.get('MainPID', '').isdigit() else None}
        return rows

    def get_servo_status(self, sid):
        sid = servo_id(sid)
        bus = self.get_bus_status()
        native = bus.get('native') if isinstance(bus.get('native'), dict) else {}
        joints = native.get('joints') if isinstance(native.get('joints'), list) else []
        joint = next((row for row in joints if isinstance(row, dict) and row.get('id') == sid), None)
        if joint is None:
            sample = bus.get('last_sample') if isinstance(bus.get('last_sample'), dict) else {}
            rows = sample.get('servos') if isinstance(sample.get('servos'), list) else []
            joint = next((row for row in rows if isinstance(row, dict) and row.get('id') == sid), None)
        if joint is None:
            raise ToolError(f'读不到 {sid} 号舵机状态')
        return {'servo_id': sid, 'joint': SERVOS[sid][0], 'name': SERVOS[sid][1],
                'mode': bus.get('mode'), 'phase': bus.get('phase'),
                'policy_enabled': bus.get('policy_motion_enabled', bus.get('policy_enabled')),
                'torque_enabled': native.get('torque_enabled'), 'reading': joint}

    def execute(self, name, arguments, allow_action=False):
        if not isinstance(arguments, dict):
            raise ToolError('工具参数必须是对象')
        if name in ('get_health', 'get_bus_status', 'get_service_status'):
            if arguments:
                raise ToolError(name + ' 不接受参数')
            return getattr(self, name)()
        if name == 'get_servo_status':
            if set(arguments) != {'servo_id'}:
                raise ToolError('get_servo_status 只需要 servo_id')
            return self.get_servo_status(arguments['servo_id'])
        if name == 'nudge_servo_and_restore':
            if not allow_action:
                raise ToolError('没有识别到用户当前明确要求舵机转动，动作已拒绝')
            if not set(arguments) <= {'servo_id', 'direction'} or 'servo_id' not in arguments:
                raise ToolError('受控动作只需要 servo_id 和可选 direction')
            return self.maintenance.run(arguments['servo_id'], arguments.get('direction', 'forward'))
        raise ToolError('不支持的工具：' + str(name))

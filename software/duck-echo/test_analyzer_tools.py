import unittest

from analyzer_client import mentioned_servo_ids, servo_action_requested, should_analyze
from analyzer_tools import DuckTools, ServoMaintenance, ToolError, SERVO_IDS


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeRobot:
    def __init__(self, policy=False, torque=False):
        self.policy = policy
        self.torque = torque
        self.calls = []

    def call(self, method):
        self.calls.append(method)
        if method == 'robot.busStatus':
            return {'mode': 'motion', 'phase': 'control', 'policy_motion_enabled': self.policy,
                    'native': {'torque_enabled': self.torque, 'joints': [
                        {'id': 11, 'position_raw': 2048, 'volts': 7.4, 'temperature_c': 35}]}}
        if method == 'robot.policies':
            return {'sitting': False}
        if method == 'robot.health':
            return {'battery': {'volts': 7.4}}
        raise AssertionError(method)


class FakeHelper:
    def __init__(self):
        self.taken = 0
        self.returned = 0
        self.active = True
        self.flag = False

    def robotd_active(self):
        return self.active

    def flag_present(self):
        return self.flag

    def take(self):
        self.taken += 1

    def give_back(self):
        self.returned += 1


class FakeBus:
    def __init__(self, track=True):
        self.track = track
        self.regs = {40: 0, 41: 50, 42: 2048, 46: 800, 48: 1000, 50: 5, 51: 0}
        self.pos = 2048
        self.temp = 35
        self.closed = False
        self.torque_writes = []

    def sync_read(self, ids, addr, size):
        return {sid: (0, bytes([0])) for sid in ids}

    def read_u8(self, sid, addr):
        return self.regs[addr]

    def read_u16(self, sid, addr):
        return self.regs[addr]

    def write(self, sid, addr, data):
        data = bytes(data)
        if addr == 40:
            self.regs[addr] = data[0]
            self.torque_writes.append(data[0])
        elif addr in (41,):
            self.regs[addr] = data[0]
        elif addr == 42:
            self.regs[addr] = int.from_bytes(data, 'little')
            if self.track and self.regs[40] == 1:
                self.pos = self.regs[addr]
        elif addr == 46:
            self.regs[addr] = int.from_bytes(data, 'little')
        elif addr == 48:
            self.regs[48] = int.from_bytes(data[:2], 'little')
            self.regs[50], self.regs[51] = data[2], data[3]
        return 0

    def state(self, sid):
        return {'err': 0, 'status': 0, 'pos': self.pos, 'volt': 7.4, 'temp': self.temp, 'current_ma': 100}

    def close(self):
        self.closed = True


class RoutingTests(unittest.TestCase):
    def test_analysis_and_action_intent(self):
        for text in ('现在整机状态怎么样', '现在整肌状态怎么样', '电压正常吗', '哪颗舵机最热', '检查11号舵机'):
            self.assertTrue(should_analyze(text), text)
        self.assertFalse(should_analyze('今天天气怎么样'))
        self.assertTrue(servo_action_requested('转动11号舵机'))
        for text in ('不要转动11号舵机', '11号舵机是不是不动', '11号舵机为什么不动'):
            self.assertFalse(servo_action_requested(text), text)
        for text, ids in (('转动11号舵机', [11]), ('转动十一号舵机', [11]),
                          ('让舵机２３号动一下', [23]), ('检查34号舵机', [34])):
            self.assertEqual(mentioned_servo_ids(text), ids)


class MaintenanceTests(unittest.TestCase):
    def make(self, bus=None, robot=None):
        bus = bus or FakeBus()
        helper = FakeHelper()
        clock = FakeClock()
        maintenance = ServoMaintenance(robot=robot or FakeRobot(), helper=helper,
                                       bus_factory=lambda: bus, clock=clock, sleep=clock.sleep)
        return maintenance, bus, helper

    def test_nudge_restores_position_torque_and_motion_registers(self):
        maintenance, bus, helper = self.make()
        result = maintenance.run(11)
        self.assertEqual(result['start_position'], 2048)
        self.assertEqual(result['target_position'], 1991)
        self.assertEqual(result['restored_position'], 2048)
        self.assertEqual(bus.regs[41], 50)
        self.assertEqual(bus.regs[46], 800)
        self.assertEqual(bus.regs[40], 0)
        self.assertEqual(helper.taken, 1)
        self.assertEqual(helper.returned, 1)
        self.assertTrue(bus.closed)
        self.assertTrue(result['handed_back'])

    def test_nudge_accepts_small_steady_state_error_but_checks_actual_motion(self):
        maintenance, bus, _ = self.make()
        bus.pos = 2009
        state = maintenance._wait_position(bus, 11, 1991)
        self.assertEqual(state['pos'], 2009)

    def test_invalid_id_never_touches_maintenance(self):
        maintenance, _, helper = self.make()
        with self.assertRaises(ToolError):
            maintenance.run(1)
        self.assertEqual(helper.taken, 0)

    def test_policy_or_torque_on_refuses_before_take(self):
        for robot in (FakeRobot(policy=True), FakeRobot(torque=True)):
            maintenance, _, helper = self.make(robot=robot)
            with self.assertRaises(ToolError):
                maintenance.run(11)
            self.assertEqual(helper.taken, 0)

    def test_hot_servo_is_refused_and_bus_is_returned(self):
        bus = FakeBus()
        bus.temp = 61
        maintenance, _, helper = self.make(bus)
        with self.assertRaises(ToolError):
            maintenance.run(11)
        self.assertEqual(bus.torque_writes, [])
        self.assertEqual(helper.returned, 1)

    def test_failed_motion_still_restores_goal_and_torque(self):
        maintenance, bus, helper = self.make(FakeBus(track=False))
        with self.assertRaises(ToolError):
            maintenance.run(11)
        self.assertEqual(bus.regs[42], 2048)
        self.assertEqual(bus.regs[40], 0)
        self.assertEqual(bus.regs[41], 50)
        self.assertEqual(bus.regs[46], 800)
        self.assertEqual(helper.returned, 1)


class ToolBoundaryTests(unittest.TestCase):
    def test_specific_servo_reading(self):
        tools = DuckTools(robot=FakeRobot(), maintenance=object())
        result = tools.execute('get_servo_status', {'servo_id': 11})
        self.assertEqual(result['reading']['position_raw'], 2048)
        self.assertEqual(result['name'], '右髋横滚')

    def test_unknown_tool_and_action_without_intent_are_rejected(self):
        class Maintenance:
            def run(self, *args):
                raise AssertionError('action must not run')
        tools = DuckTools(robot=FakeRobot(), maintenance=Maintenance())
        with self.assertRaises(ToolError):
            tools.execute('robot.move', {})
        with self.assertRaises(ToolError):
            tools.execute('nudge_servo_and_restore', {'servo_id': 11}, allow_action=False)


if __name__ == '__main__':
    unittest.main()

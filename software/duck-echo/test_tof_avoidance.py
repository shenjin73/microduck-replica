import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest

import tof_avoidance as tof
import voice_commands as voice


def frame(status=255, mm=0):
    return {'rows': 8, 'cols': 8, 'distance_mm': [mm] * 64, 'status': [status] * 64}


def put(frame_data, rows, columns, mm=400, status=5):
    for row in rows:
        for column in columns:
            index = row * 8 + column
            frame_data['distance_mm'][index] = mm
            frame_data['status'][index] = status


class AvoidanceDecisionTests(unittest.TestCase):
    def test_clear_path_goes_forward(self):
        self.assertEqual(tof.avoidance_command(frame()), 'forward')

    def test_front_obstacle_stops_and_has_priority_over_turning(self):
        data = frame()
        put(data, tof.MIDDLE_ROWS, [3, 4])
        put(data, tof.MIDDLE_ROWS, tof.LEFT_COLS)
        self.assertEqual(tof.avoidance_command(data), 'stop')

    def test_left_obstacle_turns_right(self):
        data = frame()
        put(data, tof.MIDDLE_ROWS, tof.LEFT_COLS)
        self.assertEqual(tof.avoidance_command(data), 'turn_right')

    def test_right_obstacle_turns_left(self):
        data = frame()
        put(data, tof.MIDDLE_ROWS, tof.RIGHT_COLS)
        self.assertEqual(tof.avoidance_command(data), 'turn_left')

    def test_obstacles_on_both_sides_stop(self):
        data = frame()
        put(data, tof.MIDDLE_ROWS, tof.LEFT_COLS)
        put(data, tof.MIDDLE_ROWS, tof.RIGHT_COLS)
        self.assertEqual(tof.avoidance_command(data), 'stop')

    def test_unknown_front_and_malformed_frames_fail_closed(self):
        self.assertEqual(tof.avoidance_command(frame(status=4, mm=400)), 'stop')
        for data in (None, {}, frame(), frame()):
            if isinstance(data, dict) and data:
                data['distance_mm'] = data['distance_mm'][:-1]
            with self.assertRaises(ValueError):
                tof.avoidance_command(data)

    def test_invalid_side_measurements_do_not_trigger_a_turn(self):
        data = frame()
        put(data, tof.MIDDLE_ROWS, tof.LEFT_COLS, status=4)
        self.assertEqual(tof.avoidance_command(data), 'forward')

    def test_short_range_noise_is_not_an_obstacle(self):
        data = frame()
        put(data, tof.MIDDLE_ROWS, tof.LEFT_COLS, mm=50)
        self.assertEqual(tof.avoidance_command(data), 'forward')


class TofStreamTests(unittest.TestCase):
    def test_real_unix_socket_subscription_produces_a_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'tof.sock')
            server = socket.socket(socket.AF_UNIX)
            server.bind(path)
            server.listen(1)
            errors, requests = [], []

            def serve():
                try:
                    connection, _ = server.accept()
                    with connection:
                        stream = connection.makefile('rb')
                        requests.append(json.loads(stream.readline()))
                        data = frame()
                        put(data, tof.MIDDLE_ROWS, tof.LEFT_COLS)
                        response = {'jsonrpc': '2.0', 'id': 1,
                                    'result': {'accepted': True, 'rows': 8, 'cols': 8, 'hz': 15}}
                        notification = {'jsonrpc': '2.0', 'method': 'tof.frame', 'params': data}
                        connection.sendall((json.dumps(response) + '\n' + json.dumps(notification) + '\n').encode())
                except Exception as error:
                    errors.append(error)
                finally:
                    server.close()

            thread = threading.Thread(target=serve)
            thread.start()
            client = tof.TofAvoidance(path)
            self.addCleanup(client.close)
            self.assertEqual(client.next_command(), 'turn_right')
            client.close()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(requests[0]['method'], 'tof.stream')
            self.assertNotIn('tof.frame', requests[0])


class FakeRobot:
    def __init__(self):
        self.moves = []
        self.stops = 0

    def notify(self, method, params):
        if method == 'robot.move':
            self.moves.append(params)

    def call(self, method, params=None):
        if method == 'robot.policies':
            return {'sitting': False, 'homed': True}
        if method == 'robot.busStatus':
            return {'phase': 'control', 'mode': 'motion', 'policy_enabled': True,
                    'native': {'torque_state_confirmed': True}}
        if method == 'robot.stop':
            self.stops += 1
        return {'accepted': True}


class ScriptedAvoidance:
    def __init__(self, session, actions):
        self.session, self.actions = session, iter(actions)
        self.closed = False

    def next_command(self):
        action = next(self.actions)
        if action == 'forward':
            self.session.cancel.set()
        return action

    def close(self):
        self.closed = True


class MotionIntegrationTests(unittest.TestCase):
    def test_forward_worker_applies_each_avoidance_decision(self):
        robot = FakeRobot()
        session = voice._MotionSession('forward')
        avoidance = ScriptedAvoidance(session, ['turn_right', 'turn_left', 'stop', 'forward'])
        motion = voice.PostureCommands(robot, guard=lambda: True, avoidance=avoidance)
        motion._continuous_worker(session, dict(voice.MOVE_PARAMS['forward']))
        self.assertEqual(robot.moves, [voice.MOVE_PARAMS['turn_right'], voice.MOVE_PARAMS['turn_left'],
                                      {'vx': 0.0, 'vy': 0.0, 'vyaw': 0.0}, voice.MOVE_PARAMS['forward']])
        self.assertEqual(robot.stops, 1)
        self.assertTrue(avoidance.closed)
        self.assertTrue(session.stopped.is_set())
        self.assertIsNone(session.error)

    def test_tof_failure_ends_motion_with_robot_stop(self):
        class Failed:
            def next_command(self):
                raise OSError('tof disconnected')

            def close(self):
                pass

        robot = FakeRobot()
        session = voice._MotionSession('forward')
        voice.PostureCommands(robot, guard=lambda: True, avoidance=Failed())._continuous_worker(
            session, dict(voice.MOVE_PARAMS['forward']))
        self.assertEqual(robot.moves, [])
        self.assertEqual(robot.stops, 1)
        self.assertIn('tof disconnected', session.error)
        self.assertTrue(session.stopped.is_set())


if __name__ == '__main__':
    unittest.main()

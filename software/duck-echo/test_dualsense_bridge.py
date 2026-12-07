import array
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dualsense_bridge as bridge


def ordinary_report():
    report = bytearray(78)
    report[0] = 0x31
    report[2] = report[3] = report[4] = report[5] = 128
    report[9] = 8
    return report


def audio_report():
    report = bytearray(78)
    report[0], report[1], report[3] = 0x31, 2, 0xD4
    return report


class ParserTests(unittest.TestCase):
    def test_neutral_report_has_no_buttons_or_axis_deflection(self):
        state = bridge.parse_controller(ordinary_report())
        self.assertTrue(bridge.controller_neutral(state))
        self.assertEqual(state['axes']['lx'], 0)
        self.assertEqual(state['axes']['dx'], 0)

    def test_sticks_triggers_buttons_and_dpad_map_to_xbox_state(self):
        report = ordinary_report()
        report[2], report[3], report[4], report[5] = 255, 0, 255, 0
        report[6], report[7] = 255, 128
        report[9] = 0x10 | 0x20 | 0x40 | 0x80 | 1
        report[10] = 0x01 | 0x02 | 0x10 | 0x20 | 0x40 | 0x80
        report[11] = 1
        state = bridge.parse_controller(report)
        self.assertEqual(state['buttons'], {'x', 'a', 'b', 'y', 'lb', 'rb',
                                            'select', 'start', 'ls', 'rs', 'guide'})
        self.assertEqual(state['axes']['lx'], 1)
        self.assertEqual(state['axes']['ly'], -1)
        self.assertEqual(state['axes']['rx'], 1)
        self.assertEqual(state['axes']['ry'], -1)
        self.assertEqual(state['axes']['lt'], 1)
        self.assertAlmostEqual(state['axes']['rt'], 128 / 255)
        self.assertEqual((state['axes']['dx'], state['axes']['dy']), (1, -1))

    def test_audio_and_malformed_reports_are_not_controller_state(self):
        self.assertIsNone(bridge.parse_controller(audio_report()))
        self.assertIsNone(bridge.parse_controller(bytes(78)))
        short = ordinary_report()[:77]
        self.assertIsNone(bridge.parse_controller(short))
        bad_hat = ordinary_report()
        bad_hat[9] = 9
        self.assertIsNone(bridge.parse_controller(bad_hat))


class FakeDevice:
    def __init__(self):
        self.states = []
        self.closed = False

    def send(self, state):
        self.states.append(state)

    def close(self):
        self.closed = True


class FilterTests(unittest.TestCase):
    def test_audio_never_reaches_virtual_gamepad(self):
        device = FakeDevice()
        controller = bridge.FilteredController(device)
        self.assertFalse(controller.feed(audio_report()))
        self.assertTrue(controller.feed(ordinary_report()))
        self.assertFalse(controller.feed(b'\x32' + bytes(77)))
        self.assertEqual(len(device.states), 1)
        self.assertEqual(controller.summary(), {
            'gamepad_forwarded': 1, 'gamepad_audio_dropped': 1,
            'gamepad_unknown_dropped': 1, 'gamepad_non_neutral_dropped': 0,
            'gamepad_buttons_seen': [],
        })

    def test_repeated_controller_state_skips_device_write(self):
        device = FakeDevice()
        controller = bridge.FilteredController(device)
        report = ordinary_report()
        self.assertTrue(controller.feed(report))
        self.assertFalse(controller.feed(bytes(report)))
        self.assertEqual(len(device.states), 1)
        self.assertEqual(controller.forwarded, 1)
        self.assertEqual(controller.audio_dropped, 0)

    def test_button_press_after_repeat_is_forwarded(self):
        device = FakeDevice()
        controller = bridge.FilteredController(device)
        report = bytearray(ordinary_report())
        self.assertTrue(controller.feed(report))
        self.assertFalse(controller.feed(bytes(report)))
        pressed = bytearray(report)
        pressed[10] |= 0x80
        self.assertTrue(controller.feed(pressed))
        self.assertEqual(len(device.states), 2)
        self.assertEqual(controller.buttons_seen, {'rs'})

    def test_neutral_only_drops_real_input_without_touching_device(self):
        device = FakeDevice()
        controller = bridge.FilteredController(device, neutral_only=True)
        report = ordinary_report()
        report[2] = 255
        self.assertFalse(controller.feed(report))
        self.assertTrue(controller.feed(ordinary_report()))
        self.assertEqual(len(device.states), 1)
        self.assertEqual(controller.non_neutral_dropped, 1)


class VirtualDeviceTests(unittest.TestCase):
    def test_uinput_descriptor_and_r3_axis_events(self):
        writes = []
        with mock.patch.object(bridge.os, 'open', return_value=7), \
                mock.patch.object(bridge.os, 'close'), \
                mock.patch.object(bridge.fcntl, 'ioctl') as ioctl, \
                mock.patch.object(bridge.os, 'write', side_effect=lambda fd, data: writes.append(data) or len(data)):
            device = bridge.VirtualXbox()
            writes.clear()
            state = bridge.parse_controller(ordinary_report())
            state['buttons'].add('rs')
            state['axes']['lx'] = 1
            device.send(state)
            device.close()
        events = b''.join(writes)
        size = struct.calcsize('llHHi')
        decoded = [struct.unpack('llHHi', events[offset:offset + size])
                   for offset in range(0, len(events), size)]
        self.assertIn((0, 0, 1, bridge.BUTTON_CODES['rs'], 1), decoded)
        self.assertIn((0, 0, 3, bridge.AXIS_CODES['lx'], 32767), decoded)
        self.assertEqual(decoded[-1][2:], (0, 0, 0))
        self.assertEqual(ioctl.call_args_list[-1].args, (7, 0x5502))


class PcmTests(unittest.TestCase):
    def test_pcm_socket_duplicates_mono_to_stereo(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'pcm.sock'
            server = bridge.PcmServer(path)
            server.start()
            client = socket.socket(socket.AF_UNIX)
            client.settimeout(1)
            client.connect(str(path))
            for _ in range(100):
                with server.lock:
                    connected = server.client is not None
                if connected:
                    break
                client.settimeout(.01)
                try:
                    client.recv(1)
                except socket.timeout:
                    pass
            client.settimeout(1)
            server.feed(array.array('h', [100, -100]).tobytes())
            received = client.recv(16)
            self.assertEqual(array.array('h', [100, 100, -100, -100]).tobytes(), received)
            client.close()
            server.close()
            self.assertFalse(path.exists())
            self.assertEqual(server.frames, 1)


class FakeDecoder:
    def __init__(self):
        self.closed = False

    def decode(self, frame):
        return array.array('h', [100] * 480).tobytes()

    def close(self):
        self.closed = True


class FakeWriter:
    def __init__(self, fd):
        self.error = None
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True


class FakePcm:
    def __init__(self, path):
        self.path = path
        self.frames = []
        self.closed = False

    def start(self):
        pass

    def feed(self, pcm):
        self.frames.append(pcm)

    def close(self):
        self.closed = True

    def summary(self):
        return {'pcm_frames_sent': len(self.frames)}


class BridgeTests(unittest.TestCase):
    def test_run_filters_controller_and_decodes_audio(self):
        reports = [ordinary_report(), audio_report()]
        clock_value = [0.0]

        def clock():
            return clock_value[0]

        def selector(fds, write, error, timeout):
            clock_value[0] += .1
            return fds if reports else []

        def read(fd, size):
            return reports.pop(0)

        virtual = FakeDevice()
        decoder = FakeDecoder()
        writer = FakeWriter(7)
        pcm = FakePcm('unused')
        with mock.patch.object(bridge.os, 'open', return_value=7), \
                mock.patch.object(bridge.os, 'close'), \
                mock.patch.object(bridge.os, 'write', return_value=142), \
                mock.patch.object(bridge, 'get_feature', return_value=bytes(41)):
            instance = bridge.DualSenseBridge(
                'hidraw-test', virtual_factory=lambda: virtual,
                decoder_factory=lambda: decoder, writer_class=lambda fd: writer,
                pcm_factory=lambda path: pcm)
            result = instance.run(.2, clock, selector, read)
        self.assertEqual(len(virtual.states), 1)
        self.assertEqual(len(pcm.frames), 1)
        self.assertEqual(result['audio_frames'], 1)
        self.assertEqual(result['gamepad_audio_dropped'], 1)
        self.assertTrue(virtual.closed)
        self.assertTrue(decoder.closed)
        self.assertTrue(writer.closed)
        self.assertTrue(pcm.closed)


if __name__ == '__main__':
    unittest.main()

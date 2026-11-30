import json
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

import dualsense_mic as mic


class ProtocolTests(unittest.TestCase):
    def test_enable_report_matches_reference_crc(self):
        report = mic.build_mic_enable()
        self.assertEqual(len(report), 142)
        self.assertEqual(report[:11], bytes.fromhex('32009107ff404040404000'))
        self.assertEqual(report[138:].hex(), 'd70df369')
        self.assertEqual(mic.dualsense_crc(report[:138]).to_bytes(4, 'little'), report[138:])
        self.assertEqual(mic.build_mic_enable(on=False)[138:].hex(), 'c1fae193')

    def test_sequence_is_bounded_and_disable_clears_only_mic_bit(self):
        enabled = bytearray(mic.build_mic_enable(seq=0x1F, on=True))
        disabled = mic.build_mic_enable(seq=0x1F, on=False)
        self.assertEqual(enabled[1], 0xF0)
        self.assertEqual(disabled[1], 0xF0)
        self.assertEqual(enabled[4], 0xFF)
        self.assertEqual(disabled[4], 0xFE)
        self.assertEqual(enabled[5:10], disabled[5:10])

    def test_audio_frame_requires_flags_toc_and_complete_payload(self):
        report = bytearray(78)
        report[0] = 0x31
        report[1] = 0x02
        payload = bytes([0xD4]) + bytes(range(1, 71))
        report[3:74] = payload
        self.assertEqual(mic.mic_frame(report), payload)
        self.assertEqual(mic.report_kind(report), 'audio')
        for index, value in ((0, 0x30), (1, 0), (3, 0xD3)):
            broken = bytearray(report)
            broken[index] = value
            self.assertIsNone(mic.mic_frame(broken))
        self.assertIsNone(mic.mic_frame(report[:73]))

    def test_report_stats_distinguishes_empty_ordinary_audio_and_other(self):
        audio = bytearray(74)
        audio[0], audio[1], audio[3] = 0x31, 2, 0xD4
        stats = mic.ReportStats()
        for report in (b'', b'\x01' + bytes(9), bytes([0x31]) + bytes(77), audio, b'\x32'):
            stats.feed(report)
        self.assertEqual(stats.summary(), {
            'reports': 5, 'audio_reports': 1, 'ordinary_reports': 1,
            'other_reports': 2, 'empty_reports': 1,
            'report_ids': {'0x01': 1, '0x31': 2, '0x32': 1},
            'report_sizes': {0: 1, 10: 1, 78: 1, 74: 1, 1: 1},
        })


class DeviceTests(unittest.TestCase):
    def test_find_only_original_dualsense_hidraw(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, hid_id in (
                    ('hidraw1', 'HID_ID=0005:0000054C:00000DF2'),
                    ('hidraw3', 'HID_ID=0005:0000054C:00000CE6'),
                    ('hidraw2', 'HID_ID=0005:0000045E:00000B13')):
                device = Path(tmp) / name / 'device'
                device.mkdir(parents=True)
                (device / 'uevent').write_text(hid_id + '\n')
            self.assertEqual(mic.find_dualsense_hidraw(tmp), ['/dev/hidraw3'])

    def test_explicit_device_is_required_when_multiple_pads_exist(self):
        with mock.patch.object(mic, 'find_dualsense_hidraw', return_value=['/dev/hidraw1', '/dev/hidraw2']):
            with self.assertRaisesRegex(RuntimeError, '--device'):
                mic.resolve_device()
            self.assertEqual(mic.resolve_device('/dev/hidraw2'), '/dev/hidraw2')

    def test_padd_guard_detects_dualsense_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'mapping.json'
            state.write_text(json.dumps({
                'output_blocked': False,
                'device': {'id': 'evdev-v1-0005-054c-0ce6-abc', 'node': '/dev/input/event4'},
            }))
            self.assertTrue(mic.padd_dualsense_selected(state))
            state.write_text(json.dumps({
                'output_blocked': False,
                'device': {'id': 'evdev-v1-0005-045e-0b13-abc', 'node': '/dev/input/event5'},
            }))
            self.assertFalse(mic.padd_dualsense_selected(state))
            state.write_text('invalid')
            self.assertTrue(mic.padd_dualsense_selected(state))
            self.assertFalse(mic.padd_dualsense_selected(Path(tmp) / 'missing'))

    def test_capture_refuses_when_padd_owns_dualsense(self):
        with mock.patch.object(mic, 'resolve_device', return_value='/dev/hidraw0'), \
                mock.patch.object(mic, 'padd_dualsense_selected', return_value=True), \
                mock.patch.object(mic, 'capture') as capture:
            with self.assertRaisesRegex(RuntimeError, 'padd is using DualSense'):
                mic.main(['capture', '--seconds', '1', '--output', 'unused.wav'])
            capture.assert_not_called()

    def test_feature_ioctl_contains_report_id_and_expected_size(self):
        with mock.patch.object(mic.fcntl, 'ioctl', return_value=0) as ioctl:
            result = mic.get_feature(7)
        self.assertEqual(result[0], 0x05)
        self.assertEqual(len(result), mic.FEATURE_SIZE)
        fd, request, report, mutate = ioctl.call_args.args
        self.assertEqual(fd, 7)
        self.assertEqual(request, mic.hid_iocg_feature(mic.FEATURE_SIZE))
        self.assertTrue(mutate)

    def test_missing_opus_has_actionable_error(self):
        with mock.patch.object(mic.ctypes.util, 'find_library', return_value=None), \
                mock.patch.object(mic.ctypes, 'CDLL', side_effect=OSError('missing')):
            with self.assertRaisesRegex(mic.OpusError, 'libopus0'):
                mic.load_opus()


class FakeDecoder:
    def __init__(self, failing=False):
        self.failing = failing
        self.frames = []
        self.closed = False

    def decode(self, frame):
        if self.failing:
            raise mic.OpusError('bad frame')
        self.frames.append(frame)
        return bytes([100, 0, 156, 255]) * (mic.OPUS_FRAME // 2)

    def close(self):
        self.closed = True


class RecorderTests(unittest.TestCase):
    def test_wav_is_48k_mono_and_only_accepts_audio(self):
        audio = bytearray(78)
        audio[0], audio[1], audio[3] = 0x31, 2, 0xD4
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'mic.wav'
            decoder = FakeDecoder()
            recorder = mic.MicRecorder(output, decoder)
            self.assertFalse(recorder.feed(bytes([0x31]) + bytes(77)))
            self.assertTrue(recorder.feed(audio))
            recorder.close()
            summary = recorder.summary()
            with wave.open(str(output), 'rb') as recorded:
                self.assertEqual(recorded.getnchannels(), 1)
                self.assertEqual(recorded.getsampwidth(), 2)
                self.assertEqual(recorded.getframerate(), 48000)
                self.assertEqual(recorded.getnframes(), 480)
            self.assertEqual(summary['audio_frames'], 1)
            self.assertEqual(summary['ordinary_reports'], 1)
            self.assertEqual(summary['pcm_bytes'], 960)
            self.assertEqual(summary['peak'], 100)
            self.assertEqual(summary['rms'], 100)

    def test_decode_error_does_not_corrupt_good_audio(self):
        audio = bytearray(74)
        audio[0], audio[1], audio[3] = 0x31, 2, 0xD4
        with tempfile.TemporaryDirectory() as tmp:
            recorder = mic.MicRecorder(Path(tmp) / 'bad.wav', FakeDecoder(failing=True))
            self.assertFalse(recorder.feed(audio))
            recorder.close()
            self.assertEqual(recorder.summary()['decode_errors'], 1)
            self.assertEqual(recorder.summary()['pcm_bytes'], 0)


class WriterTests(unittest.TestCase):
    def test_keepalive_uses_valid_reports_and_stops(self):
        second_write = threading.Event()
        reports = []

        def write(fd, report):
            reports.append(report)
            if len(reports) >= 2:
                second_write.set()
            return len(report)

        writer = mic.MicEnableWriter(7, interval=.005, write=write)
        writer.start()
        self.assertTrue(second_write.wait(1))
        writer.close()
        self.assertIsNone(writer.error)
        self.assertGreaterEqual(len(reports), 2)
        self.assertEqual(reports[0], mic.build_mic_enable(seq=0))
        self.assertEqual(reports[1], mic.build_mic_enable(seq=1))
        self.assertFalse(writer.thread.is_alive())

    def test_short_write_is_an_error(self):
        writer = mic.MicEnableWriter(7, write=lambda fd, report: len(report) - 1)
        writer.start()
        for _ in range(100):
            if writer.error:
                break
            threading.Event().wait(.01)
        writer.close()
        self.assertIn('short HID write', writer.error)

    def test_close_before_start_is_safe(self):
        writer = mic.MicEnableWriter(7, write=lambda fd, report: len(report))
        writer.close()
        self.assertIsNone(writer.error)


class CaptureTests(unittest.TestCase):
    def test_probe_safe_never_writes(self):
        clock_value = [0.0]

        def clock():
            return clock_value[0]

        def selector(fds, write, error, timeout):
            clock_value[0] += .1
            return fds if clock_value[0] <= .1 else []

        with mock.patch.object(mic.os, 'open', return_value=7), \
                mock.patch.object(mic.os, 'close') as close, \
                mock.patch.object(mic.os, 'write') as write, \
                mock.patch.object(mic, 'get_feature', return_value=bytes(41)):
            result = mic.probe_safe('hidraw-test', .1, clock, selector,
                                    lambda fd, size: bytes([0x31]) + bytes(77))
        self.assertEqual(result['ordinary_reports'], 1)
        write.assert_not_called()
        close.assert_called_once_with(7)

    def test_capture_uses_writer_decoder_and_wav(self):
        clock_value = [0.0]
        audio = bytearray(78)
        audio[0], audio[1], audio[3] = 0x31, 2, 0xD4
        decoder = FakeDecoder()

        class Writer:
            def __init__(self, fd):
                self.error = None
                self.started = False
                self.closed = False

            def start(self):
                self.started = True

            def close(self):
                self.closed = True

        def clock():
            return clock_value[0]

        def selector(fds, write, error, timeout):
            clock_value[0] += .1
            return fds if clock_value[0] <= .2 else []

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mic.os, 'open', return_value=7), \
                mock.patch.object(mic.os, 'close') as close, \
                mock.patch.object(mic, 'get_feature', return_value=bytes(41)):
            writer = Writer(7)
            result = mic.capture('hidraw-test', Path(tmp) / 'capture.wav', .2, clock, selector,
                                 lambda fd, size: audio, lambda: decoder, lambda fd: writer)
            self.assertTrue(writer.started)
            self.assertTrue(writer.closed)
            self.assertTrue(decoder.closed)
            self.assertEqual(result['audio_frames'], 2)
            self.assertNotIn('error', result)
            close.assert_called_once_with(7)


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python3
"""Independent DualSense Bluetooth microphone probe and WAV recorder.

Protocol references: GeorgLegato/LinuxAudio4Dualsense5 (AGPL-3.0) and
Tomarai85/dualsense-bridge (GPL-3.0). This prototype never forwards gamepad
input and never sends robot commands.
"""
import argparse
import array
import ctypes
import ctypes.util
import fcntl
import glob
import json
import math
import os
import select
import sys
import threading
import time
import wave
import zlib
from pathlib import Path

VID, PID = 0x054C, 0x0CE6
REPORT_ID = 0x31
MIC_ENABLE_REPORT = 0x32
MIC_OPUS_OFFSET = 3
MIC_OPUS_SIZE = 71
MIC_TOC = 0xD4
OPUS_RATE = 48000
OPUS_FRAME = 480
ENABLE_SIZE = 142
FEATURE_SIZE = 41
AUDIO_BUFLEN = 64
KEEPALIVE_SECONDS = .5


class OpusError(RuntimeError):
    pass


def dualsense_crc(data):
    return zlib.crc32(bytes([0xA2]) + data) & 0xFFFFFFFF


def build_mic_enable(seq=0, on=True):
    report = bytearray(ENABLE_SIZE)
    report[0] = MIC_ENABLE_REPORT
    report[1] = (seq & 0x0F) << 4
    report[2] = 0x91
    report[3] = 0x07
    report[4] = 0xFF if on else 0xFE
    report[5:10] = bytes([AUDIO_BUFLEN]) * 5
    report[138:142] = dualsense_crc(report[:138]).to_bytes(4, 'little')
    return bytes(report)


def mic_frame(report):
    if (len(report) >= MIC_OPUS_OFFSET + MIC_OPUS_SIZE and report[0] == REPORT_ID
            and report[1] & 0x02 and report[MIC_OPUS_OFFSET] == MIC_TOC):
        return bytes(report[MIC_OPUS_OFFSET:MIC_OPUS_OFFSET + MIC_OPUS_SIZE])
    return None


def report_kind(report):
    if not report:
        return 'empty'
    if mic_frame(report) is not None:
        return 'audio'
    if report[0] == REPORT_ID:
        return 'ordinary'
    return 'other'


def find_dualsense_hidraw(sys_root='/sys/class/hidraw'):
    devices = []
    for directory in sorted(glob.glob(str(Path(sys_root) / 'hidraw*'))):
        try:
            event = (Path(directory) / 'device/uevent').read_text()
        except OSError:
            continue
        hid_id = f'HID_ID=0005:{VID:08X}:{PID:08X}'
        if hid_id in event:
            devices.append('/dev/' + os.path.basename(directory))
    return devices


def _ioc(direction, kind, number, size):
    return (direction << 30) | (size << 16) | (ord(kind) << 8) | number


def hid_iocg_feature(size):
    if not 0 < size <= 0x3FFF:
        raise ValueError('invalid HID feature size')
    return _ioc(3, 'H', 0x07, size)


def get_feature(fd, report_id=0x05, size=FEATURE_SIZE):
    report = bytearray(size)
    report[0] = report_id
    fcntl.ioctl(fd, hid_iocg_feature(size), report, True)
    return bytes(report)


def load_opus():
    names = [ctypes.util.find_library('opus'), 'libopus.so.0', 'libopus.so', 'libopus.dylib']
    errors = []
    for name in dict.fromkeys(name for name in names if name):
        try:
            return ctypes.CDLL(name)
        except OSError as error:
            errors.append(str(error))
    raise OpusError('missing libopus runtime; install libopus0 on the duck')


class OpusDecoder:
    def __init__(self):
        self.library = load_opus()
        self.handle = None
        self.library.opus_decoder_create.argtypes = [
            ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.library.opus_decoder_create.restype = ctypes.c_void_p
        self.library.opus_decode.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
        self.library.opus_decode.restype = ctypes.c_int
        self.library.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        self.library.opus_decoder_destroy.restype = None
        error = ctypes.c_int(0)
        self.handle = self.library.opus_decoder_create(
            OPUS_RATE, 1, ctypes.byref(error))
        if error.value != 0 or not self.handle:
            raise OpusError(f'opus_decoder_create failed: {error.value}')

    def decode(self, frame):
        if len(frame) != MIC_OPUS_SIZE:
            raise ValueError('invalid DualSense Opus frame size')
        pcm = (ctypes.c_int16 * OPUS_FRAME)()
        result = self.library.opus_decode(
            self.handle, frame, len(frame), pcm, OPUS_FRAME, 0)
        if result < 0:
            raise OpusError(f'opus_decode failed: {result}')
        if result > OPUS_FRAME:
            raise OpusError('opus_decode returned an invalid sample count')
        raw = ctypes.string_at(pcm, result * 2)
        if sys.byteorder != 'little':
            samples = array.array('h')
            samples.frombytes(raw)
            samples.byteswap()
            raw = samples.tobytes()
        return raw

    def close(self):
        if self.handle is not None:
            self.library.opus_decoder_destroy(self.handle)
            self.handle = None


class ReportStats:
    def __init__(self):
        self.reports = 0
        self.audio = 0
        self.ordinary = 0
        self.other = 0
        self.empty = 0
        self.ids = {}
        self.sizes = {}

    def feed(self, report):
        self.reports += 1
        kind = report_kind(report)
        setattr(self, kind, getattr(self, kind) + 1)
        if report:
            key = f'0x{report[0]:02x}'
            self.ids[key] = self.ids.get(key, 0) + 1
        self.sizes[len(report)] = self.sizes.get(len(report), 0) + 1
        return kind

    def summary(self):
        return {
            'reports': self.reports, 'audio_reports': self.audio,
            'ordinary_reports': self.ordinary, 'other_reports': self.other,
            'empty_reports': self.empty,
            'report_ids': self.ids, 'report_sizes': self.sizes,
        }


def pcm_levels(pcm):
    samples = array.array('h')
    samples.frombytes(pcm)
    if sys.byteorder != 'little':
        samples.byteswap()
    if not samples:
        return {'peak': 0, 'rms': 0}
    peak = max(abs(value) for value in samples)
    rms = round(math.sqrt(sum(value * value for value in samples) / len(samples)))
    return {'peak': peak, 'rms': rms}


class MicRecorder:
    def __init__(self, output, decoder):
        self.output = output
        self.decoder = decoder
        self.pcm = bytearray()
        self.stats = ReportStats()
        self.audio_frames = 0
        self.decode_errors = 0

    def feed(self, report):
        kind = self.stats.feed(report)
        if kind != 'audio':
            return False
        try:
            pcm = self.decoder.decode(mic_frame(report))
        except (OpusError, ValueError):
            self.decode_errors += 1
            return False
        self.pcm.extend(pcm)
        self.audio_frames += 1
        return True

    def close(self):
        with wave.open(str(self.output), 'wb') as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(OPUS_RATE)
            output.writeframes(bytes(self.pcm))

    def summary(self, error=None):
        result = self.stats.summary()
        result.update({
            'audio_frames': self.audio_frames,
            'decode_errors': self.decode_errors,
            'pcm_bytes': len(self.pcm),
            'seconds': len(self.pcm) / (OPUS_RATE * 2),
            'output': str(self.output),
            **pcm_levels(self.pcm),
        })
        if error:
            result['error'] = error
        return result


class MicEnableWriter:
    def __init__(self, fd, interval=KEEPALIVE_SECONDS, write=None):
        self.fd = fd
        self.interval = interval
        self.write = write or os.write
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='dualsense-mic-enable', daemon=True)
        self.error = None

    def start(self):
        self.thread.start()

    def _run(self):
        seq = 0
        failures = 0
        while not self.stop.is_set():
            try:
                written = self.write(self.fd, build_mic_enable(seq=seq, on=True))
                if written != ENABLE_SIZE:
                    raise OSError(f'short HID write: {written}/{ENABLE_SIZE}')
                seq = (seq + 1) & 0x0F
                failures = 0
            except BlockingIOError:
                failures += 1
                if failures >= 10:
                    self.error = 'DualSense HID write remained busy'
                    return
                self.stop.wait(.05)
                continue
            except OSError as error:
                self.error = f'DualSense HID write failed: {error}'
                return
            self.stop.wait(self.interval)

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=2)
        if self.thread.is_alive():
            self.error = self.error or 'DualSense HID writer did not stop'


def resolve_device(explicit=None):
    if explicit:
        return explicit
    devices = find_dualsense_hidraw()
    if not devices:
        raise RuntimeError('no Bluetooth DualSense 054C:0CE6 hidraw device found')
    if len(devices) > 1:
        raise RuntimeError('multiple DualSense devices found; pass --device /dev/hidrawN')
    return devices[0]


def padd_dualsense_selected(path='/run/padd/mapping-state.json'):
    try:
        state = json.loads(Path(path).read_text())
        device = state.get('device') or {}
        device_id = device.get('id', '').lower()
        return state.get('output_blocked') is True or '054c-0ce6' in device_id
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, AttributeError):
        return True


def probe_safe(device, seconds, clock=time.monotonic, selector=select.select, reader=os.read):
    fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    stats = ReportStats()
    try:
        get_feature(fd)
        start = clock()
        while clock() - start < seconds:
            ready = selector([fd], [], [], .1)[0]
            if not ready:
                continue
            try:
                report = reader(fd, 1024)
            except BlockingIOError:
                continue
            if not report:
                break
            stats.feed(report)
    finally:
        os.close(fd)
    return stats.summary()


def capture(device, output, seconds, clock=time.monotonic, selector=select.select,
            reader=os.read, decoder_factory=OpusDecoder, writer_class=MicEnableWriter):
    decoder = decoder_factory()
    try:
        fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)
    except BaseException:
        decoder.close()
        raise
    recorder = MicRecorder(output, decoder)
    writer = writer_class(fd)
    error = None
    try:
        get_feature(fd)
        writer.start()
        start = clock()
        last_report = start
        while clock() - start < seconds:
            if writer.error:
                error = writer.error
                break
            ready = selector([fd], [], [], .1)[0]
            now = clock()
            if not ready:
                if now - last_report > 2:
                    error = 'no HID reports for 2 seconds after enabling the microphone'
                    break
                continue
            try:
                report = reader(fd, 1024)
            except BlockingIOError:
                continue
            if not report:
                error = 'DualSense HID disconnected'
                break
            last_report = now
            recorder.feed(report)
    finally:
        writer.close()
        if writer.error:
            error = error or writer.error
        recorder.close()
        decoder.close()
        os.close(fd)
    return recorder.summary(error)


def bounded_seconds(value):
    seconds = float(value)
    if not .1 <= seconds <= 60:
        raise argparse.ArgumentTypeError('seconds must be between 0.1 and 60')
    return seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='action', required=True)
    subparsers.add_parser('list', help='list DualSense hidraw devices')
    for action in ('probe-safe', 'capture'):
        sub = subparsers.add_parser(action)
        sub.add_argument('--device', help='explicit /dev/hidrawN path')
        sub.add_argument('--seconds', type=bounded_seconds, default=3 if action == 'probe-safe' else 10)
    subparsers.choices['capture'].add_argument('--output', required=True, help='48 kHz mono WAV path')
    args = parser.parse_args(argv)
    if args.action == 'list':
        print(json.dumps({'devices': find_dualsense_hidraw()}))
        return 0
    device = resolve_device(args.device)
    if args.action == 'capture' and padd_dualsense_selected():
        raise RuntimeError(
            'padd is using DualSense; stop motion and select Xbox or stop padd before capture')
    if args.action == 'probe-safe':
        result = probe_safe(device, args.seconds)
        result['mode'] = 'read-only; no microphone enable report sent'
    else:
        result = capture(device, args.output, args.seconds)
    print(json.dumps(result, ensure_ascii=False))
    if args.action == 'probe-safe':
        return 0 if result['ordinary_reports'] or result['audio_reports'] else 2
    return 0 if result['audio_frames'] and not result.get('error') else 2


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, OpusError, RuntimeError, ValueError) as error:
        print(f'dualsense microphone probe failed: {error}', file=sys.stderr)
        sys.exit(1)

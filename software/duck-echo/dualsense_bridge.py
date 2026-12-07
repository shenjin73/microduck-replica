#!/usr/bin/env python3
"""Filtered DualSense gamepad and Bluetooth microphone bridge.

Only ordinary controller reports reach the virtual Xbox-compatible device.
Microphone reports are decoded to 48 kHz stereo PCM on a private Unix socket.
"""
import argparse
import array
import fcntl
import json
import os
import queue
import select
import signal
import socket
import stat
import struct
import sys
import threading
import time
from pathlib import Path

from dualsense_mic import (
    MicEnableWriter, OpusDecoder, OpusError, REPORT_ID, build_mic_enable,
    get_feature, mic_frame, resolve_device,
)

BUTTON_CODES = {
    'a': 0x130, 'b': 0x131, 'x': 0x133, 'y': 0x134,
    'lb': 0x136, 'rb': 0x137, 'select': 0x13A, 'start': 0x13B,
    'guide': 0x13C, 'ls': 0x13D, 'rs': 0x13E,
}
AXIS_CODES = {'lx': 0, 'ly': 1, 'lt': 2, 'rx': 3, 'ry': 4, 'rt': 5, 'dx': 16, 'dy': 17}
VIRTUAL_NAME = 'Microduck DualSense Filtered'
PCM_SOCKET = '/run/dualsense-mic/pcm.sock'


def stick_value(raw):
    if raw == 128:
        return 0.0
    return (raw - 128) / (128 if raw < 128 else 127)


def parse_controller(report):
    if len(report) != 78 or report[0] != REPORT_ID or report[1] & 0x02:
        return None
    first, second = report[9], report[10]
    hat = first & 0x0F
    if hat > 8:
        return None
    buttons = set()
    for name, mask in (('x', 0x10), ('a', 0x20), ('b', 0x40), ('y', 0x80)):
        if first & mask:
            buttons.add(name)
    for name, mask in (
            ('lb', 0x01), ('rb', 0x02), ('select', 0x10), ('start', 0x20),
            ('ls', 0x40), ('rs', 0x80)):
        if second & mask:
            buttons.add(name)
    if report[11] & 0x01:
        buttons.add('guide')
    return {
        'axes': {
            'lx': stick_value(report[2]), 'ly': stick_value(report[3]),
            'lt': report[6] / 255, 'rx': stick_value(report[4]),
            'ry': stick_value(report[5]), 'rt': report[7] / 255,
            'dx': int(hat in (1, 2, 3)) - int(hat in (5, 6, 7)),
            'dy': int(hat in (3, 4, 5)) - int(hat in (7, 0, 1)),
        },
        'buttons': buttons,
    }


def controller_neutral(state):
    axes = state['axes']
    sticks = ('lx', 'ly', 'rx', 'ry')
    return (not state['buttons'] and all(abs(axes[name]) < .15 for name in sticks)
            and axes['lt'] < .05 and axes['rt'] < .05
            and not axes['dx'] and not axes['dy'])


class VirtualXbox:
    def __init__(self, path='/dev/uinput'):
        self.fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        self.last = {}
        try:
            for event in (0, 1, 3):
                fcntl.ioctl(self.fd, 0x40045564, event)
            for key in BUTTON_CODES.values():
                fcntl.ioctl(self.fd, 0x40045565, key)
            for axis in AXIS_CODES.values():
                fcntl.ioctl(self.fd, 0x40045567, axis)
            for name, axis in AXIS_CODES.items():
                low, high, flat = -32768, 32767, 128
                if name in ('lt', 'rt'):
                    low, high, flat = 0, 255, 0
                elif name in ('dx', 'dy'):
                    low, high, flat = -1, 1, 0
                fcntl.ioctl(self.fd, 0x401C5504,
                            struct.pack('HHiiiiii', axis, 0, 0, low, high, 0, flat, 0))
            fcntl.ioctl(self.fd, 0x405C5503,
                        struct.pack('HHHH80sI', 3, 0x045E, 0x028E, 0x0114,
                                    VIRTUAL_NAME.encode(), 0))
            fcntl.ioctl(self.fd, 0x5501)
            self.send({'axes': {}, 'buttons': set()})
        except BaseException:
            os.close(self.fd)
            raise

    def send(self, state):
        axes = state['axes']
        buttons = state['buttons']
        report = {}
        for name, code in AXIS_CODES.items():
            value = axes.get(name, 0)
            if name in ('lt', 'rt'):
                raw = round(value * 255)
            elif name in ('dx', 'dy'):
                raw = int(value)
            else:
                raw = round(value * (32767 if value >= 0 else 32768))
            report[(3, code)] = raw
        report.update({(1, code): int(name in buttons) for name, code in BUTTON_CODES.items()})
        events = [struct.pack('llHHi', 0, 0, kind, code, value)
                  for (kind, code), value in report.items() if self.last.get((kind, code)) != value]
        if events:
            events.append(struct.pack('llHHi', 0, 0, 0, 0, 0))
            data = b''.join(events)
            if os.write(self.fd, data) != len(data):
                raise OSError('short uinput write')
            self.last = report

    def close(self):
        if self.fd is not None:
            try:
                fcntl.ioctl(self.fd, 0x5502)
            finally:
                os.close(self.fd)
                self.fd = None


class FilteredController:
    def __init__(self, device, neutral_only=False):
        self.device = device
        self.neutral_only = neutral_only
        self.forwarded = 0
        self.audio_dropped = 0
        self.unknown_dropped = 0
        self.non_neutral_dropped = 0
        self.buttons_seen = set()
        self.signature = None

    def feed(self, report):
        if len(report) > 1 and report[0] == REPORT_ID and report[1] & 0x02:
            self.audio_dropped += 1
            return False
        if len(report) != 78 or not report or report[0] != REPORT_ID:
            self.unknown_dropped += 1
            return False
        # Bluetooth DualSense reports arrive at roughly 700/s.  Between stick
        # or button changes the state bytes repeat, and parsing them into a
        # dict plus diffing the uinput events is the expensive part of this
        # loop.  Compare the raw state bytes first and skip duplicates.
        signature = bytes(report[2:12])
        if signature == self.signature:
            return False
        state = parse_controller(report)
        if state is None:
            self.unknown_dropped += 1
            return False
        self.signature = signature
        if self.neutral_only and not controller_neutral(state):
            self.non_neutral_dropped += 1
            return False
        self.buttons_seen.update(state['buttons'])
        self.device.send(state)
        self.forwarded += 1
        return True

    def summary(self):
        return {
            'gamepad_forwarded': self.forwarded,
            'gamepad_audio_dropped': self.audio_dropped,
            'gamepad_unknown_dropped': self.unknown_dropped,
            'gamepad_non_neutral_dropped': self.non_neutral_dropped,
            'gamepad_buttons_seen': sorted(self.buttons_seen),
        }


class PcmServer:
    def __init__(self, path=PCM_SOCKET):
        self.path = Path(path)
        self.server = None
        self.started = False
        self.client = None
        self.lock = threading.Lock()
        self.queue = queue.Queue(maxsize=100)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='dualsense-pcm', daemon=True)
        self.frames = 0
        self.disconnected = 0
        self.overflow = 0

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.exists():
            if not stat.S_ISSOCK(self.path.lstat().st_mode):
                raise RuntimeError('PCM socket path is not a socket')
            self.path.unlink()
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self.server.listen(1)
        self.server.settimeout(.2)
        self.started = True
        self.thread.start()

    def _clear_queue(self):
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                return

    def _drop_client(self):
        with self.lock:
            if self.client is not None:
                self.client.close()
                self.client = None
                self.disconnected += 1
        self._clear_queue()

    def _run(self):
        while not self.stop.is_set():
            with self.lock:
                client = self.client
            if client is None:
                self._clear_queue()
                try:
                    client, _ = self.server.accept()
                    client.settimeout(.5)
                    with self.lock:
                        self.client = client
                except socket.timeout:
                    continue
                except OSError:
                    if self.stop.is_set():
                        break
                    raise
            try:
                pcm = self.queue.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                client.sendall(pcm)
            except OSError:
                self._drop_client()

    def feed(self, mono):
        with self.lock:
            if self.client is None:
                return
        samples = array.array('h')
        samples.frombytes(mono)
        if sys.byteorder != 'little':
            samples.byteswap()
        # C-level slice assignment is much cheaper than a Python generator
        # duplicating every sample for the stereo socket.
        stereo = array.array('h', bytes(len(samples) * 4))
        stereo[0::2] = samples
        stereo[1::2] = samples
        if sys.byteorder != 'little':
            stereo.byteswap()
        with self.lock:
            if self.client is None:
                return
            try:
                self.queue.put_nowait(stereo.tobytes())
                self.frames += 1
            except queue.Full:
                self.overflow += 1

    def close(self):
        self.stop.set()
        if self.server is not None:
            self.server.close()
        self._drop_client()
        if self.thread.ident is not None:
            self.thread.join(timeout=2)
        if self.started:
            self.path.unlink(missing_ok=True)
            self.started = False

    def summary(self):
        return {'pcm_frames_sent': self.frames, 'pcm_overflow': self.overflow,
                'pcm_disconnects': self.disconnected}


class DualSenseBridge:
    def __init__(self, device, enable_mic=True, neutral_only=False, pcm_path=PCM_SOCKET,
                 virtual_factory=VirtualXbox, decoder_factory=OpusDecoder,
                 writer_class=MicEnableWriter, pcm_factory=PcmServer):
        self.device = device
        self.enable_mic = enable_mic
        self.virtual = virtual_factory()
        self.controller = FilteredController(self.virtual, neutral_only)
        self.decoder = None
        try:
            self.decoder = decoder_factory() if enable_mic else None
            self.pcm = pcm_factory(pcm_path)
        except BaseException:
            if self.decoder is not None:
                self.decoder.close()
            self.virtual.close()
            raise
        self.writer_class = writer_class
        self.stats = {'audio_frames': 0, 'decode_errors': 0}

    def run(self, seconds=None, clock=time.monotonic, selector=select.select, reader=os.read):
        flags = os.O_RDWR if self.enable_mic else os.O_RDONLY
        fd = None
        writer = None
        error = None
        try:
            fd = os.open(self.device, flags | os.O_NONBLOCK)
            writer = self.writer_class(fd) if self.enable_mic else None
            get_feature(fd)
            self.pcm.start()
            if writer is not None:
                writer.start()
            start = clock()
            last_report = start
            while seconds is None or clock() - start < seconds:
                if writer is not None and writer.error:
                    error = writer.error
                    break
                ready = selector([fd], [], [], .1)[0]
                now = clock()
                if not ready:
                    if now - last_report > 2:
                        error = 'no DualSense HID reports for 2 seconds'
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
                self.controller.feed(report)
                frame = mic_frame(report)
                if self.enable_mic and frame is not None:
                    try:
                        self.pcm.feed(self.decoder.decode(frame))
                        self.stats['audio_frames'] += 1
                    except (OpusError, ValueError):
                        self.stats['decode_errors'] += 1
        finally:
            if writer is not None:
                writer.close()
                if writer.error:
                    error = error or writer.error
                try:
                    os.write(fd, build_mic_enable(on=False))
                except OSError:
                    pass
            self.pcm.close()
            if fd is not None:
                os.close(fd)
            self.virtual.close()
            if self.decoder is not None:
                self.decoder.close()
        return self.summary(error)

    def summary(self, error=None):
        result = {**self.controller.summary(), **self.pcm.summary(), **self.stats}
        if error:
            result['error'] = error
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device', help='explicit /dev/hidrawN path')
    parser.add_argument('--seconds', type=float, help='exit after this many seconds for testing')
    parser.add_argument('--no-mic', action='store_true', help='only filter gamepad reports')
    parser.add_argument('--neutral-only', action='store_true', help='drop every non-neutral gamepad state')
    parser.add_argument('--pcm-socket', default=PCM_SOCKET)
    args = parser.parse_args(argv)
    if args.seconds is not None and not .1 <= args.seconds <= 3600:
        parser.error('--seconds must be between 0.1 and 3600')
    device = resolve_device(args.device)
    bridge = DualSenseBridge(device, not args.no_mic, args.neutral_only, args.pcm_socket)
    def stop(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        result = bridge.run(args.seconds)
    except KeyboardInterrupt:
        result = bridge.summary()
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result.get('error') else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, OpusError, RuntimeError, ValueError) as error:
        print(f'DualSense bridge failed: {error}', file=sys.stderr)
        sys.exit(1)

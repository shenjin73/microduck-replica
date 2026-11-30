#!/usr/bin/env python3
import json
import logging
import os
import select
import signal
import socket
import struct
import sys
import threading

LOG = logging.getLogger('r3-voice-bridge')
EVENT = struct.Struct('@qqHHi')
R3 = 318
CONTROL_SOCKET = '/run/duck-echo/control.sock'
INPUT_NAME = os.environ.get('R3_INPUT_NAME')


def control(method, **params):
    request = {'method': method, **params}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1.5)
        client.connect(CONTROL_SOCKET)
        client.sendall((json.dumps(request, separators=(',', ':')) + '\n').encode())
        data = client.recv(65536)
    result = json.loads(data)
    if not isinstance(result, dict) or result.get('ok') is not True:
        raise RuntimeError(str(result.get('error') or 'voice control refused'))
    return result.get('status') or {}


class R3Bridge:
    def __init__(self, stopped):
        self.stopped = stopped
        self.enabled_by_bridge = False

    def toggle(self):
        current = control('status')
        listening = current.get('listening') is True
        control('set', listening=not listening)
        self.enabled_by_bridge = not listening
        LOG.info('listening %s', 'ON' if not listening else 'OFF')

    def close(self):
        if self.enabled_by_bridge:
            try:
                control('set', listening=False)
            except (OSError, RuntimeError, ValueError):
                pass
            self.enabled_by_bridge = False

    def run(self, echo):
        while not self.stopped.is_set():
            try:
                found = echo.devices()
                if INPUT_NAME:
                    found = [item for item in found if item['name'] == INPUT_NAME]
                if not found:
                    self.stopped.wait(1)
                    continue
                item = found[0]
                fd = os.open(item['path'], os.O_RDONLY | os.O_NONBLOCK)
                try:
                    pressed = echo.right_pressed(fd)
                    LOG.info('watching %s (%s)', item['name'], item['path'])
                    while not self.stopped.is_set():
                        readable, _, _ = select.select([fd], [], [], 1)
                        if not readable:
                            continue
                        raw = os.read(fd, EVENT.size * 32)
                        if not raw:
                            raise OSError('gamepad disconnected')
                        for _, _, kind, code, value in EVENT.iter_unpack(raw):
                            if kind == 0 and code == 3:
                                pressed = echo.right_pressed(fd)
                            elif kind == 1 and code == R3:
                                if value == 1 and not pressed:
                                    self.toggle()
                                pressed = bool(value)
                finally:
                    os.close(fd)
            except (OSError, ValueError, RuntimeError) as error:
                LOG.warning('input/control unavailable: %s', error)
                self.stopped.wait(1)


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    sys.path.insert(0, os.environ.get(
        'DUCK_ECHO_DIR', '/opt/microduck/software/current/duck-echo'))
    import duck_echo as echo
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    bridge = R3Bridge(stopped)
    try:
        bridge.run(echo)
    finally:
        bridge.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

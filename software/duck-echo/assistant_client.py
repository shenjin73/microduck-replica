import base64
import json
import logging
import socket
import threading

LOG = logging.getLogger('assistant-client')


class AssistantClient:
    def __init__(self, path='/run/microduck-assistant/control.sock'):
        self.path = path
        self.condition = threading.Condition()
        self.queue = []
        self.current = None
        self.closed = False
        self.last_error = None
        self.thread = threading.Thread(target=self._run, name='assistant-client', daemon=True)
        self.thread.start()

    def submit(self, pcm, text=None):
        self.cancel()
        with self.condition:
            if self.closed:
                return
            self.queue = [(pcm, text)]
            self.condition.notify_all()

    def cancel(self):
        with self.condition:
            self.queue.clear()
            current = self.current
        if current is not None:
            try:
                current.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                current.close()
            except OSError:
                pass

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.cancel()
        self.thread.join(timeout=2)

    def _run(self):
        while True:
            with self.condition:
                while not self.queue and not self.closed:
                    self.condition.wait()
                if self.closed:
                    return
                pcm, text = self.queue.pop(0)
                self.last_error = None
            client = None
            try:
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.settimeout(5)
                client.connect(self.path)
                with self.condition:
                    self.current = client
                request = {'op': 'ask', 'pcm_b64': base64.b64encode(pcm).decode('ascii')}
                if isinstance(text, str) and text.strip():
                    request['text'] = text.strip()[:1000]
                client.sendall((json.dumps(request, separators=(',', ':')) + '\n').encode())
                stream = client.makefile('rb')
                while True:
                    line = stream.readline(65536)
                    if not line:
                        break
                    event = json.loads(line)
                    if event.get('event') == 'done':
                        break
                    if event.get('event') == 'error':
                        raise RuntimeError(str(event.get('error') or 'assistant failed'))
            except (OSError, ValueError, RuntimeError) as error:
                with self.condition:
                    self.last_error = str(error)[:240]
                LOG.warning('assistant request ended: %s', self.last_error)
            finally:
                with self.condition:
                    if self.current is client:
                        self.current = None
                if client is not None:
                    client.close()

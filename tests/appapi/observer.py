"""Synthetic Nextcloud metadata and an echo target for HaRP routing tests."""
import base64
import hashlib
import hmac
import ipaddress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
import re
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

METADATA = Path('/run/harp/metadata')
METADATA.mkdir(parents=True, exist_ok=True)
GUEST_STATE = {'dns_ready': False, 'dns_address': None}


class Recorder:
    """The output stream of an answer, which keeps its first bytes for the log."""

    def __init__(self, stream):
        self.stream, self.head = stream, b''

    def write(self, data):
        self.head += bytes(data)[:200 - len(self.head)]
        return self.stream.write(data)

    def flush(self):
        return self.stream.flush()

    def __getattr__(self, name):
        # closed, close and the rest of the stream, which the handler uses in finish(), also after a failed write
        return getattr(self.stream, name)


class Observer(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_arguments):
        pass

    def send_json(self, status, body):
        content = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        # an answer to HEAD carries no body: on a kept-alive connection the client reads those bytes as the status line
        # of its next answer
        if self.command != 'HEAD':
            self.wfile.write(content)

    def forward_legacy_docker(self):
        # AppAPI asks `HEAD /_ping` without an API version right before it creates a container (DockerActions::isPodman)
        if not re.match(r'^/_ping$|^/v[0-9]+\.[0-9]+/', urlsplit(self.path).path):
            return False
        settings = METADATA / 'legacy-engine'
        if not settings.is_file():
            self.send_json(404, {'error': 'The legacy engine fixture is not configured'})
            return True
        values = json.loads(settings.read_text())
        key = values['shared_key']
        user = values.get('user')
        if not isinstance(key, str) or not key or not isinstance(user, str) \
                or not re.fullmatch(r'[A-Za-z0-9_-]+', user) or values.get('engine_port') != 24001:
            raise ValueError('The legacy adapter requires its selected private engine and synthetic key')
        expected = 'Basic ' + base64.b64encode((user + ':' + key).encode()).decode()
        if not hmac.compare_digest(self.headers.get('Authorization', ''), expected):
            self.send_json(403, {'error': 'The legacy engine requires its synthetic Basic credentials'})
            return True
        content = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        # the engine of the private guest, as a Docker Socket Proxy gives it to AppAPI: HaRP answers only inspection, logs
        # and image pulls on its engine route (`docker_engine_backend` of haproxy.cfg.template) and denies the volume and
        # container creation that the legacy daemon type sends
        request = urllib.request.Request('http://legacy-engine:2375' + self.path,
            data=content if content else None, method=self.command,
            headers={'Content-Type': self.headers.get('Content-Type', 'application/json')})
        try:
            response = urllib.request.urlopen(request, timeout=90)
        except urllib.error.HTTPError as error:
            response = error
        except Exception as error:
            # a failure of the engine reaches AppAPI as a complete answer with its cause, and the log of the observer names it
            print('legacy engine: ' + self.command + ' ' + self.path + ' failed: ' + repr(error), flush=True)
            self.send_json(502, {'message': 'The engine of the private guest failed: ' + repr(error)})
            return True
        print('legacy engine: ' + self.command + ' ' + self.path + ' answered ' + str(response.status)
              + ' (request headers ' + repr(sorted(self.headers.keys())) + ', engine headers ' + repr(sorted(response.headers.keys())) + ')',
              flush=True)
        # one request per connection: no state of an earlier answer can precede the status line of the next one
        self.close_connection = True
        written = Recorder(self.wfile)
        self.wfile = written
        with response:
            self.send_response(response.status)
            self.send_header('Connection', 'close')
            self.send_header('Content-Type', response.headers.get('Content-Type', 'application/json'))
            length = response.headers.get('Content-Length')
            # no body follows a 204 or 304 answer, which the engine sends without a length (the terminating chunk of a
            # chunked answer would be read as the status line of the next request on the same connection)
            bodyless = response.status in (204, 304)
            if length is not None:
                self.send_header('Content-Length', length)
            elif not bodyless:
                self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            if self.command != 'HEAD' and not bodyless:
                while True:
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk if length is not None else format(len(chunk), 'x').encode() + b'\r\n' + chunk + b'\r\n')
                    self.wfile.flush()
                if length is None:
                    self.wfile.write(b'0\r\n\r\n')
                    self.wfile.flush()
        print('legacy engine: the first bytes sent to AppAPI: ' + repr(written.head), flush=True)
        self.wfile = written.stream
        return True

    def do_GET(self):
        if self.forward_legacy_docker():
            return
        path = urlsplit(self.path).path
        if path.startswith('/ocs/') and parse_qs(urlsplit(self.path).query).get('appId') == ['fixture']:
            return self.send_json(200, {'exapp_token': 'synthetic-signed-request', 'exapp_version': '1.0.0',
                                       'host': 'observer', 'port': 8088, 'routes': []})
        target = METADATA / 'nextcloud-host'
        if path.startswith(('/ocs/', '/index.php/apps/app_api/')) and target.is_file():
            request = urllib.request.Request('http://' + target.read_text().strip() + ':8080' + self.path,
                headers=dict(self.headers) | {'Host': 'nextcloud-nginx:8080'})
            try:
                response = urllib.request.urlopen(request, timeout=25)
            except urllib.error.HTTPError as error:
                response = error
            content = response.read()
            self.send_response(response.status)
            self.send_header('Content-Type', response.headers.get('Content-Type', 'application/json'))
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if path == '/guest-state':
            state = dict(GUEST_STATE)
            current = target.read_text().strip() if target.is_file() else None
            state['dns_ready'] = bool(current and state.get('dns_ready') is True
                                      and state.get('dns_address') == current)
            return self.send_json(200, state)
        if path.startswith('/guest/'):
            name = path.removeprefix('/guest/')
            if name not in {'frpc.toml', 'client.crt', 'client.key', 'ca.crt', 'nextcloud-host'}:
                return self.send_json(404, {'error': 'Unknown bootstrap resource'})
            resource = METADATA / name
            if not resource.is_file():
                return self.send_json(404, {'error': 'Bootstrap resource is not ready'})
            content = resource.read_bytes()
            self.send_response(200)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if path == '/echo':
            return self.send_json(200, {'path': self.path, 'headers': dict(self.headers)})
        if path == '/ws' and self.headers.get('Upgrade', '').lower() == 'websocket':
            key = self.headers['Sec-WebSocket-Key']
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', accept)
            self.end_headers()
            self.wfile.flush()
            first, second = self.rfile.read(2)
            length = second & 127
            if length == 126:
                length = struct.unpack('!H', self.rfile.read(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', self.rfile.read(8))[0]
            mask = self.rfile.read(4) if second & 128 else b''
            payload = self.rfile.read(length)
            if mask:
                payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            if len(payload) >= 126:
                raise ValueError('The fixture accepts short WebSocket frames')
            self.wfile.write(bytes((first, len(payload))) + payload)
            self.wfile.flush()
            self.close_connection = True
            return
        self.send_json(404, {'error': 'No synthetic application metadata'})

    def do_POST(self):
        if self.forward_legacy_docker():
            return
        content = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        if self.path == '/guest-ready':
            try:
                values = parse_qs(content.decode('ascii'), strict_parsing=True)
                if set(values) != {'dns-ready', 'address'} or values['dns-ready'] != ['1'] or len(values['address']) != 1:
                    raise ValueError('The DNS receipt requires one resolved callback address')
                address = ipaddress.IPv4Address(values['address'][0])
                if not address.is_private or address.is_loopback or address.is_link_local:
                    raise ValueError('The DNS receipt requires its private callback address')
            except (ValueError, UnicodeError):
                return self.send_json(400, {'error': 'The DNS receipt has no valid private IPv4 address'})
            target = METADATA / 'nextcloud-host'
            if not target.is_file() or target.read_text().strip() != str(address):
                return self.send_json(409, {'accepted': False, 'error': 'The DNS receipt belongs to another publication'})
            GUEST_STATE.update(dns_ready=True, dns_address=str(address))
            return self.send_json(200, {'accepted': True})
        self.send_json(404, {'error': 'Unknown guest observation'})

    def do_DELETE(self):
        if not self.forward_legacy_docker():
            self.send_json(404, {'error': 'Unknown legacy Docker operation'})

    do_PUT = do_DELETE
    do_HEAD = do_DELETE


ThreadingHTTPServer(('0.0.0.0', 8088), Observer).serve_forever()

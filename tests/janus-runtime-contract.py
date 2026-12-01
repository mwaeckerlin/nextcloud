"""Reach the actual Janus WebSocket transport of the selected runtime image."""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent


def receive(connection, minimum, buffer):
    while len(buffer) < minimum:
        chunk = connection.recv(4096)
        if not chunk:
            raise ConnectionError('The Janus transport closed before its complete frame')
        buffer += chunk
    return buffer


def command(arguments, owner, capture=True):
    environment = dict(os.environ, NEXTCLOUD_TEST_OWNER=owner,
                       NEXTCLOUD_CONTRACT_IMAGE='janus-websocket:' + sys.argv[1])
    admission = (arguments[:2] == [sys.executable, str(ROOT / 'tests/image_docker.py')]
                 and arguments[2:3] in (['run'], ['start']))
    result = subprocess.run(arguments, cwd=ROOT, env=environment, capture_output=capture,
                            text=True, timeout=None if admission else 90)
    if result.returncode:
        raise RuntimeError('Janus runtime command failed: ' + (result.stdout or '') + (result.stderr or ''))
    return result.stdout.strip() if capture else ''


def main():
    image = sys.argv[1]
    owner = os.environ.get('NEXTCLOUD_TEST_OWNER') or 'local-janus-' + os.urandom(16).hex()
    helper = [sys.executable, str(ROOT / 'tests/image_docker.py')]
    identity = None
    suffix = hashlib.sha256((owner + 'janus-websocket:' + image).encode()).hexdigest()[:16]
    record = ROOT / '.test-results' / ('image-resources-' + suffix + '.json')
    try:
        identity = command([*helper, 'create', '--pull=never', '--publish', '127.0.0.1::8188',
                            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                            '--memory', '128m', '--pids-limit', '64', image], owner)
        command([*helper, 'start', identity], owner)
        facts = json.loads(command(['docker', 'inspect', '--format',
            '{"State":{{json .State}},"Ports":{{json .NetworkSettings.Ports}},"Image":{{json .Image}}}', identity], owner))
        bindings = facts['Ports'].get('8188/tcp') or []
        if len(bindings) != 1 or bindings[0]['HostIp'] != '127.0.0.1':
            logs = command([*helper, 'logs', identity], owner)
            raise AssertionError('The Janus fixture has no unique loopback WebSocket endpoint. State: '
                                 + json.dumps(facts['State']) + '\n' + logs)
        endpoint = ('127.0.0.1', int(bindings[0]['HostPort']))
        deadline = time.monotonic() + 30
        diagnostic = ''
        while True:
            try:
                with socket.create_connection(endpoint, timeout=1) as connection:
                    connection.settimeout(2)
                    key = base64.b64encode(os.urandom(16)).decode()
                    request = ('GET /janus HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                               'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                               'Sec-WebSocket-Protocol: janus-protocol\r\nSec-WebSocket-Key: ' + key + '\r\n\r\n')
                    connection.sendall(request.encode())
                    response = b''
                    while b'\r\n\r\n' not in response and len(response) < 8192:
                        chunk = connection.recv(4096)
                        if not chunk:
                            break
                        response += chunk
                    header = response.decode('latin1')
                    expected = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
                    fields = {line.partition(':')[0].lower(): line.partition(':')[2].strip()
                              for line in header.split('\r\n')[1:] if ':' in line}
                    if (not header.startswith('HTTP/1.1 101 ') or fields.get('sec-websocket-accept') != expected
                            or fields.get('sec-websocket-protocol') != 'janus-protocol'):
                        raise AssertionError('The actual Janus transport rejected its WebSocket protocol: ' + header)
                    # The real API must parse a masked client message and answer it.
                    payload = json.dumps({'janus': 'info', 'transaction': 'runtime-transport-contract'}).encode()
                    mask = os.urandom(4)
                    connection.sendall(bytes([0x81, 0x80 | len(payload)]) + mask
                                       + bytes(value ^ mask[index % 4] for index, value in enumerate(payload)))
                    answer = response.partition(b'\r\n\r\n')[2]
                    answer = receive(connection, 2, answer)
                    length, offset = answer[1] & 127, 2
                    if length == 126:
                        answer = receive(connection, 4, answer)
                        length, offset = int.from_bytes(answer[2:4], 'big'), 4
                    elif length == 127:
                        answer = receive(connection, 10, answer)
                        length, offset = int.from_bytes(answer[2:10], 'big'), 10
                    if length > 1024 * 1024 or answer[1] & 128:
                        raise AssertionError('The Janus server returned an unsupported WebSocket frame')
                    while len(answer) < offset + length:
                        chunk = connection.recv(4096)
                        if not chunk:
                            raise AssertionError('The Janus API closed before its complete response')
                        answer += chunk
                    result = json.loads(answer[offset:offset + length])
                    if (result.get('janus') != 'server_info' or result.get('transaction') != 'runtime-transport-contract'
                            or 'janus.plugin.videoroom' not in result.get('plugins', {})):
                        raise AssertionError('The actual Janus API did not expose its VideoRoom plugin')
                    print('Actual Janus WebSocket API and VideoRoom plugin verified: ' + facts['Image'])
                    return 0
            except (ConnectionError, TimeoutError, OSError) as error:
                diagnostic = str(error)
                state = json.loads(command(['docker', 'inspect', '--format', '{{json .State}}', identity], owner))
                if not state.get('Running'):
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
        logs = command([*helper, 'logs', identity], owner)
        raise AssertionError('The actual Janus WebSocket API did not become available: ' + diagnostic + '\n' + logs)
    finally:
        if identity and record.is_file():
            from cleanup_runtime import clean_image_record
            clean_image_record(record, owner)


if __name__ == '__main__':
    raise SystemExit(main())

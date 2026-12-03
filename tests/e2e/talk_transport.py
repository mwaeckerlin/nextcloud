"""Verify real TURN allocation and bidirectional relayed application data."""
import base64
import hashlib
import hmac
import ipaddress
import os
import socket
import struct
import sys
import time
import unittest

MAGIC = 0x2112A442


def attribute(kind, value):
    return struct.pack('!HH', kind, len(value)) + value + bytes((-len(value)) % 4)


def packet(kind, transaction, attributes, integrity_key=None):
    body = b''.join(attribute(key, value) for key, value in attributes)
    length = len(body) + (24 if integrity_key else 0)
    header = struct.pack('!HHI', kind, length, MAGIC) + transaction
    if integrity_key:
        body += attribute(0x0008, hmac.new(integrity_key, header + body, hashlib.sha1).digest())
    return header + body


def parse(data):
    kind, length, cookie = struct.unpack('!HHI', data[:8])
    if cookie != MAGIC or len(data) != 20 + length:
        raise AssertionError('Invalid STUN frame')
    attributes = {}
    offset = 20
    while offset < len(data):
        key, size = struct.unpack('!HH', data[offset:offset + 4])
        attributes[key] = data[offset + 4:offset + 4 + size]
        offset += 4 + size + (-size) % 4
    return kind, data[8:20], attributes


def xor_address(address, transaction):
    host, port = address
    packed = ipaddress.ip_address(host).packed
    mask = struct.pack('!I', MAGIC) + transaction
    return struct.pack('!BBH', 0, 1 if len(packed) == 4 else 2, port ^ (MAGIC >> 16)) + bytes(
        value ^ mask[index] for index, value in enumerate(packed))


def decoded_address(value, transaction):
    family = value[1]
    port = struct.unpack('!H', value[2:4])[0] ^ (MAGIC >> 16)
    mask = struct.pack('!I', MAGIC) + transaction
    packed = bytes(byte ^ mask[index] for index, byte in enumerate(value[4:]))
    if len(packed) != (4 if family == 1 else 16):
        raise AssertionError('Invalid XOR address')
    return str(ipaddress.ip_address(packed)), port


def describe_error(attributes):
    """The ERROR-CODE attribute of a STUN error response, such as `401 Unauthorized`."""
    value = attributes.get(0x0009)
    if value is None or len(value) < 4:
        return 'the error response carries no ERROR-CODE attribute (attributes ' + ', '.join(hex(key) for key in sorted(attributes)) + ')'
    return str((value[2] & 0x07) * 100 + value[3]) + ' ' + value[4:].decode('utf-8', 'replace')


class TurnClient:
    def __init__(self, host, port, transport):
        self.transport = transport
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if transport == 'udp' else socket.SOCK_STREAM)
        self.socket.settimeout(float(os.environ.get('TURN_TEST_TIMEOUT', '10')))
        self.socket.connect((host, port))

    def close(self):
        self.socket.close()

    def receive(self):
        if self.transport == 'udp':
            return parse(self.socket.recv(65536))
        header = self.exact(20)
        length = struct.unpack('!H', header[2:4])[0]
        return parse(header + self.exact(length))

    def exact(self, size):
        data = b''
        while len(data) < size:
            part = self.socket.recv(size - len(data))
            if not part:
                raise AssertionError('TURN closed the TCP connection')
            data += part
        return data

    def send(self, data):
        self.socket.sendall(data)

    def request(self, kind, attributes, integrity_key=None):
        transaction = os.urandom(12)
        self.send(packet(kind, transaction, attributes, integrity_key))
        while True:
            result = self.receive()
            if result[1] == transaction:
                return result

    def authenticate(self, secret, wrong_password=False):
        kind, transaction, challenge = self.request(0x0003, [(0x0019, b'\x11\x00\x00\x00')])
        if kind != 0x0113 or 0x0014 not in challenge or 0x0015 not in challenge:
            raise AssertionError('TURN did not demand authenticated allocation')
        username = str(int(time.time()) + 3600) + ':nextcloud-transport-test'
        password = base64.b64encode(hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()).decode()
        if wrong_password:
            password = 'intentionally-invalid-test-password'
        realm = challenge[0x0014]
        self.key = hashlib.md5(username.encode() + b':' + realm + b':' + password.encode()).digest()
        self.auth = [(0x0006, username.encode()), (0x0014, realm), (0x0015, challenge[0x0015])]
        return self.request(0x0003, [(0x0019, b'\x11\x00\x00\x00'), *self.auth], self.key)


class TurnTransport(unittest.TestCase):
    def relay(self, transport):
        host = os.environ['TURN_TEST_HOST']
        port = int(os.environ.get('TURN_TEST_PORT', '3478'))
        client = TurnClient(host, port, transport)
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.settimeout(float(os.environ.get('TURN_TEST_TIMEOUT', '10')))
        peer_host = os.environ.get('TURN_TEST_PEER_HOST', client.socket.getsockname()[0])
        peer.bind((peer_host, 0))
        try:
            kind, transaction, allocated = client.authenticate(os.environ['TURN_TEST_SHARED_SECRET'])
            self.assertEqual(kind, 0x0103, 'The authenticated TURN allocation failed: ' + describe_error(allocated))
            self.assertIn(0x0016, allocated)
            relay = decoded_address(allocated[0x0016], transaction)
            peer_address = peer.getsockname()
            permission_transaction = os.urandom(12)
            permission = packet(0x0008, permission_transaction,
                                [(0x0012, xor_address(peer_address, permission_transaction)), *client.auth], client.key)
            client.send(permission)
            response = client.receive()
            self.assertEqual(response[0], 0x0108, 'TURN refused permission to the isolated peer')
            outward = b'Nextcloud TURN outbound ' + os.urandom(24)
            indication_transaction = os.urandom(12)
            client.send(packet(0x0016, indication_transaction,
                               [(0x0012, xor_address(peer_address, indication_transaction)), (0x0013, outward)]))
            received, actual_relay = peer.recvfrom(65536)
            self.assertEqual(received, outward)
            inward = b'Nextcloud TURN inbound ' + os.urandom(24)
            peer.sendto(inward, actual_relay)
            incoming = client.receive()
            self.assertEqual(incoming[0], 0x0017)
            self.assertEqual(incoming[2][0x0013], inward)
            released = client.request(0x0004, [(0x000D, bytes(4)), *client.auth], client.key)
            self.assertEqual(released[0], 0x0104)
            self.assertEqual(struct.unpack('!I', released[2][0x000D])[0], 0)
        finally:
            peer.close()
            client.close()

    def test_udp_allocation_relays_payload_in_both_directions(self):
        self.relay('udp')

    def test_tcp_allocation_relays_payload_in_both_directions(self):
        self.relay('tcp')

    def test_wrong_credentials_cannot_allocate_a_relay(self):
        client = TurnClient(os.environ['TURN_TEST_HOST'], int(os.environ.get('TURN_TEST_PORT', '3478')), 'udp')
        try:
            kind, _, result = client.authenticate(os.environ['TURN_TEST_SHARED_SECRET'], wrong_password=True)
            self.assertEqual(kind, 0x0113)
            self.assertNotIn(0x0016, result)
        finally:
            client.close()


if __name__ == '__main__':
    sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parent.parent))
    from regression import unittest_main
    unittest_main('turn-transport', sys.modules[__name__])

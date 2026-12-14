"""Protect AppAPI product bindings and local E2E attachment ownership."""
import ast
import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
from contextlib import redirect_stdout
import inspect
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import regression
import appapi_runtime as runtime

ROOT = Path(__file__).resolve().parent.parent
REMOTE_INPUTS = ('docker-compose.yml', 'docker-compose.appapi.remote.yml',
                 'nginx/docker-compose.yml', 'php-fpm/docker-compose.yml',
                 'notify-push/docker-compose.yml', 'janus/docker-compose.yml',
                 'coturn/docker-compose.yml', 'signaling/docker-compose.yml',
                 'appapi-harp/docker-compose.yml', 'tests/appapi/Dockerfile.observer',
                 'tests/appapi/observer.py', 'tests/appapi/Dockerfile.vm',
                 'tests/appapi/vm-launch.py', 'tests/appapi/guest-init', 'tests/appapi/build-initramfs.py')
ROLE_INPUTS = ('appapi-harp/Dockerfile', 'nginx/Dockerfile',
               'nginx/conf/conf.d/websocket.conf', 'nginx/conf/server.d/default.conf')
FIXTURE_INPUTS = tuple(name for name in REMOTE_INPUTS if name.startswith('tests/appapi/'))
DEFINITION_INPUTS = {
    '*': ('tests/appapi_runtime.py', 'tests/media_runtime.py', 'tests/cleanup_runtime.py'),
    'test_runtime_renders_the_actual_remote_overlay_with_isolated_frp_publication':
        ('tests/appapi_runtime.py', *REMOTE_INPUTS),
    'test_factory_and_inventory_capture_only_declared_fixture_sources':
        ('tests/appapi_runtime.py', *REMOTE_INPUTS, *ROLE_INPUTS),
    'test_declared_fixture_aliases_are_validated_before_source_reads': ('tests/appapi_runtime.py', *FIXTURE_INPUTS),
    'test_certificate_persistence_replaces_only_the_owned_harp_container': ('tests/appapi_runtime.py', *FIXTURE_INPUTS),
    'test_authentication_probes_the_excluded_remote_engine_port': ('tests/appapi_runtime.py', *FIXTURE_INPUTS),
    'test_patch_inventory_captures_only_manifest_declared_sources':
        ('tests/appapi_patch_contract.py', 'tests/appapi_process_contract.py', 'tests/fixtures/appapi/provenance.json'),
    'test_patch_manifest_and_declared_aliases_are_validated_before_reads':
        ('tests/appapi_patch_contract.py', 'tests/fixtures/appapi/provenance.json'),
    'test_legacy_guest_forwarding_uses_a_private_monitor_and_user_network': ('tests/appapi/vm-launch.py',),
    'test_legacy_observer_authenticates_and_preserves_real_docker_requests': ('tests/appapi/observer.py',),
    'test_legacy_monitor_checks_real_forwarding_and_rejects_invalid_ports': ('tests/appapi/vm-launch.py',),
    'test_vm_initramfs_uses_the_matching_kernel_modules': ('tests/appapi/build-initramfs.py',),
    'test_legacy_stream_delivers_a_small_chunk_before_upstream_completion': ('tests/appapi/observer.py',),
    'test_legacy_http_refuses_missing_and_invalid_credentials': ('tests/appapi/observer.py',),
    'test_legacy_observer_answers_an_engine_failure_with_its_cause': ('tests/appapi/observer.py',),
    'test_legacy_observer_sends_no_body_after_an_answer_without_content': ('tests/appapi/observer.py',),
    'test_dns_receipt_is_bound_to_the_current_published_callback': ('tests/appapi/observer.py',),
    'test_testdeploy_waits_for_the_new_callback_address_before_registration':
        ('tests/appapi_runtime.py', 'tests/media_runtime.py', 'tests/appapi/observer.py', 'tests/appapi/guest-init'),
    'test_legacy_callback_refuses_a_foreign_private_network':
        ('tests/appapi_runtime.py', 'tests/media_runtime.py'),
}


def selected_runtime():
    selected = regression.inside_root(ROOT / 'tests/appapi_runtime.py', ROOT.resolve())
    captured = selected.read_bytes()
    spec = importlib.util.spec_from_file_location('selected_appapi_remote_runtime', selected)
    module = importlib.util.module_from_spec(spec)
    exec(compile(captured, str(selected), 'exec'), module.__dict__)
    if module.HarpFixture.render_source.__code__.co_filename != str(selected):
        raise AssertionError('The real HaRP method differs from its selected source')
    print('Actual remote fixture source: ' + str(selected) + ' sha256=' + hashlib.sha256(captured).hexdigest(), flush=True)
    return module


def selected_patch_fixture():
    selected = regression.inside_root(ROOT / 'tests/appapi_patch_contract.py', ROOT.resolve())
    captured = selected.read_bytes()
    spec = importlib.util.spec_from_file_location('selected_appapi_patch_fixture', selected)
    module = importlib.util.module_from_spec(spec)
    exec(compile(captured, str(selected), 'exec'), module.__dict__)
    print('Actual patch fixture source: ' + str(selected) + ' sha256=' + hashlib.sha256(captured).hexdigest(), flush=True)
    return module


def copy_patch_fixture_inputs(root):
    actual = Path(__file__).resolve().parent.parent
    directory = actual / 'tests/fixtures/appapi'
    manifest_path = regression.inside_root(directory / 'provenance.json', actual)
    rows = json.loads(manifest_path.read_text())['sources']
    names = {'tests/fixtures/appapi/provenance.json', 'php-fpm/patch-appapi.php',
             'tests/appapi_process_contract.py', 'tests/image_docker.py',
             'tests/owned_compose.py', 'tests/cleanup_runtime.py'}
    names.update('tests/fixtures/appapi/' + row['fixture'] for row in rows)
    for name in names:
        source = regression.inside_root(actual / name, actual)
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return rows


def selected_observer(directory):
    selected = regression.inside_root(ROOT / 'tests/appapi/observer.py', ROOT.resolve())
    source = selected.read_bytes()
    tree = ast.parse(source, filename=str(selected))
    # Only the fixed metadata path and automatic listener startup are replaced in the test.
    nodes = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.FunctionDef))]
    namespace = {'METADATA': directory, 'GUEST_STATE': {'dns_ready': False}, '__name__': 'selected_observer'}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(selected), 'exec'), namespace)
    print('Selected Observer source: ' + str(selected) + ' sha256=' + hashlib.sha256(source).hexdigest(), flush=True)
    return namespace


class AppAPIBinding(unittest.TestCase):
    def test_vm_initramfs_uses_the_matching_kernel_modules(self):
        selected = regression.inside_root(ROOT / 'tests/appapi/build-initramfs.py', ROOT.resolve())
        spec = importlib.util.spec_from_file_location('selected_guest_initramfs', selected)
        module = importlib.util.module_from_spec(spec)
        exec(compile(selected.read_bytes(), str(selected), 'exec'), module.__dict__)
        with tempfile.TemporaryDirectory(prefix='appapi-initramfs-') as folder:
            root = Path(folder)
            kernel, guest, destination = root / 'vmlinuz', root / 'guest', root / 'initramfs'
            data = bytearray(1024)
            data[0x202:0x206] = b'HdrS'
            struct.pack_into('<H', data, 0x20e, 0x100)
            version = '6.1.2-synthetic-virt'
            header = (version + ' synthetic build\0').encode()
            data[0x300:0x300 + len(header)] = header
            kernel.write_bytes(data)
            directory = guest / 'lib/modules' / version
            driver = directory / 'kernel/fs/ext4/ext4.ko'
            driver.parent.mkdir(parents=True)
            driver.write_bytes(b'synthetic module')
            overlay = directory / 'kernel/fs/overlayfs/overlay.ko.gz'
            overlay.parent.mkdir(parents=True)
            overlay.write_bytes(b'synthetic module')
            with patch.object(module.subprocess, 'run') as process:
                module.build(kernel, guest, destination)
                process.assert_called_once_with(['mkinitfs', '-b', str(guest), '-F', 'base virtio ext4',
                                                 '-o', str(destination), version], check=True)
                process.reset_mock()
                different = guest / 'lib/modules' / (version + '-different')
                directory.rename(different)
                with self.assertRaisesRegex(ValueError, 'kernel and netboot modules differ'):
                    module.build(kernel, guest, destination)
                different.rename(directory)
                driver.unlink()
                with self.assertRaisesRegex(ValueError, 'no Ext4 driver'):
                    module.build(kernel, guest, destination)
                driver.write_bytes(b'synthetic module')
                overlay.unlink()
                with self.assertRaisesRegex(ValueError, 'no overlayfs driver'):
                    module.build(kernel, guest, destination)
                data[0x202:0x206] = b'bad!'
                kernel.write_bytes(data)
                with self.assertRaisesRegex(ValueError, 'no Linux boot header'):
                    module.build(kernel, guest, destination)
                process.assert_not_called()

    def test_dns_receipt_is_bound_to_the_current_published_callback(self):
        first, second = '172.30.6.6', '172.30.6.7'
        with tempfile.TemporaryDirectory(prefix='appapi-dns-receipt-') as folder:
            directory = Path(folder)
            namespace = selected_observer(directory)
            target = directory / 'nextcloud-host'
            target.write_text(first)
            namespace['GUEST_STATE'].update(dns_ready=True, dns_address=first)
            server = ThreadingHTTPServer(('127.0.0.1', 0), namespace['Observer'])
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(method, path, body=None):
                client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
                try:
                    client.request(method, path, body=body)
                    response = client.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    client.close()

            try:
                self.assertIs(request('GET', '/guest-state')[1]['dns_ready'], True)
                target.write_text(second)
                pending = request('GET', '/guest-state')[1]
                self.assertIs(pending['dns_ready'], False, 'A receipt for A accepted the newly published B')
                self.assertEqual(pending['dns_address'], first)
                self.assertEqual(request('POST', '/guest-ready', 'dns-ready=1&address=' + first)[0], 409)
                self.assertIs(request('GET', '/guest-state')[1]['dns_ready'], False)
                status, accepted = request('POST', '/guest-ready', 'dns-ready=1&address=' + second)
                self.assertEqual(status, 200)
                self.assertIs(accepted['accepted'], True)
                confirmed = request('GET', '/guest-state')[1]
                self.assertIs(confirmed['dns_ready'], True)
                self.assertEqual(confirmed['dns_address'], second)
                target.unlink()
                self.assertIs(request('GET', '/guest-state')[1]['dns_ready'], False)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def callback_pair(self, stale=True, foreign=False):
        module = selected_runtime()
        native_run = subprocess.run
        import media_runtime
        with tempfile.TemporaryDirectory(prefix='appapi-callback-pair-') as folder:
            root = Path(folder)
            directory = root / '.test-results/appapi-fixture-abcdef123456'
            directory.mkdir(parents=True)
            metadata = directory / 'observer-metadata'
            metadata.mkdir()
            e2e = root / '.test-results/e2e-fixture-abcdef123456'
            e2e.mkdir()
            owner, project, network = 'synthetic-callback-owner', 'synthetic-nextcloud', 'synthetic-appapi-network'
            fixture_project = 'synthetic-appapi-project'
            first, second = '172.30.6.6', '172.30.6.254'
            addresses = {'appapi-harp-container': '172.30.6.2', 'proxy-container': '172.30.6.3',
                         'observer-container': '172.30.6.4', 'vm-container': '172.30.6.5'}
            links, commands = {}, []
            observations = {'guest': [], 'registered': [], 'deleted': 0, 'container': False, 'early': False}
            phase = {'callback': first, 'legacy': False, 'reads': 0}

            class Counterpart(BaseHTTPRequestHandler):
                def log_message(self, *_arguments):
                    pass

                def reply(self, status, body):
                    content = json.dumps(body).encode()
                    self.send_response(status)
                    self.send_header('Content-Length', str(len(content)))
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(content)

                def do_GET(self):
                    if self.path == '/guest-state':
                        if (metadata / 'nextcloud-host').read_text() != phase['callback']:
                            return self.reply(409, {'error': 'The actual writer published another callback'})
                        phase['reads'] += 1
                        address = first if stale and phase['callback'] == second and phase['reads'] == 1 else phase['callback']
                        observations['guest'].append({'requested': phase['callback'], 'dns_ready': True, 'dns_address': address})
                        return self.reply(200, {'dns_ready': True, 'dns_address': address})
                    if self.path.endswith('/test_deploy/status'):
                        return self.reply(200, {'deploy': 100, 'init': 100, 'action': '', 'error': ''})
                    if self.path == '/exapps/app_api/containers/nc_app_test-deploy/json':
                        if not observations['container']:
                            return self.reply(404, {'message': 'No such container'})
                        environment = ['APP_HOST=legacy-engine', 'APP_PORT=23017',
                                       'NEXTCLOUD_URL=http://nextcloud-nginx:8080/subpath']
                        return self.reply(200, {'State': {'Running': True}, 'Config': {'Env': environment}})
                    self.reply(404, {'error': 'Unexpected callback test GET'})

                def do_POST(self):
                    content = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                    if self.path.endswith('/daemons'):
                        latest = observations['guest'][-1]
                        if latest['dns_address'] != phase['callback']:
                            observations['early'] = True
                            return self.reply(409, {'error': 'Daemon registration preceded acknowledgement for B'})
                        params = json.loads(content)['daemonConfigParams']
                        observations['registered'].append((phase['callback'], params))
                        return self.reply(200, {'success': True})
                    if self.path.endswith('/check'):
                        return self.reply(200, {'success': True})
                    if self.path.endswith('/test_deploy'):
                        observations['container'] = True
                        return self.reply(200, {'status': {'deploy': 0}})
                    self.reply(404, {'error': 'Unexpected callback test POST'})

                def do_DELETE(self):
                    if self.path.endswith('/test_deploy'):
                        observations['container'] = False
                        observations['deleted'] += 1
                    self.reply(200, {'success': True})

            server = ThreadingHTTPServer(('127.0.0.1', 0), Counterpart)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = 'http://127.0.0.1:' + str(server.server_port)
            state = e2e / 'state.sh'
            values = {'HOST_VALUE': '127.0.0.1:' + str(server.server_port), 'PROTOCOL_VALUE': 'http',
                      'WEBROOT': 'subpath', 'ADMIN_USER': 'synthetic-admin', 'ADMIN_PASS': 'synthetic-password',
                      'COMPOSE_PROJECT_NAME': project, 'NEXTCLOUD_TEST_OWNER': owner}
            state.write_text(''.join('declare -- ' + name + '=' + json.dumps(value) + '\n' for name, value in values.items()))
            state.chmod(0o600)
            context = e2e / 'context.json'
            context.write_text(json.dumps({'owner': owner}))
            context.chmod(0o600)
            fixture = object.__new__(module.HarpFixture)
            fixture.directory, fixture.state_file = directory, directory / 'state.json'
            fixture.compose_file = directory / 'compose.json'
            fixture.project, fixture.queue_owner = fixture_project, owner
            fixture._state = {'project': fixture_project, 'metadata_url': base, 'url': base}

            # the load of the deployment image into the guest is the boundary of the real engine; the test deploy must
            # wait for it before it asks Nextcloud for the container
            def deploy_image_ready():
                observations['image_ready'] = observations.get('image_ready', 0) + 1
                if observations['container']:
                    raise AssertionError('The test deploy started before the deployment image was in the guest')
                return 'synthetic load'
            fixture.deploy_image_ready = deploy_image_ready
            deployment = object.__new__(module.TestDeploy)
            deployment.fixture = fixture
            deployment.journey = SimpleNamespace(context=context, state=state, directory=e2e)

            def result(command, content=''):
                return subprocess.CompletedProcess(command, 0, content, '')

            def docker_boundary(command, **keywords):
                commands.append(command)
                if command[:2] == ['docker', 'ps']:
                    return result(command, 'nginx' if 'label=com.docker.compose.service=nextcloud-nginx' in command else 'php')
                if command[:2] == ['docker', 'compose'] and 'ps' in command:
                    return result(command, command[-1] + '-container')
                if command[:3] == ['docker', 'network', 'inspect']:
                    containers = {identity: {'IPv4Address': address + '/24'} for identity, address in (addresses | links).items()}
                    return result(command, json.dumps([{'Name': network, 'Id': 'a' * 64,
                        'Labels': {'claude.machine-run': 'foreign' if foreign and phase['legacy'] else owner,
                                   'com.docker.compose.project': fixture_project},
                        'IPAM': {'Config': [{'Subnet': '172.30.6.0/24', 'Gateway': '172.30.6.1'}]},
                        'Containers': containers}]))
                if command[:3] == ['docker', 'network', 'connect']:
                    identity = command[-1]
                    links[identity] = (command[command.index('--ip') + 1] if '--ip' in command else
                                       phase['callback'] if identity == 'nginx' else '172.30.6.8')
                    return result(command)
                if command[:3] == ['docker', 'network', 'disconnect']:
                    links.pop(command[-1], None)
                    return result(command)
                if command[:2] == ['docker', 'inspect']:
                    identity = command[-1]
                    labels = {'claude.machine-run': owner, 'com.docker.compose.project': project if identity in ('nginx', 'php') else fixture_project}
                    networks = {network: {'IPAddress': (addresses | links)[identity], 'NetworkID': 'a' * 64}} if identity in addresses or identity in links else {}
                    if '.Config.Labels' in command[3]:
                        return result(command, json.dumps(labels))
                    if '.NetworkSettings.Networks' in command[3]:
                        return result(command, json.dumps(networks))
                    return result(command, json.dumps({'State': {'Running': True}, 'NetworkSettings': {'Networks': networks}, 'Image': 'sha256:synthetic'}))
                if command[:2] == ['docker', 'logs']:
                    return result(command, 'The synthetic callback server rejected a stale DNS receipt')
                if command[:3] == ['docker', 'exec', 'php']:
                    if 'APPAPI_DEPLOY_PROTOCOL=' in command[-1]:
                        legacy = "'deploy_config' => []" in command[-1]
                        protocol = {'docker_url': 'http://appapi-harp:8780' + ('' if legacy else '/exapps/app_api'),
                            'free_port': 23017, 'auth_user': 'app_api_haproxy_user',
                            'source': '/app/apps/app_api/lib/DeployActions/DockerActions.php', 'source_sha256': 'd' * 64}
                        return result(command, 'APPAPI_DEPLOY_PROTOCOL=' + json.dumps(protocol))
                    if 'APPAPI_LEGACY_HOST=' in command[-1]:
                        return result(command, 'APPAPI_LEGACY_HOST=' + addresses['vm-container'])
                if command[:3] == ['docker', 'exec', 'vm-container'] and '--forward' in command:
                    return result(command, 'APPAPI_LEGACY_FORWARD=' + command[-1])
                if command[:6] == ['docker', 'exec', '-i', 'observer-container', 'python3', '-c']:
                    target = metadata / Path(command[-1]).name
                    actual = native_run([*command[4:-1], str(target)], input=keywords.get('input'),
                                        text=True, capture_output=True, timeout=5)
                    self.assertEqual(actual.returncode, 0, actual.stderr)
                    return actual
                if command[:3] == ['docker', 'exec', 'observer-container'] and 'unlink' in command[-1]:
                    script = command[-1].replace('/run/harp/metadata', str(metadata))
                    return native_run([*command[3:-1], script], text=True, capture_output=True, timeout=5)
                raise AssertionError('Unexpected callback Docker boundary: ' + repr(command))

            try:
                with patch.object(module, 'TEST_ROOT', root), patch.object(media_runtime, 'ROOT', root), \
                        patch.object(module.subprocess, 'run', side_effect=docker_boundary), \
                        patch.dict(os.environ, {'PACTA_LOCK_HOLDER_MACHINE': owner}):
                    self.assertEqual(deployment.execute(), (7, []))
                    phase.update(callback=second, legacy=True, reads=0)
                    if foreign:
                        with self.assertRaisesRegex(AssertionError, 'network.*(owner|caller|project)'):
                            deployment.execute(legacy=True)
                    else:
                        self.assertEqual(deployment.execute(legacy=True), (7, []))
                self.assertFalse(observations['early'])
                self.assertEqual(fixture.state['native_callback_address'], first)
                self.assertEqual(fixture.state.get('attachments'), [])
                connections = [command for command in commands if command[:3] == ['docker', 'network', 'connect'] and command[-1] == 'nginx']
                if foreign:
                    self.assertEqual(len(connections), 1, 'The foreign network was changed before its ownership refusal')
                else:
                    self.assertEqual(fixture.state['legacy_callback_address'], second)
                    self.assertEqual(len(connections), 2)
                    self.assertIn('--ip', connections[1])
                    self.assertEqual(connections[1][connections[1].index('--ip') + 1], second)
                    self.assertEqual(observations['deleted'], 2)
                    self.assertEqual(observations['image_ready'], 2)
                    self.assertEqual([address for address, _params in observations['registered']], [first, second])
                    if stale:
                        self.assertEqual([row['dns_address'] for row in observations['guest'] if row['requested'] == second][:2], [first, second])
                return observations
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_testdeploy_waits_for_the_new_callback_address_before_registration(self):
        self.callback_pair()

    def test_legacy_callback_refuses_a_foreign_private_network(self):
        self.callback_pair(stale=False, foreign=True)

    def test_deploy_image_load_ends_at_its_deadline_and_with_the_runner(self):
        module = selected_runtime()
        # an engine that takes the stream of the image and never answers, and a `docker save` that never ends
        engine = ThreadingHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)
        engine.closed = False

        class SilentEngine(BaseHTTPRequestHandler):
            def handle(self):
                while not engine.closed and self.rfile.read(1 << 16):
                    pass

        engine.RequestHandlerClass = SilentEngine
        serving = threading.Thread(target=engine.serve_forever, daemon=True)
        serving.start()
        saves = []
        native_popen = subprocess.Popen

        def save_boundary(command, **keywords):
            self.assertEqual(command, ['docker', 'save', '--platform', 'linux/amd64', module.DEPLOY_IMAGE])
            # the stand-in ends when the runner closes its pipe, as `docker save` does
            child = native_popen([sys.executable, '-c', 'import sys\nwhile True: sys.stdout.buffer.write(bytes(65536))'],
                                 **keywords)
            saves.append(child)
            return child

        fixture = object.__new__(module.HarpFixture)
        guests = {'identity': 'synthetic-vm-a'}
        fixture.guest_engine = lambda: (guests['identity'], '127.0.0.1')
        fixture.guest_holds_deploy_image = lambda _address: False
        try:
            with patch.object(module, 'DEPLOY_IMAGE_SECONDS', 3), patch.object(module, 'GUEST_ENGINE_PORT', engine.server_port), \
                    patch.object(module.subprocess, 'Popen', side_effect=save_boundary), \
                    patch.object(module, 'container_logs', return_value='APPAPI_GUEST_DISK=16337788 1000 15000000'):
                started = module.time.monotonic()
                fixture.load_deploy_image()
                # a second start for the same guest, such as a rerun of the private engine, starts no second load
                fixture.load_deploy_image()
                with self.assertRaisesRegex(AssertionError, r'within 3 seconds(.|\n)*did not end within 3 seconds'
                                                            r'(.|\n)*"bytes": [1-9](.|\n)*APPAPI_GUEST_DISK=16337788'):
                    fixture.deploy_image_ready()
                self.assertLess(module.time.monotonic() - started, 30)
                self.assertEqual(len(saves), 1)
                self.assertIsNotNone(saves[0].poll(), 'docker save outlived the deadline of its load')
                # the end of the runner stops a load that still runs
                guests['identity'] = 'synthetic-vm-b'
                fixture.load_deploy_image()
                streaming = module.time.monotonic() + 10
                while module.DEPLOY_IMAGE_LOADS['synthetic-vm-b']['bytes'] == 0 and module.time.monotonic() < streaming:
                    module.time.sleep(0.05)
                self.assertTrue(module.DEPLOY_IMAGE_LOADS['synthetic-vm-b']['thread'].is_alive())
                self.assertGreater(module.DEPLOY_IMAGE_LOADS['synthetic-vm-b']['bytes'], 0)
                module.stop_deploy_image_loads()
                self.assertFalse(module.DEPLOY_IMAGE_LOADS['synthetic-vm-b']['thread'].is_alive())
                self.assertEqual(module.DEPLOY_IMAGE_LOADS['synthetic-vm-b']['stopped'], 'the runner ended')
                self.assertEqual(len(saves), 2)
                self.assertIsNotNone(saves[1].poll(), 'docker save outlived the runner')
        finally:
            engine.closed = True
            for child in saves:
                if child.stdout:
                    child.stdout.close()
                child.wait(timeout=10)
            engine.shutdown()
            engine.server_close()
            serving.join(timeout=2)

    def test_legacy_http_refuses_missing_and_invalid_credentials(self):
        with tempfile.TemporaryDirectory(prefix='appapi-legacy-http-auth-') as folder:
            directory = Path(folder)
            namespace = selected_observer(directory)
            (directory / 'legacy-engine').write_text(json.dumps({'user': 'app_api_haproxy_user',
                'shared_key': 'synthetic-auth-key', 'engine_port': 24001, 'port': 23017}))
            server = ThreadingHTTPServer(('127.0.0.1', 0), namespace['Observer'])
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(namespace['urllib'].request, 'urlopen', side_effect=AssertionError('Unauthorized request reached the engine')) as engine:
                    for authorization in (None, 'Basic deliberately-invalid'):
                        with self.subTest(authorization=authorization):
                            client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
                            try:
                                client.request('GET', '/v1.41/_ping', headers={'Authorization': authorization} if authorization else {})
                                response = client.getresponse()
                                response.read()
                                self.assertEqual(response.status, 403)
                            finally:
                                client.close()
                    engine.assert_not_called()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_legacy_stream_delivers_a_small_chunk_before_upstream_completion(self):
        release, sent, received, finished = (threading.Event() for _ in range(4))
        first, last = b'first synthetic progress record\n', b'final synthetic progress record\n'
        observed = {}

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_arguments):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', '0')))
                self.send_response(200)
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                self.wfile.write(format(len(first), 'x').encode() + b'\r\n' + first + b'\r\n')
                self.wfile.flush()
                sent.set()
                # EOF remains unavailable until the client has observed the first record.
                if not release.wait(20):
                    self.close_connection = True
                    return
                self.wfile.write(format(len(last), 'x').encode() + b'\r\n' + last + b'\r\n0\r\n\r\n')
                self.wfile.flush()

        with tempfile.TemporaryDirectory(prefix='appapi-legacy-stream-') as folder:
            namespace = selected_observer(Path(folder))
            (Path(folder) / 'legacy-engine').write_text(json.dumps({'user': 'app_api_haproxy_user',
                'shared_key': 'synthetic-stream-key', 'engine_port': 24001, 'port': 23017}))
            upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
            observer = ThreadingHTTPServer(('127.0.0.1', 0), namespace['Observer'])
            servers = [threading.Thread(target=server.serve_forever, daemon=True) for server in (upstream, observer)]
            client = http.client.HTTPConnection('127.0.0.1', observer.server_port, timeout=15)
            original_urlopen = namespace['urllib'].request.urlopen

            def upstream_boundary(query, **keywords):
                self.assertEqual(query.full_url, 'http://legacy-engine:2375/v1.41/images/create')
                local = namespace['urllib'].request.Request('http://127.0.0.1:' + str(upstream.server_port)
                    + '/v1.41/images/create', data=query.data, headers=dict(query.header_items()), method=query.get_method())
                return original_urlopen(local, **keywords)

            def consume():
                try:
                    key = base64.b64encode(b'app_api_haproxy_user:synthetic-stream-key').decode()
                    client.request('POST', '/v1.41/images/create', headers={'Authorization': 'Basic ' + key})
                    response = client.getresponse()
                    observed['status'] = response.status
                    observed['first'] = response.read1(len(first))
                    observed['before_release'] = not release.is_set()
                    received.set()
                    observed['rest'] = response.read()
                except Exception as error:
                    observed['error'] = repr(error)
                finally:
                    finished.set()

            worker = threading.Thread(target=consume, daemon=True)
            try:
                for thread in servers:
                    thread.start()
                with patch.object(namespace['urllib'].request, 'urlopen', side_effect=upstream_boundary):
                    worker.start()
                    self.assertTrue(sent.wait(10), 'The actual observer never received the first upstream chunk')
                    try:
                        self.assertTrue(received.wait(10), 'The actual observer buffers a small chunk until upstream EOF')
                        self.assertIs(observed.get('before_release'), True)
                    finally:
                        release.set()
                    self.assertTrue(finished.wait(10), 'The actual streamed response did not complete')
                self.assertNotIn('error', observed)
                self.assertEqual(observed['status'], 200)
                self.assertEqual(observed['first'] + observed['rest'], first + last)
            finally:
                release.set()
                worker.join(timeout=16)
                client.close()
                for server in (observer, upstream):
                    server.shutdown()
                    server.server_close()
                for thread in servers:
                    thread.join(timeout=2)

    def test_legacy_observer_authenticates_and_preserves_real_docker_requests(self):
        with tempfile.TemporaryDirectory(prefix='appapi-legacy-observer-') as folder:
            namespace = selected_observer(Path(folder))
            (Path(folder) / 'legacy-engine').write_text(json.dumps({'user': 'app_api_haproxy_user',
                'shared_key': 'synthetic-adapter-key', 'engine_port': 24001, 'port': 23017}))
            expected = 'Basic ' + base64.b64encode(b'app_api_haproxy_user:synthetic-adapter-key').decode()
            for authorization in (expected, 'Basic deliberately-invalid'):
                with self.subTest(authorization=authorization == expected):
                    handler = object.__new__(namespace['Observer'])
                    handler.command = 'POST'
                    handler.path = '/v1.41/containers/create?name=synthetic-container'
                    payload = b'{"Image":"synthetic-existing-image","Env":["APP_PORT=23017"]}'
                    handler.headers = {'Authorization': authorization, 'Content-Length': str(len(payload)),
                                       'Content-Type': 'application/json'}
                    handler.rfile, handler.wfile = io.BytesIO(payload), io.BytesIO()
                    status, headers, requests = [], {}, []
                    handler.send_response = status.append
                    handler.send_header = lambda name, value: headers.update({name: value})
                    handler.end_headers = lambda: None

                    class Response:
                        status = 201
                        headers = {'Content-Type': 'application/json', 'Content-Length': '18'}

                        def __init__(self):
                            self.content = io.BytesIO(b'{"Id":"synthetic"}')

                        def read(self, count=-1):
                            return self.content.read(count)

                        read1 = read

                        def __enter__(self):
                            return self

                        def __exit__(self, *_arguments):
                            return False

                    def upstream(query, **_keywords):
                        requests.append(query)
                        return Response()

                    with patch.object(namespace['urllib'].request, 'urlopen', side_effect=upstream):
                        handler.do_POST()
                    self.assertEqual(status, [201] if authorization == expected else [403])
                    if authorization == expected:
                        self.assertEqual(len(requests), 1)
                        self.assertEqual(requests[0].full_url,
                            'http://legacy-engine:2375/v1.41/containers/create?name=synthetic-container')
                        self.assertEqual(requests[0].get_method(), 'POST')
                        self.assertEqual(requests[0].data, payload)
                        actual_headers = {name.lower(): value for name, value in requests[0].header_items()}
                        self.assertNotIn('harp-shared-key', actual_headers)
                        self.assertNotIn('authorization', actual_headers)
                        self.assertEqual(handler.wfile.getvalue(), b'{"Id":"synthetic"}')
                    else:
                        self.assertEqual(requests, [])

    def test_legacy_observer_sends_no_body_after_an_answer_without_content(self):
        # the engine answers the removal of a container with 204 and no length; a terminating chunk after it is read as
        # the status line of the next request on the same connection (cURL error 8 at the container creation)
        with tempfile.TemporaryDirectory(prefix='appapi-legacy-204-') as folder:
            namespace = selected_observer(Path(folder))
            (Path(folder) / 'legacy-engine').write_text(json.dumps({'user': 'app_api_haproxy_user',
                'shared_key': 'synthetic-204-key', 'engine_port': 24001, 'port': 23017}))
            handler = object.__new__(namespace['Observer'])
            handler.command, handler.path = 'DELETE', '/v1.44/containers/nc_app_test-deploy'
            handler.headers = {'Authorization': 'Basic ' + base64.b64encode(b'app_api_haproxy_user:synthetic-204-key').decode()}
            handler.rfile, handler.wfile = io.BytesIO(), io.BytesIO()
            status, headers = [], {}
            handler.send_response = status.append
            handler.send_header = lambda name, value: headers.update({name: value})
            handler.end_headers = lambda: None

            class NoContent:
                status = 204
                headers = {'Content-Type': 'application/json'}

                def read1(self, _count=-1):
                    return b''

                def __enter__(self):
                    return self

                def __exit__(self, *_arguments):
                    return False

            with patch.object(namespace['urllib'].request, 'urlopen', return_value=NoContent()), redirect_stdout(io.StringIO()):
                handler.do_DELETE()
            self.assertEqual(status, [204])
            self.assertNotIn('Transfer-Encoding', headers)
            self.assertEqual(headers['Connection'], 'close')
            self.assertTrue(handler.close_connection)
            self.assertEqual(handler.wfile.getvalue(), b'')

    def test_legacy_observer_answers_head_without_a_body_on_a_kept_alive_connection(self):
        # AppAPI sends `HEAD /_ping` without an API version right before the container creation; a body after the answer
        # to HEAD is read as the status line of the next answer on the same connection (cURL error 8 at the creation).
        # The forwarded `/_ping` closes its connection, so the creation opens a new one; the answer the observer gives
        # itself keeps the connection open, and `GET /echo` follows on it
        with tempfile.TemporaryDirectory(prefix='appapi-legacy-head-') as folder:
            namespace = selected_observer(Path(folder))
            (Path(folder) / 'legacy-engine').write_text(json.dumps({'user': 'app_api_haproxy_user',
                'shared_key': 'synthetic-head-key', 'engine_port': 24001, 'port': 23017}))
            authorization = {'Authorization': 'Basic ' + base64.b64encode(b'app_api_haproxy_user:synthetic-head-key').decode()}
            server = ThreadingHTTPServer(('127.0.0.1', 0), namespace['Observer'])
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            requests = []

            class Engine:
                def __init__(self, status, content):
                    self.status, self.content = status, io.BytesIO(content)
                    self.headers = {'Content-Type': 'text/plain', 'Content-Length': str(len(content))}

                def read1(self, count=-1):
                    return self.content.read(count)

                def __enter__(self):
                    return self

                def __exit__(self, *_arguments):
                    return False

            def engine(query, **_keywords):
                requests.append((query.get_method(), query.full_url))
                return Engine(200, b'OK') if query.full_url.endswith('/_ping') else Engine(201, b'{"Id":"synthetic"}')

            client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            try:
                thread.start()
                with patch.object(namespace['urllib'].request, 'urlopen', side_effect=engine), redirect_stdout(io.StringIO()):
                    client.request('HEAD', '/_ping', headers=authorization)
                    response = client.getresponse()
                    self.assertEqual((response.status, response.read()), (200, b''))
                    self.assertEqual(response.getheader('Connection'), 'close')
                    client.request('POST', '/v1.44/containers/create?name=synthetic-container', body=b'{}',
                                   headers=authorization | {'Content-Type': 'application/json'})
                    response = client.getresponse()
                    self.assertEqual((response.status, response.read()), (201, b'{"Id":"synthetic"}'))
                    # an answer the observer gives itself, for a path it does not know
                    client.request('HEAD', '/synthetic-unknown')
                    response = client.getresponse()
                    self.assertEqual((response.status, response.read()), (404, b''))
                    self.assertIsNone(response.getheader('Connection'))
                    client.request('GET', '/echo')
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())['path'], '/echo')
                self.assertEqual(requests, [('HEAD', 'http://legacy-engine:2375/_ping'),
                    ('POST', 'http://legacy-engine:2375/v1.44/containers/create?name=synthetic-container')])
            finally:
                client.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_legacy_observer_answers_an_engine_failure_with_its_cause(self):
        with tempfile.TemporaryDirectory(prefix='appapi-legacy-failure-') as folder:
            namespace = selected_observer(Path(folder))
            (Path(folder) / 'legacy-engine').write_text(json.dumps({'user': 'app_api_haproxy_user',
                'shared_key': 'synthetic-failure-key', 'engine_port': 24001, 'port': 23017}))
            handler = object.__new__(namespace['Observer'])
            handler.command, handler.path = 'POST', '/v1.44/containers/create?name=synthetic-container'
            handler.headers = {'Authorization': 'Basic ' + base64.b64encode(b'app_api_haproxy_user:synthetic-failure-key').decode(),
                               'Content-Length': '2', 'Content-Type': 'application/json'}
            handler.rfile, handler.wfile = io.BytesIO(b'{}'), io.BytesIO()
            status, headers = [], {}
            handler.send_response = status.append
            handler.send_header = lambda name, value: headers.update({name: value})
            handler.end_headers = lambda: None
            with patch.object(namespace['urllib'].request, 'urlopen', side_effect=TimeoutError('synthetic engine timeout')), \
                    redirect_stdout(io.StringIO()):
                handler.do_POST()
            self.assertEqual(status, [502])
            self.assertIn('synthetic engine timeout', json.loads(handler.wfile.getvalue())['message'])

    def test_legacy_monitor_checks_real_forwarding_and_rejects_invalid_ports(self):
        selected = regression.inside_root(ROOT / 'tests/appapi/vm-launch.py', ROOT.resolve())
        tree = ast.parse(selected.read_bytes(), filename=str(selected))
        nodes = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef))]
        namespace = {}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(selected), 'exec'), namespace)
        self.assertIn('forward_port', namespace, 'The actual VM entrypoint must configure its selected ExApp port')
        commands = []
        rows = [json.dumps({'QMP': {'version': {'qemu': {'major': 10}}}}),
                json.dumps({'id': 'qmp_capabilities', 'return': {}}),
                json.dumps({'id': 'human-monitor-command', 'return': 'Hub -1 (net0):\n'}),
                json.dumps({'id': 'human-monitor-command', 'return': ''}),
                json.dumps({'id': 'human-monitor-command',
                            'return': '  TCP[HOST_FORWARD]  37               * 23017       10.0.2.15 23017     0     0\n'})]

        class Stream(io.BytesIO):
            def write(self, value):
                commands.append(json.loads(value))
                return len(value)

        class Connection:
            def settimeout(self, value):
                self.timeout = value

            def connect(self, path):
                self.path = path

            def makefile(self, mode):
                return Stream(('\n'.join(rows) + '\n').encode())

            def __enter__(self):
                return self

            def __exit__(self, *_arguments):
                return False

        connection = Connection()
        with patch.object(namespace['socket'], 'socket', return_value=connection) as opened, redirect_stdout(io.StringIO()) as output:
            namespace['forward_port'](23017)
            self.assertEqual(connection.path, '/tmp/appapi-vm.qmp')
            self.assertEqual(output.getvalue(), 'APPAPI_LEGACY_FORWARD=23017\n')
            self.assertEqual(commands[2]['arguments']['command-line'],
                             'hostfwd_add net0 tcp:0.0.0.0:23017-10.0.2.15:23017')
            for value in (0, 22999, 24000, True, '23017'):
                with self.subTest(port=value), self.assertRaises(ValueError):
                    namespace['forward_port'](value)
            self.assertEqual(opened.call_count, 1)

    def test_legacy_guest_forwarding_uses_a_private_monitor_and_user_network(self):
        selected = regression.inside_root(ROOT / 'tests/appapi/vm-launch.py', ROOT.resolve())
        tree = ast.parse(selected.read_bytes(), filename=str(selected))
        expressions = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == 'arguments' for target in node.targets)
                       and isinstance(node.value, ast.List)]
        self.assertEqual(len(expressions), 1)
        arguments = eval(compile(ast.Expression(expressions[0]), str(selected), 'eval'),
                         {'metadata': 'http://192.0.2.9:8088', 'disk': Path('/synthetic/docker.ext4')})
        self.assertIn('-qmp', arguments)
        self.assertEqual(arguments[arguments.index('-qmp') + 1],
                         'unix:/tmp/appapi-vm.qmp,server=on,wait=off')
        # the guest engine for the legacy daemon: HaRP denies the volume and container creation of the legacy daemon type
        self.assertEqual(arguments[arguments.index('-netdev') + 1], 'user,id=net0,hostfwd=tcp:0.0.0.0:2375-10.0.2.15:2375')
        self.assertEqual(arguments[arguments.index('-machine') + 1], 'q35,accel=tcg')

    def test_guest_engine_shares_layers_so_that_haproxy_creates_the_container_within_its_60_seconds(self):
        script = regression.inside_root(ROOT / 'tests/appapi/guest-init', ROOT.resolve()).read_text()
        start = script.index('dockerd --host')
        before = script[:start]
        line = script[start:script.index('\n', start)]
        # vfs copies the whole PyTorch image into the writable layer of each container (63 s, HaRP answered 504)
        self.assertNotIn('--storage-driver=vfs', line)
        self.assertIn('--storage-driver="$storage_driver"', line)
        self.assertIn('--host=tcp://0.0.0.0:2375', line)
        self.assertIn('modprobe overlay', before)
        self.assertRegex(before, r'grep -qw overlay /proc/filesystems; then storage_driver=overlay2; else storage_driver=vfs; fi')
        self.assertIn('APPAPI_GUEST_STORAGE={{.Driver}}', script)

    def test_unauthenticated_guest_engine_port_is_not_published_on_the_host(self):
        # dockerd of the guest listens on 2375 without TLS and without credentials; only the fixture network reaches it,
        # and the observer adds the Basic authentication of the legacy daemon in front of it
        runtime = regression.inside_root(ROOT / 'tests/appapi_runtime.py', ROOT.resolve()).read_text()
        start = runtime.index("configuration['services']['vm'] = {")
        definition = runtime[start:runtime.index('write_atomic(self.compose_file, configuration)', start)]
        self.assertNotRegex(definition, r"""['"](ports|expose)['"]""")
        self.assertNotIn('2375', definition)
        for published in re.findall(r"'ports': \[\{[^}]*\}\]", runtime):
            self.assertIn("'host_ip': '127.0.0.1'", published)
            self.assertNotIn('2375', published)
        dockerfile = regression.inside_root(ROOT / 'tests/appapi/Dockerfile.vm', ROOT.resolve()).read_text()
        self.assertNotRegex(dockerfile, r'(?im)^\s*EXPOSE\b')
        launch = regression.inside_root(ROOT / 'tests/appapi/vm-launch.py', ROOT.resolve()).read_text()
        self.assertIn('hostfwd=tcp:0.0.0.0:2375-10.0.2.15:2375', launch)
        observer = regression.inside_root(ROOT / 'tests/appapi/observer.py', ROOT.resolve()).read_text()
        self.assertLess(observer.index('hmac.compare_digest'), observer.index('legacy-engine:2375'))

    def test_fixture_network_has_a_configured_subnet_so_that_the_legacy_callback_can_select_its_address(self):
        # docker network connect --ip fails on a network without a configured subnet (pipeline of 1.1.47, amd64:
        # appapi.runtime.legacy-test-deploy)
        script = regression.inside_root(ROOT / 'tests/appapi_runtime.py', ROOT.resolve()).read_text()
        start = script.index("'networks': {'fixture': {'labels': labels, 'ipam'")
        definition = script[start:script.index("'secrets'", start)]
        self.assertIn("'subnet': '10.201.'", definition)
        self.assertIn('self.owner', definition)
        self.assertIn("'--ip', callback", script)

    def test_failed_callback_configuration_and_media_journey_keep_their_evidence(self):
        runtime = regression.inside_root(ROOT / 'tests/appapi_runtime.py', ROOT.resolve()).read_text()
        media = regression.inside_root(ROOT / 'tests/media_runtime.py', ROOT.resolve()).read_text()
        raised = runtime[runtime.index("'The private Docker guest did not configure the actual Nextcloud callback address"):]
        self.assertIn('guest_evidence(self.fixture, receipt, address)', raised[:300])
        evidence = runtime[runtime.index('def guest_evidence'):runtime.index('def disk_lines')]
        for expected in ('Guest-state receipt', 'memory_available()', "('vm', 'observer')", 'container_logs',
                         'Files in /run/harp/metadata of the observer'):
            self.assertIn(expected, evidence)
        self.assertIn("startswith('MemAvailable:')", media)
        self.assertIn("'\\nMemAvailable of the host at the failure: ' + memory_available()", media)

    def registration(self, docker_url):
        module = selected_runtime()
        with tempfile.TemporaryDirectory(prefix='appapi-deploy-protocol-') as folder:
            root = Path(folder)
            directory = root / '.test-results/fixture'
            directory.mkdir(parents=True)
            owner = 'synthetic-testdeploy-owner'
            context = directory / 'context.json'
            context.write_text(json.dumps({'owner': owner}))
            metadata = {'docker_url': docker_url, 'free_port': 23017,
                        'auth_user': 'app_api_haproxy_user',
                        'source': '/app/apps/app_api/lib/DeployActions/DockerActions.php',
                        'source_sha256': 'd' * 64}
            commands, publications, captured = [], {}, {}
            network = 'synthetic-appapi-network'
            addresses = {'appapi-harp': '192.0.2.10', 'observer': '192.0.2.11', 'vm': '192.0.2.12'}

            def container(service):
                return service + '-container', {'NetworkSettings': {'Networks': {
                    network: {'IPAddress': addresses[service]}}}}

            fixture = SimpleNamespace(queue_owner=owner, directory=directory, owner=owner,
                state={'metadata_url': 'http://127.0.0.1:18088'}, save=lambda: None,
                container=container)
            fixture.publish_metadata = lambda name, text: module.HarpFixture.publish_metadata(fixture, name, text)
            fixture.request = lambda *_args, **_kwargs: (200, b'OK')
            deployment = object.__new__(module.TestDeploy)
            deployment.fixture = fixture
            deployment.journey = SimpleNamespace(context=context, state=directory / 'state.sh')
            deployment.settings = lambda: {'COMPOSE_PROJECT_NAME': 'synthetic-nextcloud',
                'NEXTCLOUD_TEST_OWNER': owner, 'nc_url': 'http://127.0.0.1:18824/subpath',
                'ADMIN_USER': 'synthetic-admin', 'ADMIN_PASS': 'synthetic-password'}
            deployment.target = lambda _project, service, _owner: service

            class CapturedRegistration(BaseException):
                pass

            class Response:
                status = 200

                def read(self):
                    return b'{"dns_ready":true,"dns_address":"192.0.2.20"}'

                def __enter__(self):
                    return self

                def __exit__(self, *_arguments):
                    return False

            def request_boundary(query, **_keywords):
                if isinstance(query, str) and query.endswith('/guest-state'):
                    return Response()
                if query.full_url.endswith('/index.php/apps/app_api/daemons'):
                    captured.update(json.loads(query.data)['daemonConfigParams'])
                    raise CapturedRegistration()
                raise AssertionError('Unexpected synthetic Nextcloud request: ' + str(query))

            def docker_boundary(command, **_keywords):
                commands.append(command)
                if command[:6] == ['docker', 'exec', '-i', 'observer-container', 'python3', '-c']:
                    target = directory / Path(command[-1]).name
                    result = subprocess.run([*command[4:-1], str(target)], input=_keywords['standard_input'],
                                            text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    publications[target.name] = target.read_text()
                    return result.stdout
                if command[:3] == ['docker', 'network', 'connect'] or command[:3] == ['docker', 'network', 'disconnect']:
                    return ''
                if command[:2] == ['docker', 'inspect']:
                    return json.dumps({network: {'IPAddress': '192.0.2.20'}})
                if command[:3] == ['docker', 'exec', 'nextcloud-php-fpm']:
                    if 'APPAPI_DEPLOY_PROTOCOL=' in command[-1]:
                        return 'APPAPI_DEPLOY_PROTOCOL=' + json.dumps(metadata)
                    if 'APPAPI_LEGACY_HOST=' in command[-1]:
                        return 'APPAPI_LEGACY_HOST=' + addresses['vm']
                if command[:3] == ['docker', 'exec', 'vm-container'] and '--forward' in command:
                    return 'APPAPI_LEGACY_FORWARD=' + command[-1]
                if command[:3] == ['docker', 'exec', 'observer-container'] and 'unlink' in command[-1]:
                    return ''
                raise AssertionError('Unexpected synthetic Docker operation: ' + str(command))

            with patch.object(module, 'TEST_ROOT', root), patch.object(module, 'run', side_effect=docker_boundary), \
                    patch.object(module, 'validate_attachment'), \
                    patch.object(module.urllib.request, 'urlopen', side_effect=request_boundary), \
                    self.assertRaises(CapturedRegistration):
                deployment.execute()
            return captured, commands, publications

    def test_legacy_testdeploy_uses_its_real_client_protocol_and_selected_exapp_port(self):
        params, commands, publications = self.registration('http://appapi-harp:8780')
        self.assertEqual(params['host'], 'observer:8088')
        self.assertEqual(params['protocol'], 'http')
        self.assertEqual(params['deploy_config']['nextcloud_url'], 'http://nextcloud-nginx:8080/subpath')
        self.assertEqual(params['deploy_config']['additional_options']['OVERRIDE_APP_HOST'], 'legacy-engine')
        self.assertEqual(params['deploy_config']['haproxy_password'], runtime.SHARED_KEY)
        forwards = [command for command in commands if '--forward' in command]
        self.assertEqual(len(forwards), 1)
        self.assertEqual(forwards[0][-1], '23017')
        self.assertEqual(json.loads(publications['legacy-engine'])['port'], 23017)

    def test_modern_testdeploy_retains_authenticated_harp_and_remote_engine_selection(self):
        params, _commands, _publications = self.registration('http://appapi-harp:8780/exapps/app_api')
        self.assertEqual(params['host'], 'appapi-harp:8780')
        self.assertEqual(params['deploy_config']['nextcloud_url'], 'http://nextcloud-nginx:8080/subpath')
        self.assertEqual(params['deploy_config']['haproxy_password'], runtime.SHARED_KEY)
        self.assertEqual(params['deploy_config']['harp'], {'frp_address': '192.0.2.10:8782',
            'docker_socket_port': 24001, 'exapp_direct': False})

    def test_patch_inventory_captures_only_manifest_declared_sources(self):
        module = selected_patch_fixture()
        with tempfile.TemporaryDirectory(prefix='appapi-manifest-capture-') as folder:
            root = Path(folder)
            rows = copy_patch_fixture_inputs(root)
            options = SimpleNamespace(product_root=None, images=None, journal=None)
            with patch.object(module, 'TEST_ROOT', root), patch.object(module, 'SOURCES', root / 'tests/fixtures/appapi'):
                clean = module.build_cases(options)
                for name in ('synthetic.env', 'synthetic.key'):
                    path = root / 'tests/fixtures/appapi' / name
                    path.write_text('isolated synthetic unreadable fixture')
                    path.chmod(0o000)
                observed = module.build_cases(options)
            self.assertEqual([case.record() for case in observed], [case.record() for case in clean])
            services = {row['id'].replace('.', '-') for row in rows if row['kind'] == 'service'}
            self.assertTrue({'appapi.patch.' + name for name in services}.issubset({case.id for case in observed}))
            self.assertEqual(len(rows), 13)

    def test_patch_manifest_and_declared_aliases_are_validated_before_reads(self):
        module = selected_patch_fixture()
        for target_name in ('.env', 'private.key', 'secrets/operator.conf', '.aws/credentials', 'danger/source.php'):
            for selected_name in ('provenance.json', 'service'):
                with self.subTest(target=target_name, selected=selected_name), tempfile.TemporaryDirectory(prefix='appapi-manifest-alias-') as folder:
                    root = Path(folder)
                    rows = copy_patch_fixture_inputs(root)
                    name = 'provenance.json' if selected_name == 'provenance.json' else next(row['fixture'] for row in rows if row['kind'] == 'service')
                    target = root / 'tests/fixtures/appapi' / target_name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text('isolated synthetic unreadable manifest source')
                    target.chmod(0o000)
                    alias = root / 'tests/fixtures/appapi' / name
                    alias.unlink()
                    alias.symlink_to(target)
                    with patch.object(module, 'TEST_ROOT', root), patch.object(module, 'SOURCES', root / 'tests/fixtures/appapi'), self.assertRaises(ValueError):
                        module.manifest() if selected_name == 'provenance.json' else module.fixture_path(name)

    def test_declared_fixture_aliases_are_validated_before_source_reads(self):
        module = selected_runtime()
        for target_name in ('operator.env', 'private.key', 'secrets/operator.conf', 'outside-source'):
            with self.subTest(target=target_name), tempfile.TemporaryDirectory(prefix='appapi-source-alias-') as folder:
                root = Path(folder) / 'project'
                for name in FIXTURE_INPUTS:
                    source = regression.inside_root(ROOT / name, ROOT.resolve())
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                protected = root / target_name if target_name != 'outside-source' else Path(folder) / 'outside.conf'
                protected.parent.mkdir(parents=True, exist_ok=True)
                protected.write_text('isolated synthetic unreadable source')
                protected.chmod(0o000)
                alias = root / 'tests/appapi/Dockerfile.vm'
                alias.unlink()
                alias.symlink_to(protected)
                with patch.object(module, 'TEST_ROOT', root), self.assertRaises(ValueError):
                    module.HarpFixture(SimpleNamespace(product_root=None, journal=root / '.test-results/run.json'))

    def test_proxy_source_keys_and_aliases_are_validated_before_reads(self):
        module = selected_runtime()
        for name, alias_target in (('private.key', None), ('.env', None), ('secrets/server.conf', None),
                                   ('alias.conf', 'operator.env'), ('alias.conf', 'private.key'),
                                   ('alias.conf', 'secrets/server.conf')):
            with self.subTest(source=name, target=alias_target), tempfile.TemporaryDirectory(prefix='appapi-proxy-source-') as folder:
                root = Path(folder)
                for source_name in ('docker-compose.yml', 'docker-compose.appapi.remote.yml',
                                    'appapi-harp/docker-compose.yml', 'appapi-harp/Dockerfile', 'nginx/Dockerfile'):
                    path = root / source_name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(source_name)
                path = root / 'nginx/conf' / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if alias_target:
                    target = root / alias_target
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text('isolated synthetic unreadable proxy source')
                    target.chmod(0o000)
                    path.symlink_to(target)
                else:
                    path.write_text('isolated synthetic unreadable proxy source')
                    path.chmod(0o000)
                fixture = object.__new__(module.HarpFixture)
                fixture.root = root
                with self.assertRaises(ValueError):
                    fixture.product_definition('proxy')

    def test_certificate_persistence_replaces_only_the_owned_harp_container(self):
        module = selected_runtime()
        with tempfile.TemporaryDirectory(prefix='appapi-replacement-') as folder:
            root = Path(folder)
            for name in FIXTURE_INPUTS:
                source = regression.inside_root(ROOT / name, ROOT.resolve())
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            with patch.object(module, 'TEST_ROOT', root), patch.dict(os.environ, {}, clear=True):
                fixture = module.HarpFixture(SimpleNamespace(product_root=None, journal=root / '.test-results/run.json'))
                fixture.directory.mkdir(parents=True)
                old = 'a' * 64
                state = {'container': old, 'running': True}
                replacements = []
                labels = {'claude.machine-run': fixture.owner, 'com.docker.compose.project': fixture.project}
                volume = fixture.project + '_harp-certs'

                def docker_boundary(command, **_keywords):
                    content = ''
                    if command[:2] == ['docker', 'compose']:
                        if 'ps' in command:
                            content = state['container']
                        elif '--force-recreate' in command and ('create' in command or 'up' in command):
                            replacements.append((state['container'], 'b' * 64))
                            state.update(container='b' * 64, running='up' in command)
                        elif 'stop' in command:
                            state['running'] = False
                        elif 'start' in command or 'restart' in command:
                            state['running'] = True
                        else:
                            raise AssertionError('Unexpected owned replacement command: ' + str(command))
                    elif command[:2] == ['docker', 'inspect']:
                        expression = command[3]
                        if '.Config.Labels' in expression:
                            content = json.dumps(labels)
                        elif '.Mounts' in expression:
                            content = json.dumps([{'Type': 'volume', 'Name': volume, 'Destination': '/certs'}])
                        elif '.State' in expression:
                            content = json.dumps({'State': {'Running': state['running'], 'Status': 'running' if state['running'] else 'created',
                                                           'Health': {'Status': 'healthy'}}, 'NetworkSettings': {}, 'Image': 'sha256:' + 'c' * 64})
                        else:
                            raise AssertionError('Unexpected replacement inspection: ' + str(command))
                    elif command[:3] == ['docker', 'volume', 'inspect']:
                        self.assertEqual(command[-1], volume)
                        content = json.dumps(labels)
                    elif command[:2] == ['docker', 'cp']:
                        certificate = command[2].rsplit('/', 1)[-1]
                        Path(command[3]).write_bytes(('isolated persistent ' + certificate).encode())
                    else:
                        raise AssertionError('Unexpected replacement boundary: ' + str(command))
                    return subprocess.CompletedProcess(command, 0, content + '\n', '')

                with patch.object(module.subprocess, 'run', side_effect=docker_boundary):
                    count, errors = fixture.certificates()
                self.assertGreater(count, 0)
                self.assertEqual(errors, [])
                self.assertEqual(replacements, [(old, 'b' * 64)])
                self.assertEqual(state['container'], 'b' * 64)
                self.assertTrue(state['running'])

    def test_authentication_probes_the_excluded_remote_engine_port(self):
        module = selected_runtime()
        with tempfile.TemporaryDirectory(prefix='appapi-engine-auth-') as folder:
            root = Path(folder)
            for name in FIXTURE_INPUTS:
                source = regression.inside_root(ROOT / name, ROOT.resolve())
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            with patch.object(module, 'TEST_ROOT', root):
                fixture = module.HarpFixture(SimpleNamespace(product_root=None, journal=root / '.test-results/run.json'))
                fixture.state['url'] = 'http://127.0.0.1:8780'
                requests = []

                def endpoint_boundary(request, **_keywords):
                    headers = {key.lower(): value for key, value in request.headers.items()}
                    requests.append((request.full_url, headers))
                    status = 401 if headers.get('harp-shared-key') != module.SHARED_KEY else (
                        403 if headers.get('docker-engine-port') == '24000' else 200)
                    return SimpleNamespace(status=status, read=lambda: json.dumps({'version': 'fixture', 'docker': True}).encode())

                with patch.object(module.urllib.request, 'urlopen', side_effect=endpoint_boundary):
                    count, errors = fixture.authentication()
                self.assertGreater(count, 0)
                self.assertEqual(errors, [])
                self.assertTrue(any(headers.get('docker-engine-port') == '24000'
                                    and headers.get('harp-shared-key') == module.SHARED_KEY
                                    for _url, headers in requests))

    def test_runtime_renders_the_actual_remote_overlay_with_isolated_frp_publication(self):
        module = selected_runtime()
        native_run = subprocess.run
        commands = []
        builds = []
        base_image = 'mwaeckerlin/nextcloud:appapi-harp'
        base_identity = 'sha256:' + 'a' * 64
        images = {base_image: base_identity}

        def docker_boundary(command, **keywords):
            commands.append(command)
            if command[:3] == ['docker', 'image', 'inspect']:
                if command[-1] not in images:
                    return subprocess.CompletedProcess(command, 1, '', 'Error: No such image: ' + command[-1])
                return subprocess.CompletedProcess(command, 0, images[command[-1]] + '\n', '')
            if command[:2] == ['docker', 'ps'] or command[:3] in (['docker', 'volume', 'ls'], ['docker', 'network', 'ls']):
                return subprocess.CompletedProcess(command, 0, '', '')
            self.assertEqual(command[:2], ['docker', 'compose'])
            self.assertNotIn('create', command)
            self.assertNotIn('start', command)
            if 'build' in command:
                configuration = json.loads(Path(command[command.index('-f') + 1]).read_text())
                image = configuration['services'][command[-1]]['image']
                builds.append(command)
                images[image] = 'sha256:' + hashlib.sha256(image.encode()).hexdigest()
                return subprocess.CompletedProcess(command, 0, '', '')
            self.assertIn('config', command)
            return native_run(command, **keywords)

        with tempfile.TemporaryDirectory(prefix='appapi-remote-render-') as folder:
            root = Path(folder)
            for name in REMOTE_INPUTS:
                source = regression.inside_root(ROOT / name, ROOT.resolve())
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            with patch.object(module, 'TEST_ROOT', root), patch.object(module.subprocess, 'run', side_effect=docker_boundary):
                options = SimpleNamespace(product_root=None, journal=root / '.test-results/run.json')
                fixture = module.HarpFixture(options)
                fixture.directory.mkdir(parents=True)
                fixture.render_source()
                # Retain a VM made with the previous source-only build definition.
                historical_files = {name: {'sha256': hashlib.sha256((root / 'tests/appapi' / name).read_bytes()).hexdigest(),
                                           'mode': (root / 'tests/appapi' / name).stat().st_mode}
                                    for name in ('Dockerfile.vm', 'vm-launch.py', 'guest-init')}
                historical_definition = hashlib.sha256(json.dumps(historical_files, sort_keys=True).encode()).hexdigest()
                historical_vm = 'mwaeckerlin/nextcloud:appapi-vm-test-' + hashlib.sha256(
                    (historical_definition + base_identity).encode()).hexdigest()[:12]
                historical_identity = 'sha256:' + 'b' * 64
                images[historical_vm] = historical_identity
                prepared = module.prepare_images(options)
                self.assertEqual(len(builds), 2, 'The changed external-base policy must build a new VM once')
                self.assertEqual(builds[0][builds[0].index('build'):], ['build', 'observer'])
                self.assertEqual(builds[1][builds[1].index('build'):], ['build', '--pull', 'vm-build'])
                self.assertTrue(all('--no-cache' not in command for command in builds))
                observer = 'mwaeckerlin/nextcloud:appapi-observer-test-' + hashlib.sha256(
                    (fixture.observer_definition + base_identity).encode()).hexdigest()[:12]
                self.assertEqual(prepared['observer'], observer)
                retained = json.loads(fixture.state_file.read_text())
                self.assertEqual(retained['image_ids']['observer'], images[observer])
                self.assertNotEqual(prepared['vm'], historical_vm)
                self.assertEqual(images[historical_vm], historical_identity)
                self.assertEqual(images[base_image], base_identity)
                repeated = module.prepare_images(options)
                self.assertEqual(repeated, prepared)
                self.assertEqual(len(builds), 2, 'Unchanged counterparts must retain their local image identities')
                fallback = module.HarpFixture(options)
                observer_identity = fallback.state['image_ids']['observer']
                configuration = json.loads(fallback.compose_file.read_text())
                prepared_configuration = json.loads((fallback.directory / 'build-compose.json').read_text())
                configuration['services']['vm'] = prepared_configuration['services']['vm-build']
                module.write_atomic(fallback.compose_file, configuration)
                removed_identity = images.pop(prepared['vm'])
                rebuilt_identity = fallback.ensure_image('vm')
                self.assertEqual(len(builds), 3)
                self.assertEqual(builds[2][builds[2].index('build'):], ['build', '--pull', 'vm'])
                self.assertNotIn('--no-cache', builds[2])
                self.assertEqual(rebuilt_identity, images[prepared['vm']])
                self.assertEqual(rebuilt_identity, removed_identity)
                saved = json.loads(fallback.state_file.read_text())
                self.assertEqual(saved['image_ids']['vm'], rebuilt_identity)
                self.assertEqual(saved['image_ids']['observer'], observer_identity)
                self.assertEqual(images[observer], observer_identity)
                self.assertEqual(images[historical_vm], historical_identity)
                self.assertEqual(images[base_image], base_identity)
            rendered = json.loads(fixture.compose_file.read_text())
            harp = rendered['services']['appapi-harp']
            self.assertEqual(harp['environment'].get('HP_FRP_DISABLE_TLS'), 'false')
            self.assertEqual(harp['environment'].get('HP_DOCKER_ENGINE_PORTS'), '24001-24099')
            self.assertEqual(harp['user'], '65532:65532')
            self.assertTrue(harp['read_only'])
            self.assertIn('ALL', harp['cap_drop'])
            self.assertIn('no-new-privileges:true', harp['security_opt'])
            self.assertFalse(harp.get('group_add'))
            self.assertTrue(all(volume.get('type') != 'bind' if isinstance(volume, dict) else 'docker.sock' not in volume
                                for volume in harp.get('volumes', [])))
            self.assertEqual(len(harp.get('ports', [])), 1)
            port = harp['ports'][0]
            self.assertEqual((port['host_ip'], str(port['published']), port['target'], port['protocol']),
                             ('127.0.0.1', '0', 8782, 'tcp'))
            compose = next(command for command in commands if command[:2] == ['docker', 'compose'])
            self.assertEqual([compose[index + 1] for index, value in enumerate(compose) if value == '-f'],
                             [str(root / 'docker-compose.yml'), str(root / 'docker-compose.appapi.remote.yml')])

    def test_factory_and_inventory_capture_only_declared_fixture_sources(self):
        module = selected_runtime()
        with tempfile.TemporaryDirectory(prefix='appapi-capture-') as folder:
            root = Path(folder)
            for name in (*REMOTE_INPUTS, *ROLE_INPUTS):
                source = regression.inside_root(ROOT / name, ROOT.resolve())
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            options = SimpleNamespace(product_root=None, journal=root / '.test-results/run.json')
            with patch.object(module, 'TEST_ROOT', root):
                clean = module.HarpFixture(options)
                clean_cases = module.build_cases(options)
                for name in ('protected.env', 'identity.key'):
                    path = root / 'tests/appapi' / name
                    path.write_text('isolated synthetic unreadable fixture')
                    path.chmod(0o000)
                with self.subTest(path='factory'):
                    captured = module.HarpFixture(options)
                    self.assertEqual((captured.definition, captured.observer_definition, captured.vm_definition),
                                     (clean.definition, clean.observer_definition, clean.vm_definition))
                with self.subTest(path='inventory'):
                    cases = module.build_cases(options)
                    self.assertEqual([case.record() for case in cases], [case.record() for case in clean_cases])

    def test_run_delivers_metadata_as_standard_input(self):
        payload = 'literal whitespace\n$() ; \\"quotes\\"\n'
        completed = SimpleNamespace(returncode=0, stdout='', stderr='')
        with patch.object(runtime.subprocess, 'run', return_value=completed) as execute:
            self.assertEqual(runtime.run(['docker', 'exec', '-i', 'owned-observer', 'python3'],
                                         standard_input=payload), '')
        self.assertEqual(execute.call_args.kwargs['input'], payload)
        self.assertNotIn(payload, execute.call_args.args[0])

    def test_metadata_upload_uses_owned_process_and_writable_tmpfs(self):
        fixture = object.__new__(runtime.HarpFixture)
        payload = 'synthetic certificate\nspaces \\"quotes\\" $() ;\n'
        with tempfile.TemporaryDirectory(prefix='appapi-metadata-') as folder:
            target = Path(folder) / 'client.crt'

            def execute(command, **keywords):
                self.assertEqual(command[:6], ['docker', 'exec', '-i', 'owned-observer', 'python3', '-c'])
                self.assertEqual(command[-1], '/run/harp/metadata/client.crt')
                self.assertEqual(keywords, {'standard_input': payload})
                actual = subprocess.run([*command[4:-1], str(target)], input=keywords['standard_input'],
                                        text=True, capture_output=True, timeout=5)
                self.assertEqual(actual.returncode, 0, actual.stderr)
                return actual.stdout

            with patch.object(fixture, 'container', return_value=('owned-observer', {})) as owned, \
                    patch.object(runtime, 'run', side_effect=execute) as upload:
                fixture.publish_metadata('client.crt', payload)
                owned.assert_called_once_with('observer')
                upload.assert_called_once()
                self.assertEqual(target.read_text(), payload)
                with self.assertRaises(ValueError):
                    fixture.publish_metadata('../outside', payload)
                self.assertEqual(upload.call_count, 1)

    def test_direct_entry_rejects_changed_preloaded_project_code(self):
        with tempfile.TemporaryDirectory(prefix='appapi-direct-entry-') as folder:
            root = Path(folder)
            tests = root / 'tests'
            tests.mkdir()
            for name in ('regression.py', 'regression_cycle.py', 'checkout_images.py'):
                shutil.copy2(ROOT / 'tests' / name, tests / name)
            (tests / 'cached_helper.py').write_text('VALUE = "before"\n')
            entry = tests / 'direct-entry.py'
            entry.write_text('''from pathlib import Path
import sys
import unittest
import cached_helper
Path(__file__).with_name('cached_helper.py').write_text('VALUE = "after"\\n')
from regression import unittest_main
class Probe(unittest.TestCase):
    def test_stale_helper(self):
        self.assertEqual(cached_helper.VALUE, 'before')
unittest_main('cache-probe', sys.modules[__name__])
''')
            observed = subprocess.run([sys.executable, str(entry)], cwd=root,
                                      capture_output=True, text=True, timeout=15)
            self.assertNotEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertIn('cached_helper', observed.stdout + observed.stderr)

    def test_vm_executable_probe_returns_its_observation(self):
        tree = ast.parse(inspect.getsource(runtime.HarpFixture.vm_engine).replace('    ', '', 1))
        expression = next(node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                          and isinstance(node.value, str) and '/proc/1/exe' in node.value)
        observed = io.StringIO()
        with redirect_stdout(observed):
            exec(expression, {'__import__': lambda _name: SimpleNamespace(
                readlink=lambda _path: '/usr/bin/qemu-system-x86_64')})
        self.assertEqual(observed.getvalue().strip(), '/usr/bin/qemu-system-x86_64')

    def test_product_roles_bind_the_bytes_that_they_use(self):
        module = selected_runtime()
        with tempfile.TemporaryDirectory(prefix='appapi-product-') as folder:
            root = Path(folder)
            fixture = object.__new__(module.HarpFixture)
            fixture.root = root
            for name in ('docker-compose.yml', 'docker-compose.appapi.remote.yml', 'appapi-harp/docker-compose.yml',
                         'appapi-harp/Dockerfile', 'nginx/Dockerfile', 'nginx/conf/server.d/default.conf'):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
            harp = fixture.product_definition('harp')
            proxy = fixture.product_definition('proxy')
            (root / 'docker-compose.appapi.remote.yml').write_text('changed effective remote engine contract')
            self.assertNotEqual(fixture.product_definition('harp'), harp)
            self.assertNotEqual(fixture.product_definition('proxy'), proxy)
            harp = fixture.product_definition('harp')
            proxy = fixture.product_definition('proxy')
            (root / 'nginx/conf/server.d/default.conf').write_text('changed effective proxy route')
            self.assertEqual(fixture.product_definition('harp'), harp)
            self.assertNotEqual(fixture.product_definition('proxy'), proxy)
            (root / 'appapi-harp/Dockerfile').write_text('changed effective HaRP image')
            self.assertNotEqual(fixture.product_definition('harp'), harp)
            protected = root / 'secrets'
            protected.mkdir()
            (protected / 'private.conf').write_text('must never be read')
            (root / 'nginx/conf/alias.conf').symlink_to(protected / 'private.conf')
            with self.assertRaises(ValueError):
                fixture.product_definition('proxy')

    def test_testdeploy_uses_the_existing_declaration_parser(self):
        expected = {'NEXTCLOUD_TEST_OWNER': 'local-e2e-' + 'a' * 32,
                    'ADMIN_PASS': 'synthetic\\password$with-quotes', 'nc_url': 'http://127.0.0.1:12345'}
        journey = object.__new__(runtime.TestDeploy)
        journey.journey = object()
        with patch('media_runtime.read_fixture_state', return_value=expected) as parser:
            self.assertEqual(journey.settings(), expected)
            parser.assert_called_once_with(journey.journey)

    def test_own_local_e2e_attachment_uses_its_recorded_creator(self):
        with tempfile.TemporaryDirectory(prefix='appapi-attachment-') as folder:
            root = Path(folder)
            directory = root / '.test-results/e2e-fixture-abcdef123456'
            directory.mkdir(parents=True)
            context = directory / 'context.json'
            owner = 'local-e2e-' + 'b' * 32
            context.write_text(json.dumps({'owner': owner}))
            context.chmod(0o600)
            state = directory / 'state.sh'
            state.write_text('synthetic state parsed by the shared parser')
            state.chmod(0o600)
            attachment = {'container': 'a' * 64, 'network': 'owned-harp-network',
                          'owner': owner, 'project': 'owned-e2e-project',
                          'context': str(context), 'state': str(state)}
            values = {'NEXTCLOUD_TEST_OWNER': owner, 'COMPOSE_PROJECT_NAME': attachment['project']}
            labels = {'claude.machine-run': owner, 'com.docker.compose.project': attachment['project']}
            with patch.object(runtime, 'TEST_ROOT', root), patch.object(runtime, 'run', return_value=json.dumps(labels)), \
                    patch('media_runtime.read_fixture_state', return_value=values), \
                    patch.dict(os.environ, {}, clear=True):
                runtime.validate_attachment(attachment)
                with patch.object(runtime, 'run', return_value=json.dumps(labels | {'claude.machine-run': 'foreign'})):
                    with self.assertRaises((ValueError, AssertionError)):
                        runtime.validate_attachment(attachment)
                context.write_text(json.dumps({'owner': 'another-queue-caller'}))
                queued = attachment | {'owner': 'another-queue-caller'}
                queued_values = values | {'NEXTCLOUD_TEST_OWNER': queued['owner']}
                queued_labels = labels | {'claude.machine-run': queued['owner']}
                with patch.object(runtime, 'run', return_value=json.dumps(queued_labels)), \
                        patch('media_runtime.read_fixture_state', return_value=queued_values):
                    with self.assertRaises((ValueError, AssertionError)):
                        runtime.validate_attachment(queued)


if __name__ == '__main__':
    from regression import unittest_main
    import sys
    unittest_main('appapi-binding', sys.modules[__name__])

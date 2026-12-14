"""Observe completed controller results before enforcing pending-state deadlines."""
import ast
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import regression

ROOT = Path(__file__).resolve().parent.parent
TEST_ROOT = ROOT
DEFINITION_INPUTS = {
    '*': ('tests/appapi_process_contract.py', 'tests/image_docker.py', 'tests/regression_cycle.py'),
    'test_appapi_patch_accepts_terminal_state_after_deadline': ('tests/appapi_patch_contract.py', 'tests/appapi_process_contract.py'),
    'test_appapi_patch_keeps_pending_process_deadline': ('tests/appapi_patch_contract.py', 'tests/appapi_process_contract.py'),
    'test_harp_accepts_observed_health_after_deadline': ('tests/appapi_runtime.py',),
    'test_harp_keeps_unhealthy_running_deadline': ('tests/appapi_runtime.py',),
    'test_browser_consumes_completed_frames_after_wait_or_with_expired_clock': ('tests/media_runtime.py', 'tests/office_runtime.py'),
    'test_browser_keeps_pending_stream_deadline': ('tests/media_runtime.py',),
    'test_janus_observes_available_api_after_deadline': ('tests/janus-runtime-contract.py',),
    'test_janus_keeps_pending_api_deadline': ('tests/janus-runtime-contract.py',),
    'test_media_recorded_accepts_owned_worker_and_record_after_deadline': ('tests/media_runtime.py',),
    'test_media_recorded_keeps_missing_record_deadline': ('tests/media_runtime.py',),
    'test_owned_recorded_accepts_attributed_project_after_deadline': ('tests/owned_compose.py',),
    'test_owned_recorded_keeps_missing_record_deadline': ('tests/owned_compose.py',),
    'test_image_wait_preserves_a_child_observation_after_parent_clock_jumps': ('tests/image_docker.py', 'tests/owned_compose.py'),
    'test_image_wait_preserves_a_foreign_owner_refusal': ('tests/image_docker.py', 'tests/owned_compose.py'),
    'test_image_case_parent_preserves_completed_child_after_clock_jump': ('tests/regression.py',),
    'test_shell_journey_parent_preserves_completed_child_after_clock_jump': ('tests/e2e_cases.py', 'tests/owned_compose.py'),
    **{name: (source, 'tests/image_docker.py', 'tests/owned_compose.py') for name, source in (
        ('test_talk_settings_parent_preserves_owned_admission_after_clock_jump', 'tests/talk-settings-contract.py'),
        ('test_signaling_parent_preserves_owned_admission_after_clock_jump', 'tests/signaling-session-contract.py'),
        ('test_janus_parent_preserves_owned_admission_after_clock_jump', 'tests/janus-runtime-contract.py'),
        ('test_process_parent_preserves_owned_admission_after_clock_jump', 'tests/appapi_process_contract.py'),
        ('test_office_selector_parent_preserves_owned_admission_after_clock_jump', 'tests/office-selectors-contract.py'))},
    'test_signaling_accepts_generated_private_configuration_after_deadline': ('tests/signaling-session-contract.py',),
    'test_signaling_keeps_pending_configuration_deadline': ('tests/signaling-session-contract.py',),
    'test_office_accepts_existing_collabora_frame_after_deadline': ('tests/e2e/office/office_test.py',),
    'test_office_keeps_missing_collabora_frame_deadline': ('tests/e2e/office/office_test.py',),
    **{name: ('tests/appapi_runtime.py',) for name in (
        'test_recorded_accepts_attributed_record_after_deadline',
        'test_recorded_keeps_missing_record_deadline',
        'test_vm_accepts_authenticated_engine_after_deadline',
        'test_vm_keeps_unreachable_running_engine_deadline',
        'test_vm_reports_exited_process_without_waiting_for_engine_deadline',
        'test_dns_accepts_ready_guest_after_deadline',
        'test_dns_keeps_pending_guest_deadline',
        'test_deploy_accepts_enabled_app_after_deadline',
        'test_deploy_keeps_pending_app_deadline')}}

DOCKER = '''#!/usr/bin/env python3
import json
from pathlib import Path
import sys
root = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
with (root / 'calls.jsonl').open('a') as output:
    output.write(json.dumps(args) + '\\n')
path = root / 'engine.json'
state = json.loads(path.read_text()) if path.exists() else None
if args[0] == 'create':
    labels = {}
    for index, value in enumerate(args[:-1]):
        if value == '--label':
            key, _, content = args[index + 1].partition('=')
            labels[key] = content
    state = {'Id': 'c' * 64, 'Config': {'Labels': labels}, 'Image': 'sha256:polling',
             'State': {'Status': 'created', 'Running': False, 'ExitCode': 0,
                       'Paused': False, 'Health': {'Status': 'starting'}},
             'NetworkSettings': {}, 'removed': False}
    path.write_text(json.dumps(state))
    print(state['Id'])
elif args[0] == 'inspect' or args[:2] == ['container', 'inspect']:
    if not state or state['removed']:
        print('Error: No such container: ' + args[-1], file=sys.stderr)
        sys.exit(1)
    if '--format' not in args:
        print(json.dumps([state]))
        sys.exit(0)
    template = args[args.index('--format') + 1]
    if template.startswith('{"privileged"'):
        value = {'privileged': False, 'capAdd': None, 'devices': [], 'user': '65532:65532',
                 'pidMode': '', 'networkMode': 'private-bridge'}
    elif template.startswith('{"State"'):
        value = state
    elif '.Config.Labels' in template:
        value = state['Config']['Labels']
    elif '.Mounts' in template:
        value = []
    elif '.State.Running' in template:
        value = state['State']['Running']
    elif '.State' in template:
        value = state['State']
    elif '.Id' in template:
        value = state['Id']
    else:
        raise RuntimeError('Unexpected polling inspection: ' + template)
    print(json.dumps(value) if 'json' in template or template.startswith('{"') else value)
elif args[0] == 'compose' and 'ps' in args:
    if state and not state['removed']:
        print(state['Id'])
elif args[0] == 'ps':
    if state and not state['removed']:
        print(state['Id'])
elif args[0] == 'cp':
    if not state.get('config_ready'):
        print('Private session configuration is pending', file=sys.stderr)
        sys.exit(1)
    if args[1] != state['Id'] + ':/run/signaling/server.conf':
        raise RuntimeError('Unexpected configuration copy source')
    destination = Path(args[2])
    destination.write_text('[sessions]\\nblockkey=' + 'a' * 32 + '\\nhashkey=' + 'b' * 64
                           + '\\n[clients]\\ninternalsecret=' + 'c' * 64 + '\\n')
    destination.chmod(0o600)
elif args[0] == 'logs':
    if (root / 'vm-console.log').is_file():
        print((root / 'vm-console.log').read_text())
        sys.exit(0)
    print('APPAPI_METHOD_REACHED={}')
    print('Private pending process diagnostic')
    print('Private VM boot failure')
    print('APPAPI_GUEST_KERNEL=private-test-kernel')
    print('APPAPI_GUEST_DOCKER=private-test-docker')
elif args[0] == 'exec':
    if args[2:] != ['python3', '-c', 'print(__import__("os").readlink("/proc/1/exe"))']:
        raise RuntimeError('Unexpected VM executable probe')
    print('/usr/bin/qemu-system-x86_64')
elif args[0] == 'rm':
    state['removed'] = True
    path.write_text(json.dumps(state))
else:
    raise RuntimeError('Unexpected polling engine action: ' + repr(args))
'''


class Clock:
    def __init__(self, expired=True):
        self.calls = 0
        self.expired = expired
        self.sleeps = []

    def monotonic(self):
        self.calls += 1
        return 2000 if self.calls > 1 and self.expired else 0

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.expired = True


class JanusConnection:
    def __init__(self):
        self.buffer = b''
        self.info_requested = False

    def __enter__(self):
        return self

    def __exit__(self, *_arguments):
        return False

    def settimeout(self, _seconds):
        pass

    def sendall(self, value):
        if value.startswith(b'GET '):
            key = next(line.partition(b':')[2].strip().decode() for line in value.split(b'\r\n')
                       if line.lower().startswith(b'sec-websocket-key:'))
            accepted = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
            self.buffer += (b'HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: ' + accepted
                            + b'\r\nSec-WebSocket-Protocol: janus-protocol\r\n\r\n')
        else:
            mask = value[2:6]
            request = json.loads(bytes(byte ^ mask[index % 4] for index, byte in enumerate(value[6:])))
            if request != {'janus': 'info', 'transaction': 'runtime-transport-contract'}:
                raise AssertionError('The real Janus controller sent another request')
            self.info_requested = True
            payload = json.dumps({'janus': 'server_info', 'transaction': request['transaction'],
                                  'plugins': {'janus.plugin.videoroom': {}}}).encode()
            self.buffer += (bytes([0x81, len(payload)]) if len(payload) < 126 else bytes([0x81, 126]) + len(payload).to_bytes(2, 'big')) + payload

    def recv(self, size):
        value, self.buffer = self.buffer[:size], self.buffer[size:]
        return value


class PollingOrder(unittest.TestCase):
    def captured(self, entry):
        path = regression.inside_root(ROOT / entry, ROOT.resolve())
        if not hasattr(self, '_sources'):
            self._sources = {}
        if path not in self._sources:
            self._sources[path] = path.read_bytes()
        return path, self._sources[path]

    def subject(self, entry):
        path, content = self.captured(entry)
        name = 'polling_subject_' + hashlib.sha256(str(path).encode()).hexdigest()[:12]
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        self.addCleanup(sys.modules.pop, name, None)
        exec(compile(content, str(path), 'exec'), module.__dict__)
        print('Actual polling source: ' + str(path) + ' sha256=' + hashlib.sha256(content).hexdigest())
        return module, ast.parse(content), path

    def fixture(self, root, variant='polling-observation'):
        (root / 'tests').mkdir()
        (root / 'bin').mkdir()
        (root / '.test-results').mkdir()
        for name in ('image_docker.py', 'regression_cycle.py'):
            shutil.copy2(TEST_ROOT / 'tests' / name, root / 'tests' / name)
        executable = root / 'bin/docker'
        executable.write_text(DOCKER)
        executable.chmod(0o755)
        context = patch.dict(os.environ, {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                                         'HOME': str(root / 'home'), 'TMPDIR': str(root)}, clear=True)
        context.start()
        self.addCleanup(context.stop)
        module, _, _ = self.subject('tests/appapi_process_contract.py')
        module.ROOT = root
        fixture = object.__new__(module.ProcessFixture)
        fixture.image = 'fixture:runtime'
        fixture.variant = variant
        fixture.journal = root / '.test-results/run.json'
        owner = 'local-appapi-' + 'd' * 32
        identity = fixture.helper(owner, 'create', '--network', 'none', fixture.image)
        project = 'nextcloud-image-' + hashlib.sha256((owner + fixture.variant).encode()).hexdigest()[:16]
        return module, fixture, owner, project, identity

    def state(self, root, terminal=False, healthy=False):
        path = root / 'engine.json'
        state = json.loads(path.read_text())
        state['State'].update(Status='exited' if terminal else 'running', Running=not terminal,
                              Health={'Status': 'healthy' if healthy else 'starting'})
        path.write_text(json.dumps(state))

    def loop(self, entry, owner, method, namespace, parameters, expected_seconds, process=True):
        path, content = self.captured(entry)
        tree = ast.parse(content)
        scope = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner) if owner else tree
        function = next(node for node in scope.body if isinstance(node, ast.FunctionDef) and node.name == method)
        candidates = []
        for node in ast.walk(function):
            for _field, value in ast.iter_fields(node):
                if isinstance(value, list):
                    for index, child in enumerate(value):
                        if isinstance(child, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'deadline' for target in child.targets):
                            candidates.append(value[index:])
        self.assertEqual(len(candidates), 1)
        body = candidates[0]
        self.assertEqual(ast.literal_eval(body[0].value.right), expected_seconds)
        end = next(index for index, node in enumerate(body) if isinstance(node, ast.While))
        if process:
            selected = body[:end + 1] + [ast.Return(value=ast.Name(id='state', ctx=ast.Load()))]
        else:
            selected = body[:end + 3]
        wrapper = ast.FunctionDef(name='actual_poll', args=ast.arguments(posonlyargs=[], args=[ast.arg(arg=name) for name in parameters],
            vararg=None, kwarg=None, kwonlyargs=[], kw_defaults=[], defaults=[]), body=selected, decorator_list=[],
            returns=None, type_comment=None)
        code = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
        exec(compile(code, str(path), 'exec'), namespace)
        self.assertEqual(namespace['actual_poll'].__code__.co_filename, str(path))
        return namespace['actual_poll']

    def process(self, patch_source, terminal):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-process-') as folder:
            root = Path(folder)
            module, fixture, owner, project, identity = self.fixture(root)
            self.state(root, terminal=terminal)
            clock = Clock()
            namespace = dict(module.__dict__, time=clock)
            entry, kind, method, seconds = ('tests/appapi_patch_contract.py', 'PatchFixture', 'execute', 45) if patch_source else (
                'tests/appapi_process_contract.py', 'ProcessFixture', 'invoke', 30)
            poll = self.loop(entry, kind, method, namespace, ('self', 'identity', 'owner', 'project'), seconds)
            if terminal:
                self.assertEqual(poll(fixture, identity, owner, project)['Status'], 'exited')
            else:
                with self.assertRaisesRegex(AssertionError, str(seconds) + 's deadline'):
                    poll(fixture, identity, owner, project)
            self.assertEqual(clock.sleeps, [])
            fixture.helper(owner, 'rm', '-f', identity)

    def test_appapi_process_accepts_terminal_state_after_deadline(self):
        self.process(False, True)

    def test_appapi_process_keeps_pending_process_deadline(self):
        self.process(False, False)

    def test_appapi_patch_accepts_terminal_state_after_deadline(self):
        self.process(True, True)

    def test_appapi_patch_keeps_pending_process_deadline(self):
        self.process(True, False)

    def harp(self, healthy):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-harp-') as folder:
            root = Path(folder)
            process_module, process, owner, project, identity = self.fixture(root)
            self.state(root, healthy=healthy)
            module, tree, _ = self.subject('tests/appapi_runtime.py')
            subject_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'HarpFixture')
            method = next(node for node in subject_class.body if isinstance(node, ast.FunctionDef) and node.name == 'healthy')
            self.assertEqual(ast.literal_eval(method.body[0].value.right), 180)
            module.TEST_ROOT = root
            clock = Clock()
            module.time = clock
            fixture = object.__new__(module.HarpFixture)
            fixture.queue_owner = ''
            fixture._state = {'project': project, 'local_creator': {'id': owner, 'uid': os.getuid()}}
            fixture.compose_file = root / '.test-results/compose.json'
            fixture.compose_file.write_text('{}')
            if healthy:
                fixture.healthy()
            else:
                with self.assertRaisesRegex(AssertionError, 'startup deadline'):
                    fixture.healthy()
            self.assertEqual(clock.sleeps, [])
            process.helper(owner, 'rm', '-f', identity)

    def test_harp_accepts_observed_health_after_deadline(self):
        self.harp(True)

    def test_harp_keeps_unhealthy_running_deadline(self):
        self.harp(False)

    def appapi_fixture(self, root):
        process_module, process, owner, project, identity = self.fixture(root)
        self.state(root)
        module, tree, path = self.subject('tests/appapi_runtime.py')
        module.TEST_ROOT = root
        fixture = object.__new__(module.HarpFixture)
        fixture.queue_owner = ''
        fixture._state = {'project': project, 'local_creator': {'id': owner, 'uid': os.getuid()},
                          'url': 'http://private-harp.test', 'metadata_url': 'http://private-observer.test'}
        fixture.directory = root / '.test-results/appapi-fixture-abcdef123456'
        fixture.state_file = fixture.directory / 'state.json'
        fixture.compose_file = root / '.test-results/compose.json'
        fixture.compose_file.write_text('{}')
        return module, tree, path, fixture, process, owner, identity

    def appapi_loop(self, module, tree, path, owner, method, seconds, namespace, parameters, tail=False):
        scope = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner) if owner else tree
        function = next(node for node in scope.body if isinstance(node, ast.FunctionDef) and node.name == method)
        candidates = []
        for node in ast.walk(function):
            for _field, value in ast.iter_fields(node):
                if isinstance(value, list):
                    for index, child in enumerate(value):
                        if (isinstance(child, ast.Assign)
                                and any(isinstance(target, ast.Name) and target.id == 'deadline' for target in child.targets)
                                and isinstance(child.value, ast.BinOp)
                                and isinstance(child.value.right, ast.Constant)
                                and child.value.right.value == seconds):
                            candidates.append(value[index:])
        self.assertEqual(len(candidates), 1)
        body = candidates[0]
        if not tail:
            end = next(index for index, node in enumerate(body) if isinstance(node, ast.While))
            body = body[:end + 1] + [ast.Return(value=ast.Name(id='last', ctx=ast.Load()) if seconds in (600, 1200) else ast.Constant(value=None))]
        wrapper = ast.FunctionDef(name='actual_appapi_poll', args=ast.arguments(
            posonlyargs=[], args=[ast.arg(arg=name) for name in parameters], vararg=None,
            kwarg=None, kwonlyargs=[], kw_defaults=[], defaults=[]), body=body,
            decorator_list=[], returns=None, type_comment=None)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[])), str(path), 'exec'), namespace)
        self.assertEqual(namespace['actual_appapi_poll'].__code__.co_filename, str(path))
        return namespace['actual_appapi_poll'], function

    def recorded(self, available):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-recorded-') as folder:
            root = Path(folder)
            module, tree, path, fixture, process, owner, identity = self.appapi_fixture(root)
            fixture.queue_owner = owner
            record = root / 'home/.claude/locks/runs' / (owner + '.json')
            record.parent.mkdir(parents=True)
            if available:
                record.write_text(json.dumps({'who': owner, 'projects': [fixture.state['project']]}))
            clock = Clock()
            module.time = clock
            # Compile the selected deadline once to retain the existing 50s contract.
            self.appapi_loop(module, tree, path, 'HarpFixture', 'recorded', 50, dict(module.__dict__), ('self',), tail=True)
            if available:
                fixture.recorded()
            else:
                with self.assertRaisesRegex(AssertionError, 'did not record the attributed fixture'):
                    fixture.recorded()
            self.assertEqual(clock.sleeps, [])
            process.helper(owner, 'rm', '-f', identity)

    def test_recorded_accepts_attributed_record_after_deadline(self):
        self.recorded(True)

    def test_recorded_keeps_missing_record_deadline(self):
        self.recorded(False)

    def http_counterpart(self, calls, path, payload, status=200):
        def respond(query, timeout):
            url = query.full_url if hasattr(query, 'full_url') else query
            self.assertTrue(url.endswith(path), url)
            self.assertGreater(timeout, 0)
            calls.append(url)
            response = io.BytesIO(payload)
            response.status = status
            return response
        return respond

    def vm(self, available, exited=False, fatal=False):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-vm-') as folder:
            root = Path(folder)
            module, tree, path, fixture, process, owner, identity = self.appapi_fixture(root)
            if exited:
                self.state(root, terminal=True)
                state_path = root / 'engine.json'
                engine = json.loads(state_path.read_text())
                engine['State']['ExitCode'] = 1
                state_path.write_text(json.dumps(engine))
            if fatal:
                (root / 'vm-console.log').write_text(
                    '[    3.148385] Mounting root...\n'
                    ' * Mounting root: mount: mounting /dev/vda on /sysroot failed: Invalid argument\n'
                    '[    6.028325] Mounting root: failed.\nfailed.\n'
                    'Launching initramfs emergency recovery shell.\n'
                    "sh: can't access tty; job control turned off\n" + module.SHARED_KEY + '\n')
            clock = Clock(expired=not (exited or fatal))
            module.time = clock
            # the load of the deployment image has its own contract in appapi_binding_contract.py;
            # here it counts only that the poll starts it once, after the engine answered
            loads = []
            fixture.load_deploy_image = lambda: loads.append(fixture.state.get('engine_port'))
            namespace = dict(module.__dict__)
            poll, _ = self.appapi_loop(module, tree, path, 'HarpFixture', 'vm_engine', 600,
                                      namespace, ('self',), tail=True)
            calls = []
            response = self.http_counterpart(calls, '/exapps/app_api/_ping', b'OK' if available else b'pending',
                                             200 if available else 503)
            with patch.object(module.urllib.request, 'urlopen', side_effect=response):
                if exited:
                    with self.assertRaisesRegex(AssertionError, '(?s)(exited|dead).*exit.*1.*Private VM boot failure'):
                        poll(fixture)
                elif fatal:
                    with self.assertRaisesRegex(AssertionError,
                            '(?s)private VM guest.*initramfs recovery shell.*Mounting root.*Invalid argument') as failed:
                        poll(fixture)
                    self.assertNotIn(module.SHARED_KEY, str(failed.exception))
                    self.assertIn('[SYNTHETIC-KEY]', str(failed.exception))
                    observations = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
                    logs = [command for command in observations if command[0] == 'logs']
                    self.assertEqual(logs, [['logs', '--tail', '100', identity]])
                    self.assertEqual(calls, [], 'The identified fatal guest must fail before another engine probe')
                elif available:
                    self.assertEqual(poll(fixture), (2, []))
                    self.assertEqual(fixture.state['engine_port'], 24001)
                    self.assertEqual(fixture.state['guest_runtime_observation']['container'], identity)
                    self.assertEqual(fixture.state['guest_runtime_observation']['kernel'], 'private-test-kernel')
                    self.assertEqual(loads, [24001], 'The answering engine must start the load of the deployment image once')
                else:
                    with self.assertRaisesRegex(AssertionError, 'did not become reachable through HaRP'):
                        poll(fixture)
            if not available:
                self.assertEqual(loads, [], 'An engine that never answered must not start a load')
            self.assertEqual(clock.sleeps, [], 'A completed or expired VM observation must not sleep')
            self.assertLessEqual(len(calls), 1)
            process.helper(owner, 'rm', '-f', identity)

    def test_vm_accepts_authenticated_engine_after_deadline(self):
        self.vm(True)

    def test_vm_keeps_unreachable_running_engine_deadline(self):
        self.vm(False)

    def test_vm_reports_exited_process_without_waiting_for_engine_deadline(self):
        self.vm(False, exited=True)
        self.vm(False, fatal=True)

    def deploy(self, dns, available):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-deploy-') as folder:
            root = Path(folder)
            module, tree, path, fixture, process, owner, identity = self.appapi_fixture(root)
            clock = Clock()
            module.time = clock
            namespace = dict(module.__dict__, base='http://private-nextcloud.test', authorization='Basic synthetic',
                             php=identity, values={'ADMIN_PASS': 'synthetic-password'}, address='192.0.2.20')
            poll, execute = self.appapi_loop(module, tree, path, 'TestDeploy', 'execute', 60 if dns else 1200,
                                            namespace, ('self',) if dns else ('self', 'daemon'))
            journey = object.__new__(module.TestDeploy)
            journey.fixture = fixture
            calls = []
            if dns:
                payload = json.dumps({'dns_ready': available, 'dns_address': '192.0.2.20'}).encode()
                response = self.http_counterpart(calls, '/guest-state', payload)
            else:
                request = next(node for node in execute.body if isinstance(node, ast.FunctionDef) and node.name == 'request')
                exec(compile(ast.fix_missing_locations(ast.Module(body=[request], type_ignores=[])), str(path), 'exec'), namespace)
                self.assertEqual(namespace['request'].__code__.co_filename, str(path))
                payload = json.dumps({'deploy': 100 if available else 10, 'init': 100 if available else 0,
                                      'action': '' if available else 'deploy', 'error': ''}).encode()
                response = self.http_counterpart(calls, '/test_deploy/status', payload)
            with patch.object(module.urllib.request, 'urlopen', side_effect=response):
                if available:
                    observed = poll(journey) if dns else poll(journey, 'private-daemon')
                    if not dns:
                        self.assertEqual(observed, json.loads(payload))
                    self.assertEqual(len(calls), 1)
                else:
                    diagnostic = 'did not configure the actual Nextcloud callback address' if dns else 'did not reach enabled state'
                    with self.assertRaisesRegex(AssertionError, diagnostic):
                        poll(journey) if dns else poll(journey, 'private-daemon')
            self.assertEqual(clock.sleeps, [])
            process.helper(owner, 'rm', '-f', identity)

    def test_dns_accepts_ready_guest_after_deadline(self):
        self.deploy(True, True)

    def test_dns_keeps_pending_guest_deadline(self):
        self.deploy(True, False)

    def test_deploy_accepts_enabled_app_after_deadline(self):
        self.deploy(False, True)

    def test_deploy_keeps_pending_app_deadline(self):
        self.deploy(False, False)

    def media_recorded(self, available):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-media-record-') as folder:
            root = Path(folder)
            (root / 'bin').mkdir()
            (root / '.test-results').mkdir()
            executable = root / 'bin/docker'
            executable.write_text(DOCKER)
            executable.chmod(0o755)
            environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                           'HOME': str(root / 'home'), 'TMPDIR': str(root)}
            with patch.dict(os.environ, environment, clear=True):
                module, tree, path = self.subject('tests/media_runtime.py')
                module.ROOT = root
                clock = Clock()
                module.time = clock
                fixture = object.__new__(module.MediaFixture)
                fixture.queue_owner = 'private-media-poll-caller'
                fixture.project = 'private-media-poll-project'
                fixture.name = fixture.project + '-worker'
                fixture.values = None
                fixture._state = {'project': fixture.project, 'name': fixture.name, 'uid': os.getuid()}
                labels = [value for name, content in fixture.labels.items() for value in ('--label', name + '=' + content)]
                identity = fixture.docker('create', *labels, 'fixture:runtime')
                fixture.state.update(container=identity, image='sha256:polling')
                record = root / 'home/.claude/locks/runs' / (fixture.owner + '.json')
                record.parent.mkdir(parents=True)
                if available:
                    record.write_text(json.dumps({'who': fixture.owner, 'dir': str(root), 'projects': [fixture.project]}))
                self.appapi_loop(module, tree, path, 'MediaFixture', 'queue_recorded', 60,
                                 dict(module.__dict__), ('self',), tail=True)
                if available:
                    fixture.queue_recorded()
                    calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
                    self.assertIn(['container', 'inspect', identity], calls)
                else:
                    with self.assertRaisesRegex(AssertionError, 'did not record the stopped and labelled media container'):
                        fixture.queue_recorded()
                self.assertEqual(clock.sleeps, [])
                fixture.docker('rm', identity)

    def test_media_recorded_accepts_owned_worker_and_record_after_deadline(self):
        self.media_recorded(True)

    def test_media_recorded_keeps_missing_record_deadline(self):
        self.media_recorded(False)

    def owned_recorded(self, available):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-owned-record-') as folder:
            root = Path(folder)
            _, process, owner, project, identity = self.fixture(root)
            module, tree, path = self.subject('tests/owned_compose.py')
            module.ROOT = root
            clock = Clock()
            module.time = clock
            record = root / 'home/.claude/locks/runs' / (owner + '.json')
            record.parent.mkdir(parents=True)
            if available:
                record.write_text(json.dumps({'who': owner, 'dir': str(root), 'projects': [project]}))
            self.appapi_loop(module, tree, path, None, 'wait_for_queue', 60,
                             dict(module.__dict__), (), tail=True)
            with patch.dict(os.environ, {'PACTA_LOCK_HOLDER_MACHINE': owner, 'COMPOSE_PROJECT_NAME': project}):
                if available:
                    module.wait_for_queue()
                else:
                    with self.assertRaisesRegex(ValueError, 'has not recorded the stopped test project'):
                        module.wait_for_queue()
            self.assertEqual(clock.sleeps, [])
            process.helper(owner, 'rm', '-f', identity)

    def test_owned_recorded_accepts_attributed_project_after_deadline(self):
        self.owned_recorded(True)

    def test_owned_recorded_keeps_missing_record_deadline(self):
        self.owned_recorded(False)

    def image_wait(self, foreign):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-image-wait-', dir='/tmp') as folder:
            root = Path(folder)
            _, process, owner, project, identity = self.fixture(root)
            shutil.copy2(ROOT / 'tests/owned_compose.py', root / 'tests/owned_compose.py')
            module, _, _ = self.subject('tests/image_docker.py')
            module.ROOT = root
            if foreign:
                path = root / 'engine.json'
                state = json.loads(path.read_text())
                state['Config']['Labels']['claude.machine-run'] = 'another-caller'
                path.write_text(json.dumps(state))
                with self.assertRaisesRegex(RuntimeError, 'different caller'):
                    module.wait(owner, project)
                state['Config']['Labels']['claude.machine-run'] = owner
                path.write_text(json.dumps(state))
            else:
                # A stopped process resumes with an advanced monotonic clock.
                # The actual child owns the bounded observation and must return its result.
                clock = Clock()
                with patch.object(module.subprocess, '_time', clock.monotonic):
                    module.wait(owner, project)
                calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
                self.assertIn(['inspect', '--format', '{{json .State}}', identity], calls)
            process.helper(owner, 'rm', '-f', identity)

    def test_image_wait_preserves_a_child_observation_after_parent_clock_jumps(self):
        self.image_wait(False)

    def test_image_wait_preserves_a_foreign_owner_refusal(self):
        self.image_wait(True)

    def admission_parent(self, kind):
        sources = {'talk': 'tests/talk-settings-contract.py',
                   'signaling': 'tests/signaling-session-contract.py',
                   'janus': 'tests/janus-runtime-contract.py',
                   'process': 'tests/appapi_process_contract.py',
                   'office': 'tests/office-selectors-contract.py'}
        with tempfile.TemporaryDirectory(prefix='nextcloud-admission-parent-', dir='/tmp') as folder:
            root = Path(folder)
            _, fixture, owner, project, identity = self.fixture(root, 'janus-websocket:fixture:runtime')
            shutil.copy2(TEST_ROOT / 'tests/owned_compose.py', root / 'tests/owned_compose.py')
            executable = root / 'bin/docker'
            executable.write_text(DOCKER.replace("elif args[0] == 'logs':", "elif args[0] == 'start':\n"
                "    print('OWNED_ADMISSION_COMPLETED')\n" + "elif args[0] == 'logs':"))
            module, tree, path = self.subject(sources[kind])
            module.ROOT = module.TEST_ROOT = root
            environment = fixture.environment(owner)
            if kind == 'talk':
                method = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'TalkSettings')
                function = next(node for node in method.body if isinstance(node, ast.FunctionDef) and node.name == 'run_registration')
                # Compile the actual call, including its timeout and environment, at its original filename.
                # Its __file__ selects the privately copied, unchanged owned_compose child.
                def selected_call(action):
                    calls = [node.value for node in ast.walk(function) if isinstance(node, ast.Assign)
                             and isinstance(node.value, ast.Call)
                             and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == 'run'
                             and isinstance(node.value.args[0], ast.List)
                             and ((action == 'wait' and 'owned_compose.py' in ast.unparse(node.value.args[0]))
                                  or (action == 'start' and ast.unparse(node.value.args[0]).startswith("['docker', 'start'")))]
                    self.assertEqual(len(calls), 1)
                    selected = ast.FunctionDef(name='actual_parent_call', args=ast.arguments(
                        posonlyargs=[], args=[], vararg=None, kwarg=None, kwonlyargs=[], kw_defaults=[], defaults=[]),
                        body=[ast.Return(value=calls[0])], decorator_list=[], returns=None, type_comment=None)
                    namespace = dict(module.__dict__, __file__=str(root / sources[kind]),
                                     owner=owner, project=project, container=identity)
                    exec(compile(ast.fix_missing_locations(ast.Module(body=[selected], type_ignores=[])), str(path), 'exec'), namespace)
                    self.assertEqual(namespace['actual_parent_call'].__code__.co_filename, str(path))
                    return namespace['actual_parent_call']
                admission = selected_call('wait')
                bounded = selected_call('start')
                with patch.object(subprocess, '_time', Clock().monotonic):
                    observed = admission()
                self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                with patch.object(subprocess, '_time', Clock().monotonic), self.assertRaises(subprocess.TimeoutExpired):
                    bounded()
            else:
                helper = [sys.executable, str(root / 'tests/image_docker.py')]
                if kind == 'signaling':
                    module.HELPER = root / 'tests/image_docker.py'
                    invoke = lambda action, *arguments: module.execute(action, *arguments)
                elif kind == 'janus':
                    invoke = lambda action, *arguments: module.command([*helper, action, *arguments], owner)
                elif kind == 'process':
                    selected = object.__new__(module.ProcessFixture)
                    selected.image, selected.variant, selected.journal = fixture.image, fixture.variant, fixture.journal
                    invoke = lambda action, *arguments: selected.helper(owner, action, *arguments)
                else:
                    invoke = lambda action, *arguments: module.command([*helper, action, *arguments], environment)
                with patch.dict(os.environ, environment), patch.object(module.sys, 'argv', [str(path), fixture.image]):
                    for action, arguments in (('start', (identity,)), ('run', ('--pull=never', '--network', 'none', fixture.image))):
                        with self.subTest(action=action):
                            with patch.object(subprocess, '_time', Clock().monotonic):
                                observed = invoke(action, *arguments)
                            self.assertIn('OWNED_ADMISSION_COMPLETED', observed.stdout if hasattr(observed, 'stdout') else observed)
                    with patch.object(subprocess, '_time', Clock().monotonic), self.assertRaises(subprocess.TimeoutExpired):
                        invoke('logs', identity)
            calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
            self.assertIn(['inspect', '--format', '{{json .State}}', identity], calls)
            fixture.helper(owner, 'rm', '-f', identity)

    def test_talk_settings_parent_preserves_owned_admission_after_clock_jump(self):
        self.admission_parent('talk')

    def test_signaling_parent_preserves_owned_admission_after_clock_jump(self):
        self.admission_parent('signaling')

    def test_janus_parent_preserves_owned_admission_after_clock_jump(self):
        self.admission_parent('janus')

    def test_process_parent_preserves_owned_admission_after_clock_jump(self):
        self.admission_parent('process')

    def test_office_selector_parent_preserves_owned_admission_after_clock_jump(self):
        self.admission_parent('office')

    def parent_journey_clock(self):
        readings = iter((0.0, 10000.0))
        return lambda: next(readings, 10000.0)

    def test_image_case_parent_preserves_completed_child_after_clock_jump(self):
        path, content = self.captured('tests/regression.py')
        tree = ast.parse(content)
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in ('inside_root', 'command_case')]
        self.assertEqual(len(functions), 2)
        inventory = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'inventory')
        calls = [node for node in ast.walk(inventory) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == 'command_case'
                 and isinstance(node.args[0], ast.BinOp)
                 and isinstance(node.args[0].left, ast.Constant) and node.args[0].left.value == 'image.']
        self.assertEqual(len(calls), 1)
        print('Actual image-case parent: ' + str(path) + ' sha256=' + hashlib.sha256(content).hexdigest())
        with tempfile.TemporaryDirectory(prefix='nextcloud-image-parent-', dir='/tmp') as folder:
            root = Path(folder)
            (root / 'tests').mkdir()
            child = root / 'tests/image-contract.sh'
            child.write_text("#!/bin/bash\nsleep 0.05\nprintf 'Image contract results: 1 passed, 0 failed\\n'\n")
            namespace = dict(regression.__dict__, ROOT=root, image='fixture:runtime')
            exec(compile(ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[])), str(path), 'exec'), namespace)
            self.assertEqual(namespace['command_case'].__code__.co_filename, str(path))
            case = eval(compile(ast.Expression(body=calls[0]), str(path), 'eval'), namespace)
            self.assertEqual(case.id, 'image.runtime')
            output = io.StringIO()
            with patch.object(subprocess, '_time', self.parent_journey_clock()), patch.object(sys, 'stdout', output):
                self.assertEqual(case.run(), (1, []))
            self.assertIn('Image contract results: 1 passed, 0 failed', output.getvalue())
            bounded = namespace['command_case']('ordinary.check', ['bash', str(child)], lambda value: bool(value), 120)
            with patch.object(subprocess, '_time', self.parent_journey_clock()), self.assertRaises(subprocess.TimeoutExpired):
                bounded.run()

    def test_shell_journey_parent_preserves_completed_child_after_clock_jump(self):
        module, _, _ = self.subject('tests/e2e_cases.py')
        with tempfile.TemporaryDirectory(prefix='nextcloud-shell-parent-', dir='/tmp') as folder:
            root = Path(folder)
            module.ROOT = root
            (root / 'tests').mkdir()
            shutil.copy2(TEST_ROOT / 'tests/owned_compose.py', root / 'tests/owned_compose.py')
            journey = object.__new__(module.ShellJourney)
            journey.directory = root / '.test-results/e2e-fixture-abcdef123456'
            journey.directory.mkdir(parents=True, mode=0o700)
            journey.state = journey.directory / 'state.sh'
            journey.state.write_text('declare -- SYNTHETIC_VALUE="before"\n')
            journey.state.chmod(0o600)
            journey.context = journey.directory / 'context.json'
            journey.context.write_text(json.dumps({'gateway': '127.0.0.1', 'http': 12345, 'turn': 12346,
                'janus_min': 12347, 'janus_max': 12355, 'turn_min': 12356, 'turn_max': 12364,
                'owner': 'synthetic-shell-parent'}))
            journey.project = 'synthetic-shell-parent'
            journey.journal = root / '.test-results/run.json'
            journey.product_root = root
            journey.compose_file = journey.directory / 'compose.json'
            journey.variables, journey.functions = ['SYNTHETIC_VALUE'], []
            journey.sections = [('e2e.unused', 'Unused setup', ''), ('e2e.synthetic-admission', 'Synthetic child',
                "sleep 0.05\nSYNTHETIC_VALUE=completed\nprintf 'E2E_ADMISSION_COMPLETED\\n'\n")]
            output = io.StringIO()
            with patch.object(subprocess, '_time', self.parent_journey_clock()), patch.object(sys, 'stdout', output):
                self.assertEqual(journey.run(1), (1, []))
            self.assertIn('E2E_ADMISSION_COMPLETED', output.getvalue())
            self.assertIn('SYNTHETIC_VALUE="completed"', journey.state.read_text())
            self.assertEqual(journey.state.stat().st_mode & 0o777, 0o600)
            # The real Compose-render operation keeps its independent timeout.
            (root / 'bin').mkdir()
            docker = root / 'bin/docker'
            docker.write_text('#!' + sys.executable + '\nimport time\ntime.sleep(0.05)\nprint("{}")\n')
            docker.chmod(0o755)
            with patch.dict(os.environ, {'PATH': str(root / 'bin') + os.pathsep + os.defpath}), \
                    patch.object(subprocess, '_time', self.parent_journey_clock()), self.assertRaises(subprocess.TimeoutExpired):
                journey.prepare_product()

    def signaling(self, available):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-signaling-') as folder:
            root = Path(folder)
            _, process, owner, _, identity = self.fixture(root, 'fixture:runtime')
            engine_path = root / 'engine.json'
            engine = json.loads(engine_path.read_text())
            engine['config_ready'] = available
            engine_path.write_text(json.dumps(engine))
            module, tree, path = self.subject('tests/signaling-session-contract.py')
            module.ROOT = root
            module.HELPER = root / 'tests/image_docker.py'
            clock = Clock()
            module.time = clock
            poll, _ = self.appapi_loop(module, tree, path, None, 'main', 30, dict(module.__dict__),
                                      ('identity', 'image', 'generated'), tail=True)
            generated = root / '.test-results/server.conf'
            with patch.dict(os.environ, {'NEXTCLOUD_TEST_OWNER': owner, 'NEXTCLOUD_CONTRACT_IMAGE': process.image}):
                if available:
                    poll(identity, process.image, generated)
                    self.assertEqual(generated.stat().st_mode & 0o777, 0o600)
                else:
                    with self.assertRaisesRegex(AssertionError, 'generated no session configuration'):
                        poll(identity, process.image, generated)
                    self.assertFalse(generated.exists())
            self.assertEqual(clock.sleeps, [])
            process.helper(owner, 'rm', '-f', identity)

    def test_signaling_accepts_generated_private_configuration_after_deadline(self):
        self.signaling(True)

    def test_signaling_keeps_pending_configuration_deadline(self):
        self.signaling(False)

    def office_frame(self, available):
        module, tree, path = self.subject('tests/e2e/office/office_test.py')
        clock = Clock()
        clock.time = clock.monotonic
        module.time = clock
        screenshots, waits = [], []
        frame = SimpleNamespace(url='http://private-collabora.test/browser/example/cool.html')
        page = SimpleNamespace(frames=[frame] if available else [],
                               wait_for_timeout=waits.append,
                               screenshot=lambda **arguments: screenshots.append(arguments))
        # Select only the frame wait and its original failure; the browser's save/WebDAV journey remains unchanged.
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'run')
        blocks = [value[index:] for node in ast.walk(function) for _field, value in ast.iter_fields(node)
                  if isinstance(value, list) for index, child in enumerate(value)
                  if isinstance(child, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == 'deadline' for target in child.targets)
                  and isinstance(child.value, ast.BinOp) and isinstance(child.value.right, ast.Constant)
                  and child.value.right.value == 120]
        self.assertEqual(len(blocks), 1)
        body = blocks[0]
        end = next(index for index, node in enumerate(body) if isinstance(node, ast.While))
        selected = body[:end + 2] + [ast.Return(value=ast.Name(id='frame', ctx=ast.Load()))]
        wrapper = ast.FunctionDef(name='actual_office_frame', args=ast.arguments(
            posonlyargs=[], args=[ast.arg(arg='page')], vararg=None, kwarg=None,
            kwonlyargs=[], kw_defaults=[], defaults=[]), body=selected,
            decorator_list=[], returns=None, type_comment=None)
        namespace = dict(module.__dict__)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[])), str(path), 'exec'), namespace)
        poll = namespace['actual_office_frame']
        self.assertEqual(poll.__code__.co_filename, str(path))
        if available:
            self.assertIs(poll(page), frame)
            self.assertEqual(screenshots, [])
            self.assertEqual(waits, [])
        else:
            with self.assertRaisesRegex(module.OfficeFailure, 'no Collabora frame'):
                poll(page)
            self.assertEqual(len(screenshots), 1)
            self.assertEqual(waits, [])

    def test_office_accepts_existing_collabora_frame_after_deadline(self):
        self.office_frame(True)

    def test_office_keeps_missing_collabora_frame_deadline(self):
        self.office_frame(False)

    def browser(self, mode):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-browser-') as folder:
            root = Path(folder)
            module, tree, _ = self.subject('tests/media_runtime.py')
            subject_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'MediaFixture')
            method = next(node for node in subject_class.body if isinstance(node, ast.FunctionDef) and node.name == 'receive')
            self.assertIsInstance(method.body[0].value.right, ast.Name)
            self.assertEqual(method.body[0].value.right.id, 'seconds')
            module.ROOT = root
            clock = Clock(expired=mode != 'selected')
            module.time = clock
            fixture = object.__new__(module.MediaFixture)
            fixture.directory = root / '.test-results/media-fixture-abcdef123456'
            fixture.state_file = fixture.directory / 'state.json'
            fixture.project, fixture.name = 'owned-browser', 'owned-browser-worker'
            fixture.values = None
            fixture._state = {'project': fixture.project, 'uid': os.getuid(), 'name': fixture.name}
            answer = b'{"case":"completed","passed":true}\n'
            fixture.buffer = answer if mode == 'buffered' else b''
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, answer)
                class Selector:
                    def select(self, timeout):
                        clock.expired = True
                        return [(SimpleNamespace(fd=read_fd), selectors.EVENT_READ)] if mode == 'selected' else []
                fixture.selector = Selector()
                if mode == 'pending':
                    with self.assertRaisesRegex(AssertionError, 'bounded controller deadline'):
                        fixture.receive(1)
                    self.assertNotIn('frames_consumed', fixture.state)
                else:
                    self.assertEqual(fixture.receive(1), {'case': 'completed', 'passed': True})
                    self.assertEqual(fixture.state['frames_consumed'], 1)
            finally:
                os.close(read_fd)
                os.close(write_fd)

    def test_browser_consumes_completed_frames_after_wait_or_with_expired_clock(self):
        for mode in ('buffered', 'selected'):
            with self.subTest(mode=mode):
                self.browser(mode)

    def test_browser_keeps_pending_stream_deadline(self):
        self.browser('pending')

    def janus(self, available):
        with tempfile.TemporaryDirectory(prefix='nextcloud-poll-janus-') as folder:
            root = Path(folder)
            _, process, owner, _, identity = self.fixture(root, 'janus-websocket:fixture:runtime')
            self.state(root)
            module, _, _ = self.subject('tests/janus-runtime-contract.py')
            module.ROOT = root
            clock = Clock()
            namespace = dict(module.__dict__, time=clock)
            poll = self.loop('tests/janus-runtime-contract.py', None, 'main', namespace,
                             ('endpoint', 'facts', 'identity', 'helper', 'owner'), 30, process=False)
            connection = JanusConnection()
            effect = (lambda *_args, **_kwargs: connection) if available else ConnectionRefusedError('Private Janus endpoint remains pending')
            with patch.object(module.socket, 'create_connection', side_effect=effect), patch.object(module.sys, 'argv', ['janus-runtime-contract.py', 'fixture:runtime']):
                if available:
                    self.assertEqual(poll(('127.0.0.1', 1), {'Image': 'sha256:polling'}, identity,
                                          [sys.executable, str(root / 'tests/image_docker.py')], owner), 0)
                    self.assertTrue(connection.info_requested)
                else:
                    with self.assertRaisesRegex(AssertionError, 'did not become available'):
                        poll(('127.0.0.1', 1), {'Image': 'sha256:polling'}, identity,
                             [sys.executable, str(root / 'tests/image_docker.py')], owner)
            self.assertEqual(clock.sleeps, [])
            process.helper(owner, 'rm', '-f', identity)

    def test_janus_observes_available_api_after_deadline(self):
        self.janus(True)

    def test_janus_keeps_pending_api_deadline(self):
        self.janus(False)


if __name__ == '__main__':
    regression.unittest_main('polling', sys.modules[__name__])

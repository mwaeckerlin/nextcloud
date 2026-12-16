"""Exercise media resume through the real controller and a fake Docker boundary."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import regression
import e2e_cases
from prepare_images import source_hash

TEST_ROOT = Path(__file__).resolve().parent.parent
ROOT = TEST_ROOT
DEFINITION_INPUTS = ('tests/media_runtime.py', 'tests/media_binding_contract.py',
                     'tests/e2e_cases.py', 'tests/prepare_images.py', 'tests/e2e/talk-media/worker.py',
                     'tests/e2e/talk-media/janus_client.js')


class WorkerInput(io.BytesIO):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def write(self, content):
        written = super().write(content)
        for line in content.splitlines():
            command = json.loads(line)
            response = self.client.boundary.responses.get(command.get('case'))
            if response is not None:
                frame = (json.dumps(response) + '\n').encode()
                self.client.boundary.frames.append(frame)
                os.write(self.client.writer, frame)
        return written


class AttachedClient:
    def __init__(self, boundary, command):
        self.boundary = boundary
        read, self.writer = os.pipe()
        self.stdin = WorkerInput(self)
        self.stdout = os.fdopen(read, 'rb', buffering=0)
        self.code = None
        if command[1] == 'start':
            boundary.worker['State'] = {'Status': 'running', 'Running': True, 'Paused': False}
            boundary.frames = [b'{"ready":true}\n']
            os.write(self.writer, b''.join(boundary.frames))
        elif '--logs' in command:
            os.write(self.writer, b''.join(boundary.frames))
        self.command = command

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.code = 0
        if self.boundary.worker is not None:
            self.boundary.worker['State'] = {'Status': 'exited', 'Running': False}
        return 0

    def disconnect(self):
        if not self.stdin.closed:
            self.stdin.close()
        if not self.stdout.closed:
            self.stdout.close()
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None


class DockerBoundary:
    def __init__(self, root):
        self.root = root
        self.commands = []
        self.clients = []
        self.worker = None
        self.frames = []
        self.responses = {}
        self.created = 0
        self.janus = {'Id': 'janus-container', 'Config': {'Labels': {
            'com.docker.compose.project': 'isolated-e2e', 'claude.machine-run': 'synthetic-e2e',
            'com.docker.compose.project.working_dir': str(root)}},
            'State': {'Running': True, 'Paused': False},
            'NetworkSettings': {'Networks': {'talk-media': {'IPAddress': '172.19.0.5'}}}}

    def run(self, command, **kwargs):
        self.commands.append(command)
        if command[:3] == ['docker', 'image', 'inspect']:
            identity = 'sha256:browser' if ':office-test-' in command[-1] else 'sha256:media'
            return subprocess.CompletedProcess(command, 0, identity, '')
        if command[:2] == ['docker', 'ps']:
            return subprocess.CompletedProcess(command, 0, 'janus-container', '')
        if command[:3] == ['docker', 'container', 'inspect']:
            identity = command[-1]
            facts = self.janus if identity == 'janus-container' else self.worker
            if facts is None or identity not in (facts['Id'], facts.get('Name', '').lstrip('/')):
                return subprocess.CompletedProcess(command, 1, '', 'No such container')
            return subprocess.CompletedProcess(command, 0, json.dumps([facts]), '')
        if command[:2] == ['docker', 'create']:
            self.created += 1
            labels = dict(command[index + 1].split('=', 1) for index, value in enumerate(command) if value == '--label')
            self.worker = {'Id': 'media-container-' + str(self.created),
                           'Name': '/' + command[command.index('--name') + 1],
                           'Image': 'sha256:media', 'Config': {'Labels': labels},
                           'State': {'Running': False, 'Status': 'created'}}
            return subprocess.CompletedProcess(command, 0, self.worker['Id'], '')
        if command[:2] == ['docker', 'cp']:
            return subprocess.CompletedProcess(command, 0, '', '')
        if command[:2] == ['docker', 'rm']:
            self.worker = None
            return subprocess.CompletedProcess(command, 0, '', '')
        if command[:2] == ['docker', 'logs']:
            return subprocess.CompletedProcess(command, 0, '{"ready":true}\n', '')
        raise AssertionError('Unexpected fake Docker boundary call: ' + repr(command))

    def popen(self, command, **kwargs):
        self.commands.append(command)
        if command[:2] not in (['docker', 'start'], ['docker', 'attach']):
            raise AssertionError('The media controller attempted another process')
        client = AttachedClient(self, command)
        self.clients.append(client)
        return client


class MediaResume(unittest.TestCase):
    def setUp(self):
        results = TEST_ROOT / '.test-results'
        results.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix='media-binding-', dir=results)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.cleanup_resources)
        self.root = Path(self.temporary.name)
        for name in ('tests/e2e/run-compose-e2e.sh', '.env.sample'):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(TEST_ROOT / name, target)
        shutil.copytree(TEST_ROOT / 'tests/e2e/talk-media', self.root / 'tests/e2e/talk-media')
        spec = importlib.util.spec_from_file_location('media_runtime_binding_fixture', ROOT / 'tests/media_runtime.py')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.module.ROOT = self.root
        self.options = SimpleNamespace(journal=self.root / '.test-results/round.json', suite=['e2e'], product_root=None)
        self.boundary = DockerBoundary(self.root)
        self.patches = [patch.object(e2e_cases, 'ROOT', self.root),
                        patch.dict(os.environ, {'PACTA_LOCK_HOLDER_MACHINE': ''}),
                        patch.object(self.module.subprocess, 'run', self.boundary.run),
                        patch.object(self.module.subprocess, 'Popen', self.boundary.popen)]
        for active in self.patches:
            self.addCleanup(active.stop)
            active.start()
        fixture = self.module.MediaFixture(self.options)
        fixture.journey.directory.mkdir(parents=True)
        values = {'HOST_VALUE': '172.19.0.1:8824', 'PROTOCOL_VALUE': 'http',
                  'ADMIN_USER': 'synthetic-admin', 'ADMIN_PASS': 'synthetic-password',
                  'WEBROOT': '', 'COMPOSE_PROJECT_NAME': 'isolated-e2e', 'NEXTCLOUD_TEST_OWNER': 'synthetic-e2e'}
        fixture.journey.state.write_text(''.join('declare -- ' + key + '=' + json.dumps(value) + '\n' for key, value in values.items()))
        record = {'components': {'media': {'definition': {
            'source': source_hash(self.root / 'tests/e2e/talk-media'), 'browser': 'sha256:browser'},
            'image': 'sha256:media'}}, 'images': {self.module.IMAGE: 'sha256:media'}}
        (self.root / '.test-results/runtime-images.json').write_text(json.dumps(record))
        self.first = fixture

    def cleanup_resources(self):
        boundary = getattr(self, 'boundary', None)
        for client in boundary.clients if boundary is not None else ():
            client.disconnect()
        for fixture in (getattr(self, 'first', None), getattr(self, 'resumed', None)):
            if fixture is not None and fixture.selector is not None:
                fixture.selector.close()
            if fixture is not None and fixture.stderr is not None:
                fixture.stderr.close()

    def test_running_fixture_is_reattached_without_recreating_browser_or_waiting_for_ready(self):
        self.assertEqual(self.first.startup()[1], [])
        identity = self.first.state['container']
        self.resumed = self.module.MediaFixture(self.options)
        self.assertEqual(self.resumed.startup()[1], [])
        self.assertEqual(self.resumed.state['container'], identity)
        self.assertEqual(self.boundary.created, 1)
        attached = [command for command in self.boundary.commands if command[:2] == ['docker', 'attach']]
        self.assertEqual(len(attached), 1)
        self.assertIn('--sig-proxy=false', attached[0])
        self.assertIn('--interactive', attached[0])
        self.assertFalse(any(command[:2] == ['docker', 'rm'] for command in self.boundary.commands))

    def test_exited_worker_is_reconstructed_and_measurement_evidence_survives(self):
        self.first.startup()
        proof = self.first.directory / 'janus.json'
        proof.write_text('{"outcome":"passed","measurement":{"receivedBytes":123}}')
        previous = proof.read_bytes()
        self.boundary.worker['State'] = {'Status': 'exited', 'Running': False, 'ExitCode': 1}
        self.resumed = self.module.MediaFixture(self.options)
        self.resumed.startup()
        self.assertEqual(self.boundary.created, 2)
        self.assertEqual(proof.read_bytes(), previous)
        self.assertEqual(self.resumed.state['reconstructions'][-1]['reason'], 'exited')

    def test_foreign_labels_refuse_resume_without_replacing_container(self):
        self.first.startup()
        self.boundary.worker['Config']['Labels']['claude.machine-run'] = 'another-caller'
        self.resumed = self.module.MediaFixture(self.options)
        with self.assertRaisesRegex(AssertionError, 'another caller'):
            self.resumed.startup()
        self.assertEqual(self.boundary.created, 1)
        self.assertFalse(any(command[:2] == ['docker', 'rm'] for command in self.boundary.commands))

    def test_completed_interrupted_response_is_reconciled_from_docker_stream_history(self):
        self.first.startup()
        self.first.state['pending'] = 'janus'
        self.first.state['pending_after'] = self.first.state['frames_consumed']
        self.first.save()
        response = {'case': 'janus', 'passed': True, 'measurement': {'receivedBytes': 123}}
        self.boundary.frames.append((json.dumps(response) + '\n').encode())
        self.resumed = self.module.MediaFixture(self.options)
        self.resumed.startup()
        recovered = json.loads((self.resumed.directory / 'recovered-janus.json').read_text())
        self.assertEqual(recovered, response)
        self.assertNotIn('pending', self.resumed.state)
        self.assertEqual(self.boundary.created, 1)

    def recovered_measurement(self, result):
        self.first.startup()
        self.first.state.update(pending='janus', pending_after=self.first.state['frames_consumed'],
                                pending_started=123.0)
        self.first.save()
        self.boundary.frames.append((json.dumps(result) + '\n').encode())
        self.boundary.responses['janus'] = {'case': 'janus', 'passed': False,
                                            'error': 'The completed journey was sent twice'}
        self.resumed = self.module.MediaFixture(self.options)
        self.resumed.startup()

    def test_recovered_success_is_consumed_without_repeating_the_media_journey(self):
        measured = {'sentBytes': 1000, 'receivedBytes': 900, 'receivedSamples': 48000,
                    'audioEnergy': 0.5, 'sentVideoBytes': 8000, 'receivedVideoBytes': 7500,
                    'framesDecoded': 24}
        self.recovered_measurement({'case': 'janus', 'passed': True, 'measurement': measured})
        self.assertGreater(self.resumed.measure('janus')[0], 0)
        record = json.loads((self.resumed.directory / 'janus.json').read_text())
        self.assertEqual(record['measurement'], measured)
        self.assertEqual(record['started'], 123.0)
        self.assertEqual(self.boundary.clients[-1].stdin.getvalue(), b'')
        self.assertEqual(self.boundary.created, 1)

    def test_recovered_failure_preserves_the_original_diagnostic_without_repeating(self):
        self.recovered_measurement({'case': 'janus', 'passed': False,
                                    'error': 'Original interrupted media failure'})
        with self.assertRaisesRegex(AssertionError, 'Original interrupted media failure'):
            self.resumed.measure('janus')
        record = json.loads((self.resumed.directory / 'janus.json').read_text())
        self.assertIn('Original interrupted media failure', record['error'])
        self.assertEqual(self.boundary.created, 1)

    def test_recovered_result_from_a_replaced_worker_is_measured_again(self):
        measured = {'sentBytes': 1000, 'receivedBytes': 900, 'receivedSamples': 48000,
                    'audioEnergy': 0.5, 'sentVideoBytes': 8000, 'receivedVideoBytes': 7500,
                    'framesDecoded': 24}
        self.recovered_measurement({'case': 'janus', 'passed': True, 'measurement': measured})
        self.boundary.worker['State'] = {'Status': 'exited', 'Running': False, 'ExitCode': 1}
        self.resumed.process.code = 1
        fresh = dict(measured, receivedBytes=1900)
        self.boundary.responses['janus'] = {'case': 'janus', 'passed': True, 'measurement': fresh}
        self.assertGreater(self.resumed.measure('janus')[0], 0)
        record = json.loads((self.resumed.directory / 'janus.json').read_text())
        self.assertEqual(record['measurement'], fresh)
        self.assertEqual(self.boundary.created, 2)

    def test_recovered_audio_only_result_still_requires_decoded_video(self):
        self.recovered_measurement({'case': 'janus', 'passed': True, 'measurement': {
            'sentBytes': 1000, 'receivedBytes': 900, 'receivedSamples': 48000, 'audioEnergy': 0.5}})
        with self.assertRaisesRegex(AssertionError, 'requires non-silent decoded audio and decoded video'):
            self.resumed.measure('janus')
        record = json.loads((self.resumed.directory / 'janus.json').read_text())
        self.assertEqual(record['outcome'], 'failed')
        self.assertEqual(self.boundary.created, 1)

    def measure_video(self, video=True, frames=24):
        for selected in ('janus', 'talk', 'talk-relay'):
            with self.subTest(journey=selected):
                participant = {'sentBytes': 1000, 'receivedBytes': 900,
                               'receivedSamples': 48000, 'audioEnergy': 0.5}
                if video:
                    participant.update(sentVideoBytes=8000, receivedVideoBytes=7500, framesDecoded=frames)
                if selected == 'janus':
                    measured = participant
                else:
                    participant.update(remoteAddresses=['172.19.0.5'],
                                       localCandidateTypes=['relay' if selected == 'talk-relay' else 'host'])
                    measured = {'participants': [dict(participant), dict(participant)],
                                'authenticatedMediaHandshakes': 2,
                                'relayRequired': selected == 'talk-relay'}
                response = {'case': selected, 'passed': True, 'measurement': measured}
                self.boundary.responses[selected] = response
                if not video or frames == 0:
                    with self.assertRaisesRegex(AssertionError, 'real media result'):
                        self.first.measure(selected)
                    record = json.loads((self.first.directory / (selected + '.json')).read_text())
                    self.assertEqual(record['outcome'], 'failed')
                    self.assertIn('real media result', record['error'])
                    self.assertIsNone(self.boundary.worker, 'A rejected result must close its attributed worker')
                else:
                    observations, warnings = self.first.measure(selected)
                    self.assertGreater(observations, 0)
                    self.assertEqual(warnings, [])
                    record = json.loads((self.first.directory / (selected + '.json')).read_text())
                    self.assertEqual(record['outcome'], 'passed')
                    self.assertEqual(record['measurement'], measured)
                    self.assertEqual(record['owner'], self.first.owner)
                    self.assertEqual(record['container'], self.boundary.worker['Id'])
                    self.assertEqual(record['image'], 'sha256:media')
                    self.assertNotIn('pending', self.first.state)
                sent = [json.loads(line) for line in self.boundary.clients[-1].stdin.getvalue().splitlines()] if not self.boundary.clients[-1].stdin.closed else []
                if video and frames > 0:
                    self.assertIn({'case': selected}, sent)

    def test_actual_host_measure_refuses_audio_only_results_for_all_media_journeys(self):
        self.measure_video(video=False)

    def test_actual_host_measure_refuses_video_bytes_without_decoded_frames_for_all_media_journeys(self):
        self.measure_video(frames=0)

    def test_actual_host_measure_accepts_audio_and_decoded_video_for_all_media_journeys(self):
        self.measure_video()
        self.assertEqual(self.boundary.created, 1, 'All accepted journeys must retain the same owned browser')

    def advertised_fixture(self, addresses):
        self.boundary.janus['Config']['Env'] = ['JANUS_PUBLIC_IP=' + ','.join(addresses)]
        self.first.startup()
        fixture = json.loads((self.first.directory / 'fixture.json').read_text())
        self.assertEqual(fixture['janus_url'], 'ws://172.19.0.5:8188')
        self.assertEqual(set(fixture['janus_ips']), {'172.19.0.5', *addresses})
        self.assertEqual(set(fixture['janus_advertised_ips']), set(addresses))
        self.assertNotIn('8.8.4.4', fixture['janus_ips'], 'An unconfigured public address reached the media allowlist')

    def test_owned_janus_advertised_private_ip_preserves_the_private_websocket_endpoint(self):
        self.advertised_fixture(['172.19.0.1'])

    def test_owned_janus_advertised_public_ipv4_preserves_the_private_websocket_endpoint(self):
        self.advertised_fixture(['8.8.8.8'])

    def test_owned_janus_advertised_public_ipv6_preserves_the_private_websocket_endpoint(self):
        self.advertised_fixture(['2001:4860:4860::8888'])

    def test_owned_janus_advertised_numeric_address_list_is_included_exactly(self):
        self.advertised_fixture(['172.19.0.1', '8.8.8.8', '2001:4860:4860::8888'])

    def test_invalid_owned_janus_advertised_addresses_are_refused_before_worker_creation(self):
        for address in ('turn.example.test', '8.8.8.8/32', '172.19.0.1,invalid', '172.19.0.1,', '[2001:4860:4860::8888]'):
            with self.subTest(address=address):
                self.boundary.janus['Config']['Env'] = ['JANUS_PUBLIC_IP=' + address]
                with self.assertRaisesRegex((ValueError, AssertionError), 'JANUS_PUBLIC_IP'):
                    self.first.startup()
                self.assertEqual(self.boundary.created, 0)


class FixtureCleanup(unittest.TestCase):
    def test_container_address_fixture_uses_tmp_despite_caller_tmpdir_and_cached_fallback(self):
        source = regression.inside_root(ROOT / 'tests/media_binding_contract.py', ROOT.resolve())
        content = source.read_bytes()
        selected = importlib.util.module_from_spec(importlib.util.spec_from_file_location('selected_media_tmpdir_contract', source))
        exec(compile(content, str(source), 'exec'), selected.__dict__)
        selected.ROOT = selected.TEST_ROOT = TEST_ROOT
        self.assertEqual(selected.WorkerFixtureAddresses.setUp.__code__.co_filename, str(source))
        print('Actual fixture source: ' + str(source) + ' sha256=' + hashlib.sha256(content).hexdigest())
        results = TEST_ROOT / '.test-results'
        results.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='caller-media-tmpdir-', dir=results) as caller:
            for cache in (None, caller):
                with self.subTest(cached_fallback=cache is not None):
                    result = unittest.TestResult()
                    actual = selected.WorkerFixtureAddresses('test_configured_numeric_public_media_addresses_are_accepted')
                    with patch.dict(os.environ, {'TMPDIR': caller}), patch.object(tempfile, 'tempdir', cache):
                        actual.run(result)
                    self.assertEqual(result.errors, [], result.errors)
                    self.assertEqual(result.failures, [], result.failures)
                    self.assertEqual(result.testsRun, 1)
                    self.assertEqual(actual.directory.parent, Path('/tmp'))
                    self.assertFalse(actual.directory.exists(), 'The container fixture must clean its own temporary directory')

    def test_setup_failure_restores_shared_bindings_and_removes_temporary_files(self):
        original_root = e2e_cases.ROOT
        original_run = subprocess.run
        original_popen = subprocess.Popen
        original_environment = dict(os.environ)
        directories = []

        class BrokenSetup(MediaResume):
            def setUp(self):
                super().setUp()
                directories.append(self.root)
                del self.first
                raise RuntimeError('synthetic setup failure before the first controller is retained')

            def test_probe(self):
                raise AssertionError('The test body must not execute after setup failure')

        observed = unittest.TestResult()
        BrokenSetup('test_probe').run(observed)
        self.assertEqual(len(observed.errors), 1, observed.errors)
        self.assertIn('synthetic setup failure', observed.errors[0][1])
        self.assertEqual(observed.failures, [])
        self.assertEqual(e2e_cases.ROOT, original_root)
        self.assertIs(subprocess.run, original_run)
        self.assertIs(subprocess.Popen, original_popen)
        self.assertEqual(dict(os.environ), original_environment)
        self.assertTrue(directories)
        self.assertTrue(all(not directory.exists() for directory in directories))


class WorkerFixtureAddresses(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='nextcloud-worker-addresses-', dir='/tmp')
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        boundary = ModuleType('playwright')
        boundary.__path__ = []
        sync_api = ModuleType('playwright.sync_api')
        boundary.sync_api = sync_api

        def browser_forbidden():
            raise AssertionError('The fixture parser contract must not start a browser')

        sync_api.sync_playwright = browser_forbidden
        source = ROOT / 'tests/e2e/talk-media/worker.py'
        spec = importlib.util.spec_from_file_location('media_worker_fixture_addresses', source)
        self.worker = importlib.util.module_from_spec(spec)
        # Only the optional import is replaced; fixture_from and endpoint checks are the actual source.
        with patch.dict(sys.modules, {'playwright': boundary, 'playwright.sync_api': sync_api}):
            spec.loader.exec_module(self.worker)

    def fixture(self, addresses, advertised, websocket='ws://127.0.0.1:8188'):
        path = self.directory / 'fixture.json'
        settings = {'isolated': True, 'owner': 'synthetic-parser-owner', 'compose_project': 'synthetic-parser-project',
                    'nc_url': 'http://127.0.0.1:8824', 'janus_url': websocket,
                    'janus_ips': addresses, 'janus_advertised_ips': advertised,
                    'output_directory': str(self.directory / 'screens')}
        path.write_text(json.dumps(settings))
        return path

    def test_configured_numeric_public_media_addresses_are_accepted(self):
        for address in ('8.8.8.8', '2001:4860:4860::8888'):
            with self.subTest(address=address):
                result = self.worker.fixture_from(self.fixture(['172.19.0.5', address], [address]))
                self.assertEqual(result['janus_ips'], ['172.19.0.5', address])
                self.assertEqual(result['janus_advertised_ips'], [address])
                self.assertEqual(result['janus_url'], 'ws://127.0.0.1:8188')

    def test_unconfigured_numeric_public_media_addresses_remain_forbidden(self):
        for address in ('8.8.8.8', '2001:4860:4860::8888'):
            for advertised in ([], ['8.8.4.4']):
                with self.subTest(address=address, advertised=advertised):
                    with self.assertRaises((self.worker.ProbeError, ValueError)):
                        self.worker.fixture_from(self.fixture(['172.19.0.5', *advertised, address], advertised))

    def test_advertised_public_media_address_does_not_enable_a_public_websocket_endpoint(self):
        with self.assertRaises(self.worker.ProbeError):
            self.worker.fixture_from(self.fixture(['8.8.8.8'], ['8.8.8.8'], websocket='ws://8.8.8.8:8188'))


RTC_BOUNDARY = r'''
const vm = require('node:vm')
const measured = async () => {
  let clock = 0
  let clockReads = 0
  let reads = 0
  const sleeps = []
  const peer = rows => ({
    connectionState: 'connected',
    getStats: async () => new Map(rows.map(stat => [stat.id, stat])),
  })
  const sandbox = {
    window: { __talkMediaPeers: (input.reports ?? []).map(peer) },
    performance: { now: () => input.paused ? (clockReads++ === 0 ? 0 : 1000) : clock },
    setTimeout: (resolve, duration) => {
      sleeps.push(duration)
      clock += duration
      resolve()
    },
  }
  if (['talk-stats', 'talk-predicate'].includes(input.operation)) {
    const evaluate = vm.runInNewContext('(' + input.source + ')', sandbox)
    return { result: await evaluate(input.argument) }
  }
  // Export the existing lexical functions without replacing their bodies.
  const selected = input.source.replace(/\}\)\(\)\s*$/, 'window.__contract = { until, audioStats }\n})()')
  vm.runInNewContext(selected, sandbox)
  if (!sandbox.window.__contract) throw new Error('The selected Janus source exposes no private functions')
  if (input.operation === 'janus-stats') {
    return { result: await sandbox.window.__contract.audioStats(peer(input.reports[0]), peer(input.reports[1])) }
  }
  if (input.operation !== 'until') throw new Error('Unknown private RTC boundary operation')
  try {
    const result = await sandbox.window.__contract.until(async () => {
      reads++
      return input.value
    }, value => value.ready, input.timeout)
    return { result, reads, sleeps, clock }
  } catch (error) {
    return { error: error.message, reads, sleeps, clock }
  }
}
measured().then(result => process.stdout.write(JSON.stringify(result))).catch(error => {
  process.stderr.write(error.stack)
  process.exitCode = 1
})
'''


def rtc_boundary(operation, source, **settings):
    payload = {'operation': operation, 'source': source, **settings}
    result = subprocess.run(['node'], input='const input = ' + json.dumps(payload) + '\n' + RTC_BOUNDARY,
                            capture_output=True, text=True, timeout=10)
    if result.returncode or result.stderr:
        raise AssertionError('The selected JavaScript failed at its private RTC boundary: ' + result.stderr)
    return json.loads(result.stdout)


def rtc_reports(video=True, frames=24, candidate='host'):
    sent = [{'id': 'audio-sent', 'type': 'outbound-rtp', 'kind': 'audio', 'bytesSent': 1000}]
    received = [{'id': 'audio-received', 'type': 'inbound-rtp', 'kind': 'audio',
                 'bytesReceived': 900, 'totalSamplesReceived': 48000, 'totalAudioEnergy': 0.5}]
    if video:
        sent.append({'id': 'video-sent', 'type': 'outbound-rtp', 'kind': 'video', 'bytesSent': 8000})
        received.append({'id': 'video-received', 'type': 'inbound-rtp', 'kind': 'video',
                         'bytesReceived': 7500, 'framesDecoded': frames})
    route = [{'id': 'transport', 'type': 'transport', 'selectedCandidatePairId': 'pair'},
             {'id': 'pair', 'type': 'candidate-pair', 'state': 'succeeded', 'nominated': True,
              'remoteCandidateId': 'remote', 'localCandidateId': 'local'},
             {'id': 'remote', 'type': 'remote-candidate', 'address': '172.19.0.5'},
             {'id': 'local', 'type': 'local-candidate', 'candidateType': candidate}]
    return [sent + route, received + route]


class MediaPageBoundary:
    def __init__(self, reports, measurement=None):
        self.reports = reports
        self.measurement = measurement
        self.screenshots = []

    def route(self, *arguments):
        pass

    def on(self, *arguments):
        pass

    def goto(self, *arguments):
        pass

    def add_script_tag(self, **arguments):
        pass

    def evaluate(self, source, argument):
        if 'window.runJanusMediaProbe' in source:
            return self.measurement
        return rtc_boundary('talk-stats', source, reports=self.reports, argument=argument)['result']

    def wait_for_function(self, source, *, arg, timeout):
        if not rtc_boundary('talk-predicate', source, reports=self.reports, argument=arg)['result']:
            raise TimeoutError('The actual media predicate remained false at the browser boundary')

    def screenshot(self, **arguments):
        self.screenshots.append(arguments)


BUTTON_BOUNDARY = r'''
const vm = require('node:vm')
const front = { tagName: 'DIV', id: '', className: ' modal-mask  dark ', innerText: ' Unsupported browser ' }
const button = { disabled: input.disabled, title: input.title, innerText: ' Start call ',
  parentElement: { outerHTML: input.parent },
  getAttribute: name => name === 'aria-label' ? 'Start call' : null,
  getBoundingClientRect: () => ({ left: 10.4, top: 20, width: 100, height: 40 }),
  contains: element => element === button }
const points = []
const sandbox = { document: { elementFromPoint: (x, y) => points.push([x, y]) && (input.covered ? front : button) } }
const result = vm.runInNewContext('(' + input.source + ')', sandbox)(button)
process.stdout.write(JSON.stringify({ result, points }))
'''


class CallButtonBoundary:
    """The call button of Talk at the browser boundary: its click fails with the error Playwright raises, and its
    state comes from the actual page script of the worker, run against a button and an element in front of it."""

    def __init__(self, error, **state):
        self.error = error
        self.state = state
        self.points = []

    @property
    def first(self):
        return self

    def wait_for(self, **arguments):
        pass

    def click(self):
        raise self.error

    def evaluate(self, source, *, timeout):
        self.timeout = timeout
        result = subprocess.run(['node'], input='const input = ' + json.dumps({'source': source, **self.state}) + '\n'
                                + BUTTON_BOUNDARY, capture_output=True, text=True, timeout=10)
        if result.returncode or result.stderr:
            raise AssertionError('The button script failed at its browser boundary: ' + result.stderr)
        measured = json.loads(result.stdout)
        self.points.extend(measured['points'])
        return measured['result']


class CallPageBoundary:
    def __init__(self, button, screenshot_error=None):
        self.button = button
        self.screenshot_error = screenshot_error
        self.screenshots = []

    def get_by_role(self, role, name):
        return self.button

    def screenshot(self, **arguments):
        self.screenshots.append(arguments)
        if self.screenshot_error:
            raise self.screenshot_error
        Path(arguments['path']).write_bytes(b'\x89PNG synthetic page')

    def locator(self, selector):
        return SimpleNamespace(all_inner_texts=lambda: [])


# the error of Playwright for a visible, disabled call button, as its call log reports every retried attempt
DISABLED_CLICK = ('Locator.click: Timeout 100ms exceeded.\nCall log:\n'
                  '  - waiting for get_by_role("button", name=re.compile(r"^(Start|Join)( this)? call\\b")).first\n'
                  '    - locator resolved to <button disabled title="Waiting">Start call</button>\n'
                  '  - attempting click action\n'
                  '    2 × waiting for element to be visible, enabled and stable\n'
                  '      - element is not enabled\n'
                  '    - retrying click action\n'
                  '    2 × waiting for element to be visible, enabled and stable\n'
                  '      - element is not enabled\n')


class MediaContextBoundary:
    def __init__(self, page):
        self.page = page
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class MediaVideo(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='nextcloud-media-video-')
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        boundary = ModuleType('playwright')
        boundary.__path__ = []
        sync_api = ModuleType('playwright.sync_api')
        sync_api.sync_playwright = lambda: (_ for _ in ()).throw(AssertionError('A browser must not start in this contract'))
        boundary.sync_api = sync_api
        spec = importlib.util.spec_from_file_location('media_worker_video_contract', ROOT / 'tests/e2e/talk-media/worker.py')
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'playwright': boundary, 'playwright.sync_api': sync_api}):
            spec.loader.exec_module(self.module)
        self.janus_source = (ROOT / 'tests/e2e/talk-media/janus_client.js').read_text()

    def worker(self, page):
        context = MediaContextBoundary(page)
        self.context_arguments = []
        browser = SimpleNamespace(version='139.0.7258.5', close=lambda: None,
                                  new_context=lambda **kwargs: self.context_arguments.append(kwargs) or context)
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))
        fixture = {'admin_user': 'isolated-video-admin', 'admin_password': 'isolated-video-password',
                   'nc_url': 'http://127.0.0.1:8824', 'janus_url': 'ws://172.19.0.5:8188',
                   'janus_ips': ['172.19.0.5'], 'timeout_ms': 100, 'output_directory': self.directory}
        worker = self.module.BrowserWorker(fixture, playwright)
        self.addCleanup(worker.close)
        return worker, context

    def audio(self):
        return {'sentBytes': 1000, 'receivedBytes': 900, 'receivedSamples': 48000, 'audioEnergy': 0.5}

    def video(self, frames=24):
        return {**self.audio(), 'sentVideoBytes': 8000, 'receivedVideoBytes': 7500, 'framesDecoded': frames}

    def test_the_browser_context_names_a_regular_chrome_for_talk_and_the_janus_failure_carries_the_console(self):
        worker, _ = self.worker(MediaPageBoundary([], self.audio()))
        worker.context()
        agent = self.context_arguments[-1]['user_agent']
        self.assertIn('Chrome/139.0.7258.5', agent)
        self.assertNotIn('Headless', agent)
        with self.assertRaises(self.module.ProbeError) as raised:
            worker.janus()
        self.assertIn('console of the browser', str(raised.exception))

    def test_actual_janus_worker_refuses_audio_only_measurements(self):
        page = MediaPageBoundary([], self.audio())
        worker, context = self.worker(page)
        with self.assertRaises(self.module.ProbeError):
            worker.janus()
        self.assertTrue(context.closed)
        self.assertEqual(len(page.screenshots), 1)

    def test_actual_janus_worker_refuses_video_bytes_without_decoded_frames(self):
        worker, context = self.worker(MediaPageBoundary([], self.video(frames=0)))
        with self.assertRaises(self.module.ProbeError):
            worker.janus()
        self.assertTrue(context.closed)

    def test_actual_janus_worker_accepts_audio_and_decoded_video(self):
        expected = self.video()
        worker, context = self.worker(MediaPageBoundary([], expected))
        self.assertEqual(worker.janus(), expected)
        self.assertTrue(context.closed)

    def test_actual_janus_javascript_preserves_audio_and_measures_decoded_video(self):
        actual = rtc_boundary('janus-stats', self.janus_source, reports=rtc_reports())['result']
        self.assertEqual(actual, self.video())

    def test_actual_talk_worker_refuses_audio_only_for_direct_and_relay_calls(self):
        for relay in (False, True):
            with self.subTest(relay=relay):
                worker, _ = self.worker(MediaPageBoundary(rtc_reports(video=False, candidate='relay' if relay else 'host')))
                with self.assertRaises(TimeoutError):
                    worker.audible(worker.context().new_page(), relay=relay)

    def test_actual_talk_worker_refuses_zero_frames_despite_video_bytes(self):
        for relay in (False, True):
            with self.subTest(relay=relay):
                worker, _ = self.worker(MediaPageBoundary(rtc_reports(frames=0, candidate='relay' if relay else 'host')))
                with self.assertRaises(TimeoutError):
                    worker.audible(worker.context().new_page(), relay=relay)

    def test_actual_talk_statistics_accept_audio_and_decoded_video_for_direct_and_relay_calls(self):
        for relay in (False, True):
            with self.subTest(relay=relay):
                candidate = 'relay' if relay else 'host'
                worker, _ = self.worker(MediaPageBoundary(rtc_reports(candidate=candidate)))
                actual = worker.audible(worker.context().new_page(), relay=relay)
                for key, value in self.video().items():
                    self.assertEqual(actual[key], value)
                self.assertEqual(set(actual['remoteAddresses']), {'172.19.0.5'})
                self.assertEqual(set(actual['localCandidateTypes']), {candidate})

    def test_actual_talk_video_keeps_janus_address_and_forced_relay_requirements(self):
        reports = rtc_reports()
        for rows in reports:
            next(row for row in rows if row['id'] == 'remote')['address'] = '172.19.0.99'
        worker, _ = self.worker(MediaPageBoundary(reports))
        with self.assertRaises(TimeoutError):
            worker.audible(worker.context().new_page())
        worker, _ = self.worker(MediaPageBoundary(rtc_reports(candidate='host')))
        with self.assertRaises(TimeoutError):
            worker.audible(worker.context().new_page(), relay=True)

    def test_a_call_button_that_takes_no_click_names_its_state_its_cover_and_every_measured_attempt(self):
        button = CallButtonBoundary(TimeoutError(DISABLED_CLICK), disabled=True, title='Waiting for the signaling',
                                    covered=False, parent='<div class="call-button"><button disabled>Start call</button></div>')
        page = CallPageBoundary(button)
        worker, _ = self.worker(page)
        with self.assertRaises(RuntimeError) as raised:
            worker.join(page, 'talk-participant-1')
        message = str(raised.exception)
        self.assertIn('The call button could not be clicked; messages on the page: none; '
                      'Locator.click: Timeout 100ms exceeded.', message)
        self.assertIn('"disabled": true', message)
        self.assertIn('"title": "Waiting for the signaling"', message)
        self.assertIn('"label": "Start call"', message)
        self.assertIn('"coveredBy": null', message)
        self.assertIn('locator resolved to <button disabled title="Waiting">Start call</button>', message)
        # the call log repeats each attempt; the failure names each measured line once
        self.assertEqual(message.count('element is not enabled'), 1)
        self.assertEqual(button.points, [[60.4, 40]])
        self.assertNotIn('parentHtml', message)

    def test_a_call_button_that_takes_no_click_leaves_a_bounded_screenshot_and_the_parent_markup(self):
        parent = '<div class="call-button"><button disabled title="Waiting">Start call</button></div>'
        button = CallButtonBoundary(TimeoutError(DISABLED_CLICK), disabled=True, title='Waiting', covered=False,
                                    parent=parent)
        page = CallPageBoundary(button)
        worker, _ = self.worker(page)
        with self.assertRaises(RuntimeError) as raised:
            worker.join(page, 'talk-participant-1')
        message = str(raised.exception)
        # each capture is bounded, so the evidence cannot hold the failure for the whole journey deadline
        self.assertEqual(button.timeout, self.module.CAPTURE_TIMEOUT_MS)
        self.assertLessEqual(self.module.CAPTURE_TIMEOUT_MS, 5000)
        self.assertEqual(page.screenshots, [{'path': str(self.directory / 'talk-participant-1-call-button.png'),
                                             'full_page': True, 'timeout': self.module.CAPTURE_TIMEOUT_MS}])
        self.assertEqual((self.directory / 'talk-participant-1-call-button.png').read_bytes(), b'\x89PNG synthetic page')
        self.assertEqual((self.directory / 'talk-participant-1-call-button-parent.html').read_text(), parent)
        self.assertIn('the parent element: ' + parent, message)
        self.assertIn('evidence in the output directory: talk-participant-1-call-button-parent.html, '
                      'talk-participant-1-call-button.png', message)

        # a page too slow for its screenshot still fails with the markup and names the missing screenshot
        long_parent = '<div class="call-button">' + 'x' * 5000 + '</div>'
        button = CallButtonBoundary(TimeoutError(DISABLED_CLICK.replace('element is not enabled',
                                                                         '<div class="modal-mask"> intercepts pointer events')),
                                    disabled=False, title='', covered=True, parent=long_parent)
        page = CallPageBoundary(button, screenshot_error=TimeoutError('Page.screenshot: Timeout 3000ms exceeded.\nCall log:'))
        worker, _ = self.worker(page)
        with self.assertRaises(RuntimeError) as raised:
            worker.join(page, 'talk-relay-participant-2')
        message = str(raised.exception)
        self.assertIn('"disabled": false', message)
        self.assertIn('"coveredBy": "div.modal-mask.dark Unsupported browser"', message)
        self.assertIn('<div class="modal-mask"> intercepts pointer events', message)
        self.assertEqual(len(page.screenshots), 1)
        self.assertIn('no screenshot: Page.screenshot: Timeout 3000ms exceeded.', message)
        self.assertEqual((self.directory / 'talk-relay-participant-2-call-button-parent.html').read_text(), long_parent)
        self.assertIn('the parent element: ' + long_parent[:self.module.PARENT_EXCERPT] + ';', message)
        self.assertNotIn(long_parent[:self.module.PARENT_EXCERPT + 1], message)

    def test_actual_janus_poll_reads_a_completed_observation_after_a_pause(self):
        result = rtc_boundary('until', self.janus_source, paused=True, timeout=100, value={'ready': True})
        self.assertNotIn('error', result)
        self.assertEqual(result['result'], {'ready': True})
        self.assertEqual(result['reads'], 1)
        self.assertEqual(result['sleeps'], [])

    def test_actual_janus_poll_observes_pending_state_once_before_expiring_after_a_pause(self):
        result = rtc_boundary('until', self.janus_source, paused=True, timeout=100, value={'ready': False})
        self.assertIn('error', result)
        self.assertEqual(result['reads'], 1)
        self.assertEqual(result['sleeps'], [])

    def test_actual_janus_poll_retains_the_bounded_deadline_and_100ms_retry(self):
        result = rtc_boundary('until', self.janus_source, paused=False, timeout=250, value={'ready': False})
        self.assertIn('error', result)
        self.assertEqual(result['sleeps'], [100, 100, 100])
        self.assertLessEqual(result['clock'], 350)

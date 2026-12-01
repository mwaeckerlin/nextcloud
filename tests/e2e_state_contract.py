"""Verify complete, private E2E checkpoint publication without a Docker engine."""
from pathlib import Path
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import regression
import owned_compose
import e2e_cases
from e2e_cases import ShellJourney

ROOT = Path(__file__).resolve().parent.parent
TEST_ROOT = ROOT
DEFINITION_INPUTS = {
    '*': ('tests/owned_compose.py', 'tests/e2e_cases.py', 'tests/e2e/run-compose-e2e.sh', '.env.sample'),
    'test_nginx_upstream_probe_uses_latest_curl_and_preserves_routes': (
        'tests/image-contract.sh', 'tests/image_docker.py', 'tests/owned_compose.py',
        'tests/cleanup_runtime.py', 'tests/regression_cycle.py'),
    'test_general_curl_runtime_identity_matches_actual_clients': ('tests/regression.py',),
    **{name: ('tests/e2e/run-compose-e2e.sh', 'tests/image_docker.py', 'tests/owned_compose.py',
              'tests/cleanup_runtime.py', 'tests/regression_cycle.py') for name in (
        'test_collabora_launcher_records_creator_and_cleanup_before_start_and_preserves_response',
        'test_local_e2e_caller_cleanup_uses_its_recorded_image_rollup_without_a_queue',
        'test_websocket_launcher_remains_alive_until_its_journal_drives_owned_cleanup',
        'test_websocket_cleanup_preserves_unrecorded_matching_labels_and_missing_container_is_noop')}}
LAUNCH_DOCKER = '''#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import re
import sys
root = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
with (root / 'engine-calls.jsonl').open('a') as output:
    output.write(json.dumps(args) + '\\n')
path = root / 'engine.json'
state = json.loads(path.read_text()) if path.exists() else None
def absent():
    print('Error: No such container: ' + args[-1], file=sys.stderr)
    sys.exit(1)
if args[0] == 'run':
    print('a' * 64 if '-d' in args else 'collabora fixture response')
    sys.exit(0)
if args[0] == 'create':
    labels = {}
    for index, value in enumerate(args[:-1]):
        if value == '--label':
            key, _, content = args[index + 1].partition('=')
            labels[key] = content
    state = {'id': 'a' * 64, 'labels': labels, 'arguments': args,
             'status': 'created', 'removed': False}
    path.write_text(json.dumps(state))
    owner = labels['claude.machine-run']
    directory = Path.home() / '.claude/locks/runs'
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / (re.sub(r'[^A-Za-z0-9._-]', '_', owner) + '.json')
    record.write_text(json.dumps({'who': owner, 'dir': str(root),
                                'projects': [labels['com.docker.compose.project']]}))
    print(state['id'])
    sys.exit(0)
if args[0] == 'ps':
    if state and not state['removed']:
        print(state['id'])
    sys.exit(0)
if args[0] in ('network', 'volume') and args[1] == 'ls':
    sys.exit(0)
if args[0] == 'inspect' or args[:2] == ['container', 'inspect']:
    if not state or state['removed']:
        absent()
    template = args[args.index('--format') + 1]
    if '.Config.Labels' in template:
        value = state['labels']
    elif '.Mounts' in template:
        value = []
    elif '.State.Running' in template:
        value = state['status'] == 'running'
    elif '.State' in template:
        value = {'Status': state['status'], 'Running': state['status'] == 'running'}
    elif '.Id' in template:
        value = state['id']
    else:
        raise RuntimeError('Unexpected launcher inspection: ' + template)
    print(json.dumps(value) if 'json' in template else value)
    sys.exit(0)
if args[0] == 'start':
    records = [(entry, json.loads(entry.read_text())) for entry in (root / '.test-results').glob('image-resources-*.json')]
    matching = [(entry, record) for entry, record in records if state['id'] in record['containers']]
    if len(matching) != 1:
        raise RuntimeError('Startup has no durable creator record')
    resource_path, resource = matching[0]
    if resource['owner'] != state['labels']['claude.machine-run'] or resource['project'] != state['labels']['com.docker.compose.project']:
        raise RuntimeError('Startup creator record differs from actual labels')
    journal = os.environ['NEXTCLOUD_RUNTIME_JOURNAL']
    suffix = hashlib.sha256(journal.encode()).hexdigest()[:12]
    rollup = json.loads((root / '.test-results' / ('image-rollup-' + suffix + '.json')).read_text())
    if not any(row == {'owner': resource['owner'], 'path': str(resource_path)} for row in rollup['records']):
        raise RuntimeError('Startup has no journal-bound cleanup reference')
    (root / 'startup-proof.json').write_text(json.dumps({'creator': resource, 'rollup': rollup, 'arguments': state['arguments']}))
    state['status'] = 'exited' if '--attach' in args else 'running'
    path.write_text(json.dumps(state))
    if '--attach' in args:
        print('502' if any(value.startswith('http://synthetic-nginx:8080')
                           for value in state['arguments']) else 'collabora fixture response')
    sys.exit(0)
if args[0] == 'stop':
    if not state or state['removed']:
        absent()
    state['status'] = 'exited'
    path.write_text(json.dumps(state))
    sys.exit(0)
if args[0] == 'rm':
    if not state or state['removed']:
        absent()
    state['removed'] = True
    path.write_text(json.dumps(state))
    sys.exit(0)
raise RuntimeError('Unexpected launcher engine action: ' + repr(args))
'''
COLD_DOCKER = '''#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys
root = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
if args[:3] == ['network', 'inspect', 'bridge']:
    print('127.0.0.1')
    sys.exit(0)
if args[0] in ('network', 'volume') and args[1] == 'inspect':
    print('Error: No such ' + args[0] + ': ' + args[-1], file=sys.stderr)
    sys.exit(1)
if args[0] == 'compose' and 'config' in args:
    project = args[args.index('--project-name') + 1] if '--project-name' in args else os.environ['COMPOSE_PROJECT_NAME']
    overlay = Path(os.environ.get('NEXTCLOUD_E2E_FIXTURE', str(root))) / 'owner.json'
    labels = ({'claude.machine-run': os.environ['NEXTCLOUD_TEST_OWNER'],
               'nextcloud.e2e-owner': hashlib.sha256(str(root).encode()).hexdigest()[:8]} if overlay.is_file() else {})
    print(json.dumps({'name': project, 'services': {'office-browser': {'image': 'fixture:browser', 'labels': labels},
        'php': {'image': 'fixture:php', 'labels': labels, 'volumes': [{'type': 'volume', 'source': 'data', 'target': '/data'}]}},
        'volumes': {'data': {'name': project + '-resolved-data', 'labels': labels}},
        'networks': {'default': {'name': project + '-resolved-network', 'labels': labels}}}))
    sys.exit(0)
if args[0] == 'compose' and 'create' in args:
    directory = Path(os.environ['NEXTCLOUD_E2E_FIXTURE'])
    creator = json.loads((directory / 'creator.json').read_text())
    manifest = Path(creator['compose_file'])
    model = json.loads(manifest.read_text())
    if creator['owner'] != os.environ['NEXTCLOUD_TEST_OWNER'] or creator['project'] != os.environ['COMPOSE_PROJECT_NAME']:
        raise RuntimeError('The pre-create record identifies another creator')
    if hashlib.sha256(manifest.read_bytes()).hexdigest() != creator['compose_sha256']:
        raise RuntimeError('The pre-create manifest has no matching source identity')
    for collection in ('volumes', 'networks'):
        for definition in model[collection].values():
            if not definition['name'].startswith(creator['project']) or '${' in json.dumps(definition):
                raise RuntimeError('The pre-create resource name is unresolved')
            if definition.get('labels', {}).get('claude.machine-run') != creator['owner']:
                raise RuntimeError('The pre-create resource has no caller label')
    (root / 'creator-observation.json').write_text(json.dumps(creator))
    print('synthetic create failure after creator publication', file=sys.stderr)
    sys.exit(23)
if args[0] == 'ps' or (args[0] in ('volume', 'network') and args[1] == 'ls'):
    sys.exit(0)  # the stack of this run has no resource yet
if args[0] == 'compose' and 'down' in args:
    sys.exit(0)
print('Unexpected cold-setup Docker operation: ' + repr(args), file=sys.stderr)
sys.exit(9)
'''


class E2EState(unittest.TestCase):
    def launcher_environment(self, root):
        (root / 'tests').mkdir()
        (root / 'bin').mkdir()
        (root / '.test-results').mkdir()
        for name in ('image_docker.py', 'owned_compose.py', 'regression_cycle.py', 'cleanup_runtime.py'):
            shutil.copy2(ROOT / 'tests' / name, root / 'tests' / name)
        fake = root / 'bin/docker'
        fake.write_text(LAUNCH_DOCKER)
        fake.chmod(0o755)
        return {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                'HOME': str(root / 'home'), 'TMPDIR': str(root),
                'PACTA_LOCK_HOLDER_MACHINE': 'synthetic-e2e-launcher',
                'NEXTCLOUD_TEST_OWNER': 'synthetic-e2e-launcher',
                'NEXTCLOUD_RUNTIME_JOURNAL': str(root / '.test-results/run.json'),
                'COMPOSE_PROJECT_NAME': 'synthetic-e2e-project',
                'COLLAB_NET': 'synthetic-collabora-network', 'WS_NET': 'synthetic-websocket-network'}

    def launcher(self, folder, kind, local=False):
        root = Path(folder)
        environment = self.launcher_environment(root)
        if local:
            environment.pop('PACTA_LOCK_HOLDER_MACHINE')
            environment['NEXTCLOUD_TEST_OWNER'] = 'local-e2e-' + 'a' * 32
        source = (ROOT / 'tests/e2e/run-compose-e2e.sh').read_text()
        if kind == 'collabora':
            beginning = source.index('collab_curl() {')
            end = source.index('\n}', beginning) + 2
            script = source[beginning:end] + '\ncollab_curl "http://collabora:9980/hosting/discovery?fixture=1"\n'
        else:
            lines = source.splitlines()
            candidates = [index for index, line in enumerate(lines)
                          if '--name "${COMPOSE_PROJECT_NAME}-ws"' in line and ' run ' in line]
            self.assertEqual(len(candidates), 1, 'The actual E2E script must have one WebSocket counterpart launch')
            beginning = candidates[0]
            end = beginning
            while lines[end].endswith('\\'):
                end += 1
            script = '\n'.join(lines[beginning:end + 1]) + '\n'
        observed = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + script], cwd=root, env=environment,
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
        if kind == 'collabora':
            self.assertEqual(observed.stdout.strip(), 'collabora fixture response')
        else:
            self.assertEqual(observed.stdout, '')
        proof = root / 'startup-proof.json'
        self.assertTrue(proof.is_file(), 'The actual launcher started without durable creator and journal-bound cleanup metadata')
        before_start = json.loads(proof.read_text())
        self.assertEqual(before_start['creator']['owner'], environment['NEXTCLOUD_TEST_OWNER'])
        calls = [json.loads(line) for line in (root / 'engine-calls.jsonl').read_text().splitlines()]
        self.assertFalse(any(call[0] == 'run' for call in calls), 'The actual launcher bypassed the owned create/wait/start path')
        self.assertLess(next(index for index, call in enumerate(calls) if call[0] == 'ps'),
                        next(index for index, call in enumerate(calls) if call[0] == 'start'))
        return root, environment, before_start

    def test_collabora_launcher_records_creator_and_cleanup_before_start_and_preserves_response(self):
        with tempfile.TemporaryDirectory(prefix='e2e-collabora-launcher-') as folder:
            root, _, proof = self.launcher(folder, 'collabora')
            arguments = proof['arguments']
            self.assertIn('curlimages/curl:latest', arguments)
            self.assertIn('http://collabora:9980/hosting/discovery?fixture=1', arguments)
            self.assertIn('--max-time', arguments)
            self.assertTrue(json.loads((root / 'engine.json').read_text())['removed'])

    def test_nginx_upstream_probe_uses_latest_curl_and_preserves_routes(self):
        with tempfile.TemporaryDirectory(prefix='e2e-nginx-curl-client-') as folder:
            root = Path(folder)
            environment = self.launcher_environment(root)
            selected = regression.inside_root(ROOT / 'tests/image-contract.sh', ROOT.resolve())
            content = selected.read_bytes()
            source = content.decode()
            beginning = source.index('        codes=""')
            end = source.index('        startlog=', beginning)
            script = ('docker() { python3 tests/image_docker.py "$@"; }\n'
                      'NGINX_CONTAINER=synthetic-nginx\nalone_net=synthetic-upstream-network\n'
                      + source[beginning:end] + '\nprintf "%s" "$codes"\n')
            print('Actual nginx HTTP client: ' + str(selected) + ' sha256='
                  + hashlib.sha256(content).hexdigest())
            observed = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + script],
                                      cwd=root, env=environment, capture_output=True, text=True, timeout=30)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertEqual(observed.stdout.strip(), '502 502 502 502 502')
            calls = [json.loads(line) for line in (root / 'engine-calls.jsonl').read_text().splitlines()]
            self.assertFalse(any(call[0] == 'run' for call in calls))
            creations = [call for call in calls if call[0] == 'create']
            self.assertEqual(len(creations), 5)
            self.assertEqual([call[-1] for call in creations], ['http://synthetic-nginx:8080' + path for path in (
                '/index.php', '/browser/dist/cool.html', '/hosting/discovery',
                '/push/test/version', '/standalone-signaling/api/v1/welcome')])
            for arguments in creations:
                self.assertIn('curlimages/curl:latest', arguments)
                self.assertIn('--max-time', arguments)
            self.assertTrue(json.loads((root / 'engine.json').read_text())['removed'])

    def test_general_curl_runtime_identity_matches_actual_clients(self):
        selected = regression.inside_root(ROOT / 'tests/regression.py', ROOT.resolve())
        content = selected.read_bytes()
        spec = importlib.util.spec_from_file_location('curl_selected_regression', selected)
        product = importlib.util.module_from_spec(spec)
        finders = tuple(sys.meta_path)
        with patch.dict(sys.modules, {spec.name: product}), patch.object(sys, 'meta_path', list(finders)):
            exec(compile(content, str(selected), 'exec'), product.__dict__)
        self.assertEqual(tuple(sys.meta_path), finders,
                         'The isolated producer import changed the live source-capture imports')
        self.assertEqual(product.runtime_identity.__code__.co_filename, str(selected))
        self.assertEqual(product.bind_runtime.__code__.co_filename, str(selected))
        print('Actual curl runtime binding: ' + str(selected) + ' sha256='
              + hashlib.sha256(content).hexdigest())
        inspected = []

        def inspect_image(arguments, **kwargs):
            self.assertEqual(arguments[:5], ['docker', 'image', 'inspect', '--format', '{{.Id}}'])
            image = arguments[-1]
            inspected.append(image)
            return SimpleNamespace(returncode=0, stderr='',
                stdout='sha256:' + hashlib.sha256(image.encode()).hexdigest() + '\n')

        options = SimpleNamespace(images=[])
        fixture_parent = selected.parent.parent / '.test-results'
        fixture_parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='e2e-curl-runtime-binding-', dir=fixture_parent) as folder, \
                patch.object(product, 'ROOT', Path(folder)), \
                patch.object(product.subprocess, 'run', side_effect=inspect_image):
            environment = product.runtime_identity(('image',), options)
            self.assertIn('curlimages/curl:latest', inspected)
            self.assertNotIn('curlimages/curl:8.10.1', inspected)
            self.assertIn('python:latest', inspected)
            self.assertNotIn('python:3-alpine', inspected)
            self.assertIn('mysql:8.4', inspected, 'The named legacy authentication counterpart was omitted')
            cases = [product.Case(identity, lambda: (1, []), definition=identity)
                     for identity in ('image.nginx', 'image.php-fpm', 'e2e.fixture')]
            product.bind_runtime(cases, environment, options)
        nginx, php, e2e = [json.loads(case.definition)['runtime']['images'] for case in cases]
        self.assertEqual(set(nginx), {'mwaeckerlin/nextcloud:nginx', 'curlimages/curl:latest'})
        self.assertEqual(set(php), {'mwaeckerlin/nextcloud:php-fpm', 'mwaeckerlin/nextcloud:nginx', 'mysql:8.4'})
        self.assertIn('curlimages/curl:latest', e2e)
        self.assertNotIn('curlimages/curl:8.10.1', e2e)
        self.assertIn('python:latest', e2e)
        self.assertNotIn('python:3-alpine', e2e)

    def test_local_e2e_caller_cleanup_uses_its_recorded_image_rollup_without_a_queue(self):
        with tempfile.TemporaryDirectory(prefix='e2e-local-launcher-cleanup-') as folder:
            root, environment, _ = self.launcher(folder, 'collabora', local=True)
            self.assertNotIn('PACTA_LOCK_HOLDER_MACHINE', environment)
            cleanup = subprocess.run([sys.executable, str(root / 'tests/cleanup_runtime.py'), '--journal',
                environment['NEXTCLOUD_RUNTIME_JOURNAL']], cwd=root, env=environment,
                capture_output=True, text=True, timeout=10)
            self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
            self.assertEqual(json.loads(cleanup.stdout)['failures'], [])

    def test_websocket_launcher_remains_alive_until_its_journal_drives_owned_cleanup(self):
        with tempfile.TemporaryDirectory(prefix='e2e-websocket-launcher-') as folder:
            root, environment, proof = self.launcher(folder, 'websocket')
            arguments = proof['arguments']
            self.assertIn('python:latest', arguments)
            self.assertEqual(arguments[arguments.index('--user') + 1], '65532:65532')
            self.assertEqual(arguments[arguments.index('--network-alias') + 1], 'e2e-ws')
            self.assertIn('python -m http.server 3001', arguments[-1])
            state = json.loads((root / 'engine.json').read_text())
            self.assertFalse(state['removed'], 'Detached --rm removed the running WebSocket counterpart before its measurement')
            self.assertEqual(state['status'], 'running')
            cleanup = subprocess.run([sys.executable, str(root / 'tests/cleanup_runtime.py'), '--journal',
                environment['NEXTCLOUD_RUNTIME_JOURNAL']], cwd=root, env=environment,
                capture_output=True, text=True, timeout=10)
            self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
            self.assertTrue(json.loads((root / 'engine.json').read_text())['removed'])
            self.assertEqual(json.loads(cleanup.stdout)['failures'], [])

    def test_websocket_cleanup_preserves_unrecorded_matching_labels_and_missing_container_is_noop(self):
        source = (ROOT / 'tests/e2e/run-compose-e2e.sh').read_text()
        removals = [line for line in source.splitlines()
                    if '${COMPOSE_PROJECT_NAME}-ws' in line and ' rm ' in line and not line.startswith('trap ')]
        self.assertEqual(len(removals), 2, 'The WebSocket fixture must retain its cleanup before and after measurement')
        for position, removal in enumerate(removals):
            for present in (True, False):
                with self.subTest(position=position, present=present), tempfile.TemporaryDirectory(prefix='e2e-ws-cleanup-') as folder:
                    root = Path(folder)
                    environment = self.launcher_environment(root)
                    owner = environment['NEXTCLOUD_TEST_OWNER']
                    project = 'nextcloud-image-' + hashlib.sha256((owner + 'image-contract').encode()).hexdigest()[:16]
                    engine = root / 'engine.json'
                    if present:
                        state = {'id': 'b' * 64, 'removed': False, 'status': 'running',
                                 'labels': {'claude.machine-run': owner, 'com.docker.compose.project': project,
                                            'com.docker.compose.project.working_dir': str(root)}}
                        engine.write_text(json.dumps(state))
                    observed = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + removal], cwd=root, env=environment,
                                              capture_output=True, text=True, timeout=10)
                    if present:
                        self.assertFalse(json.loads(engine.read_text())['removed'],
                                         'Matching labels alone authorised deleting an unrecorded container')
                        self.assertNotEqual(observed.returncode, 0, 'The actual consumer concealed an ownership refusal')
                    else:
                        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                        self.assertFalse(engine.exists())

    def test_creator_and_effective_model_are_published_before_first_compose_create(self):
        with tempfile.TemporaryDirectory(prefix='e2e-cold-creator-') as folder:
            root = Path(folder)
            (root / 'tests/e2e').mkdir(parents=True)
            (root / 'bin').mkdir()
            for source in ('tests/e2e/run-compose-e2e.sh', 'tests/owned_compose.py', 'tests/image_docker.py',
                           'tests/regression_cycle.py'):
                shutil.copy2(ROOT / source, root / source)
            shutil.copy2(TEST_ROOT / '.env.sample', root / '.env.sample')
            (root / 'docker-compose.yml').write_text('services: {}\n')
            executable = root / 'bin/docker'
            executable.write_text(COLD_DOCKER)
            executable.chmod(0o755)
            environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                           'HOME': str(root / 'home'), 'TMPDIR': str(root)}
            options = SimpleNamespace(journal=root / '.test-results/run.json', product_root=None, suite=['e2e'])
            selected = (ROOT / 'tests/e2e_cases.py').resolve()
            self.assertTrue(selected.is_relative_to(ROOT.resolve()))
            content = selected.read_bytes()
            spec = importlib.util.spec_from_file_location('cold_setup_selected_product', selected)
            product = importlib.util.module_from_spec(spec)
            exec(compile(content, str(selected), 'exec'), product.__dict__)
            self.assertEqual(product.ShellJourney.run.__code__.co_filename, str(selected))
            self.assertEqual(Path(product.__file__).resolve(), selected)
            print('Actual cold-setup producer: ' + str(selected) + ' sha256=' + hashlib.sha256(content).hexdigest())
            with patch.object(product, 'ROOT', root), patch.dict(os.environ, environment, clear=True):
                journey = product.ShellJourney(options)
                count, errors = journey.run(0)
            self.assertEqual(count, 1)
            self.assertIn('synthetic create failure after creator publication', '\n'.join(errors))
            observation = root / 'creator-observation.json'
            self.assertTrue(observation.is_file(), 'The actual create boundary saw no complete creator record')
            creator = json.loads(observation.read_text())
            self.assertEqual(creator['project'], journey.project)
            self.assertEqual(creator['journal'], str(options.journal))
            self.assertFalse(journey.state.exists())
            self.assertEqual(stat.S_IMODE((journey.directory / 'creator.json').stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(creator['compose_file']).stat().st_mode), 0o600)

    def test_no_section_runs_an_exit_trap_that_would_remove_the_stack(self):
        # every section runs in a process of its own: an EXIT trap in its preamble would tear the stack
        # down at the end of the first section, and the journey removes it through cleanup()
        journey = ShellJourney(SimpleNamespace(journal=ROOT / '.test-results/e2e-trap-check.json',
                                               product_root=None, suite=['e2e']))
        self.assertIsNone(re.search(r'(?m)^trap\s+\S+\s+EXIT', journey.preamble),
                          'The preamble of every section installs an EXIT trap')
        for identity, _, body in journey.sections:
            self.assertNotRegex(body, r'(?m)^trap\s', identity)
        self.assertIn('cleanup', journey.functions)

    def run_final_cleanup(self, work_status=0, rm_status=0, docker_status=0):
        """Run the real cleanup() and finish() of the script with stand-in resource operations."""
        text = (ROOT / 'tests/e2e/run-compose-e2e.sh').read_text()
        functions = ''.join(re.search(r'(?ms)^' + name + r'\(\) \{.*?^\}\n', text).group(0)
                            for name in ('cleanup', 'finish'))
        script = ('python3() { return 0; }\n'
                  'docker() { return ' + str(docker_status) + '; }\n'
                  'rm() { return ' + str(rm_status) + '; }\n'
                  'WS_CONTAINER=fixture-ws\nFIXTURE_ENV=/nonexistent/fixture.env\nCOMPOSE_PROJECT_NAME=fixture\n'
                  + functions + '(exit ' + str(work_status) + ')\nfinish\n')
        return subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)

    def test_a_failed_final_cleanup_turns_a_green_run_red_and_a_red_run_stays_red(self):
        for work, rm, docker, expected in ((0, 0, 0, 0), (0, 1, 0, 1), (0, 0, 1, 1), (3, 0, 0, 3), (3, 1, 0, 3)):
            with self.subTest(work=work, rm=rm, docker=docker):
                observed = self.run_final_cleanup(work, rm, docker)
                self.assertEqual(observed.returncode, expected, observed.stdout + observed.stderr)
                if rm or docker:
                    self.assertIn('E2E ERROR', observed.stderr)

    def test_context_replace_failure_leaves_no_partial_context(self):
        with tempfile.TemporaryDirectory(prefix='e2e-context-failure-') as folder:
            directory = Path(folder) / '.test-results/e2e-fixture-abcdef123456'
            journey = object.__new__(ShellJourney)
            journey.directory = directory
            journey.state, journey.context = directory / 'state.sh', directory / 'context.json'
            journey.sections = [('e2e.fixture', 'Fixture', '')]
            journey.preamble, journey.project = '', 'nextcloud-e2e-abcdef123456'
            journey.variables, journey.functions = [], []
            observed = SimpleNamespace(returncode=0, stdout='172.20.0.1\n', stderr='')
            with patch.object(e2e_cases, 'ROOT', Path(folder)), patch.object(journey, 'prepare_product'), \
                    patch.object(e2e_cases.subprocess, 'run', return_value=observed), \
                    patch.object(e2e_cases, 'free_port', return_value=32000), \
                    patch.object(e2e_cases.os, 'replace', side_effect=OSError('synthetic context replacement failure')):
                with self.assertRaises(OSError):
                    journey.run(0)
            self.assertFalse(journey.context.exists())

    def fixture(self, root):
        directory = root / '.test-results/e2e-fixture-abcdef123456'
        directory.mkdir(parents=True, mode=0o700)
        directory.chmod(0o700)
        previous = directory / 'state.sh'
        previous.write_text('previous complete checkpoint\n')
        previous.chmod(0o600)
        source = directory / '.state-complete123'
        source.write_text('declare -- VALUE="complete"\nexample () { printf complete; }\n')
        source.chmod(0o600)
        return directory, previous, source

    def test_complete_state_replaces_old_state_and_preserves_private_mode(self):
        with tempfile.TemporaryDirectory(prefix='e2e-state-contract-') as folder:
            root = Path(folder)
            _, previous, source = self.fixture(root)
            expected = source.read_bytes()
            with patch.object(owned_compose, 'ROOT', root):
                owned_compose.publish_state(source)
            self.assertEqual(previous.read_bytes(), expected)
            self.assertEqual(stat.S_IMODE(previous.stat().st_mode), 0o600)
            self.assertFalse(source.exists())

    def test_failed_prepublication_fsync_keeps_previous_checkpoint(self):
        with tempfile.TemporaryDirectory(prefix='e2e-state-failure-') as folder:
            root = Path(folder)
            _, previous, source = self.fixture(root)
            expected = previous.read_bytes()
            with patch.object(owned_compose, 'ROOT', root), patch.object(owned_compose.os, 'fsync', side_effect=OSError('synthetic writeback failure')):
                with self.assertRaises(OSError):
                    owned_compose.publish_state(source)
            self.assertEqual(previous.read_bytes(), expected)
            self.assertTrue(source.exists())

    def test_symlink_and_public_source_refused_before_replacement(self):
        with tempfile.TemporaryDirectory(prefix='e2e-state-refusal-') as folder:
            root = Path(folder)
            directory, previous, source = self.fixture(root)
            expected = previous.read_bytes()
            alias = directory / '.state-linked123'
            alias.symlink_to(source)
            with patch.object(owned_compose, 'ROOT', root):
                with self.assertRaises((ValueError, OSError)):
                    owned_compose.publish_state(alias)
                hardlink = directory / '.state-hardlink123'
                hardlink.hardlink_to(source)
                with self.assertRaises((ValueError, OSError)):
                    owned_compose.publish_state(hardlink)
                hardlink.unlink()
                source.chmod(0o644)
                with self.assertRaises((ValueError, OSError)):
                    owned_compose.publish_state(source)
            self.assertEqual(previous.read_bytes(), expected)

    def test_another_uid_and_symbolic_destination_preserve_existing_files(self):
        with tempfile.TemporaryDirectory(prefix='e2e-state-owner-') as folder:
            root = Path(folder)
            directory, previous, source = self.fixture(root)
            expected = previous.read_bytes()
            uid = previous.stat().st_uid
            with patch.object(owned_compose, 'ROOT', root), patch.object(owned_compose.os, 'getuid', return_value=uid + 1):
                with self.assertRaises(ValueError):
                    owned_compose.publish_state(source)
            self.assertEqual(previous.read_bytes(), expected)
            protected = directory / 'preserved-checkpoint'
            previous.rename(protected)
            previous.symlink_to(protected)
            with patch.object(owned_compose, 'ROOT', root):
                with self.assertRaises(ValueError):
                    owned_compose.publish_state(source)
            self.assertEqual(protected.read_bytes(), expected)
            self.assertTrue(source.exists())

    def test_shell_snapshot_publishes_variables_and_functions_together(self):
        with tempfile.TemporaryDirectory(prefix='e2e-state-shell-') as folder:
            root = Path(folder)
            directory, previous, _ = self.fixture(root)
            tests = root / 'tests'
            tests.mkdir()
            (tests / 'owned_compose.py').write_bytes((ROOT / 'tests/owned_compose.py').read_bytes())
            journey = object.__new__(ShellJourney)
            journey.directory, journey.state = directory, previous
            journey.variables, journey.functions = ['VALUE'], ['example', 'later_function']
            script = 'set -euo pipefail\nVALUE="complete synthetic value"\nexample() { printf "function complete"; }\n' + journey.save_state()
            result = subprocess.run(['bash', '-c', script], cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            observed = subprocess.run(['bash', '-c', 'source "$1"\nprintf "%s\\n" "$VALUE"\nexample', 'checkpoint-reader', str(previous)],
                                      cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(observed.returncode, 0, observed.stderr)
            self.assertEqual(observed.stdout, 'complete synthetic value\nfunction complete')

    def test_serialization_failure_does_not_publish_a_partial_shell_snapshot(self):
        with tempfile.TemporaryDirectory(prefix='e2e-state-partial-') as folder:
            root = Path(folder)
            directory, previous, _ = self.fixture(root)
            tests = root / 'tests'
            tests.mkdir()
            (tests / 'owned_compose.py').write_bytes((ROOT / 'tests/owned_compose.py').read_bytes())
            journey = object.__new__(ShellJourney)
            journey.directory, journey.state = directory, previous
            journey.variables, journey.functions = ['VALUE'], ['example']
            expected = previous.read_bytes()
            prefix = ('set -euo pipefail\nVALUE="incomplete"\nexample() { printf complete; }\n'
                      + 'declare() { if [[ "$1" == -f ]]; then builtin declare -f example; return 1; fi; builtin declare "$@"; }\n')
            result = subprocess.run(['bash', '-c', prefix + journey.save_state()],
                                    cwd=root, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(previous.read_bytes(), expected)


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('e2e-state', sys.modules[__name__])

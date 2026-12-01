"""Exercise cleanup absence and refusal paths through a recording Docker boundary."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = ('tests/cleanup_runtime.py',)
OWNER = 'nextcloud-cleanup-fixture'
FAKE = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
root = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
with (root / 'docker-calls.log').open('a') as output:
    output.write(json.dumps(args) + '\\n')
cold_path = root / 'cold-runtime.json'
if cold_path.exists():
    cold = json.loads(cold_path.read_text())
    resources = cold['resources']
    if args[0] == 'ps' or len(args) > 1 and args[1] == 'ls':
        kind = 'container' if args[0] == 'ps' else args[0]
        print('\\n'.join(resources[kind]))
        sys.exit(0)
    if args[0] in ('container', 'network', 'volume') and args[1] == 'inspect':
        kind, identity = args[0], args[-1]
        if os.environ.get('INSPECTION_FAILURE'):
            print('cold fixture inspection unavailable', file=sys.stderr)
            sys.exit(1)
        if identity not in resources[kind]:
            print('Error: No such ' + kind + ': ' + identity, file=sys.stderr)
            sys.exit(1)
        template = args[args.index('--format') + 1]
        labels = {'claude.machine-run': 'foreign-caller' if os.environ.get('FOREIGN_COLD_OWNER') else cold['owner'],
                  'com.docker.compose.project': cold['project'],
                  'com.docker.compose.project.working_dir': str(root)}
        if '.Labels' in template:
            print(json.dumps(labels))
        elif '.Containers' in template:
            print(json.dumps({identity: {} for identity in resources['container']}))
        elif '.Name' in template or '.Id' in template:
            print(json.dumps(identity))
        else:
            print('Unexpected cold fixture inspection', file=sys.stderr)
            sys.exit(9)
        sys.exit(0)
    if args[0] == 'compose' and 'down' in args:
        manifests = [args[index + 1] for index, value in enumerate(args[:-1]) if value in ('-f', '--file')]
        if manifests != [cold['compose_file']] or '--volumes' not in args or '--remove-orphans' not in args:
            print('Cold cleanup omitted its effective manifest or volume cleanup', file=sys.stderr)
            sys.exit(9)
        if cold['project'] not in args:
            print('Cold cleanup omitted its recorded project', file=sys.stderr)
            sys.exit(9)
        for kind in resources:
            resources[kind] = []
        cold_path.write_text(json.dumps(cold))
        sys.exit(0)
    print('Unexpected cold fixture engine action', file=sys.stderr)
    sys.exit(9)
if len(args) > 1 and args[1] == 'inspect':
    message = 'daemon inspection denied' if os.environ.get('INSPECTION_FAILURE') else 'Error: No such ' + args[0] + ': ' + args[-1]
    print(message, file=sys.stderr)
    sys.exit(1)
if args[0] == 'ps' or len(args) > 1 and args[1] == 'ls':
    sys.exit(0)
print('A destructive shared-resource request reached the fake', file=sys.stderr)
sys.exit(9)
'''
COLD_IMAGE_EXTENSION = '''if cold_path.exists():
    cold = json.loads(cold_path.read_text())
    image = cold.get('image_fixture')
    if image:
        project = next((value.removeprefix('label=com.docker.compose.project=') for value in args
                        if value.startswith('label=com.docker.compose.project=')), '')
        if args[0] == 'ps' or len(args) > 1 and args[1] == 'ls':
            kind = 'container' if args[0] == 'ps' else args[0]
            rows = ([image['id']] if image['present'] else []) if project == image['project'] and kind == 'container' else []
            if project == cold['project']:
                rows = cold['resources'][kind]
            print('\\n'.join(rows))
            sys.exit(0)
        if args[0] in ('container', 'network', 'volume') and args[1] == 'inspect':
            kind, identity = args[0], args[-1]
            is_image = kind == 'container' and identity == image['id'] and image['present']
            if not is_image and identity not in cold['resources'][kind]:
                print('Error: No such ' + kind + ': ' + identity, file=sys.stderr)
                sys.exit(1)
            template = args[args.index('--format') + 1]
            if '.Labels' in template:
                value = {'claude.machine-run': cold['owner'],
                         'com.docker.compose.project': image['project'] if is_image else cold['project']}
            elif '.Containers' in template:
                value = {identifier: {} for identifier in cold['resources']['container']}
                if image['present']:
                    value[image['id']] = {}
            elif '.State.Running' in template:
                value = image['running']
            elif '.Mounts' in template:
                value = []
            elif '.Id' in template or '.Name' in template:
                value = identity
            else:
                raise RuntimeError('Unexpected retained-image inspection')
            print(json.dumps(value))
            sys.exit(0)
        if args[0] in ('stop', 'rm') and args[-1] == image['id']:
            image['running'] = False
            if args[0] == 'rm':
                image['present'] = False
            cold_path.write_text(json.dumps(cold))
            sys.exit(0)
        if args[0] == 'compose' and 'down' in args:
            if image['present']:
                raise RuntimeError('The recorded helper still occupies the E2E network')
            manifests = [args[index + 1] for index, value in enumerate(args[:-1]) if value in ('-f', '--file')]
            if manifests != [cold['compose_file']] or '--volumes' not in args:
                raise RuntimeError('The E2E cleanup omitted its recorded effective model')
            cold['resources'] = {kind: [] for kind in cold['resources']}
            cold_path.write_text(json.dumps(cold))
            sys.exit(0)
        raise RuntimeError('Unexpected retained-image cleanup operation: ' + repr(args))
'''


class RuntimeCleanup(unittest.TestCase):
    def test_recorded_image_counterpart_is_removed_before_its_e2e_network_and_volumes(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-image-network-cleanup-') as folder:
            root = self.fixture(folder)
            self.cold_fixture(root)
            record = self.image_record(root)
            image = json.loads(record.read_text())
            image['containers'] = ['a' * 64]
            record.write_text(json.dumps(image))
            cold_path = root / 'cold-runtime.json'
            cold = json.loads(cold_path.read_text())
            cold['image_fixture'] = {'id': 'a' * 64, 'project': image['project'],
                                     'present': True, 'running': True}
            cold_path.write_text(json.dumps(cold))
            (root / 'bin/docker').write_text(FAKE.replace('if cold_path.exists():',
                COLD_IMAGE_EXTENSION + '\nif cold_path.exists():', 1))
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = self.cold_calls(root)
            removal = next(index for index, call in enumerate(calls) if call[0] == 'rm' and call[-1] == 'a' * 64)
            down = next(index for index, call in enumerate(calls) if call[0] == 'compose' and 'down' in call)
            self.assertLess(removal, down)
            after = json.loads(cold_path.read_text())
            self.assertFalse(after['image_fixture']['present'])
            self.assertFalse(any(after['resources'].values()))

    def fixture(self, folder):
        root = Path(folder)
        (root / 'tests').mkdir()
        (root / 'bin').mkdir()
        (root / '.test-results').mkdir()
        for name in ('cleanup_runtime.py', 'regression_cycle.py'):
            shutil.copy2(ROOT / 'tests' / name, root / 'tests' / name)
        fake = root / 'bin/docker'
        fake.write_text(FAKE)
        fake.chmod(0o755)
        return root

    def image_record(self, root, owner=OWNER):
        image = 'mwaeckerlin/nextcloud:nginx'
        suffix = hashlib.sha256((OWNER + image).encode()).hexdigest()[:16]
        path = root / '.test-results' / ('image-resources-' + suffix + '.json')
        path.write_text(json.dumps({'owner': owner, 'project': 'nextcloud-image-' + suffix,
                                    'containers': ['fixture-container'], 'networks': []}))
        path.chmod(0o600)
        return path

    def invoke(self, root, failed=False, **flags):
        environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                       'HOME': str(root / 'home'), 'PACTA_LOCK_HOLDER_MACHINE': OWNER}
        if failed:
            environment['INSPECTION_FAILURE'] = '1'
        environment.update(flags)
        return subprocess.run([sys.executable, str(root / 'tests/cleanup_runtime.py'),
                               '--journal', str(root / '.test-results/run.json')],
                              cwd=root, env=environment, capture_output=True, text=True, timeout=10)

    def cold_fixture(self, root, creator=True):
        journal = root / '.test-results/run.json'
        suffix = hashlib.sha256(str(journal).encode()).hexdigest()[:12]
        directory = root / '.test-results' / ('e2e-fixture-' + suffix)
        directory.mkdir(mode=0o700)
        project = 'nextcloud-e2e-' + suffix
        labels = {'claude.machine-run': OWNER, 'com.docker.compose.project': project}
        manifest = directory / 'effective-compose.json'
        model = {'name': project,
                 'services': {'php': {'image': 'fixture:php', 'labels': labels,
                                     'volumes': [{'type': 'volume', 'source': 'data', 'target': '/data'}]}},
                 'volumes': {'data': {'name': project + '-actual-data', 'labels': labels}},
                 'networks': {'default': {'name': project + '-actual-network', 'labels': labels}}}
        manifest.write_text(json.dumps(model))
        manifest.chmod(0o600)
        context = directory / 'context.json'
        context.write_text(json.dumps({'owner': OWNER, 'project': project}))
        context.chmod(0o600)
        record = directory / 'creator.json'
        if creator:
            record.write_text(json.dumps({'schema': 1, 'uid': os.getuid(), 'journal': str(journal),
                'owner': OWNER, 'project': project, 'compose_file': str(manifest),
                'compose_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest()}))
            record.chmod(0o600)
        resources = {'container': ['owned-cold-container'], 'network': [project + '-actual-network'],
                     'volume': [project + '-actual-data']}
        (root / 'cold-runtime.json').write_text(json.dumps({'owner': OWNER, 'project': project,
            'compose_file': str(manifest), 'resources': resources}))
        return directory, manifest, record

    def cold_calls(self, root):
        path = root / 'docker-calls.log'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_cold_setup_without_shell_state_removes_its_exact_owned_stack_and_named_volume(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-cold-cleanup-') as folder:
            root = self.fixture(folder)
            directory, manifest, _ = self.cold_fixture(root)
            self.assertFalse((directory / 'state.sh').exists())
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(any(call[0] == 'compose' and 'down' in call and str(manifest) in call
                                for call in self.cold_calls(root)), 'No cleanup used the retained effective manifest')
            self.assertFalse(any(json.loads((root / 'cold-runtime.json').read_text())['resources'].values()))
            self.assertTrue(any(row['fixture'] == 'e2e' for row in json.loads(result.stdout)['removed']))

    def test_cold_setup_with_foreign_labels_preserves_all_resources_and_creator_metadata(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-cold-foreign-') as folder:
            root = self.fixture(folder)
            _, _, creator = self.cold_fixture(root)
            before = creator.read_bytes()
            result = self.invoke(root, FOREIGN_COLD_OWNER='1')
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(creator.read_bytes(), before)
            self.assertTrue(all(json.loads((root / 'cold-runtime.json').read_text())['resources'].values()))
            self.assertFalse(any('down' in call or 'rm' in call for call in self.cold_calls(root)))

    def test_cold_setup_inspection_failure_preserves_resources_and_original_diagnostic(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-cold-inspection-') as folder:
            root = self.fixture(folder)
            self.cold_fixture(root)
            result = self.invoke(root, failed=True)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('cold fixture inspection unavailable', result.stdout + result.stderr)
            self.assertTrue(all(json.loads((root / 'cold-runtime.json').read_text())['resources'].values()))
            self.assertFalse(any('down' in call or 'rm' in call for call in self.cold_calls(root)))

    def test_cold_setup_with_changed_manifest_refuses_cleanup_before_docker(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-cold-manifest-') as folder:
            root = self.fixture(folder)
            _, manifest, _ = self.cold_fixture(root)
            manifest.write_text(manifest.read_text() + ' ')
            result = self.invoke(root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.cold_calls(root), [])

    def test_cold_setup_without_creator_record_reports_incomplete_metadata_without_docker(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-cold-metadata-') as folder:
            root = self.fixture(folder)
            self.cold_fixture(root, creator=False)
            result = self.invoke(root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.cold_calls(root), [])

    def test_no_created_fixture_needs_no_docker_action(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-empty-cleanup-') as folder:
            root = self.fixture(folder)
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)['failures'], [])
            self.assertFalse((root / 'docker-calls.log').exists())

    def test_another_owner_is_preserved_before_any_docker_action(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-foreign-cleanup-') as folder:
            root = self.fixture(folder)
            path = self.image_record(root, owner='foreign-caller')
            before = path.read_bytes()
            result = self.invoke(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse((root / 'docker-calls.log').exists())

    def test_only_a_real_no_such_response_establishes_absence(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-absent-cleanup-') as folder:
            root = self.fixture(folder)
            path = self.image_record(root)
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(path.read_text())['containers'], [])

    def test_inspection_failure_preserves_the_resource_and_diagnostic(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-inspection-cleanup-') as folder:
            root = self.fixture(folder)
            path = self.image_record(root)
            result = self.invoke(root, failed=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('daemon inspection denied', result.stdout + result.stderr)
            self.assertEqual(json.loads(path.read_text())['containers'], ['fixture-container'])


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('cleanup', sys.modules[__name__])

"""Exercise retained-stack refresh through its CLI and an isolated fake Docker."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = ('tests/owned_compose.py', 'tests/runtime_refresh_contract.py')
FAKE = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
root = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
with (root / 'docker-calls.jsonl').open('a') as output:
    output.write(json.dumps(args) + '\\n')
state = root / 'recreated.json'
updated = state.exists()
owner = os.environ['NEXTCLOUD_TEST_OWNER']
project = os.environ['COMPOSE_PROJECT_NAME']
labels = {'claude.machine-run': owner, 'com.docker.compose.project': project,
          'com.docker.compose.project.working_dir': str(root)}
if args[0] == 'ps':
    print('php-id nginx-id db-id')
elif args[:2] == ['compose', 'config']:
    configuration = {'services': {
        'php': {'build': {'context': str(root / 'php')}, 'image': 'own:php', 'labels': {'claude.machine-run': owner}, 'networks': {'private': {}},
                'volumes': [{'type': 'volume', 'source': 'data', 'target': '/data'}]},
        'nginx': {'build': {'context': str(root / 'nginx')}, 'image': 'own:nginx', 'labels': {'claude.machine-run': owner}, 'networks': {'private': {}}},
        'db': {'image': 'mariadb:latest', 'networks': {'private': {}}}},
        'networks': {'private': {'name': 'fixture-private'}, 'unused': {'name': 'unused-profile-network'}},
        'volumes': {'data': {'name': 'fixture-data'}, 'unused': {'name': 'unused-profile-volume'}}}
    if os.environ.get('INACTIVE_BUILT'):
        for name, profile in (('browser', 'tools'), ('harp', 'appapi')):
            configuration['services'][name] = {'build': {'context': str(root / name)},
                                                'image': 'own:' + name, 'profiles': [profile]}
    if os.environ.get('MISSING_ACTIVE'):
        configuration['services']['api'] = {'build': {'context': str(root / 'api')}, 'image': 'own:api'}
    print(json.dumps(configuration))
elif args[:2] == ['image', 'inspect']:
    print({'own:php': 'sha256:php-new', 'own:nginx': 'sha256:nginx'}[args[-1]])
elif args[0] == 'inspect':
    service = args[-1].removesuffix('-id')
    if '.Config.Labels' in args[2]:
        labels['com.docker.compose.service'] = service
        if updated and service == 'php' and os.environ.get('DERIVE_WORKING_DIRECTORY'):
            command = json.loads(state.read_text())
            working = command[command.index('--project-directory') + 1] if '--project-directory' in command else str(Path(os.environ['COMPOSE_FILE'].split(os.pathsep)[0]).parent)
            labels['com.docker.compose.project.working_dir'] = working
        if os.environ.get('FOREIGN_OWNER'):
            labels['claude.machine-run'] = 'another-caller'
        print(json.dumps(labels))
    elif '.State' in args[2]:
        health = 'unhealthy' if updated and os.environ.get('UNHEALTHY') and service == 'php' else 'healthy'
        print(json.dumps({'Status': 'running', 'Running': True, 'Health': {'Status': health}}))
    elif '.Image' in args[2]:
        image = 'sha256:' + service
        if service == 'php':
            image = 'sha256:php-new' if os.environ.get('UNCHANGED') or (updated and not os.environ.get('WRONG_IMAGE')) else 'sha256:php-old'
        print(image)
    else:
        sys.exit(9)
elif args[0] in ('network', 'volume') and args[1] == 'inspect':
    if args[-1].startswith('unused-'):
        print('unused profile resource inspected', file=sys.stderr)
        sys.exit(9)
    if os.environ.get('FOREIGN_RESOURCE') == args[0]:
        labels['claude.machine-run'] = 'another-caller'
    print(json.dumps(labels))
elif args[0] == 'compose' and 'up' in args:
    state.write_text(json.dumps(args))
else:
    print('Unexpected engine action', file=sys.stderr)
    sys.exit(9)
'''


class RuntimeRefresh(unittest.TestCase):
    def invoke(self, directory, **flags):
        root = Path(directory)
        (root / 'tests').mkdir()
        (root / 'bin').mkdir()
        (root / '.test-results').mkdir()
        shutil.copy2(ROOT / 'tests/owned_compose.py', root / 'tests/owned_compose.py')
        executable = root / 'bin/docker'
        executable.write_text(FAKE)
        executable.chmod(0o755)
        environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                       'HOME': str(root / 'private-home'), 'COMPOSE_PROJECT_NAME': 'isolated-project',
                       'NEXTCLOUD_TEST_OWNER': 'synthetic-owner',
                       'NEXTCLOUD_E2E_FIXTURE': str(root / '.test-results'),
                       'NEXTCLOUD_REFRESH_TIMEOUT_SECONDS': '0.05', **flags}
        if flags.get('DERIVE_WORKING_DIRECTORY'):
            composition = root / '.test-results/e2e-fixture-abcdef123456/compose.json'
            composition.parent.mkdir()
            composition.write_text('{}')
            environment['COMPOSE_FILE'] = str(composition)
        observed = subprocess.run([sys.executable, str(root / 'tests/owned_compose.py'), 'refresh'],
                                  cwd=root, env=environment, capture_output=True, text=True, timeout=5)
        calls = [json.loads(line) for line in (root / 'docker-calls.jsonl').read_text().splitlines()] if (root / 'docker-calls.jsonl').exists() else []
        return root, observed, calls

    def test_refreshed_containers_keep_the_project_root_when_compose_file_is_in_a_private_fixture(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-directory-') as directory:
            root, observed, calls = self.invoke(directory, DERIVE_WORKING_DIRECTORY='1')
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            updates = [call for call in calls if call[0] == 'compose' and 'up' in call]
            self.assertEqual(len(updates), 1)
            command = updates[0]
            self.assertIn('--project-directory', command)
            self.assertEqual(command[command.index('--project-directory') + 1], str(root))
            proof = json.loads((root / '.test-results/refreshed-images.json').read_text())
            self.assertEqual(proof['events'][-1]['changed'], ['php'])
            self.assertEqual(proof['events'][-1]['images']['php'], 'sha256:php-new')

    def test_only_changed_built_service_is_replaced_without_dependencies_or_build(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-') as directory:
            root, observed, calls = self.invoke(directory)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertEqual([call for call in calls if call[0] == 'compose' and 'up' in call],
                             [['compose', '--project-directory', str(root), 'up', '-d', '--no-deps', '--no-build', 'php']])
            proof = json.loads((root / '.test-results/refreshed-images.json').read_text())
            self.assertEqual(proof['events'][-1]['changed'], ['php'])
            self.assertEqual(proof['events'][-1]['images']['php'], 'sha256:php-new')
            self.assertFalse((root / 'private-home/.claude').exists())

    def test_unchanged_image_ids_do_not_recreate_any_service(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-unchanged-') as directory:
            _, observed, calls = self.invoke(directory, UNCHANGED='1')
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))

    def test_foreign_container_blocks_all_recreation(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-foreign-') as directory:
            _, observed, calls = self.invoke(directory, FOREIGN_OWNER='1')
            self.assertNotEqual(observed.returncode, 0)
            self.assertIn('different caller', observed.stdout + observed.stderr)
            self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))

    def test_foreign_network_or_volume_blocks_all_recreation(self):
        for kind in ('network', 'volume'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix='nextcloud-refresh-resource-') as directory:
                _, observed, calls = self.invoke(directory, FOREIGN_RESOURCE=kind)
                self.assertNotEqual(observed.returncode, 0)
                self.assertIn('different caller', observed.stdout + observed.stderr)
                self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))

    def test_successful_compose_exit_does_not_hide_an_old_container_image(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-wrong-image-') as directory:
            _, observed, _ = self.invoke(directory, WRONG_IMAGE='1')
            self.assertNotEqual(observed.returncode, 0)
            self.assertIn('image', observed.stdout + observed.stderr)

    def test_replaced_service_must_be_healthy_before_refresh_succeeds(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-unhealthy-') as directory:
            _, observed, _ = self.invoke(directory, UNHEALTHY='1')
            self.assertNotEqual(observed.returncode, 0)
            self.assertIn('healthy', observed.stdout + observed.stderr)

    def test_missing_inactive_built_profile_services_do_not_trigger_refresh(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-inactive-') as directory:
            _, observed, calls = self.invoke(directory, INACTIVE_BUILT='1', UNCHANGED='1')
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))
            self.assertFalse(any(call[:2] == ['image', 'inspect'] and call[-1] in ('own:browser', 'own:harp') for call in calls))

    def test_missing_active_built_service_is_refused(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-refresh-missing-active-') as directory:
            _, observed, calls = self.invoke(directory, MISSING_ACTIVE='1', UNCHANGED='1')
            self.assertNotEqual(observed.returncode, 0)
            self.assertIn('no container for built service api', observed.stdout + observed.stderr)
            self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))

    def test_enabled_and_wildcard_profiles_require_their_built_service(self):
        for profiles, missing in (('unused, appapi', 'harp'), ('*', 'browser')):
            with self.subTest(profiles=profiles), tempfile.TemporaryDirectory(prefix='nextcloud-refresh-profile-') as directory:
                _, observed, calls = self.invoke(directory, INACTIVE_BUILT='1', UNCHANGED='1', COMPOSE_PROFILES=profiles)
                self.assertNotEqual(observed.returncode, 0)
                self.assertIn('no container for built service ' + missing, observed.stdout + observed.stderr)
                self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))

    def test_nonfinite_deadlines_are_refused_before_any_recreation(self):
        for value in ('nan', 'inf', '-inf'):
            with self.subTest(deadline=value), tempfile.TemporaryDirectory(prefix='nextcloud-refresh-deadline-') as directory:
                _, observed, calls = self.invoke(directory, UNCHANGED='1', NEXTCLOUD_REFRESH_TIMEOUT_SECONDS=value)
                self.assertNotEqual(observed.returncode, 0)
                self.assertIn('deadline must be', observed.stdout + observed.stderr)
                self.assertFalse(any(call[0] == 'compose' and 'up' in call for call in calls))


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('runtime-refresh', sys.modules[__name__])

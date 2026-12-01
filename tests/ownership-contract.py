"""Verify project-local ownership without requiring an AI queue installation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = ('tests/owned_compose.py', 'tests/image_docker.py')
FAKE = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
root = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
with (root / 'docker-calls.log').open('a') as output:
    output.write(json.dumps(args) + '\\n')
if args[0] == 'ps' and '--format' in args:
    print(os.environ.get('FIXTURE_STACK_CONTAINERS', ''))
elif args[0] in ('volume', 'network') and args[1] == 'ls':
    if os.environ.get('FIXTURE_LISTING_FAILS') == args[0]:
        print('Error: the listing failed', file=sys.stderr)
        sys.exit(1)
    # the project label and the name filter select different resources
    selection = args[args.index('--filter') + 1]
    print(os.environ.get('FIXTURE_' + ('BY_LABEL_' if selection.startswith('label=') else 'BY_NAME_') + args[0].upper() + 'S', ''))
elif args[0] == 'ps':
    print('fixture-container')
elif args[0] == 'compose' and 'config' in args:
    print(json.dumps({'services': {'probe': {'image': 'fixture'}},
                      'networks': {'private': {'name': 'local-test-private'}},
                      'volumes': {'data': {'name': 'local-test-data'}}}))
elif args[0] in ('network', 'volume') and args[1] == 'inspect':
    if os.environ.get('FIXTURE_FOREIGN_NETWORK'):
        print(json.dumps({'claude.machine-run': 'foreign-owner', 'com.docker.compose.project': 'foreign-project'}))
    else:
        print('Error: No such ' + args[0] + ': ' + args[-1], file=sys.stderr)
        sys.exit(1)
elif args[0] == 'inspect' and '.Config.Labels' in args[2]:
    print(json.dumps({'claude.machine-run': 'foreign-owner' if os.environ.get('FIXTURE_REJECT_OWNER') else os.environ['NEXTCLOUD_TEST_OWNER'],
          'com.docker.compose.project': os.environ['COMPOSE_PROJECT_NAME'],
          'com.docker.compose.project.working_dir': str(root),
          'com.docker.compose.service': os.environ.get('FIXTURE_SERVICE', 'probe')}))
elif args[0] == 'inspect' and '.State' in args[2]:
    status = os.environ.get('FIXTURE_STATUS', 'running')
    print(json.dumps({'Status': status, 'Running': status == 'running',
                      'ExitCode': int(os.environ.get('FIXTURE_EXIT_CODE', '0')),
                      'Paused': os.environ.get('FIXTURE_PAUSED') == '1',
                      'Health': {'Status': 'healthy'}}))
else:
    print('Unexpected shared-resource action', file=sys.stderr)
    sys.exit(9)
'''


class LocalOwnership(unittest.TestCase):
    def invoke(self, directory, reject=False, prepare=False, foreign_network=False, ready=False, stack=False, **flags):
        root = Path(directory)
        (root / 'tests').mkdir()
        (root / 'bin').mkdir()
        (root / '.test-results').mkdir()
        shutil.copy2(ROOT / 'tests/owned_compose.py', root / 'tests/owned_compose.py')
        docker = root / 'bin/docker'
        docker.write_text(FAKE)
        docker.chmod(0o755)
        environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath,
                       'HOME': str(root / 'private-home'), 'COMPOSE_PROJECT_NAME': 'local-test-fixture',
                       'NEXTCLOUD_TEST_OWNER': 'immutable-local-fixture'}
        if reject:
            environment['FIXTURE_REJECT_OWNER'] = '1'
        if foreign_network:
            environment['FIXTURE_FOREIGN_NETWORK'] = '1'
        environment.update(flags)
        action = (['prepare', str(root / '.test-results/owner.json')] if prepare
                  else ['verify-stack'] if stack else ['ready' if ready else 'wait'])
        observed = subprocess.run([sys.executable, str(root / 'tests/owned_compose.py'), *action],
                                  cwd=root, env=environment, capture_output=True, text=True, timeout=5)
        return root, observed

    def test_ready_accepts_running_access_fix_and_retains_successful_exited_support(self):
        for status in ('running', 'exited'):
            with self.subTest(status=status), tempfile.TemporaryDirectory(prefix='nextcloud-access-ready-') as directory:
                _, observed = self.invoke(directory, ready=True, FIXTURE_SERVICE='access-fix',
                                          FIXTURE_STATUS=status, FIXTURE_EXIT_CODE='0')
                self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                self.assertIn('ready', observed.stdout)

    def test_ready_refuses_failed_dead_and_paused_access_fix(self):
        for service, status, exit_code, paused in (
                ('access-fix', 'exited', '17', '0'), ('access-fix', 'dead', '0', '0'),
                ('access-fix', 'running', '0', '1'), ('probe', 'exited', '0', '0')):
            with self.subTest(service=service, status=status, exit_code=exit_code, paused=paused), \
                    tempfile.TemporaryDirectory(prefix='nextcloud-access-not-ready-') as directory:
                _, observed = self.invoke(directory, ready=True, FIXTURE_SERVICE=service,
                                          FIXTURE_STATUS=status, FIXTURE_EXIT_CODE=exit_code, FIXTURE_PAUSED=paused)
                self.assertNotEqual(observed.returncode, 0, observed.stdout + observed.stderr)

    def test_local_run_checks_ownership_without_waiting_for_a_global_queue(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-local-ownership-') as directory:
            root, result = self.invoke(directory)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((root / 'private-home/.claude').exists())
            calls = [json.loads(line) for line in (root / 'docker-calls.log').read_text().splitlines()]
            self.assertTrue(calls)
            self.assertTrue(all(call[0] in {'ps', 'inspect'} for call in calls))

    def test_a_foreign_container_is_refused_even_without_an_ai_queue(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-foreign-ownership-') as directory:
            root, result = self.invoke(directory, reject=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('different caller', result.stdout + result.stderr)
            self.assertFalse((root / 'private-home/.claude').exists())

    def test_preparation_attributes_services_networks_and_volumes(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-complete-ownership-') as directory:
            root, result = self.invoke(directory, prepare=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            configuration = json.loads((root / '.test-results/owner.json').read_text())
            for kind, name in [('services', 'probe'), ('networks', 'private'), ('volumes', 'data')]:
                self.assertEqual(configuration[kind][name]['labels']['claude.machine-run'], 'immutable-local-fixture')
                self.assertEqual(configuration[kind][name]['labels']['nextcloud.e2e-owner'],
                                 self.owner_of(root))

    @staticmethod
    def owner_of(path):
        return hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest()[:8]

    def removal(self, **listings):
        """Run verify-stack; `{own}` in a listing is the owner label of the copied checkout, `{foreign}` the
        one of another checkout path, and `{queue}` the attribution value of the queue run."""
        with tempfile.TemporaryDirectory(prefix='nextcloud-stack-removal-') as directory:
            values = {'own': self.owner_of(directory),
                      'foreign': self.owner_of('/another/checkout/of/the/same/repository'),
                      'queue': 'immutable-local-fixture'}
            flags = {name: (value.replace('{own}', values['own']).replace('{foreign}', values['foreign'])
                            .replace('{queue}', values['queue']) if isinstance(value, str) else value)
                     for name, value in listings.items()}
            return self.invoke(directory, stack=True, **flags)[1]

    def refused(self, **listings):
        observed = self.removal(**listings)
        self.assertNotEqual(observed.returncode, 0, observed.stdout + observed.stderr)
        self.assertIn('stays', observed.stdout + observed.stderr)

    def test_a_stack_whose_every_resource_carries_this_checkout_is_removable(self):
        observed = self.removal(
            FIXTURE_STACK_CONTAINERS='c1 {own}\nc2 {own}',
            FIXTURE_BY_LABEL_VOLUMES='local-test-fixture_data {own}\nexplicit-name-volume {own}',
            FIXTURE_BY_NAME_VOLUMES='local-test-fixture_data {own}',
            FIXTURE_BY_LABEL_NETWORKS='local-test-fixture_default {own}',
            FIXTURE_BY_NAME_NETWORKS='local-test-fixture_default {own}')
        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)

    def test_a_name_that_only_contains_the_project_prefix_is_ignored(self):
        observed = self.removal(FIXTURE_BY_NAME_VOLUMES='foreign-local-test-fixture_data',
                                FIXTURE_BY_NAME_NETWORKS='foreign-local-test-fixture_default')
        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)

    def test_an_empty_stack_is_removable(self):
        self.assertEqual(self.removal().returncode, 0)

    def test_a_container_of_another_checkout_without_a_label_or_with_the_queue_value_keeps_the_stack(self):
        for listing in ('c1 {foreign}', 'c1', 'c1 {queue}', 'c1 {own}\nc2 {foreign}', 'c1 {foreign}\nc2 {own}'):
            with self.subTest(listing=listing):
                self.refused(FIXTURE_STACK_CONTAINERS=listing)

    def test_a_resource_found_only_by_the_project_label_of_another_owner_keeps_the_stack(self):
        for kind in ('VOLUMES', 'NETWORKS'):
            for listing in ('explicit-name {foreign}', 'explicit-name', 'explicit-name {queue}',
                            'local-test-fixture_x {own}\nexplicit-name {foreign}'):
                with self.subTest(kind=kind, listing=listing):
                    self.refused(**{'FIXTURE_BY_LABEL_' + kind: listing})

    def test_a_resource_found_only_by_the_name_prefix_of_another_owner_keeps_the_stack(self):
        for kind in ('VOLUMES', 'NETWORKS'):
            for listing in ('local-test-fixture_x {foreign}', 'local-test-fixture_x', 'local-test-fixture_x {queue}',
                            'local-test-fixture_y {own}\nlocal-test-fixture_x {foreign}'):
                with self.subTest(kind=kind, listing=listing):
                    self.refused(**{'FIXTURE_BY_NAME_' + kind: listing})

    def test_a_listing_that_fails_keeps_the_stack(self):
        for kind in ('volume', 'network'):
            with self.subTest(kind=kind):
                observed = self.removal(FIXTURE_LISTING_FAILS=kind)
                self.assertNotEqual(observed.returncode, 0)
                self.assertIn('could not be listed', observed.stdout + observed.stderr)

    def test_preparation_refuses_an_existing_foreign_network(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-foreign-network-') as directory:
            root, result = self.invoke(directory, prepare=True, foreign_network=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / '.test-results/owner.json').exists())


class ImageVolumeProof(unittest.TestCase):
    def test_failed_container_identity_inspection_prevents_removal(self):
        import image_docker
        with tempfile.TemporaryDirectory(prefix='nextcloud-image-identity-') as folder:
            root = Path(folder)
            owner = 'isolated-image-owner'
            project = 'nextcloud-image-' + __import__('hashlib').sha256((owner + 'fixture').encode()).hexdigest()[:16]
            values = {'claude.machine-run': owner, 'com.docker.compose.project': project}
            observed = [subprocess.CompletedProcess([], 0, json.dumps(values), ''),
                        subprocess.CompletedProcess([], 1, '', 'fixture container identity unavailable')]
            with patch.object(image_docker, 'ROOT', root), patch.object(image_docker, 'execute', side_effect=observed) as docker, \
                    patch.dict(os.environ, {'NEXTCLOUD_TEST_OWNER': owner, 'NEXTCLOUD_CONTRACT_IMAGE': 'fixture'}, clear=True):
                with self.assertRaisesRegex(RuntimeError, 'fixture container identity unavailable'):
                    image_docker.main(['rm', 'fixture-container'])
                self.assertFalse(any(call.args[0][0] == 'rm' for call in docker.call_args_list))

    def observe(self, directory, result):
        import image_docker
        root = Path(directory)
        path = root / '.test-results/resources.json'
        state = {'containers': ['owned-container'], 'volumes': [
            {'name': 'anonymous-fixture', 'container': 'owned-container',
             'destination': '/data', 'created_at': 'fixture-created-at'}]}
        with patch.object(image_docker, 'ROOT', root), patch.object(image_docker, 'execute', return_value=result) as docker:
            try:
                image_docker.record_removed(state, path, 'owned-container')
                error = None
            except RuntimeError as failure:
                error = str(failure)
        self.assertEqual(docker.call_args.args[0],
                         ['volume', 'inspect', '--format', '{{.CreatedAt}}', 'anonymous-fixture'])
        return json.loads(path.read_text()), error

    def test_remaining_anonymous_volume_retains_its_creator_evidence(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-volume-remaining-') as folder:
            state, error = self.observe(folder, subprocess.CompletedProcess([], 0, 'fixture-created-at\n', ''))
            self.assertEqual(state['containers'], [])
            self.assertEqual(state['volumes'][0]['name'], 'anonymous-fixture')
            self.assertIn('remains', error)

    def test_confirmed_missing_anonymous_volume_releases_its_record(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-volume-absent-') as folder:
            state, error = self.observe(folder, subprocess.CompletedProcess([], 1, '',
                'Error response from daemon: get anonymous-fixture: no such volume'))
            self.assertEqual(state['volumes'], [])
            self.assertIsNone(error)

    def test_volume_inspection_failure_preserves_the_record_and_diagnostic(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-volume-inspection-') as folder:
            state, error = self.observe(folder, subprocess.CompletedProcess([], 1, '', 'fixture Docker inspection unavailable'))
            self.assertEqual(state['volumes'][0]['created_at'], 'fixture-created-at')
            self.assertIn('fixture Docker inspection unavailable', error)


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('ownership', sys.modules[__name__])

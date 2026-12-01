"""Verify project-local ownership without requiring an AI queue installation."""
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
if args[0] == 'ps':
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
    def invoke(self, directory, reject=False, prepare=False, foreign_network=False, ready=False, **flags):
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
        action = ['prepare', str(root / '.test-results/owner.json')] if prepare else ['ready' if ready else 'wait']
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

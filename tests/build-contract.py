"""Verify build provenance with an isolated, recording Docker executable."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = {
    '*': ('scripts/build-images.py',),
    'test_workflow_prepares_recorded_images_and_runtime_before_full_tests':
        ('.github/workflows/docker.yml', 'package.json'),
    **{name: ('tests/image-contract.sh', 'create-branches.sh') for name in (
        'test_latest_image_requires_its_three_latest_generated_major_lines',
        'test_latest_image_accepts_three_lines_and_retains_older_lines',
        'test_version_branch_still_requires_its_own_major',
        'test_latest_image_refuses_invalid_or_missing_generator_bounds',
        'test_failed_or_malformed_actual_version_probe_cannot_pass')}}
COMPONENTS = ('nginx', 'php-fpm', 'notify-push', 'janus', 'coturn', 'signaling', 'appapi-harp')
FAKE_DOCKER = '''#!/usr/bin/env python3
import hashlib
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent
args = sys.argv[1:]
with (ROOT / 'docker-invocations.log').open('a') as output:
    output.write(json.dumps(args) + '\\n')
if args[:2] == ['image', 'inspect']:
    print('sha256:' + hashlib.sha256(args[-1].encode()).hexdigest())
elif args[0] == 'compose' and 'config' in args:
    components = ('nginx', 'php-fpm', 'notify-push', 'janus', 'coturn', 'signaling', 'appapi-harp')
    print(json.dumps({'services': {name: {'image': 'mwaeckerlin/nextcloud:' + name,
          'build': {'context': str(ROOT / name), 'dockerfile': 'Dockerfile'}} for name in components}}))
elif args[0] == 'compose' and 'build' in args:
    if (ROOT / 'reject-build').exists():
        print('deliberate build failure', file=sys.stderr)
        sys.exit(7)
    if (ROOT / 'warn-build').exists():
        print('warning: deliberate successful-build diagnostic', file=sys.stderr)
else:
    print('Unexpected fake Docker command', file=sys.stderr)
    sys.exit(9)
'''


class BuildProvenance(unittest.TestCase):
    def fixture(self, directory):
        root = Path(directory)
        (root / 'scripts').mkdir()
        shutil.copy2(ROOT / 'scripts/build-images.py', root / 'scripts/build-images.py')
        (root / '.env.sample').write_text('NEXTCLOUD_DB_PASSWORD=synthetic-test-password\n')
        (root / '.env').write_text('MUST_NEVER_BE_READ=synthetic-protected-fixture\n')
        (root / 'docker-compose.yml').write_text('services: {}\n')
        for name in COMPONENTS:
            (root / name).mkdir()
            (root / name / 'Dockerfile').write_text('FROM mwaeckerlin/scratch\n')
            (root / name / 'init.cpp').write_text('int main() { return 0; }\n')
        fake = root / 'docker-fixture'
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)
        return root, fake

    def invoke(self, root, fake, *arguments):
        return subprocess.run([sys.executable, str(root / 'scripts/build-images.py'),
                               '--root', str(root), '--docker', str(fake), *arguments],
                              capture_output=True, text=True, timeout=30)

    def test_builds_all_components_using_only_the_sample_and_records_real_ids(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-build-provenance-') as directory:
            root, fake = self.fixture(directory)
            result = self.invoke(root, fake)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            record = json.loads((root / '.test-results/build.json').read_text())
            self.assertEqual(len(record['images']), 7)
            self.assertTrue(all(identity.startswith('sha256:') for identity in record['images'].values()))
            commands = [json.loads(line) for line in (root / 'docker-invocations.log').read_text().splitlines()]
            builds = [command for command in commands if command[0] == 'compose' and 'build' in command]
            self.assertEqual(len(builds), 1)
            self.assertEqual(builds[0][builds[0].index('--parallel') + 1], '2')
            self.assertIn('--pull', builds[0])
            self.assertEqual(record['command'], [str(fake), *builds[0]])
            self.assertIn('--profile', builds[0])
            self.assertIn('appapi', builds[0])
            self.assertEqual(Path(builds[0][builds[0].index('--env-file') + 1]).name, '.env.sample')
            verified = self.invoke(root, fake, '--check')
            self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_cpp_and_janus_configuration_changes_require_a_new_build(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-build-inputs-') as directory:
            root, fake = self.fixture(directory)
            initial = self.invoke(root, fake)
            self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
            (root / 'janus/init.cpp').write_text('int main() { return 1; }\n')
            stale = self.invoke(root, fake, '--check')
            self.assertNotEqual(stale.returncode, 0)
            rebuilt = self.invoke(root, fake)
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stdout + rebuilt.stderr)
            (root / 'janus/janus.jcfg').write_text('general: { ice_lite = true }\n')
            stale = self.invoke(root, fake, '--check')
            self.assertNotEqual(stale.returncode, 0)

    def test_failed_build_preserves_the_previous_successful_record(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-build-failure-') as directory:
            root, fake = self.fixture(directory)
            initial = self.invoke(root, fake)
            self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
            path = root / '.test-results/build.json'
            before = path.read_bytes()
            (root / 'janus/init.cpp').write_text('int main() { return 2; }\n')
            (root / 'reject-build').touch()
            failed = self.invoke(root, fake)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('deliberate build failure', failed.stdout + failed.stderr)
            self.assertEqual(path.read_bytes(), before)

    def test_successful_exit_with_a_build_warning_preserves_the_previous_record(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-build-warning-') as directory:
            root, fake = self.fixture(directory)
            initial = self.invoke(root, fake)
            self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
            path = root / '.test-results/build.json'
            before = path.read_bytes()
            (root / 'janus/init.cpp').write_text('int main() { return 3; }\n')
            (root / 'warn-build').touch()
            warned = self.invoke(root, fake)
            self.assertNotEqual(warned.returncode, 0)
            self.assertIn('warning: deliberate successful-build diagnostic', warned.stdout + warned.stderr)
            self.assertEqual(path.read_bytes(), before)


class GeneratedMajorLines(unittest.TestCase):
    def invoke(self, major='82', first='80', last='82', source='latest.tar.bz2', exit_code=0):
        selected = ROOT / 'tests/image-contract.sh'
        content = selected.read_text()
        functions = re.search(r'(?ms)^_nextcloud_major\(\) \{\n.*?^\}', content)
        self.assertIsNotNone(functions, 'The actual image contract must expose its version check')
        results = [line for line in content.splitlines() if line.startswith(('_pass() {', '_fail() {'))]
        self.assertEqual(len(results), 2)
        with tempfile.TemporaryDirectory(prefix='nextcloud-major-lines-', dir='/tmp') as folder:
            root = Path(folder)
            (root / 'php-fpm').mkdir()
            (root / 'php-fpm/Dockerfile').write_text('ARG SOURCE_FILE="' + source + '"\n')
            (root / 'create-branches.sh').write_text(
                'START_VERSION="${START_VERSION:-' + first + '}"\n'
                + ('END_VERSION="${END_VERSION:-' + last + '}"\n' if last is not None else ''))
            script = '\n'.join([
                'set -uo pipefail', 'PASS=0', 'FAIL=0', 'declare -a FAILED_NAMES', *results,
                'docker() { printf "%s" "$SYNTHETIC_MAJOR"; return "$SYNTHETIC_EXIT"; }',
                functions[0], '_nextcloud_major mwaeckerlin/nextcloud:php-fpm',
                'printf "Major contract verdict: %s %s\\n" "$PASS" "$FAIL"'])
            environment = {'PATH': os.defpath, 'SYNTHETIC_MAJOR': major, 'SYNTHETIC_EXIT': str(exit_code)}
            observed = subprocess.run(['bash', '-c', script], cwd=root, env=environment,
                                      capture_output=True, text=True, timeout=10)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            verdict = re.search(r'^Major contract verdict: (\d+) (\d+)$', observed.stdout, re.MULTILINE)
            self.assertIsNotNone(verdict, observed.stdout + observed.stderr)
            return int(verdict[1]), int(verdict[2]), observed.stdout

    def test_latest_image_requires_its_three_latest_generated_major_lines(self):
        for first, last in (('80', '81'), ('81', '82'), ('82', '82')):
            with self.subTest(first=first, last=last):
                passed, failed, output = self.invoke(first=first, last=last)
                self.assertGreater(failed, 0, output)
                self.assertIn('generated', output)

    def test_latest_image_accepts_three_lines_and_retains_older_lines(self):
        for first, last in (('80', '82'), ('30', '82'), ('30', '83')):
            with self.subTest(first=first, last=last):
                passed, failed, output = self.invoke(first=first, last=last)
                self.assertGreater(passed, 0, output)
                self.assertEqual(failed, 0, output)

    def test_version_branch_still_requires_its_own_major(self):
        for actual, expected_failure in (('30', False), ('31', True)):
            with self.subTest(actual=actual):
                passed, failed, output = self.invoke(major=actual, first='30', last='82', source='latest-30.tar.bz2')
                self.assertEqual(failed > 0, expected_failure, output)
                self.assertEqual(passed > 0, not expected_failure, output)

    def test_latest_image_refuses_invalid_or_missing_generator_bounds(self):
        for first, last in (('wrong', '82'), ('80', None), ('80', 'wrong')):
            with self.subTest(first=first, last=last):
                passed, failed, output = self.invoke(first=first, last=last)
                self.assertGreater(failed, 0, output)

    def test_failed_or_malformed_actual_version_probe_cannot_pass(self):
        for major, exit_code in (('', 0), ('invalid', 0), ('82', 17)):
            with self.subTest(major=major, exit_code=exit_code):
                passed, failed, output = self.invoke(major=major, exit_code=exit_code)
                self.assertGreater(failed, 0, output)


class WorkflowPreparation(unittest.TestCase):
    def test_workflow_prepares_recorded_images_and_runtime_before_full_tests(self):
        import regression
        workflow = regression.workflow_source(ROOT / '.github/workflows/docker.yml')
        content = workflow.read_text()
        selected = re.search(r'^      test: \|\n((?:        .*\n|\n)+)', content, re.M)
        script = ''.join(line[8:] if line.startswith('        ') else line
                         for line in selected[1].splitlines(keepends=True)) if selected else 'npm test'
        journal = '.test-results/ci.json'
        # every external image the runner inspects, pulled before the run in the order of the workflow
        pulls = ['curlimages/curl:latest', 'python:latest', 'mariadb:latest', 'mysql:8.4', 'collabora/code', 'nats',
                 'axllent/mailpit', 'mwaeckerlin/redis', 'mwaeckerlin/smtp-relay']
        self.assertEqual(sorted(pulls), sorted(regression.RUNTIME_COUNTERPARTS))
        expected = [['npm', 'run', 'build'], *(['docker', 'pull', image] for image in pulls),
                    ['npm', 'run', 'test:runtime:prepare', '--', '--journal', journal],
                    ['npm', 'test', '--', '--journal', journal],
                    ['npm', 'run', 'test:runtime:cleanup', '--', '--journal', journal]]
        # position in `expected`; the cleanup runs after every failure and its own failure counts only alone
        cleanup, prepare, full = len(expected) - 1, len(expected) - 3, len(expected) - 2
        for failed in ((), (0,), (1,), (len(pulls),), (prepare,), (full,), (cleanup,), (full, cleanup), (1, cleanup),
                       (len(pulls), cleanup)):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory(prefix='nextcloud-ci-preparation-') as directory:
                fixture = Path(directory)
                executable = '#!' + sys.executable + '\n' + (
                               'import json, os, pathlib, sys\n'
                               'path = pathlib.Path(os.environ["CI_INVOCATIONS"])\n'
                               'rows = json.loads(path.read_text()) if path.exists() else []\n'
                               'command = [pathlib.Path(sys.argv[0]).name, *sys.argv[1:]]\n'
                               'rows.append(command)\n'
                               'path.write_text(json.dumps(rows))\n'
                               'operations = json.loads(os.environ["CI_OPERATIONS"])\n'
                               'index = operations.index(command)\n'
                               'sys.exit(40 + index if index in json.loads(os.environ["CI_FAILED_STEPS"]) else 0)\n')
                for name in ('npm', 'docker'):
                    command = fixture / name
                    command.write_text(executable)
                    command.chmod(0o755)
                calls = fixture / 'commands.json'
                result = subprocess.run(['bash', '-c', script], cwd=fixture,
                                        env={'PATH': str(fixture) + os.pathsep + os.defpath,
                                             'CI_INVOCATIONS': str(calls), 'CI_FAILED_STEPS': json.dumps(failed),
                                             'CI_OPERATIONS': json.dumps(expected)},
                                        capture_output=True, text=True, timeout=10)
                actual = json.loads(calls.read_text()) if calls.is_file() else []
                first_failure = min((step for step in failed if step != cleanup), default=cleanup if cleanup in failed else None)
                steps = expected if first_failure in (None, cleanup) else expected[:first_failure + 1] + [expected[cleanup]]
                self.assertEqual(actual, steps,
                                 result.stdout + result.stderr)
                self.assertEqual(result.returncode, 0 if first_failure is None else 40 + first_failure,
                                 result.stdout + result.stderr)


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('build', sys.modules[__name__])

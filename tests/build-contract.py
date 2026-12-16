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
    'test_workflow_test_jobs_cover_every_test_once_in_order':
        ('.github/workflows/docker.yml', 'package.json', 'tests/regression.py'),
    'test_test_job_records_the_pulled_images_and_prepares_the_runtime_before_its_range':
        ('tests/ci-test-job.sh', 'tests/regression.py'),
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
    if (ROOT / 'missing-image').exists() and args[-1].endswith(':appapi-harp'):
        print('Error response from daemon: No such image: ' + args[-1], file=sys.stderr)
        sys.exit(1)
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

    def test_pulled_images_are_recorded_without_a_build(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-build-pulled-') as directory:
            root, fake = self.fixture(directory)
            result = self.invoke(root, fake, '--pulled')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            record = json.loads((root / '.test-results/build.json').read_text())
            self.assertEqual(sorted(record['images']), sorted('mwaeckerlin/nextcloud:' + name for name in COMPONENTS))
            self.assertEqual(record['command'], 'pulled')
            commands = [json.loads(line) for line in (root / 'docker-invocations.log').read_text().splitlines()]
            self.assertEqual([command for command in commands if command[0] == 'compose' and 'build' in command], [])
            verified = self.invoke(root, fake, '--check')
            self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_pulled_fails_where_an_image_is_missing_and_keeps_the_previous_record(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-build-pulled-missing-') as directory:
            root, fake = self.fixture(directory)
            initial = self.invoke(root, fake)
            self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
            path = root / '.test-results/build.json'
            before = path.read_bytes()
            (root / 'missing-image').touch()
            missing = self.invoke(root, fake, '--pulled')
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn('No such image: mwaeckerlin/nextcloud:appapi-harp', missing.stdout + missing.stderr)
            self.assertEqual(path.read_bytes(), before)
            both = self.invoke(root, fake, '--pulled', '--check')
            self.assertNotEqual(both.returncode, 0)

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
    def test_workflow_test_jobs_cover_every_test_once_in_order(self):
        import regression
        workflow = regression.workflow_source(ROOT / '.github/workflows/docker.yml')
        content = workflow.read_text()
        self.assertIsNone(re.search(r'^      test: ', content, re.M), 'the job build runs no test beside test-jobs')
        self.assertIsNotNone(re.search(r'^      compose-profiles: appapi$', content, re.M))
        block = re.search(r'^      test-jobs: \|\n((?:        .*\n)+)', content, re.M)
        self.assertIsNotNone(block, 'docker.yml lists its test-jobs as a JSON block')
        commands = json.loads(block[1])
        self.assertEqual(json.loads((ROOT / 'package.json').read_text())['scripts']['test:ci'], 'bash tests/ci-test-job.sh')
        listed = subprocess.run([sys.executable, str(ROOT / 'tests/regression.py'), '--list'], cwd=ROOT,
                                capture_output=True, text=True, timeout=600)
        self.assertEqual(listed.returncode, 0, listed.stderr[-4000:])
        order = [record['id'] for record in json.loads(listed.stdout)]
        ranges = []
        for command in commands:
            match = re.fullmatch(r'npm run test:ci --(?: --from (\S+))?(?: --to (\S+))?', command)
            self.assertIsNotNone(match, command)
            self.assertTrue(match[1] or match[2], 'a test job without a range runs the whole suite: ' + command)
            for identity in filter(None, match.groups()):
                self.assertIn(identity, order, command)
            ranges.append((order.index(match[1]) if match[1] else 0,
                           order.index(match[2]) if match[2] else len(order) - 1))
        # the ranges start at the first test, end at the last, and each starts right after the one before it ends
        self.assertEqual(ranges[0][0], 0)
        self.assertEqual(ranges[-1][1], len(order) - 1)
        for (_, end), (start, last) in zip(ranges, ranges[1:]):
            self.assertEqual(start, end + 1, f'{order[end]} is followed by {order[end + 1]}, not {order[start]}')
            self.assertLessEqual(start, last)

    def test_test_job_records_the_pulled_images_and_prepares_the_runtime_before_its_range(self):
        import regression
        script = (ROOT / 'tests/ci-test-job.sh').read_text()
        journal = '.test-results/ci.json'
        selection = ['--from', 'oidc.contract.start-step', '--to', 'oidc.second-login-reuses-user']
        # every external image the runner inspects, pulled before the run in the order of the script; the image the
        # AppAPI runtime test loads into its x86_64 guest is pulled for amd64 on every runner
        pulls = [[image] for image in ('curlimages/curl:latest', 'python:latest', 'mariadb:latest', 'mysql:8.4',
                                       'collabora/code', 'nats', 'axllent/mailpit', 'mwaeckerlin/redis',
                                       'mwaeckerlin/smtp-relay', 'mwaeckerlin/allow-write-access')]
        pulls.append(['--platform', 'linux/amd64', 'ghcr.io/nextcloud/test-deploy:release'])
        self.assertEqual(sorted(pull[-1] for pull in pulls), sorted(regression.RUNTIME_COUNTERPARTS))
        expected = [['npm', 'run', 'build', '--', '--pulled'], *(['docker', 'pull', *pull] for pull in pulls),
                    ['npm', 'run', 'test:runtime:prepare', '--', '--journal', journal],
                    ['npm', 'test', '--', '--journal', journal, *selection],
                    ['npm', 'run', 'test:runtime:cleanup', '--', '--journal', journal]]
        # position in `expected`; the cleanup runs after every failure and its own failure counts only alone
        cleanup, prepare, full = len(expected) - 1, len(expected) - 3, len(expected) - 2
        # the pulls and the preparation run at the same time: each of them waits until all of them started, so a
        # script that runs them one after the other fails with 98
        parallel = expected[1:prepare + 1]
        for failed in ((), (0,), (1,), (len(pulls),), (prepare,), (full,), (cleanup,), (full, cleanup), (1, cleanup),
                       (len(pulls), cleanup), (prepare, 1)):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory(prefix='nextcloud-ci-preparation-') as directory:
                fixture = Path(directory)
                executable = '#!' + sys.executable + '\n' + (
                               'import fcntl, json, os, pathlib, sys, time\n'
                               # the stacks of the tests choose their profiles; the profile of the workflow stays out
                               'if "COMPOSE_PROFILES" in os.environ: sys.exit(99)\n'
                               'path = pathlib.Path(os.environ["CI_INVOCATIONS"])\n'
                               'def rows():\n'
                               '    with open(str(path) + ".lock", "a") as lock:\n'
                               '        fcntl.flock(lock, fcntl.LOCK_EX)\n'
                               '        return json.loads(path.read_text()) if path.exists() else []\n'
                               'command = [pathlib.Path(sys.argv[0]).name, *sys.argv[1:]]\n'
                               'with open(str(path) + ".lock", "a") as lock:\n'
                               '    fcntl.flock(lock, fcntl.LOCK_EX)\n'
                               '    recorded = json.loads(path.read_text()) if path.exists() else []\n'
                               '    path.write_text(json.dumps(recorded + [command]))\n'
                               'operations = json.loads(os.environ["CI_OPERATIONS"])\n'
                               'parallel = json.loads(os.environ["CI_PARALLEL"])\n'
                               'index = operations.index(command)\n'
                               'deadline = time.monotonic() + 5\n'
                               'while command in parallel and sum(row in parallel for row in rows()) < len(parallel):\n'
                               '    if time.monotonic() > deadline: sys.exit(98)\n'
                               '    time.sleep(0.02)\n'
                               'sys.exit(40 + index if index in json.loads(os.environ["CI_FAILED_STEPS"]) else 0)\n')
                for name in ('npm', 'docker'):
                    command = fixture / name
                    command.write_text(executable)
                    command.chmod(0o755)
                calls = fixture / 'commands.json'
                result = subprocess.run(['bash', '-c', script, 'ci-test-job.sh', *selection], cwd=fixture,
                                        env={'PATH': str(fixture) + os.pathsep + os.defpath, 'COMPOSE_PROFILES': 'appapi',
                                             'CI_INVOCATIONS': str(calls), 'CI_FAILED_STEPS': json.dumps(failed),
                                             'CI_OPERATIONS': json.dumps(expected), 'CI_PARALLEL': json.dumps(parallel)},
                                        capture_output=True, text=True, timeout=20)
                actual = json.loads(calls.read_text()) if calls.is_file() else []
                first_failure = min((step for step in failed if step != cleanup), default=cleanup if cleanup in failed else None)
                if first_failure == 0:
                    steps = [expected[0], expected[cleanup]]
                elif first_failure in (None, cleanup, full):
                    steps = [expected[0], *parallel, expected[full], expected[cleanup]]
                else:
                    steps = [expected[0], *parallel, expected[cleanup]]
                # the parallel steps start in any order; every one of them ends before the range starts
                diagnostic = result.stdout + result.stderr
                if len(steps) == 2:
                    self.assertEqual(actual, steps, diagnostic)
                else:
                    self.assertEqual(actual[:1], steps[:1], diagnostic)
                    self.assertEqual(sorted(actual[1:len(parallel) + 1]), sorted(parallel), diagnostic)
                    self.assertEqual(actual[len(parallel) + 1:], steps[len(parallel) + 1:], diagnostic)
                # the log names every failed parallel step, because their outputs interleave
                for step in failed:
                    if 1 <= step <= prepare:
                        name = 'test:runtime:prepare' if step == prepare else expected[step][-1]
                        self.assertIn('ci-test-job: ' + name + ' failed with exit code ' + str(40 + step),
                                      result.stderr, diagnostic)
                self.assertEqual(result.returncode, 0 if first_failure is None else 40 + first_failure,
                                 result.stdout + result.stderr)


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('build', sys.modules[__name__])

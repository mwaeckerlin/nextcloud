#!/usr/bin/env python3
"""Exercise selection, failure recording and resume through the runner CLI."""
import json
import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = ('tests/regression.py', 'tests/regression_cycle.py', 'tests/image-contract.sh', 'tests/branch-rules.py')


def scratchpad_root():
    """The per-user scratchpad directory the protection tests place their scratch folders in."""
    path = Path('/tmp') / ('claude-' + str(os.getuid()))
    path.mkdir(mode=0o700, exist_ok=True)
    return str(path)
FIXTURE = '''import pathlib
import unittest
ROOT = pathlib.Path(__file__).resolve().parent.parent
class Probe(unittest.TestCase):
    def record(self, name):
        with (ROOT / 'invocations.log').open('a') as handle:
            handle.write(name + '\\n')
    def test_a(self):
        self.record('a')
        self.assertEqual(2 + 2, 4)
    def test_b(self):
        self.record('b')
        self.assertFalse((ROOT / 'reject').exists(), 'deliberate failed fixture')
    def test_c(self):
        self.record('c')
        self.assertEqual(3 + 3, 6)
'''


class RegressionRunner(unittest.TestCase):
    def test_legacy_inventory_reuses_observed_neighbours_and_remeasures_missing_runtime_evidence(self):
        for missing_python in (False, True):
            with self.subTest(missing_python=missing_python), tempfile.TemporaryDirectory(prefix='nextcloud-legacy-runtime-') as folder:
                root = Path(folder)
                (root / 'bin').mkdir()
                shutil.copy2(ROOT / 'tests/regression_cycle.py', root / 'regression_cycle.py')
                shutil.copy2(ROOT / 'tests/regression.py', root / 'adapter-source.py')
                fake = root / 'bin/docker'
                fake.write_text('#!/usr/bin/env python3\nfrom pathlib import Path\n'
                                'print(Path(__file__).resolve().parent.parent.joinpath("image-id").read_text().strip())\n')
                fake.chmod(0o755)
                (root / 'image-id').write_text('sha256:original')
                client = root / 'legacy-client.py'
                client.write_text('''import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from regression_cycle import Case, Cycle, exclusive
root = Path(__file__).resolve().parent
image = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', 'mwaeckerlin/nextcloud:php-fpm'],
                       capture_output=True, text=True, check=True).stdout.strip()
environment = {'python': {'path': sys.executable, 'sha256': hashlib.sha256(Path(sys.executable).resolve().read_bytes()).hexdigest()},
               'platform': sys.platform, 'project_root': str(root),
               'docker': {'sha256': hashlib.sha256((root / 'bin/docker').read_bytes()).hexdigest()},
               'images': {'mwaeckerlin/nextcloud:php-fpm': image}}
if sys.argv[1] == 'legacy-missing':
    del environment['python']
def measured():
    actual = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', 'mwaeckerlin/nextcloud:php-fpm'],
                            capture_output=True, text=True, check=True).stdout.strip()
    with (root / 'invocations.log').open('a') as output:
        output.write('runtime:' + actual + '\\n')
    return 1, [] if actual == image else ['The selected runtime changed during measurement']
def independent():
    with (root / 'invocations.log').open('a') as output:
        output.write('independent\\n')
    return 1, []
cases = [Case('talk-settings.measured', measured, definition='original-runtime-source'),
         Case('branch.independent', independent, definition='original-static-source')]
if sys.argv[1] == 'current':
    source = root / 'adapter-source.py'
    nodes = [node for node in ast.parse(source.read_text()).body
             if (isinstance(node, ast.FunctionDef) and node.name == 'bind_runtime')
             or (isinstance(node, ast.Assign) and any(getattr(target, 'id', '') == 'ADMIN_FILTER_CASE' for target in node.targets))]
    namespace = {'json': json, 'os': os}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), namespace)
    namespace['bind_runtime'](cases, environment, SimpleNamespace(images=None))
with exclusive(root / 'results.lock'):
    cycle = Cycle(root / 'results.json', cases, {'source': 'unchanged'}, environment)
    print(json.dumps(cycle.run(auto_final=False), sort_keys=True))
''')
                environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath, 'HOME': str(root / 'home')}
                def invoke(mode):
                    return subprocess.run([sys.executable, str(client), mode], cwd=root, env=environment,
                                          capture_output=True, text=True, timeout=15)
                initial = invoke('legacy-missing' if missing_python else 'legacy')
                self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
                before = json.loads((root / 'results.json').read_text())
                self.assertTrue(all(not row['definition'].startswith('{') for row in before['inventory']))
                (root / 'image-id').write_text('sha256:replacement')
                repaired = invoke('current')
                self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
                after = json.loads((root / 'results.json').read_text())
                self.assertEqual(after['id'], before['id'])
                self.assertEqual(after['attempts'][:len(before['attempts'])], before['attempts'])
                expected = ['runtime:sha256:original', 'independent', 'runtime:sha256:replacement']
                if missing_python:
                    expected.append('independent')
                self.assertEqual((root / 'invocations.log').read_text().splitlines(), expected)
                self.assertFalse(json.loads(repaired.stdout.splitlines()[-1])['approved'])
                self.assertEqual(after['phase'], 'final')
                self.assertTrue(any(row.get('inventory') == before['inventory']
                                    and row.get('environment') == before['environment']
                                    for row in after.get('inventory_history', [])),
                                'The original inventory and its observed runtime must remain available')

    def test_cooperative_stop_finishes_the_current_case_and_resume_preserves_its_success(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-cooperative-stop-') as folder:
            root = self.fixture(folder)
            (root / 'tests/probe-contract.py').write_text('''from pathlib import Path
import time
import unittest
ROOT = Path(__file__).resolve().parent.parent
class Probe(unittest.TestCase):
    def test_a(self):
        (ROOT / 'entered').write_text('actual first case entered')
        deadline = time.monotonic() + 12
        while not (ROOT / 'release').exists():
            if time.monotonic() >= deadline:
                self.fail('The controlled first case was not released within its private deadline')
            time.sleep(0.02)
        with (ROOT / 'invocations.log').open('a') as output:
            output.write('a\\n')
    def test_b(self):
        with (ROOT / 'invocations.log').open('a') as output:
            output.write('b\\n')
''')
            command = [sys.executable, str(root / 'tests/regression.py'), '--suite', 'probe',
                       '--journal', str(root / 'results.json')]
            process = subprocess.Popen(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 8
                while not (root / 'entered').exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail('The actual runner did not reach its controlled first case')
                    time.sleep(0.02)
                before = json.loads((root / 'results.json').read_text())
                stopped = subprocess.run([sys.executable, str(root / 'tests/regression.py'), '--stop',
                    '--journal', str(root / 'results.json')], cwd=root, capture_output=True, text=True, timeout=3)
                self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                self.assertIsNone(process.poll(), 'The stop request interrupted the active case')
            finally:
                (root / 'release').touch()
                stdout, stderr = process.communicate(timeout=15)
            self.assertNotEqual(process.returncode, 0, stdout + stderr)
            retained = json.loads((root / 'results.json').read_text())
            self.assertEqual(retained['id'], before['id'])
            self.assertIn('probe.Probe.test_a', retained['passed'])
            self.assertNotIn('probe.Probe.test_b', retained['passed'])
            self.assertEqual((root / 'invocations.log').read_text().splitlines(), ['a'])
            first_attempt = retained['attempts'][0]
            resumed = self.invoke(root, '--resume')
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            completed = json.loads((root / 'results.json').read_text())
            self.assertEqual(completed['id'], before['id'])
            self.assertEqual(completed['attempts'][0], first_attempt)
            self.assertEqual((root / 'invocations.log').read_text().splitlines(), ['a', 'b'])
            self.assertEqual(completed['phase'], 'done')
            self.assertFalse((root / 'results.stop.json').exists())

    def test_cooperative_stop_refuses_missing_foreign_and_escaped_journals(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-stop-refusals-') as folder:
            base = Path(folder)
            root = self.fixture(base / 'project')
            missing = root / 'missing.json'
            foreign = root / 'foreign.json'
            foreign.write_text(json.dumps({'schema': 1, 'id': '00000000-0000-4000-8000-000000000001', 'uid': os.getuid() + 1,
                                           'environment': {'project_root': str(root)}}))
            foreign.chmod(0o600)
            outside = base / 'preserved.json'
            outside.write_text('preserved outside the selected project')
            alias = root / 'alias.json'
            alias.symlink_to(outside)
            before = foreign.read_bytes(), outside.read_bytes()
            for journal in (missing, foreign, alias):
                observed = subprocess.run([sys.executable, str(root / 'tests/regression.py'), '--stop',
                    '--journal', str(journal)], cwd=root, capture_output=True, text=True, timeout=3)
                self.assertNotEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                self.assertFalse(journal.with_suffix('.stop.json').exists())
            self.assertFalse(missing.exists())
            self.assertEqual((foreign.read_bytes(), outside.read_bytes()), before)

    def test_runtime_bindings_change_only_cases_using_the_replaced_image(self):
        from regression_cycle import Case
        path = ROOT / 'tests/regression.py'
        selected = [node for node in ast.parse(path.read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == 'bind_runtime']
        self.assertEqual(len(selected), 1, 'The actual adapter has no per-case runtime binding')
        constants = [node for node in ast.parse(path.read_text()).body
                     if isinstance(node, ast.Assign) and any(getattr(target, 'id', '') == 'ADMIN_FILTER_CASE' for target in node.targets)]
        namespace = {'json': json, 'os': os}
        exec(compile(ast.Module(body=constants + selected, type_ignores=[]), str(path), 'exec'), namespace)
        binder = namespace['bind_runtime']
        identities = ['branch.independent', 'talk-settings.registration', 'appapi.process.arguments',
                      'image.php-fpm', 'image.nginx', 'image.signaling', 'e2e.authentication']
        environment = {'python': {'sha256': 'python'}, 'bash': {'sha256': 'bash'},
                       'docker': {'sha256': 'docker'}, 'images': {
                           'mwaeckerlin/nextcloud:php-fpm': 'php-original',
                           'mwaeckerlin/nextcloud:nginx': 'nginx-original',
                           'mwaeckerlin/nextcloud:signaling': 'signaling-original'}}
        def definitions(observed):
            cases = [Case(identity, lambda: (1, []), definition='unchanged-source') for identity in identities]
            binder(cases, observed, SimpleNamespace(images=['mwaeckerlin/nextcloud:php-fpm']))
            return {case.id: case.definition for case in cases}
        before = definitions(environment)
        changed_signaling = json.loads(json.dumps(environment))
        changed_signaling['images']['mwaeckerlin/nextcloud:signaling'] = 'signaling-replacement'
        after = definitions(changed_signaling)
        for identity in identities:
            if identity in ('image.signaling', 'e2e.authentication'):
                self.assertNotEqual(before[identity], after[identity], identity)
            else:
                self.assertEqual(before[identity], after[identity], identity)
        changed_php = json.loads(json.dumps(environment))
        changed_php['images']['mwaeckerlin/nextcloud:php-fpm'] = 'php-replacement'
        after = definitions(changed_php)
        for identity in identities:
            if identity in ('talk-settings.registration', 'appapi.process.arguments',
                            'image.php-fpm', 'e2e.authentication'):
                self.assertNotEqual(before[identity], after[identity], identity)
            else:
                self.assertEqual(before[identity], after[identity], identity)

    def test_image_auth_configuration_uses_the_selected_database_container_name(self):
        source = (ROOT / 'tests/image-contract.sh').read_text()
        beginning = source.index('        auth_config=$(mktemp)')
        end = source.index('        # mktemp creates', beginning)
        generator = source[beginning:end]
        with tempfile.TemporaryDirectory(prefix='nextcloud-image-auth-config-') as folder:
            for hostname in ('fixture-db-one', 'fixture-db-two-1234'):
                script = ('set -euo pipefail\nMYSQL_CONTAINER=' + hostname + '\n' + generator
                          + '\nprintf "%s\\n" "$auth_config"\n')
                observed = subprocess.run(['bash', '-c', script], cwd=folder,
                    env={'PATH': os.defpath, 'TMPDIR': folder}, capture_output=True, text=True, timeout=10)
                self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                generated = Path(observed.stdout.strip()).read_text()
                self.assertIn('"dbhost" => "' + hostname + '"', generated)
                self.assertIn('$CONFIG = [', generated)
                self.assertNotIn('${MYSQL_CONTAINER}', generated)

    def test_runtime_image_change_repairs_the_same_journal_and_requires_a_fresh_full_round(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runtime-resume-') as folder:
            root = Path(folder)
            (root / 'bin').mkdir()
            shutil.copy2(ROOT / 'tests/regression_cycle.py', root / 'regression_cycle.py')
            fake = root / 'bin/docker'
            fake.write_text('#!/usr/bin/env python3\nfrom pathlib import Path\n'
                            'print(Path(__file__).resolve().parent.parent.joinpath("image-id").read_text().strip())\n')
            fake.chmod(0o755)
            (root / 'image-id').write_text('sha256:original')
            client = root / 'runtime-client.py'
            client.write_text('''import json
from pathlib import Path
import subprocess
from regression_cycle import Case, Cycle, exclusive
root = Path(__file__).resolve().parent
image = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', 'fixture:runtime'],
                       capture_output=True, text=True, check=True).stdout.strip()
def measure():
    actual = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', 'fixture:runtime'],
                            capture_output=True, text=True, check=True).stdout.strip()
    with (root / 'invocations.log').open('a') as output:
        output.write('runtime:' + actual + '\\n')
    return 1, [] if actual == image else ['The selected runtime changed during measurement']
def independent():
    with (root / 'invocations.log').open('a') as output:
        output.write('independent\\n')
    return 1, []
cases = [Case('runtime.measured', measure, definition='measured:' + image),
         Case('runtime.independent', independent, definition='independent')]
with exclusive(root / 'results.lock'):
    cycle = Cycle(root / 'results.json', cases, {'actual_client': 'unchanged'},
                  {'images': {'fixture:runtime': image}})
    print(json.dumps(cycle.run(auto_final=False), sort_keys=True))
''')
            environment = {'PATH': str(root / 'bin') + os.pathsep + os.defpath, 'HOME': str(root / 'home')}
            def invoke():
                return subprocess.run([sys.executable, str(client)], cwd=root, env=environment,
                                      capture_output=True, text=True, timeout=15)
            original = invoke()
            self.assertEqual(original.returncode, 0, original.stdout + original.stderr)
            before = json.loads((root / 'results.json').read_text())
            self.assertTrue(json.loads(original.stdout.splitlines()[-1])['approved'])
            original_attempts = before['attempts']
            (root / 'image-id').write_text('sha256:replacement')
            repaired = invoke()
            self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
            after = json.loads((root / 'results.json').read_text())
            self.assertEqual(after['id'], before['id'])
            self.assertEqual(after['environment']['images']['fixture:runtime'], 'sha256:replacement')
            self.assertEqual(after['phase'], 'final')
            self.assertFalse(json.loads(repaired.stdout.splitlines()[-1])['approved'])
            for previous, retained in zip(original_attempts, after['attempts']):
                for key, value in previous.items():
                    self.assertEqual(retained[key], value)
            history = after.get('environment_history', [])
            self.assertTrue(any(row.get('environment') == before['environment'] for row in history),
                            'The original runtime identity must remain attached to its observations')
            self.assertEqual((root / 'invocations.log').read_text().splitlines(),
                             ['runtime:sha256:original', 'independent', 'runtime:sha256:replacement'])
            final = invoke()
            self.assertEqual(final.returncode, 0, final.stdout + final.stderr)
            self.assertTrue(json.loads(final.stdout.splitlines()[-1])['approved'])
            self.assertEqual((root / 'invocations.log').read_text().splitlines(),
                ['runtime:sha256:original', 'independent', 'runtime:sha256:replacement',
                 'runtime:sha256:replacement', 'independent'])

    def test_image_contract_direct_inventory_accepts_options_and_legacy_images(self):
        for arguments, expected in ((['--list'], 8),
                                    (['mwaeckerlin/nextcloud:signaling', '--list'], 2)):
            result = subprocess.run(['bash', str(ROOT / 'tests/image-contract.sh'), *arguments],
                                    cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            inventory = json.loads(result.stdout)
            self.assertEqual(len(inventory), expected)
            self.assertIn('image.signaling', [case['id'] for case in inventory])

    def test_direct_client_refuses_source_changed_before_adapter_import(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runner-direct-') as folder:
            root = self.fixture(folder)
            client = root / 'tests/probe-contract.py'
            client.write_text(FIXTURE + '''
if __name__ == '__main__':
    import sys
    pathlib.Path(__file__).write_text(pathlib.Path(__file__).read_text().replace('2 + 2', '2 + 3'))
    from regression import unittest_main
    unittest_main('probe', sys.modules[__name__])
''')
            observed = subprocess.run([sys.executable, str(client), '--list'], cwd=root,
                                      capture_output=True, text=True, timeout=30)
            self.assertNotEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertIn('running direct test entry differs', observed.stdout + observed.stderr)
            self.assertFalse((root / 'invocations.log').exists())

    def test_product_fixture_mutation_invalidates_approval_after_execution(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runner-product-') as folder:
            root = self.fixture(folder)
            product = root / 'vendor/product'
            product.mkdir(parents=True)
            marker = product / 'marker.py'
            marker.write_text('original = True\n')
            (root / 'tests/probe-contract.py').write_text(FIXTURE.replace(
                "self.record('a')", "self.record('a')\n        pathlib.Path(" + repr(str(marker)) + ").write_text('original = False\\n')"))
            result = self.invoke(root, '--product-root', str(product))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            summary = json.loads(result.stdout.splitlines()[-1])
            self.assertTrue(summary['source_changed'])
            self.assertFalse(summary['approved'])
            self.assertEqual(json.loads((root / 'results.json').read_text())['phase'], 'repair')

    def test_full_e2e_inventory_contains_media_turn_and_actual_test_deploy(self):
        result = subprocess.run([sys.executable, str(ROOT / 'tests/regression.py'),
                                 '--suite', 'e2e', '--list'], cwd=ROOT,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        inventory = {case['id']: case for case in json.loads(result.stdout)}
        self.assertIn('build.current-runtime-images', inventory)
        self.assertEqual(inventory['build.current-runtime-images']['requires'], ['build.current-images'])
        expected = {'talk.media.startup', 'talk.media.janus', 'talk.media.calls', 'talk.media.relay-calls',
                    'talk.turn.udp', 'talk.turn.tcp', 'talk.turn.authentication',
                    'appapi.runtime.actual-test-deploy'}
        self.assertTrue(expected.issubset(inventory),
                        'The complete runtime inventory is missing: ' + ', '.join(sorted(expected - inventory.keys())))
        for identity in expected:
            self.assertTrue(inventory[identity]['requires'], identity + ' needs its real runtime fixture')
        self.assertIn('appapi.runtime.private-engine',
                      inventory['appapi.runtime.actual-test-deploy']['requires'])

    def fixture(self, folder):
        root = Path(folder)
        root.mkdir(parents=True, exist_ok=True)
        (root / 'tests').mkdir()
        for filename in ['regression.py', 'regression_cycle.py', 'checkout_images.py']:
            shutil.copy2(ROOT / 'tests' / filename, root / 'tests' / filename)
        (root / 'tests/probe-contract.py').write_text(FIXTURE)
        return root

    def invoke(self, root, *arguments):
        return subprocess.run([sys.executable, str(root / 'tests/regression.py'), '--suite', 'probe',
                               '--journal', str(root / 'results.json'), *arguments],
                              capture_output=True, text=True, timeout=30)

    def test_lists_full_inventory_with_explicit_dependencies(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runner-inventory-') as folder:
            root = self.fixture(folder)
            result = self.invoke(root, '--list')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            inventory = json.loads(result.stdout)
            self.assertEqual(len(inventory), 3)
            self.assertEqual([case['id'] for case in inventory],
                             ['probe.Probe.test_a', 'probe.Probe.test_b', 'probe.Probe.test_c'])
            self.assertTrue(all(case['requires'] == [] for case in inventory))
            self.assertFalse((root / 'invocations.log').exists())

    def test_failure_preserves_diagnostic_and_successful_neighbours_on_resume(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runner-resume-') as folder:
            root = self.fixture(folder)
            (root / 'reject').touch()
            result = self.invoke(root)
            self.assertNotEqual(result.returncode, 0)
            state = json.loads((root / 'results.json').read_text())
            self.assertEqual((root / 'invocations.log').read_text().splitlines(), ['a', 'b', 'c'])
            failed = [case for case in state['attempts'] if case['outcome'] == 'failed']
            self.assertEqual(len(failed), 1)
            self.assertIn('deliberate failed fixture', '\n'.join(failed[0]['errors']))
            (root / 'reject').unlink()
            repaired = self.invoke(root, '--resume')
            self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
            self.assertEqual((root / 'invocations.log').read_text().splitlines(), ['a', 'b', 'c', 'b'])
            state = json.loads((root / 'results.json').read_text())
            self.assertTrue(any(case['outcome'] == 'failed' for case in state['attempts']))
            self.assertEqual(state['phase'], 'final')
            final = self.invoke(root, '--resume')
            self.assertEqual(final.returncode, 0, final.stdout + final.stderr)
            self.assertEqual((root / 'invocations.log').read_text().splitlines(),
                             ['a', 'b', 'c', 'b', 'a', 'b', 'c'])
            self.assertEqual(json.loads((root / 'results.json').read_text())['phase'], 'done')

    def test_inclusive_range_retains_the_complete_inventory(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runner-range-') as folder:
            root = self.fixture(folder)
            result = self.invoke(root, '--from', '2', '--to', 'probe.Probe.test_c')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((root / 'invocations.log').read_text().splitlines(), ['b', 'c'])
            state = json.loads((root / 'results.json').read_text())
            self.assertEqual(len(state['inventory']), 3)
            self.assertEqual(state['selection'], ['probe.Probe.test_b', 'probe.Probe.test_c'])
            self.assertNotEqual(state['phase'], 'done')

    def test_unknown_or_reversed_ranges_fail_before_execution(self):
        for start, end in [('missing', '3'), ('3', '1')]:
            with self.subTest(start=start, end=end):
                with tempfile.TemporaryDirectory(prefix='nextcloud-runner-invalid-') as folder:
                    root = self.fixture(folder)
                    result = self.invoke(root, '--from', start, '--to', end)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((root / 'invocations.log').exists())


class BranchPathTests(unittest.TestCase):
    def fixture(self, root, scratch):
        (root / 'tests').mkdir(parents=True)
        for name in ('regression.py', 'regression_cycle.py', 'branch-rules.py', 'checkout_images.py'):
            shutil.copy2(ROOT / 'tests' / name, root / 'tests' / name)
        (root / 'tests/probe-contract.py').write_text(FIXTURE)
        content = 'branches: ["new"]\nbranch-tags: ' + json.dumps([
            {'branch': 'new', 'suffix': '', 'version': 'v'}]) + '\n'
        accepted, protected = [], []
        for base in (root, scratch):
            for name in ('workflow.yml', '.env.sample'):
                path = base / name
                path.write_text(content)
                accepted.append(path)
            for name in ('.env', 'danger/workflow.yml', 'private.key'):
                target = base / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                alias = base / (name.replace('/', '-') + '-alias.yml')
                alias.symlink_to(target)
                protected.extend((target, alias))
        return accepted, protected

    def test_workflow_cli_rejects_protected_project_and_scratchpad_paths_before_inventory(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-workflow-project-') as folder, \
                tempfile.TemporaryDirectory(prefix='nextcloud-workflow-scratch-', dir=scratchpad_root()) as temporary:
            root, scratch = Path(folder), Path(temporary)
            accepted, protected = self.fixture(root, scratch)
            for path in accepted + protected:
                with self.subTest(path=path):
                    observed = subprocess.run([sys.executable, str(root / 'tests/regression.py'),
                        '--suite', 'probe', '--list', '--workflow', str(path)], cwd=root,
                        capture_output=True, text=True, timeout=10)
                    if path in accepted:
                        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                        self.assertEqual(len(json.loads(observed.stdout)), 3)
                    else:
                        self.assertNotEqual(observed.returncode, 0, 'Protected workflow reached inventory: ' + str(path))
                        self.assertIn('protected', observed.stdout + observed.stderr)
            self.assertFalse((root / 'invocations.log').exists())

    def test_direct_branch_workflow_reader_rejects_protected_targets_before_reading(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-workflow-reader-') as folder, \
                tempfile.TemporaryDirectory(prefix='nextcloud-workflow-scratch-', dir=scratchpad_root()) as temporary:
            root, scratch = Path(folder), Path(temporary)
            accepted, protected = self.fixture(root, scratch)
            client = root / 'tests/workflow-reader.py'
            client.write_text('''import json
from pathlib import Path
import sys
import regression
module = regression.load(Path(__file__).with_name('branch-rules.py'))
target = Path(sys.argv[1]).resolve()
original_text, original_bytes = Path.read_text, Path.read_bytes
def observed_text(path, *arguments, **keywords):
    if path.resolve() == target:
        Path(__file__).with_name('workflow-read.log').write_text('read_text')
    return original_text(path, *arguments, **keywords)
def observed_bytes(path, *arguments, **keywords):
    if path.resolve() == target:
        Path(__file__).with_name('workflow-read.log').write_text('read_bytes')
    return original_bytes(path, *arguments, **keywords)
Path.read_text, Path.read_bytes = observed_text, observed_bytes
print(json.dumps(module.rules_from(Path(sys.argv[1]))))
''')
            marker = root / 'tests/workflow-read.log'
            for path in accepted + protected:
                with self.subTest(path=path):
                    marker.unlink(missing_ok=True)
                    observed = subprocess.run([sys.executable, str(client), str(path)], cwd=root,
                        capture_output=True, text=True, timeout=10)
                    if path in accepted:
                        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                        self.assertEqual(json.loads(observed.stdout)[1], ['new'])
                        self.assertTrue(marker.exists(), 'The accepted workflow was never parsed')
                    else:
                        self.assertFalse(marker.exists(), 'The branch reader opened protected material: ' + str(path))
                        self.assertNotEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                        self.assertIn('protected', observed.stdout + observed.stderr)


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('runner', sys.modules[__name__])

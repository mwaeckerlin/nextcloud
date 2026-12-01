"""Render isolated E2E configurations through their actual product selection."""
from pathlib import Path
import hashlib
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import regression
import json
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from e2e_cases import ShellJourney

ROOT = Path(__file__).resolve().parent.parent
TEST_ROOT = ROOT
DEFINITION_INPUTS = {
    '*': ('tests/e2e_cases.py', 'docker-compose.yml'),
    'test_admin_findings_accept_only_the_verified_latest_mariadb_warning': (
        'tests/e2e/run-compose-e2e.sh', 'tests/e2e/setup-findings.php',
        'tests/image_docker.py', 'tests/owned_compose.py', 'tests/regression_cycle.py'),
}
SETUP_FILTER_DRIVER = r'''<?php
declare(strict_types=1);
echo 'SETUP_FILTER_RUNTIME=' . json_encode(['binary' => PHP_BINARY, 'version' => PHP_VERSION], JSON_THROW_ON_ERROR) . "\n";
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
foreach ($request['cases'] as $case) {
    $input = '/tmp/setup-filter-input.json';
    file_put_contents($input, json_encode($case['payload'], JSON_THROW_ON_ERROR));
    $arguments = $request['external']
        ? ['filter', $request['allowed'], json_encode($case['context'], JSON_THROW_ON_ERROR)]
        : [$request['allowed']];
    $process = proc_open([PHP_BINARY, __DIR__ . '/filter.php', ...$arguments],
        [0 => ['file', $input, 'r'], 1 => ['pipe', 'w'], 2 => ['pipe', 'w']], $pipes);
    if (!is_resource($process)) {
        throw new RuntimeException('The actual setup filter did not start');
    }
    $output = stream_get_contents($pipes[1]);
    $error = stream_get_contents($pipes[2]);
    fclose($pipes[1]);
    fclose($pipes[2]);
    $code = proc_close($process);
    echo 'SETUP_FILTER_RESULT=' . json_encode(['id' => $case['id'], 'exit' => $code,
        'stdout' => $output, 'stderr' => $error], JSON_THROW_ON_ERROR) . "\n";
}
'''


class E2EConfiguration(unittest.TestCase):
    def test_admin_findings_accept_only_the_verified_latest_mariadb_warning(self):
        selected = regression.inside_root(ROOT / 'tests/e2e/run-compose-e2e.sh', ROOT.resolve())
        captured = selected.read_bytes()
        caller = captured.decode()
        external = 'php /tmp/setup-findings.php filter' in caller
        if external:
            selected = regression.inside_root(ROOT / 'tests/e2e/setup-findings.php', ROOT.resolve())
            captured_filter = selected.read_bytes()
        else:
            beginning = caller.index("FINDINGS=$(docker compose exec -T nextcloud-php-fpm php -r '")
            beginning += len("FINDINGS=$(docker compose exec -T nextcloud-php-fpm php -r '")
            end = caller.index("' \"$ADMIN_TASKS\" <<<\"$SETUP\")", beginning)
            captured_filter = ('<?php\n' + caller[beginning:end]).encode()
        print('Actual admin filter: ' + str(selected) + ' sha256=' + hashlib.sha256(captured_filter).hexdigest())
        database_class = 'OCA\\Settings\\SetupChecks\\SupportedDatabase'
        allowed_class = 'OCA\\AppAPI\\SetupChecks\\DaemonCheck'
        description = ('MariaDB version "13.0.2-MariaDB-ubu2604" detected. MariaDB >=10.11 and <=12.3 is suggested '
                       'for best performance, stability and functionality with this version of Nextcloud.')
        result = {'severity': 'warning', 'name': 'Database version', 'description': description}
        context = {'class': database_class, 'source': '/app/apps/settings/lib/SetupChecks/SupportedDatabase.php',
                   'source_sha256': 'a' * 64, 'provider': 'mysql', 'strict_provider': 'mariadb',
                   'provider_strict_supported': True,
                   'version': '13.0.2-MariaDB-ubu2604', 'minimum': '10.11', 'maximum': '12.3',
                   'image': 'mariadb:latest', 'result': result}
        cases = []

        def add(identity, expected, *, changes=None, row=None, name=database_class):
            observed = dict(context, **(changes or {}))
            cases.append({'id': identity, 'context': observed, 'payload': {'database': {name: row or result}},
                          'expected': expected})

        add('latest-mariadb', '')
        add('latest-legacy-mariadb', '', changes={'provider_strict_supported': False, 'strict_provider': None})
        add('legacy-mysql-provider', description, changes={'provider_strict_supported': False,
            'strict_provider': None, 'version': '13.0.2-MySQL'})
        add('mysql-provider', description, changes={'strict_provider': 'mysql'})
        add('postgres-provider', description, changes={'provider': 'postgres', 'strict_provider': 'postgres'})
        add('below-minimum', description, changes={'version': '10.5.9-MariaDB'})
        add('within-range-warning', description, changes={'version': '12.3.7-MariaDB'})
        add('pinned-image', description, changes={'image': 'mariadb:13'})
        add('unknown-class', description, name='OCA\\Unknown\\SupportedDatabase')
        add('unknown-warning', 'Another database warning', row=dict(result, description='Another database warning'))
        add('database-error', description, row=dict(result, severity='error'))
        add('allowed-class-error', 'Daemon error', name=allowed_class,
            row={'severity': 'error', 'name': 'Daemon', 'description': 'Daemon error'})
        add('missing-maximum', description, changes={'maximum': None})
        add('actual-result-mismatch', description, changes={'result': dict(result, description='Another warning')})
        add('known-admin-warning', '', name=allowed_class,
            row={'severity': 'warning', 'name': 'Daemon', 'description': 'No deployment daemon registered'})
        https_class = 'OCA\\Settings\\SetupChecks\\HttpsUrlGeneration'
        add('allowed-text-error', '', name=https_class,
            row={'severity': 'error', 'name': 'HTTPS access', 'description': 'Accessing site insecurely via HTTP. Set up HTTPS.'})
        add('other-text-error', 'Another text', name=https_class,
            row={'severity': 'error', 'name': 'HTTPS access', 'description': 'Another text'})
        allowed = (allowed_class + '\nOCA\\Settings\\SetupChecks\\SecurityHeaders|Strict-Transport-Security\n'
                   + https_class + '|Accessing site insecurely via HTTP')
        owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE') or 'local-e2e-' + uuid.uuid4().hex
        image = os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm')
        environment = dict(os.environ, NEXTCLOUD_TEST_OWNER=owner, NEXTCLOUD_CONTRACT_IMAGE=image + ':setup-findings')
        helper = [sys.executable, str(TEST_ROOT / 'tests/image_docker.py')]
        created = subprocess.run([*helper, 'create', '--pull=never', '--network', 'none', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--pids-limit', '64', '--entrypoint', '/usr/bin/php',
            image, '/tmp/setup-filter/driver.php'], env=environment, capture_output=True, text=True, timeout=45)
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        identity = created.stdout.strip()
        self.assertRegex(identity, r'^[a-f0-9]{64}$')
        try:
            with tempfile.TemporaryDirectory(prefix='nextcloud-setup-filter-') as folder:
                directory = Path(folder) / 'setup-filter'
                directory.mkdir(mode=0o755)
                (directory / 'driver.php').write_text(SETUP_FILTER_DRIVER)
                (directory / 'filter.php').write_bytes(captured_filter)
                (directory / 'request.json').write_text(json.dumps({'cases': cases, 'allowed': allowed, 'external': external}))
                for path in directory.iterdir():
                    path.chmod(0o644)
                copied = subprocess.run(['docker', 'cp', str(directory), identity + ':/tmp/setup-filter'],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(copied.returncode, 0, copied.stdout + copied.stderr)
                observed = subprocess.run([*helper, 'start', '--attach', identity], env=environment,
                    capture_output=True, text=True)
                self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                runtime = [json.loads(line.partition('=')[2]) for line in observed.stdout.splitlines()
                           if line.startswith('SETUP_FILTER_RUNTIME=')]
                self.assertEqual(len(runtime), 1, observed.stdout + observed.stderr)
                print('Actual setup filter PHP runtime: ' + json.dumps(runtime[0]), flush=True)
                rows = [json.loads(line.partition('=')[2]) for line in observed.stdout.splitlines()
                        if line.startswith('SETUP_FILTER_RESULT=')]
                self.assertEqual([row['id'] for row in rows], [case['id'] for case in cases], observed.stdout)
                for case, row in zip(cases, rows):
                    with self.subTest(case=case['id']):
                        self.assertEqual(row['exit'], 0, row)
                        if case['expected']:
                            self.assertIn(case['expected'], row['stdout'], row)
                        else:
                            self.assertEqual(row['stdout'], '', row)
                        if case['id'].startswith('latest-'):
                            self.assertIn(description, row['stderr'], row)
                            for field in ('strict_provider', 'version', 'minimum', 'maximum'):
                                self.assertIn(field, row['stderr'], row)
        finally:
            cleaned = subprocess.run([*helper, 'rm', '--force', identity], env=environment,
                capture_output=True, text=True, timeout=45)
            self.assertEqual(cleaned.returncode, 0, cleaned.stdout + cleaned.stderr)

    def render(self, journal, product_root=None):
        journey = ShellJourney(SimpleNamespace(journal=journal, product_root=product_root, suite=['e2e']))
        journey.directory.mkdir(parents=True, exist_ok=True)
        journey.directory.chmod(0o700)
        try:
            journey.prepare_product()
            return journey, json.loads(journey.compose_file.read_text())
        finally:
            shutil.rmtree(journey.directory)

    def test_prepared_compose_has_isolated_resource_names_and_the_browser_profile(self):
        result_root = ROOT / '.test-results'
        result_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='e2e-compose-', dir=result_root) as folder:
            journey, configuration = self.render(Path(folder) / 'result.json')
        self.assertIn('office-browser', configuration['services'])
        self.assertEqual(configuration['services']['office-browser']['build']['context'],
                         str(ROOT / 'tests/e2e/office'))
        for collection in ('networks', 'volumes'):
            for name, definition in configuration[collection].items():
                if name == 'appapi':
                    continue
                self.assertTrue(definition['name'].startswith(journey.project + '_'),
                                'The prepared resource must retain its isolated project name: ' + name)

    def test_selected_product_root_supplies_the_effective_compose_and_build_paths(self):
        result_root = ROOT / '.test-results'
        result_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='e2e-product-', dir=result_root) as folder:
            variant = Path(folder) / 'product'
            entries = [ROOT / 'docker-compose.yml', ROOT / '.env.sample', *ROOT.glob('*/docker-compose.yml')]
            for source in entries:
                target = variant / source.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            compose = variant / 'docker-compose.yml'
            compose.write_text(compose.read_text().replace('MYSQL_HOST: nextcloud-db', 'MYSQL_HOST: fixture-database-marker'))
            _, configuration = self.render(Path(folder) / 'result.json', variant)
            php = configuration['services']['nextcloud-php-fpm']
            self.assertEqual(php['environment']['MYSQL_HOST'], 'fixture-database-marker')
            self.assertEqual(php['build']['context'], str(variant / 'php-fpm'))


if __name__ == '__main__':
    regression.unittest_main('e2e-fixture', sys.modules[__name__])

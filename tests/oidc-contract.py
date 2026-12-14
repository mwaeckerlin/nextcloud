"""Run the OpenID Connect step of the real start script in its non-root PHP runtime."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import regression
from appapi_process_contract import ProcessFixture
from regression_cycle import Case

TEST_ROOT = Path(__file__).resolve().parent.parent
ROOT = TEST_ROOT
SOURCE = 'php-fpm/office-bootstrap.php'
HELP = TEST_ROOT / 'tests/fixtures/oidc/provider-help.txt'
# isSecure() of lib/Controller/LoginController.php in user_oidc 8.13.0, lines 130 to 135
CONTROLLER = TEST_ROOT / 'tests/fixtures/oidc/login-controller-is-secure.txt'
SECRET = 'synthetic-client-secret-not-a-credential'
DISCOVERY = 'https://id.example.test/application/o/nextcloud/.well-known/openid-configuration'
COMPLETE = {'OIDC_DISCOVERY_URI': DISCOVERY, 'OIDC_PROVIDER_ID': 'My IdP', 'OIDC_CLIENT_ID': 'cloud'}

PROBE = r'''<?php
declare(strict_types=1);
if (posix_geteuid() === 0) { throw new RuntimeException('The contract requires a non-root user'); }
$source = file_get_contents(__DIR__ . '/office-bootstrap.php');
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
if (hash('sha256', $source) !== $request['source_sha256']) {
    throw new RuntimeException('The selected start script differs from its captured bytes');
}
$boundary = strpos($source, "// Nextcloud's log file on to the container log");
if ($boundary === false) { throw new RuntimeException('The start script has no function boundary'); }
$functions = substr($source, 0, $boundary);
$functions = str_replace("['php', '/app/occ']", '[PHP_BINARY, __DIR__ . "/occ.php"]', $functions, $occ);
$functions = str_replace('fwrite(STDERR, "nextcloud-office-bootstrap: {$message}\n");', '$GLOBALS["logLines"][] = $message;', $functions, $log);
$functions = str_replace("['/app/custom_apps', '/app/apps']", "[__DIR__ . '/apps']", $functions, $apps);
if ($occ !== 1 || $log !== 1 || $apps !== 1) { throw new RuntimeException('The start script has no unique occ, log or app endpoint'); }
file_put_contents(__DIR__ . '/functions.php', $functions);
require __DIR__ . '/functions.php';
$names = ['OIDC_DISCOVERY_URI', 'OIDC_PROVIDER_ID', 'OIDC_CLIENT_ID', 'OIDC_CLIENT_SECRET_FILE',
          'OIDC_UNIQUE_UID', 'OIDC_GROUPS', 'OIDC_ONLY', 'OIDC_ALLOW_INSECURE_HTTP'];
$controller = __DIR__ . '/apps/user_oidc/lib/Controller/LoginController.php';
$results = [];
foreach ($request['scenarios'] as $scenario) {
    foreach ($names as $name) { putenv($name); }
    foreach ($scenario['env'] as $name => $value) { putenv($name . '=' . $value); }
    @unlink(__DIR__ . '/secret');
    if ($scenario['secret'] !== null) { file_put_contents(__DIR__ . '/secret', $scenario['secret']); }
    // the installed user_oidc: its isSecure() of the current release, one of a release before the key, or none
    @unlink($controller);
    if ($scenario['app'] !== null) {
        @mkdir(dirname($controller), 0777, true);
        file_put_contents($controller, file_get_contents(__DIR__ . '/controller-' . $scenario['app'] . '.txt'));
    }
    @unlink(__DIR__ . '/calls.jsonl');
    file_put_contents(__DIR__ . '/occ-config.json', json_encode($scenario['occ']));
    $GLOBALS['logLines'] = [];
    applyOidcConfig();
    $calls = is_file(__DIR__ . '/calls.jsonl') ? array_map(fn($l) => json_decode($l, true), file(__DIR__ . '/calls.jsonl', FILE_IGNORE_NEW_LINES)) : [];
    $results[] = ['name' => $scenario['name'], 'uid' => posix_geteuid(),
        'calls' => array_values(array_filter($calls, fn($c) => $c[0] !== 'status')), 'log' => $GLOBALS['logLines']];
}
echo 'OIDC_RESULT=' . json_encode($results, JSON_THROW_ON_ERROR) . "\n";
'''

OCC = r'''<?php
$config = json_decode(file_get_contents(__DIR__ . '/occ-config.json'), true, 512, JSON_THROW_ON_ERROR);
$args = array_slice($argv, 1);
file_put_contents(__DIR__ . '/calls.jsonl', json_encode($args) . "\n", FILE_APPEND);
$command = $args[0] ?? '';
if ($command === 'status') { echo $config['installed'] ? "installed: true\n" : "installed: false\n"; exit(0); }
if ($command === 'user_oidc:provider' && in_array('--help', $args, true)) {
    echo file_get_contents(__DIR__ . '/help-' . $config['help'] . '.txt');
    exit(0);
}
if ($command === 'app:enable') { exit($config['enable_exit']); }
if ($command === 'user_oidc:provider') {
    foreach ($args as $argument) {
        if (str_starts_with($argument, '--clientsecret=')) { echo 'stored ' . substr($argument, 15) . "\n"; }
        if (str_starts_with($argument, '--clientsecret-file=')) { echo 'stored ' . file_get_contents(substr($argument, 20)) . "\n"; }
    }
    exit($config['provider_exit']);
}
exit(0);
'''


class OidcContract(ProcessFixture):
    def __init__(self, options, source, help_text, controller_text):
        super().__init__(options)
        self.source = source
        self.help_text = help_text
        self.controller_text = controller_text
        self.variant = 'oidc-contract:' + self.image

    def scenarios(self):
        def scenario(name, env, secret=SECRET, help='current', provider_exit=0, enable_exit=0, installed=True, app='current'):
            return {'name': name, 'env': env, 'secret': secret, 'app': app,
                    'occ': {'help': help, 'provider_exit': provider_exit, 'enable_exit': enable_exit, 'installed': installed}}
        file_env = {**COMPLETE, 'OIDC_CLIENT_SECRET_FILE': '/tmp/oidc-process/secret'}
        return [
            scenario('unset', {}),
            scenario('minimal', file_env),
            scenario('all-on', {**file_env, 'OIDC_UNIQUE_UID': '1', 'OIDC_GROUPS': 'true', 'OIDC_ONLY': 'yes'}),
            scenario('all-off', {**file_env, 'OIDC_UNIQUE_UID': '0', 'OIDC_GROUPS': 'off', 'OIDC_ONLY': '0'}),
            scenario('old-release', {**file_env, 'OIDC_GROUPS': '1', 'OIDC_ONLY': '1'}, help='old'),
            scenario('no-group-option', {**file_env, 'OIDC_GROUPS': '1'}, help='nogroups'),
            scenario('no-client-id', {**file_env, 'OIDC_CLIENT_ID': ''}),
            scenario('no-secret-file', file_env, secret=None),
            scenario('empty-secret-file', file_env, secret='  \n'),
            scenario('no-url', {**file_env, 'OIDC_DISCOVERY_URI': 'id.example.test'}),
            scenario('foreign-scheme', {**file_env, 'OIDC_DISCOVERY_URI': 'ftp://id.example.test/x'}),
            scenario('bad-identifier', {**file_env, 'OIDC_PROVIDER_ID': 'bad;id'}),
            scenario('bad-switch', {**file_env, 'OIDC_ONLY': 'maybe'}),
            scenario('provider-fails', {**file_env, 'OIDC_ONLY': '1'}, provider_exit=1),
            scenario('enable-fails', file_env, enable_exit=1),
            scenario('newline-secret', file_env, secret=SECRET + "\n"),
            scenario('hostile-client-id', {**file_env, 'OIDC_CLIENT_ID': '--delete'}),
            scenario('not-installed', file_env, installed=False),
            scenario('http-discovery', {**file_env, 'OIDC_DISCOVERY_URI': 'http://id.example.test/.well-known/openid-configuration'}),
            scenario('insecure-http-on', {**file_env, 'OIDC_ALLOW_INSECURE_HTTP': 'on'}),
            scenario('insecure-http-off', {**file_env, 'OIDC_ALLOW_INSECURE_HTTP': 'false'}),
            scenario('insecure-http-old-release', {**file_env, 'OIDC_ALLOW_INSECURE_HTTP': '1'}, app='old'),
            scenario('insecure-http-no-app', {**file_env, 'OIDC_ALLOW_INSECURE_HTTP': '1'}, app=None),
            scenario('insecure-http-bad-switch', {**file_env, 'OIDC_ALLOW_INSECURE_HTTP': 'sometimes'}),
            scenario('insecure-http-provider-fails', {**file_env, 'OIDC_ALLOW_INSECURE_HTTP': '1'}, provider_exit=1),
        ]

    def run(self):
        from cleanup_runtime import clean_image_record
        owner = self.owner()
        suffix = hashlib.sha256((owner + self.variant).encode()).hexdigest()[:16]
        project = 'nextcloud-image-' + suffix
        record = TEST_ROOT / '.test-results' / ('image-resources-' + suffix + '.json')
        identity = None
        try:
            identity = self.helper(owner, 'create', '--pull=never', '--init', '--network', 'none',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--memory', '256m',
                '--pids-limit', '64', '--entrypoint', '/usr/bin/php', self.image, '/tmp/oidc-process/probe.php')
            self.verify(identity, owner, project)
            with tempfile.TemporaryDirectory(prefix='oidc-process-', dir=TEST_ROOT / '.test-results') as folder:
                directory = Path(folder) / 'oidc-process'
                directory.mkdir(mode=0o777)
                directory.chmod(0o777)
                files = {'probe.php': PROBE.encode(), 'occ.php': OCC.encode(), 'office-bootstrap.php': self.source,
                         'help-current.txt': self.help_text.encode(),
                         'help-old.txt': ''.join(line for line in self.help_text.splitlines(keepends=True)
                                                 if '--group-provisioning' not in line and '--clientsecret-file' not in line).encode(),
                         'help-nogroups.txt': ''.join(line for line in self.help_text.splitlines(keepends=True)
                                                      if '--group-provisioning' not in line).encode(),
                         'controller-current.txt': self.controller_text.encode(),
                         'controller-old.txt': ''.join(line for line in self.controller_text.splitlines(keepends=True)
                                                       if 'allow_insecure_http' not in line).encode(),
                         'request.json': json.dumps({'source_sha256': hashlib.sha256(self.source).hexdigest(),
                                                    'scenarios': self.scenarios()}).encode()}
                for name, content in files.items():
                    path = directory / name
                    path.write_bytes(content)
                    path.chmod(0o644)
                self.helper(owner, 'cp', str(directory), identity + ':/tmp/oidc-process')
            self.helper(owner, 'start', '--attach', identity)
            state = self.verify(identity, owner, project)
            observed = subprocess.run([sys.executable, str(TEST_ROOT / 'tests/image_docker.py'), 'logs', identity],
                                      cwd=TEST_ROOT, env=self.environment(owner), capture_output=True, text=True, timeout=30)
            output = observed.stdout + observed.stderr
            lines = [line.partition('=')[2] for line in output.splitlines() if line.startswith('OIDC_RESULT=')]
            if observed.returncode or state.get('ExitCode') != 0 or len(lines) != 1:
                raise AssertionError('The OpenID Connect probe failed before completion: ' + output)
            rows = {row['name']: row for row in json.loads(lines[0])}
            return 25, self.judge(rows)
        finally:
            if identity and record.is_file():
                clean_image_record(record, owner)

    @staticmethod
    def judge(rows):
        problems = []

        def expect(condition, message):
            if not condition:
                problems.append(message)

        def provider(row):
            return next((call for call in row['calls'] if call[0] == 'user_oidc:provider' and '--help' not in call), None)

        def switch(row):
            return [call for call in row['calls'] if call[0] == 'config:app:set' and 'allow_multiple_user_backends' in call]

        expect(SECRET not in json.dumps([row['log'] for row in rows.values()]), 'a client secret reached the start log')
        expect(rows['unset']['calls'] == [] and rows['unset']['log'] == [], 'without OIDC_DISCOVERY_URI the start must do nothing')
        minimal = rows['minimal']
        call = provider(minimal)
        expect(call == ['user_oidc:provider', 'My IdP', '--clientid=cloud',
                        '--clientsecret-file=/tmp/oidc-process/secret', '--discoveryuri=' + DISCOVERY,
                        '--no-interaction', '--no-ansi', '--no-warnings'],
               'unset switches must leave unique uid, groups and the only login alone: ' + json.dumps(call))
        expect(minimal['calls'][0] == ['app:install', 'user_oidc', '--no-interaction', '--no-ansi', '--no-warnings'],
               'the app is installed first: ' + json.dumps(minimal['calls'][:1]))
        expect(not switch(minimal), 'an unset OIDC_ONLY changed allow_multiple_user_backends')
        on = rows['all-on']
        expect('--unique-uid=1' in provider(on) and '--group-provisioning=1' in provider(on), 'on switches are not passed: ' + json.dumps(provider(on)))
        expect(len(switch(on)) == 1 and '--value=0' in switch(on)[0], 'OIDC_ONLY=1 must set allow_multiple_user_backends 0: ' + json.dumps(switch(on)))
        off = rows['all-off']
        expect('--unique-uid=0' in provider(off) and '--group-provisioning=0' in provider(off), 'off switches are not passed: ' + json.dumps(provider(off)))
        expect(len(switch(off)) == 1 and '--value=1' in switch(off)[0], 'OIDC_ONLY=0 must set allow_multiple_user_backends 1: ' + json.dumps(switch(off)))
        for name, row in rows.items():
            expect(not any(SECRET in argument or argument.startswith('--clientsecret=') for call in row['calls'] for argument in call),
                   name + ': the client secret stands in an argument of a command: ' + json.dumps(row['calls']))
        old = rows['old-release']
        expect(provider(old) is None and not switch(old) and
               any('OpenID Connect is not configured: this Nextcloud release has no --clientsecret-file' in line for line in old['log']),
               'a release without --clientsecret-file must change nothing and say so: ' + json.dumps(old))
        missing = rows['no-group-option']
        expect(provider(missing) is not None and not any(a.startswith('--group-provisioning') for a in provider(missing)) and
               any('--group-provisioning' in line and 'OIDC_GROUPS is ignored' in line for line in missing['log']),
               'an option the release lacks is ignored with a log line: ' + json.dumps(missing))
        for name, cause in (('no-client-id', 'OIDC_CLIENT_ID is empty'), ('no-secret-file', 'is missing'),
                            ('empty-secret-file', 'is empty'), ('no-url', 'is no http or https address'),
                            ('foreign-scheme', 'is no http or https address'), ('bad-identifier', 'OIDC_PROVIDER_ID'),
                            ('bad-switch', "OIDC_ONLY is 'maybe', expected 1 or 0")):
            row = rows[name]
            expect(row['calls'] == [] and any('OpenID Connect is not configured' in line and cause in line for line in row['log']),
                   name + ' must change nothing and name its cause: ' + json.dumps(row))
        failed = rows['provider-fails']
        expect(not switch(failed) and any('returned 1' in line for line in failed['log']),
               'a failing provider command must stop before the only login is set: ' + json.dumps(failed))
        broken = rows['enable-fails']
        expect(provider(broken) is None and any('could not be enabled' in line for line in broken['log']),
               'a user_oidc that cannot be enabled must not be configured: ' + json.dumps(broken))
        newline = rows['newline-secret']
        expect(provider(newline) is not None and '--clientsecret-file=/tmp/oidc-process/secret' in provider(newline),
               'a secret file that ends in a newline is passed as the file: ' + json.dumps(newline))
        hostile = provider(rows['hostile-client-id'])
        expect(hostile is not None and '--clientid=--delete' in hostile and '--delete' not in hostile,
               'a client ID that looks like an option stays one argument: ' + json.dumps(hostile))
        expect(rows['not-installed']['calls'] == [] and any('Nextcloud is not installed' in line for line in rows['not-installed']['log']),
               'an installation that has not finished is named in the log: ' + json.dumps(rows['not-installed']))
        plain = rows['http-discovery']
        expect(provider(plain) is not None and any(line.startswith('warning:') and 'http address' in line for line in plain['log']),
               'a plain http discovery address is registered with a warning: ' + json.dumps(plain))
        def insecure(row):
            return [call for call in row['calls'] if call[0] == 'config:app:set' and 'allow_insecure_http' in call]

        for name, row in rows.items():
            if not name.startswith('insecure-http-'):
                expect(not insecure(row), name + ': an unset OIDC_ALLOW_INSECURE_HTTP changed allow_insecure_http: ' + json.dumps(insecure(row)))
        for name, value in (('insecure-http-on', '1'), ('insecure-http-off', '0')):
            row = rows[name]
            # typed and lazy as user_oidc reads it: getValueBool(..., lazy: true)
            expect(insecure(row) == [['config:app:set', 'user_oidc', 'allow_insecure_http', '--value=' + value, '--type=boolean',
                                      '--lazy', '--no-interaction', '--no-warnings', '--no-ansi']],
                   name + ' must set allow_insecure_http ' + value + ' as a lazy boolean: ' + json.dumps(row['calls']))
            expect((value == '1') == any(line.startswith('warning:') and 'plain http' in line for line in row['log']),
                   name + ': only the switch that is on logs the warning: ' + json.dumps(row['log']))
        for name in ('insecure-http-old-release', 'insecure-http-no-app'):
            row = rows[name]
            expect(provider(row) is not None and not insecure(row)
                   and any('has no allow_insecure_http, OIDC_ALLOW_INSECURE_HTTP is ignored' in line for line in row['log']),
                   name + ': a user_oidc that does not read the key gets no setting and a log line: ' + json.dumps(row))
        bad = rows['insecure-http-bad-switch']
        expect(bad['calls'] == [] and any("OIDC_ALLOW_INSECURE_HTTP is 'sometimes', expected 1 or 0" in line for line in bad['log']),
               'an invalid OIDC_ALLOW_INSECURE_HTTP must change nothing and name its cause: ' + json.dumps(bad))
        expect(not insecure(rows['insecure-http-provider-fails']),
               'a failing provider command must stop before allow_insecure_http is set: ' + json.dumps(rows['insecure-http-provider-fails']))
        expect(all(row['uid'] != 0 for row in rows.values()), 'the probe ran as root')
        return problems


def build_cases(options):
    path = regression.inside_root(ROOT / SOURCE, ROOT.resolve())
    source = path.read_bytes()
    help_text = regression.inside_root(ROOT / HELP.relative_to(TEST_ROOT), ROOT.resolve()).read_text()
    controller_text = regression.inside_root(ROOT / CONTROLLER.relative_to(TEST_ROOT), ROOT.resolve()).read_text()
    fixture = OidcContract(options, source, help_text, controller_text)
    definition = json.dumps({'source_sha256': hashlib.sha256(source).hexdigest(),
        'test': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'help': hashlib.sha256(help_text.encode()).hexdigest(),
        'controller': hashlib.sha256(controller_text.encode()).hexdigest(), 'image': fixture.image,
        'helpers': {name: hashlib.sha256((TEST_ROOT / 'tests' / name).read_bytes()).hexdigest()
                    for name in ('appapi_process_contract.py', 'image_docker.py', 'cleanup_runtime.py', 'owned_compose.py')}})
    return [Case('oidc.contract.start-step', fixture.run, definition=definition)]


if __name__ == '__main__':
    raise SystemExit(regression.main(['--suite', 'oidc-contract', *sys.argv[1:]]))

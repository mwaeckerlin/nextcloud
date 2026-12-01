"""Apply the real PHP build patch to recorded official AppAPI source files."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import regression
from appapi_process_contract import ARGUMENTS, CONSOLE, ProcessFixture
from regression_cycle import Case

TEST_ROOT = Path(__file__).resolve().parent.parent
ROOT = TEST_ROOT
SOURCES = TEST_ROOT / 'tests/fixtures/appapi'
PUBLIC_STRING = 'app_api:fixture plain literal;meta dollar$value back\\slash quote"value'

ASYNC_CONSOLE = r'''<?php
declare(strict_types=1);
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
$deadline = microtime(true) + 8;
if (!is_file(__DIR__ . '/child-release')) {
    file_put_contents(__DIR__ . '/child-started', 'waiting for the independent release');
    while (!is_file(__DIR__ . '/child-release')) {
        clearstatcache();
        if (microtime(true) >= $deadline) {
            file_put_contents(__DIR__ . '/child-timeout', 'the caller did not release its child');
            exit(124);
        }
        usleep(20000);
    }
}
file_put_contents(__DIR__ . '/child-result.tmp', json_encode([
    'args' => array_slice($argv, 1), 'php_binary' => PHP_BINARY,
    'directory' => getcwd(), 'requested_exit' => $request['exit'],
], JSON_THROW_ON_ERROR));
rename(__DIR__ . '/child-result.tmp', __DIR__ . '/child.json');
exit($request['exit']);
'''

PROBE = r'''<?php
declare(strict_types=1);
$settings = json_decode(file_get_contents(__DIR__ . '/settings.json'), true, 512, JSON_THROW_ON_ERROR);
$source = '/tmp/release/apps/app_api/lib/Service/AppAPIService.php';
$before = is_file($source) ? hash_file('sha256', $source) : null;
if ($before !== $settings['source_sha256']) {
    throw new RuntimeException('The staged upstream source differs from its recorded input');
}
echo 'APPAPI_PATCH_FIXTURE_READY=' . json_encode([
    'source_sha256' => $before, 'patch_sha256' => hash_file('sha256', __DIR__ . '/patch-appapi.php'),
    'tokenizer' => function_exists('token_get_all'),
], JSON_THROW_ON_ERROR) . "\n";
flush();
function applyPatch(): int {
    $process = proc_open(['/usr/bin/php', __DIR__ . '/patch-appapi.php', '/tmp/release'],
        [0 => ['file', '/dev/null', 'r'], 1 => STDOUT, 2 => STDERR], $pipes);
    if (!is_resource($process)) { throw new RuntimeException('The real PHP patch process did not start'); }
    return proc_close($process);
}
$patched = applyPatch();
$after = is_file($source) ? hash_file('sha256', $source) : null;
$result = ['patch_return' => $patched, 'before' => $before, 'after' => $after, 'runs' => []];
if ($settings['mode'] !== 'execute' || $patched !== 0) {
    echo 'APPAPI_PATCH_RESULT=' . json_encode($result, JSON_THROW_ON_ERROR) . "\n";
    exit(0);
}
$result['repeat_return'] = applyPatch();
$result['repeated_sha256'] = hash_file('sha256', $source);
require '/app/3rdparty/autoload.php';
require $source;
$reflection = new ReflectionClass(\OCA\AppAPI\Service\AppAPIService::class);
$service = $reflection->newInstanceWithoutConstructor();
$logger = new class extends \Psr\Log\AbstractLogger {
    public array $messages = [];
    public function log($level, $message, array $context = []): void {
        $this->messages[] = ['level' => (string) $level, 'message' => (string) $message];
    }
};
$reflection->getProperty('logger')->setValue($service, $logger);
$result['public_parameter_type'] = $reflection->getMethod('runOccCommand')->getParameters()[0]->getType()->getName();
if (!chdir(__DIR__)) { throw new RuntimeException('The private console directory is unavailable'); }
$modes = $settings['asynchronous'] ? ['internal', 'public', 'nonzero'] : ['internal', 'public', 'nonzero', 'noisy'];
foreach ($modes as $mode) {
    foreach (['child.json', 'child-started', 'child-release', 'child-timeout'] as $artifact) {
        @unlink(__DIR__ . '/' . $artifact);
    }
    $exit = $mode === 'nonzero' ? 13 : 0;
    file_put_contents(__DIR__ . '/request.json', json_encode([
        'exit' => $exit, 'noisy' => $mode === 'noisy',
    ], JSON_THROW_ON_ERROR));
    $method = $reflection->getMethod($mode === 'public' ? 'runOccCommand' : 'runOccCommandInternal');
    $argument = $settings['args'];
    if ($mode === 'public') {
        $stringCaller = $method->getParameters()[0]->getType()->getName() === 'string';
        $argument = $stringCaller ? $settings['public_string'] : $settings['public_parts'];
    }
    $logs = count($logger->messages);
    echo 'APPAPI_PATCH_METHOD_REACHED=' . json_encode([
        'mode' => $mode, 'class' => $reflection->getName(), 'method' => $method->getName(),
        'source' => $method->getFileName(), 'sha256' => hash_file('sha256', $method->getFileName()),
    ], JSON_THROW_ON_ERROR) . "\n";
    flush();
    $returned = $method->invoke($service, $argument);
    $beforeRelease = false;
    $blockedChild = false;
    if ($settings['asynchronous']) {
        $beforeRelease = !is_file(__DIR__ . '/child-release') && !is_file(__DIR__ . '/child.json');
        $deadline = microtime(true) + 5;
        while (!is_file(__DIR__ . '/child-started') && microtime(true) < $deadline) {
            clearstatcache();
            usleep(20000);
        }
        clearstatcache();
        $blockedChild = is_file(__DIR__ . '/child-started') && !is_file(__DIR__ . '/child.json') && !is_file(__DIR__ . '/child-timeout');
        file_put_contents(__DIR__ . '/child-release', 'released after the actual method returned');
        $deadline = microtime(true) + 5;
        while (!is_file(__DIR__ . '/child.json') && microtime(true) < $deadline) {
            clearstatcache();
            usleep(20000);
        }
        clearstatcache();
    }
    $child = is_file(__DIR__ . '/child.json')
        ? json_decode(file_get_contents(__DIR__ . '/child.json'), true, 512, JSON_THROW_ON_ERROR) : null;
    $result['runs'][$mode] = ['returned' => $returned, 'child' => $child,
        'returned_before_release' => $beforeRelease, 'blocked_child_observed' => $blockedChild,
        'logs' => array_slice($logger->messages, $logs)];
}
$result['class'] = $reflection->getName();
$result['source'] = $reflection->getFileName();
echo 'APPAPI_PATCH_RESULT=' . json_encode($result, JSON_THROW_ON_ERROR) . "\n";
'''


def fixture_path(name):
    path = SOURCES / name
    resolved = regression.inside_root(path, TEST_ROOT)
    if resolved.parent != SOURCES or not resolved.is_file():
        raise ValueError('The AppAPI source fixture must remain inside its recorded source directory')
    return resolved


def manifest():
    data = json.loads(fixture_path('provenance.json').read_text())
    if data.get('schema') != 1 or not isinstance(data.get('sources'), list):
        raise ValueError('The AppAPI source provenance has no supported source inventory')
    return data['sources']


def provenance():
    errors, count = [], 0
    def require(condition, reason):
        nonlocal count
        count += 1
        if not condition:
            errors.append(reason)
    rows = manifest()
    for row in rows:
        content = fixture_path(row['fixture']).read_bytes()
        blob = hashlib.sha1(b'blob ' + str(len(content)).encode() + b'\0' + content).hexdigest()
        require(blob == row['git_blob_sha1'], 'The observed Git blob differs: ' + row['id'])
        require(hashlib.sha256(content).hexdigest() == row['sha256'], 'The recorded source bytes differ: ' + row['id'])
        if row['kind'] == 'shipped':
            shipped = json.loads(content)
            require('app_api' in shipped['shippedApps'], 'The official branch does not bundle AppAPI: ' + row['id'])
            require('app_api' in shipped['defaultEnabled'], 'The official branch does not enable AppAPI: ' + row['id'])
    actual = {row['id'] for row in rows if row['kind'] == 'service'}
    require({f'stable{number}' for number in range(30, 36)}.issubset(actual), 'The recorded matrix lacks an official source from Nextcloud 30–35')
    return count, errors


class PatchFixture(ProcessFixture):
    def __init__(self, options):
        super().__init__(options)
        self.variant = 'appapi-patch:' + self.image
        product = options.product_root.resolve() if options.product_root else TEST_ROOT
        if not any(product.is_relative_to(base) for base in (TEST_ROOT, Path('/tmp') / ('claude-' + str(os.getuid())))):
            raise ValueError('The selected AppAPI build patch must remain inside the project or scratchpad')
        self.patch = product / 'php-fpm/patch-appapi.php'
        self.patch = regression.inside_root(self.patch, product)

    def execute(self, source, mode='execute', transformation=None):
        owner = self.owner()
        suffix = hashlib.sha256((owner + self.variant).encode()).hexdigest()[:16]
        project = 'nextcloud-image-' + suffix
        resource_record = TEST_ROOT / '.test-results' / ('image-resources-' + suffix + '.json')
        identity = None
        internal = re.search(rb'public\s+function\s+runOccCommandInternal\b(.*?)\n\t\}', source, re.S) if source is not None else None
        asynchronous = internal is not None and b'proc_close' not in internal[1]
        request = {'source_sha256': hashlib.sha256(source).hexdigest() if source is not None else None,
                   'mode': mode, 'args': ARGUMENTS, 'public_string': PUBLIC_STRING,
                   'asynchronous': asynchronous,
                   'public_parts': ['app_api:fixture', None, *ARGUMENTS]}
        try:
            image = json.loads(self.command(['docker', 'image', 'inspect', '--format', '{"id":{{json .Id}},"user":{{json .Config.User}}}', self.image]))
            if image['user'].split(':', 1)[0] in ('', 'root', '0'):
                raise AssertionError('The selected PHP patch-test image must run as a non-root user')
            identity = self.helper(owner, 'create', '--pull=never', '--network', 'none', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true', '--memory', '256m', '--pids-limit', '64',
                '--entrypoint', '/usr/bin/php', self.image, '/tmp/occ-fixture/patch-probe.php')
            if not re.fullmatch(r'[a-f0-9]{64}', identity):
                raise AssertionError('The PHP patch fixture has no unique immutable container identity')
            with tempfile.TemporaryDirectory(prefix='nextcloud-appapi-patch-') as folder:
                directory = Path(folder)
                console = directory / 'occ-fixture'
                console.mkdir(mode=0o777)
                console.chmod(0o777)
                for name, content in {'patch-probe.php': PROBE, 'console.php': ASYNC_CONSOLE if asynchronous else CONSOLE,
                    'patch-appapi.php': self.patch.read_text(), 'settings.json': json.dumps(request)}.items():
                    path = console / name
                    path.write_text(content)
                    path.chmod(0o644)
                release = directory / 'release'
                (release / 'apps').mkdir(parents=True)
                if source is not None:
                    path = release / 'apps/app_api/lib/Service/AppAPIService.php'
                    path.parent.mkdir(parents=True)
                    path.write_bytes(source)
                    path.chmod(0o666)
                for path in [release, *release.rglob('*')]:
                    if path.is_dir():
                        path.chmod(0o777)
                for path in (release, console):
                    self.verify(identity, owner, project)
                    self.command(['docker', 'cp', str(path), identity + ':/tmp/' + path.name])
            self.helper(owner, 'start', identity)
            deadline = time.monotonic() + 45
            while True:
                state = self.verify(identity, owner, project)
                if state['Status'] in ('exited', 'dead'):
                    break
                if time.monotonic() >= deadline:
                    output = self.helper(owner, 'logs', identity)
                    raise AssertionError('The real PHP patch/source process exceeded its 45s deadline.\n' + output[-8192:])
                time.sleep(0.2)
            logs = subprocess.run([sys.executable, str(TEST_ROOT / 'tests/image_docker.py'), 'logs', identity],
                cwd=TEST_ROOT, env=self.environment(owner), capture_output=True, text=True, timeout=30)
            output = logs.stdout + logs.stderr
            ready = [line.partition('=')[2] for line in output.splitlines() if line.startswith('APPAPI_PATCH_FIXTURE_READY=')]
            final = [line.partition('=')[2] for line in output.splitlines() if line.startswith('APPAPI_PATCH_RESULT=')]
            if logs.returncode or state.get('ExitCode') != 0 or len(ready) != 1 or len(final) != 1:
                raise AssertionError('The actual PHP patch fixture did not complete its recorded-source invocation.\n' + output)
            metadata, result = json.loads(ready[0]), json.loads(final[0])
            if metadata['source_sha256'] != request['source_sha256']:
                raise AssertionError('The actual PHP runtime reached another upstream source')
            print('Actual AppAPI patch observation: ' + json.dumps({'image': image['id'], 'input': metadata,
                'patch_return': result['patch_return'], 'transformation': transformation,
                'executed_methods': list(result['runs'])}), flush=True)
            return result, output
        finally:
            previous = sys.exc_info()[1]
            try:
                if identity and self.verify(identity, owner, project).get('Running'):
                    self.command(['docker', 'stop', '--timeout', '5', identity])
                if resource_record.is_file():
                    from cleanup_runtime import clean_image_record
                    clean_image_record(resource_record, owner)
            except Exception as error:
                raise AssertionError((str(previous) + '\n' if previous else '') + 'Owned AppAPI patch cleanup failed: ' + str(error)) from error

    def supported(self, row, source=None, transformation=None):
        content = fixture_path(row['fixture']).read_bytes() if source is None else source
        result, output = self.execute(content, transformation=transformation)
        errors, count = [], 0
        def require(condition, reason):
            nonlocal count
            count += 1
            if not condition:
                errors.append(row['id'] + ': ' + reason)
        require(result['patch_return'] == 0, 'the real build patch rejected an official source\n' + output)
        if result['patch_return'] != 0:
            return count, errors
        require(result['after'] != result['before'], 'the process implementation remained unchanged')
        require(result.get('repeat_return') == 0 and result.get('repeated_sha256') == result['after'], 'repeating the real patch changed its result')
        require(result.get('class') == 'OCA\\AppAPI\\Service\\AppAPIService', 'another service class was invoked')
        require(result.get('source') == '/tmp/release/apps/app_api/lib/Service/AppAPIService.php', 'another service source was invoked')
        runs = result['runs']
        signature = re.search(rb'public\s+function\s+runOccCommand\s*\(\s*(string|array)\b', content)
        if signature is None:
            raise AssertionError('The official fixture has an unsupported public command signature')
        parameter = signature[1].decode()
        legacy = parameter == 'string'
        require(result.get('public_parameter_type') == parameter, 'the public method signature changed')
        names = ('internal', 'public', 'nonzero') if legacy else ('internal', 'public', 'nonzero', 'noisy')
        require(set(runs) == set(names), 'the actual method matrix is incomplete')
        for name in names:
            actual = runs.get(name, {})
            child = actual.get('child') or {}
            args = ARGUMENTS if name != 'public' else (PUBLIC_STRING.split(' ') if legacy else ['app_api:fixture', *ARGUMENTS]) + ['--no-ansi', '--no-warnings']
            require(child.get('args') == args, name + ' altered literal arguments or public flags')
            require(child.get('directory') == '/tmp/occ-fixture', name + ' used another working directory')
            require(actual.get('returned') is (legacy or name != 'nonzero'), name + ' did not preserve its launch/status contract')
            if legacy:
                require(actual.get('returned_before_release') is True, name + ' waited for its blocked child')
                require(actual.get('blocked_child_observed') is True, name + ' did not leave a real child waiting for release')
            if name == 'nonzero':
                require(child.get('requested_exit') == 13, 'the nonzero child did not run')
            if name == 'noisy':
                require(any('E' * (88 * 1024) in log.get('message', '') for log in actual.get('logs', [])), 'the real method did not collect complete 88KB stderr')
        if errors:
            errors.append('Actual PHP patch/probe output:\n' + output)
        return count, errors


def build_cases(options):
    fixture = PatchFixture(options)
    declared = manifest()
    rows = [row for row in declared if row['kind'] == 'service']
    names = {'provenance.json', *(row['fixture'] for row in declared)}
    data = {name: hashlib.sha256(fixture_path(name).read_bytes()).hexdigest()
            for name in sorted(names)}
    source_definition = Path(__file__).read_text() + json.dumps(data, sort_keys=True)
    definition = source_definition + fixture.patch.read_text() + fixture.image + ''.join((TEST_ROOT / name).read_text() for name in
        ('tests/appapi_process_contract.py', 'tests/image_docker.py', 'tests/owned_compose.py', 'tests/cleanup_runtime.py'))
    cases = [Case('appapi.patch.provenance', provenance, definition=source_definition)]
    cases.extend(Case('appapi.patch.' + row['id'].replace('.', '-'), lambda row=row: fixture.supported(row), definition=definition + row['id']) for row in rows)
    base = next(row for row in rows if row['id'] == 'stable32')
    def formatting():
        content = fixture_path(base['fixture']).read_text()
        content = content.replace('public function runOccCommandInternal(array $args): bool {',
                                  'public function runOccCommandInternal(array $args): bool {\n\t\t/* Same method, different formatting. */', 1)
        content = content.replace('if (!file_exists("console.php")) {', "if ( ! file_exists('console.php') ) { // Same constant", 1)
        return fixture.supported(base, content.encode(), 'comments, whitespace and constant quoting')
    def unknown():
        content = fixture_path(base['fixture']).read_text().replace("'php console.php '", "'php unexpected.php '", 1).encode()
        result, _ = fixture.execute(content, mode='refuse', transformation='changed executed script')
        return 2, [] if result['patch_return'] != 0 and result['after'] == result['before'] else ['An unknown process implementation was accepted or modified']
    def unknown_caller():
        legacy = next(row for row in rows if row['id'] == 'stable30')
        original = fixture_path(legacy['fixture']).read_text()
        content = original.replace("'--no-ansi --no-warnings'", "'--different-option'", 1).encode()
        if content == original.encode():
            raise AssertionError('The official string caller fixture did not contain its recorded option')
        result, _ = fixture.execute(content, mode='refuse', transformation='changed public caller option')
        return 2, [] if result['patch_return'] != 0 and result['after'] == result['before'] else ['An unknown public caller was accepted or modified']
    def absent():
        result, _ = fixture.execute(None, mode='absent')
        return 2, [] if result['patch_return'] == 0 and result['before'] is None and result['after'] is None else ['A release without AppAPI did not remain unchanged']
    cases.extend([Case('appapi.patch.formatting', formatting, definition=definition),
                  Case('appapi.patch.unknown-method', unknown, definition=definition),
                  Case('appapi.patch.unknown-caller', unknown_caller, definition=definition),
                  Case('appapi.patch.absent-app', absent, definition=definition)])
    return cases


if __name__ == '__main__':
    raise SystemExit(regression.main(['--suite', 'appapi-patch', *sys.argv[1:]]))

"""Exercise the shipped AppAPI process method with a real PHP child process.

This supplements the complete Test Deploy journey. Only the logger and the
console.php endpoint are controlled; the AppAPI service and proc_open are real.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

import regression
from regression_cycle import Case, write_atomic

TEST_ROOT = Path(__file__).resolve().parent.parent
ROOT = TEST_ROOT
DEFAULT_IMAGE = 'mwaeckerlin/nextcloud:php-fpm'
ARGUMENTS = ['value with spaces', 'single\' and double" quotes',
             'literal;dollar$backtick`pipe|and$(not-executed)', 'back\\slash', '--literal=argument']

PROBE = r'''<?php
declare(strict_types=1);
require '/app/3rdparty/autoload.php';
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
require $request['service_source'];
$reflection = new ReflectionClass(\OCA\AppAPI\Service\AppAPIService::class);
$service = $reflection->newInstanceWithoutConstructor();
$logger = new class extends \Psr\Log\AbstractLogger {
    public array $messages = [];
    public function log($level, $message, array $context = []): void {
        $this->messages[] = ['level' => (string) $level, 'message' => (string) $message];
    }
};
$reflection->getProperty('logger')->setValue($service, $logger);
if (!chdir(__DIR__)) { throw new RuntimeException('The private console fixture is unavailable'); }
$method = $reflection->getMethod('runOccCommandInternal');
$callerType = (string) $reflection->getMethod('runOccCommand')->getParameters()[0]->getType();
if (!in_array($callerType, ['string', 'array'], true)) {
    throw new RuntimeException('The actual AppAPI caller has an unreviewed process protocol');
}
$asynchronous = $callerType === 'string';
file_put_contents(__DIR__ . '/protocol.json', json_encode(['asynchronous' => $asynchronous], JSON_THROW_ON_ERROR));
echo 'APPAPI_METHOD_REACHED=' . json_encode([
    'class' => $reflection->getName(), 'method' => $method->getName(),
    'source' => $method->getFileName(), 'source_sha256' => hash_file('sha256', $method->getFileName()),
    'php_binary' => PHP_BINARY, 'caller_type' => $callerType,
    'protocol' => $asynchronous ? 'asynchronous-launch' : 'synchronous-result',
], JSON_THROW_ON_ERROR) . "\n";
flush();
$returned = $method->invoke($service, $request['args']);
$beforeRelease = null;
$blockedChild = null;
$exitCode = null;
if ($asynchronous) {
    $beforeRelease = !is_file(__DIR__ . '/child-release') && !is_file(__DIR__ . '/child.json');
    $deadline = microtime(true) + 5;
    while (!is_file(__DIR__ . '/child-started') && microtime(true) < $deadline) { usleep(1000); }
    if (!is_file(__DIR__ . '/child-started')) {
        throw new RuntimeException('The asynchronous AppAPI child did not publish its actual PID');
    }
    $pid = (int) file_get_contents(__DIR__ . '/child-started');
    $blockedChild = $pid > 0 && !is_file(__DIR__ . '/child.json') && !is_file(__DIR__ . '/child-timeout');
    file_put_contents(__DIR__ . '/child-release', '1');
    $deadline = microtime(true) + 5;
    $waited = 0;
    do {
        $waited = pcntl_waitpid($pid, $status, WNOHANG);
        if ($waited === $pid) { break; }
        if ($waited < 0) { throw new RuntimeException('The asynchronous AppAPI child exit could not be observed'); }
        usleep(1000);
    } while (microtime(true) < $deadline);
    if ($waited !== $pid || !pcntl_wifexited($status)) {
        throw new RuntimeException('The asynchronous AppAPI child did not exit normally within its observation deadline');
    }
    $exitCode = pcntl_wexitstatus($status);
}
$child = file_exists(__DIR__ . '/child.json')
    ? json_decode(file_get_contents(__DIR__ . '/child.json'), true, 512, JSON_THROW_ON_ERROR) : null;
echo 'APPAPI_PROCESS_RESULT=' . json_encode([
    'returned' => $returned, 'child' => $child, 'logs' => $logger->messages,
    'protocol' => $asynchronous ? 'asynchronous-launch' : 'synchronous-result',
    'returned_before_release' => $beforeRelease, 'blocked_child' => $blockedChild, 'child_exit' => $exitCode,
], JSON_THROW_ON_ERROR) . "\n";
'''

CONSOLE = r'''<?php
declare(strict_types=1);
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
$protocol = is_file(__DIR__ . '/protocol.json')
    ? json_decode(file_get_contents(__DIR__ . '/protocol.json'), true, 512, JSON_THROW_ON_ERROR) : [];
$asynchronous = ($protocol['asynchronous'] ?? false) === true;
if ($asynchronous) {
    file_put_contents(__DIR__ . '/child-pid.tmp', (string) getmypid());
    rename(__DIR__ . '/child-pid.tmp', __DIR__ . '/child-started');
    $deadline = microtime(true) + 8;
    while (!is_file(__DIR__ . '/child-release') && microtime(true) < $deadline) { usleep(1000); }
    if (!is_file(__DIR__ . '/child-release')) {
        file_put_contents(__DIR__ . '/child-timeout', '1');
        exit(124);
    }
}
$stderr = $request['noisy'] ? str_repeat('E', 88 * 1024) : '';
// The legacy method closes its output pipes before the child writes to them.
$written = $stderr === '' ? 0 : ($asynchronous ? @fwrite(STDERR, $stderr) : fwrite(STDERR, $stderr));
file_put_contents(__DIR__ . '/child-result.tmp', json_encode([
    'args' => array_slice($argv, 1), 'php_binary' => PHP_BINARY,
    'directory' => getcwd(), 'requested_exit' => $request['exit'],
    'stderr_attempted_bytes' => strlen($stderr), 'stderr_sha256' => hash('sha256', $stderr),
    'stderr_written_bytes' => $written,
], JSON_THROW_ON_ERROR));
rename(__DIR__ . '/child-result.tmp', __DIR__ . '/child.json');
if (!$asynchronous) { echo "APPAPI_CHILD_FINISHED\n"; }
exit($request['exit']);
'''

BOOTSTRAP = r'''<?php
declare(strict_types=1);
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
$source = $request['service_source'];
if (hash_file('sha256', $source) !== $request['source_sha256']) {
    throw new RuntimeException('The selected official process source differs from its recorded bytes');
}
echo 'APPAPI_PROCESS_SOURCE=' . json_encode([
    'id' => $request['source_id'], 'sha256' => hash_file('sha256', $source),
    'patch_sha256' => hash_file('sha256', __DIR__ . '/patch-appapi.php'),
], JSON_THROW_ON_ERROR) . "\n";
flush();
$process = proc_open(['/usr/bin/php', __DIR__ . '/patch-appapi.php', '/tmp/release'],
    [0 => ['file', '/dev/null', 'r'], 1 => STDOUT, 2 => STDERR], $pipes);
if (!is_resource($process) || proc_close($process) !== 0) {
    throw new RuntimeException('The actual build patch rejected the selected process source');
}
require __DIR__ . '/probe.php';
'''


def checked(path):
    path = Path(path).absolute()
    results = ROOT.resolve() / '.test-results'
    if results.resolve() != results or not path.resolve().is_relative_to(results):
        raise ValueError('The AppAPI process fixture must remain inside its private project results')
    return path.resolve()


class ProcessFixture:
    def __init__(self, options):
        images = options.images or [DEFAULT_IMAGE]
        if len(images) != 1:
            raise ValueError('The AppAPI process suite requires exactly one selected PHP image')
        self.image = images[0]
        self.journal = checked(options.journal or ROOT / '.test-results/appapi-process.json')
        suffix = hashlib.sha256(str(self.journal).encode()).hexdigest()[:12]
        self.owner_file = checked(ROOT / '.test-results' / ('appapi-process-owner-' + suffix + '.json'))
        self.variant = 'appapi-process:' + self.image
        self.source_row = None
        product = options.product_root.resolve() if options.product_root else ROOT
        self.patch = regression.inside_root(product / 'php-fpm/patch-appapi.php', product)

    def owner(self):
        queued = os.environ.get('PACTA_LOCK_HOLDER_MACHINE')
        if queued:
            return queued
        if self.owner_file.is_file():
            from cleanup_runtime import read_record
            state = read_record(checked(self.owner_file))
            if state.get('uid') != os.getuid() or state.get('journal') != str(self.journal) or not re.fullmatch(r'local-image-[a-f0-9]{32}', state.get('owner', '')):
                raise ValueError('The retained AppAPI process caller identifies another user')
            return state['owner']
        owner = 'local-image-' + uuid.uuid4().hex
        write_atomic(self.owner_file, {'uid': os.getuid(), 'owner': owner, 'journal': str(self.journal)})
        return owner

    def environment(self, owner):
        return dict(os.environ, NEXTCLOUD_TEST_OWNER=owner, NEXTCLOUD_CONTRACT_IMAGE=self.variant,
                    NEXTCLOUD_RUNTIME_JOURNAL=str(self.journal))

    def command(self, arguments, environment=None, timeout=30):
        result = subprocess.run(arguments, cwd=ROOT, env=environment, capture_output=True,
                                text=True, timeout=timeout)
        if result.returncode:
            raise AssertionError('The isolated AppAPI process operation failed: ' + result.stdout + result.stderr)
        return result.stdout.strip()

    def helper(self, owner, *arguments):
        return self.command([sys.executable, str(ROOT / 'tests/image_docker.py'), *arguments],
                            environment=self.environment(owner),
                            timeout=None if arguments and arguments[0] in ('run', 'start') else 90)

    def verify(self, identity, owner, project):
        labels = json.loads(self.command(['docker', 'inspect', '--format', '{{json .Config.Labels}}', identity]))
        if labels.get('claude.machine-run') != owner or labels.get('com.docker.compose.project') != project:
            raise AssertionError('The AppAPI process container belongs to another creator')
        return json.loads(self.command(['docker', 'inspect', '--format', '{{json .State}}', identity]))

    def invoke(self, exit_code=0, noisy=False):
        owner = self.owner()
        suffix = hashlib.sha256((owner + self.variant).encode()).hexdigest()[:16]
        project = 'nextcloud-image-' + suffix
        resource_record = checked(ROOT / '.test-results' / ('image-resources-' + suffix + '.json'))
        image = json.loads(self.command(['docker', 'image', 'inspect', '--format',
                                         '{"id":{{json .Id}},"user":{{json .Config.User}}}', self.image]))
        if image['user'].split(':', 1)[0] in ('', 'root', '0'):
            raise AssertionError('The selected PHP runtime must declare a non-root user')
        identity = None
        source = '/tmp/release/apps/app_api/lib/Service/AppAPIService.php' if self.source_row else '/app/apps/app_api/lib/Service/AppAPIService.php'
        try:
            identity = self.helper(owner, 'create', '--pull=never', '--network', 'none', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true', '--memory', '256m', '--pids-limit', '64',
                '--entrypoint', '/usr/bin/php', self.image,
                '/tmp/occ-fixture/bootstrap.php' if self.source_row else '/tmp/occ-fixture/probe.php')
            if not re.fullmatch(r'[a-f0-9]{64}', identity):
                raise AssertionError('The private AppAPI container has no unique immutable identity')
            self.verify(identity, owner, project)
            with tempfile.TemporaryDirectory(prefix='nextcloud-appapi-process-') as folder:
                directory = Path(folder) / 'occ-fixture'
                directory.mkdir(mode=0o777)
                directory.chmod(0o777)
                request = {'args': ARGUMENTS, 'exit': exit_code, 'noisy': noisy, 'service_source': source}
                files = {'probe.php': PROBE, 'console.php': CONSOLE}
                if self.source_row:
                    from appapi_patch_contract import fixture_path
                    content = fixture_path(self.source_row['fixture']).read_bytes()
                    if hashlib.sha256(content).hexdigest() != self.source_row['sha256']:
                        raise AssertionError('The selected process fixture differs from its recorded official source')
                    request.update(source_id=self.source_row['id'], source_sha256=self.source_row['sha256'])
                    files.update({'bootstrap.php': BOOTSTRAP, 'patch-appapi.php': self.patch.read_text()})
                    release = Path(folder) / 'release'
                    service = release / 'apps/app_api/lib/Service/AppAPIService.php'
                    service.parent.mkdir(parents=True)
                    service.write_bytes(content)
                    service.chmod(0o666)
                    for path in [release, *release.rglob('*')]:
                        if path.is_dir():
                            path.chmod(0o777)
                    self.verify(identity, owner, project)
                    self.command(['docker', 'cp', str(release), identity + ':/tmp/release'])
                files['request.json'] = json.dumps(request)
                for name, content in files.items():
                    target = directory / name
                    target.write_text(content)
                    target.chmod(0o644)
                self.verify(identity, owner, project)
                self.command(['docker', 'cp', str(directory), identity + ':/tmp/occ-fixture'])
            self.helper(owner, 'start', identity)
            deadline = time.monotonic() + 30
            while True:
                state = self.verify(identity, owner, project)
                if state['Status'] in ('exited', 'dead'):
                    break
                if time.monotonic() >= deadline:
                    logs = self.helper(owner, 'logs', identity)[-8192:]
                    if 'APPAPI_METHOD_REACHED=' not in logs:
                        raise AssertionError('AppAPI fixture setup did not reach the actual method before its 30s deadline.\n' + logs)
                    raise AssertionError('The actual AppAPI process method exceeded its 30s deadline; possible blocked child pipes.\n' + logs)
                time.sleep(0.2)
            result = subprocess.run([sys.executable, str(ROOT / 'tests/image_docker.py'), 'logs', identity],
                                    cwd=ROOT, env=self.environment(owner), capture_output=True, text=True, timeout=30)
            if result.returncode:
                raise AssertionError('The actual AppAPI process output could not be read: ' + result.stderr)
            output = result.stdout + result.stderr
            reached = [line.partition('=')[2] for line in output.splitlines() if line.startswith('APPAPI_METHOD_REACHED=')]
            completed = [line.partition('=')[2] for line in output.splitlines() if line.startswith('APPAPI_PROCESS_RESULT=')]
            if len(reached) != 1 or len(completed) != 1 or state.get('ExitCode') != 0:
                raise AssertionError('AppAPI process fixture setup/invocation failed before a completed actual method result.\n' + output)
            provenance, observed = json.loads(reached[0]), json.loads(completed[0])
            if provenance.get('class') != 'OCA\\AppAPI\\Service\\AppAPIService' or provenance.get('method') != 'runOccCommandInternal' or provenance.get('source') != source:
                raise AssertionError('The process fixture did not invoke the actual shipped AppAPI method')
            print('Actual AppAPI process observation: ' + json.dumps({'image': image['id'], 'method': provenance,
                'returned': observed['returned'], 'child_started': observed['child'] is not None,
                'noisy': noisy, 'requested_exit': exit_code}), flush=True)
            return observed, output
        finally:
            previous = sys.exc_info()[1]
            try:
                if identity:
                    state = self.verify(identity, owner, project)
                    if state.get('Running'):
                        self.command(['docker', 'stop', '--timeout', '5', identity])
                if resource_record.is_file():
                    from cleanup_runtime import clean_image_record
                    clean_image_record(resource_record, owner)
            except Exception as error:
                original = str(previous) + '\n' if previous else ''
                raise AssertionError(original + 'Owned AppAPI process cleanup failed: ' + str(error)) from error

    def assert_child(self, observed, output):
        child = observed.get('child')
        if not isinstance(child, dict):
            raise AssertionError('The actual AppAPI method completed without starting its console.php child.\n' + output)
        if child.get('args') != ARGUMENTS or child.get('directory') != '/tmp/occ-fixture':
            raise AssertionError('The actual AppAPI child received altered literal arguments or working directory')
        binary = Path(child.get('php_binary', '')).name
        if not binary.startswith('php') or 'fpm' in binary:
            raise AssertionError('The actual AppAPI child did not use a PHP CLI binary')
        if observed.get('protocol') == 'asynchronous-launch':
            if observed.get('returned_before_release') is not True or observed.get('blocked_child') is not True:
                raise AssertionError('The legacy AppAPI method did not return before its independently released child')
            if observed.get('child_exit') != child.get('requested_exit'):
                raise AssertionError('The legacy AppAPI child did not reach its requested actual exit status')
        elif observed.get('protocol') != 'synchronous-result':
            raise AssertionError('The actual AppAPI result has an unreviewed process protocol')

    def arguments(self):
        observed, output = self.invoke()
        self.assert_child(observed, output)
        if observed.get('returned') is not True:
            raise AssertionError('The real AppAPI method rejected a successful child.\n' + output)
        return (7 if observed.get('protocol') == 'asynchronous-launch' else 5), []

    def nonzero(self):
        observed, output = self.invoke(exit_code=13)
        self.assert_child(observed, output)
        if observed.get('protocol') == 'asynchronous-launch':
            if observed.get('returned') is not True or observed.get('child_exit') != 13:
                raise AssertionError('The legacy AppAPI launch did not preserve its later failing child exit')
            return 8, []
        if observed.get('returned') is not False or observed['child'].get('requested_exit') != 13:
            raise AssertionError('The real AppAPI method did not propagate the nonzero child outcome')
        if not any('Return code: 13' in row.get('message', '') for row in observed.get('logs', [])):
            raise AssertionError('The actual AppAPI logger did not record the child exit code')
        return 6, []

    def stderr(self):
        observed, output = self.invoke(noisy=True)
        self.assert_child(observed, output)
        if observed.get('protocol') == 'asynchronous-launch':
            child = observed['child']
            if (observed.get('returned') is not True or child.get('stderr_attempted_bytes') != 88 * 1024
                    or child.get('stderr_sha256') != hashlib.sha256(b'E' * (88 * 1024)).hexdigest()
                    or observed.get('child_exit') != 0):
                raise AssertionError('The legacy AppAPI child did not finish its real 88KB stderr attempt')
            return 8, []
        if observed.get('returned') is not True or not any('E' * (88 * 1024) in row.get('message', '') for row in observed.get('logs', [])):
            raise AssertionError('The actual AppAPI method did not collect the complete 88KB child stderr')
        return 6, []


def build_cases(options):
    from appapi_patch_contract import fixture_path, manifest
    selected = regression.inside_root((options.product_root or TEST_ROOT) / 'tests/appapi_process_contract.py',
                                      (options.product_root or TEST_ROOT).resolve())
    captured = selected.read_bytes()
    spec = importlib.util.spec_from_file_location('selected_appapi_process_contract', selected)
    module = importlib.util.module_from_spec(spec)
    exec(compile(captured, str(selected), 'exec'), module.__dict__)
    module.ROOT = TEST_ROOT
    fixture = module.ProcessFixture(options)
    definition = Path(__file__).read_text() + captured.decode() + fixture.image + ''.join((TEST_ROOT / name).read_text() for name in
        ('tests/image_docker.py', 'tests/owned_compose.py', 'tests/cleanup_runtime.py'))
    actions = (('arguments', 'arguments'), ('nonzero-exit', 'nonzero'), ('noisy-stderr', 'stderr'))
    cases = [Case('appapi.process.' + name, getattr(fixture, method), definition=definition + name,
                  requires=('build.current-images',))
             for name, method in actions]
    rows = [row for row in manifest() if row['kind'] == 'service' and row['id'] in ('stable30', 'stable35')]
    if {row['id'] for row in rows} != {'stable30', 'stable35'}:
        raise AssertionError('The process protocol regression requires both recorded official caller variants')
    for row in rows:
        protocol = module.ProcessFixture(options)
        protocol.source_row = row
        protocol.variant += ':' + row['id']
        source_definition = definition + fixture_path(row['fixture']).read_text() + protocol.patch.read_text() + json.dumps(row, sort_keys=True)
        cases.extend(Case('appapi.process.' + row['id'] + '.' + name, getattr(protocol, method),
                          definition=source_definition + name) for name, method in actions)
    return cases


if __name__ == '__main__':
    raise SystemExit(regression.main(['--suite', 'appapi-process', *sys.argv[1:]]))

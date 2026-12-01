"""Run actual Office bootstrap process handling in its non-root PHP runtime."""
import hashlib
import json
import os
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

PROBE = r'''<?php
declare(strict_types=1);
if (posix_geteuid() === 0) { throw new RuntimeException('The process fixture requires a non-root user'); }
$source = file_get_contents(__DIR__ . '/office-bootstrap.php');
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
if (hash('sha256', $source) !== $request['source_sha256']) {
    throw new RuntimeException('The selected Office source differs from its captured bytes');
}
$boundary = strpos($source, "// Nextcloud's log file on to the container log");
if ($boundary === false) { throw new RuntimeException('The selected Office source has no function boundary'); }
$functions = substr($source, 0, $boundary);
$functions = str_replace("['php', '/app/occ']", '[PHP_BINARY, __DIR__ . "/occ.php"]', $functions, $count);
if ($count !== 1) { throw new RuntimeException('The selected source has no unique occ endpoint'); }
file_put_contents(__DIR__ . '/office-functions.php', $functions);
require __DIR__ . '/office-functions.php';
echo 'OFFICE_METHOD_REACHED=' . json_encode(['source_sha256' => $request['source_sha256'],
    'source' => __DIR__ . '/office-bootstrap.php', 'uid' => posix_geteuid(),
    'php_binary' => PHP_BINARY, 'php_version' => PHP_VERSION], JSON_THROW_ON_ERROR) . "\n";
flush();
$observations = [];
foreach ([['exit' => 0, 'noisy' => false], ['exit' => 17, 'noisy' => false],
          ['exit' => 0, 'noisy' => true]] as $variant) {
    foreach (['child.started', 'watcher.pid'] as $file) {
        if (is_file(__DIR__ . '/' . $file)) { unlink(__DIR__ . '/' . $file); }
    }
    file_put_contents(__DIR__ . '/variant.json', json_encode($variant, JSON_THROW_ON_ERROR));
    $watcher = proc_open([PHP_BINARY, __DIR__ . '/watcher.php'],
        [0 => ['file', '/dev/null', 'r'], 1 => ['file', '/dev/null', 'w'], 2 => STDERR], $pipes);
    if (!is_resource($watcher)) { throw new RuntimeException('The isolated watcher did not start'); }
    $bootstrapBackgroundProcesses = [$watcher];
    $unregistered = proc_open([PHP_BINARY, '-r', 'exit(31);'],
        [0 => ['file', '/dev/null', 'r'], 1 => ['file', '/dev/null', 'w'], 2 => STDERR], $callerPipes);
    if (!is_resource($unregistered)) { throw new RuntimeException('The caller-owned child did not start'); }
    [$code, $stdout, $stderr] = runOcc($request['args']);
    clearstatcache();
    $pid = (int)file_get_contents(__DIR__ . '/watcher.pid');
    $registeredRemains = is_file('/proc/' . $pid . '/status');
    $callerCode = proc_close($unregistered);
    $observations[] = ['variant' => $variant, 'code' => $code,
        'stdout' => $stdout, 'stderr' => $stderr, 'watcher_pid' => $pid,
        'registered_remains' => $registeredRemains, 'caller_code' => $callerCode,
        'background_count' => count($bootstrapBackgroundProcesses)];
    if (is_resource($watcher)) { proc_close($watcher); }
    $bootstrapBackgroundProcesses = [];
}
echo 'OFFICE_PROCESS_RESULT=' . json_encode($observations, JSON_THROW_ON_ERROR) . "\n";
'''

WATCHER = r'''<?php
file_put_contents(__DIR__ . '/watcher.pid', (string)getmypid());
$deadline = hrtime(true) + 10_000_000_000;
do {
    clearstatcache();
    if (is_file(__DIR__ . '/child.started')) { exit(23); }
    if (hrtime(true) >= $deadline) { throw new RuntimeException('The synchronous child did not start'); }
    usleep(1000);
} while (true);
'''

OCC = r'''<?php
$request = json_decode(file_get_contents(__DIR__ . '/request.json'), true, 512, JSON_THROW_ON_ERROR);
$variant = json_decode(file_get_contents(__DIR__ . '/variant.json'), true, 512, JSON_THROW_ON_ERROR);
file_put_contents(__DIR__ . '/child.started', 'started');
$deadline = hrtime(true) + 10_000_000_000;
do {
    clearstatcache();
    if (is_file(__DIR__ . '/watcher.pid')) {
        $pid = (int)file_get_contents(__DIR__ . '/watcher.pid');
        if ($pid > 1) {
            $path = '/proc/' . $pid . '/status';
            $status = @file_get_contents($path);
            if ($status === false) {
                clearstatcache();
                if (!is_file($path)) { break; }
                throw new RuntimeException('The isolated watcher status was unreadable');
            }
            if (preg_match('/^State:\s+Z/m', $status)) { break; }
        }
    }
    if (hrtime(true) >= $deadline) { throw new RuntimeException('The registered watcher did not exit'); }
    usleep(1000);
} while (true);
echo json_encode(array_slice($argv, 1), JSON_THROW_ON_ERROR);
fwrite(STDERR, $variant['noisy'] ? str_repeat('E', 88 * 1024) : 'complete stderr');
exit($variant['exit']);
'''


class OfficeFixture(ProcessFixture):
    def __init__(self, options, source):
        super().__init__(options)
        self.source = source
        self.variant = 'office-process:' + self.image

    def run(self):
        from cleanup_runtime import clean_image_record
        from appapi_process_contract import ARGUMENTS
        owner = self.owner()
        suffix = hashlib.sha256((owner + self.variant).encode()).hexdigest()[:16]
        project = 'nextcloud-image-' + suffix
        record = TEST_ROOT / '.test-results' / ('image-resources-' + suffix + '.json')
        identity = None
        try:
            identity = self.helper(owner, 'create', '--pull=never', '--init', '--network', 'none',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--memory', '256m',
                '--pids-limit', '64', '--entrypoint', '/usr/bin/php', self.image, '/tmp/office-process/probe.php')
            self.verify(identity, owner, project)
            with tempfile.TemporaryDirectory(prefix='office-process-', dir=TEST_ROOT / '.test-results') as folder:
                directory = Path(folder) / 'office-process'
                directory.mkdir(mode=0o777)
                directory.chmod(0o777)
                files = {'probe.php': PROBE.encode(), 'watcher.php': WATCHER.encode(), 'occ.php': OCC.encode(),
                         'office-bootstrap.php': self.source,
                         'request.json': json.dumps({'source_sha256': hashlib.sha256(self.source).hexdigest(),
                                                    'args': ARGUMENTS}).encode()}
                for name, content in files.items():
                    path = directory / name
                    path.write_bytes(content)
                    path.chmod(0o644)
                self.helper(owner, 'cp', str(directory), identity + ':/tmp/office-process')
            self.helper(owner, 'start', '--attach', identity)
            state = self.verify(identity, owner, project)
            observed = subprocess.run([sys.executable, str(TEST_ROOT / 'tests/image_docker.py'), 'logs', identity],
                                      cwd=TEST_ROOT, env=self.environment(owner), capture_output=True, text=True, timeout=30)
            if observed.returncode:
                raise AssertionError('The actual Office process output was unavailable: ' + observed.stderr)
            output = observed.stdout + observed.stderr
            reached = [line.partition('=')[2] for line in output.splitlines() if line.startswith('OFFICE_METHOD_REACHED=')]
            completed = [line.partition('=')[2] for line in output.splitlines() if line.startswith('OFFICE_PROCESS_RESULT=')]
            if state.get('ExitCode') != 0 or len(reached) != 1 or len(completed) != 1:
                raise AssertionError('The actual Office process fixture failed before completion: ' + output)
            provenance, rows = json.loads(reached[0]), json.loads(completed[0])
            if provenance['source_sha256'] != hashlib.sha256(self.source).hexdigest() or provenance['uid'] == 0:
                raise AssertionError('The real process fixture did not execute the selected non-root Office source')
            if len(rows) != 3:
                raise AssertionError('The actual Office process fixture omitted a required scenario')
            problems = []
            for row in rows:
                variant = row['variant']
                expected_stderr = 'E' * (88 * 1024) if variant['noisy'] else 'complete stderr'
                if (row['code'] != variant['exit'] or json.loads(row['stdout']) != ARGUMENTS
                        or row['stderr'] != expected_stderr or row['caller_code'] != 31):
                    problems.append('The synchronous child exit, arguments, streams or caller-owned exit changed: ' + str(variant))
                if row['registered_remains'] or row['background_count'] != 0:
                    problems.append('The actual Office bootstrap left its registered background child unreaped: ' + str(variant))
            print('Actual Office process observation: ' + json.dumps({'source': provenance,
                'scenarios': [{name: value for name, value in row.items() if name not in ('stdout', 'stderr')}
                              for row in rows]}), flush=True)
            return 20, problems
        finally:
            if identity and record.is_file():
                clean_image_record(record, owner)


def build_cases(options):
    path = regression.inside_root(ROOT / SOURCE, ROOT.resolve())
    source = path.read_bytes()
    fixture = OfficeFixture(options, source)
    definition = json.dumps({'source_path': str(path), 'source_sha256': hashlib.sha256(source).hexdigest(),
        'test': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), 'image': fixture.image,
        'helpers': {name: hashlib.sha256((TEST_ROOT / 'tests' / name).read_bytes()).hexdigest()
                    for name in ('appapi_process_contract.py', 'image_docker.py', 'cleanup_runtime.py', 'owned_compose.py')}})
    return [Case('office.process.registered-background', fixture.run, definition=definition)]


if __name__ == '__main__':
    raise SystemExit(regression.main(['--suite', 'office-process', *sys.argv[1:]]))

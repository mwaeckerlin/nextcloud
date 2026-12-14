"""Exercise the shipped HaRP runtime and proxy with owned, isolated fixtures."""
import base64
import argparse
import atexit
import datetime
import hashlib
import http.client
import ipaddress
import inspect
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
import uuid

from regression_cycle import Case, write_atomic

TEST_ROOT = Path(__file__).resolve().parent.parent
ROOT = TEST_ROOT
SHARED_KEY = 'synthetic-harp-runtime-key-not-a-production-credential'
# the image the deployment test of AppAPI starts; it holds PyTorch, so the host pulls it before the run
# (RUNTIME_COUNTERPARTS of regression.py) and loads its uncompressed layers into the engine of the guest
DEPLOY_IMAGE = 'ghcr.io/nextcloud/test-deploy:release'
# the whole load, from its start, may take this long: the load took 116 seconds locally, and a test job ends after
# 20 minutes, so a hung load still ends with its diagnosis inside the job
DEPLOY_IMAGE_SECONDS = 900
# the port of the VM container that QEMU forwards to the engine of the guest (hostfwd of vm-launch.py)
GUEST_ENGINE_PORT = 2375
# the running or finished load of DEPLOY_IMAGE per VM container, in this process
DEPLOY_IMAGE_LOADS = {}


def stop_deploy_image_loads():
    """End every load still running when the process ends, such as after a range that stops at the private engine, so
    no `docker save` outlives the runner; a later run loads into a guest that does not hold the image again."""
    for result in DEPLOY_IMAGE_LOADS.values():
        if result['thread'].is_alive():
            result['stop']('the runner ended')
            result['thread'].join(30)


atexit.register(stop_deploy_image_loads)


def project_path(path):
    path = Path(path)
    if not path.resolve().is_relative_to(TEST_ROOT.resolve()):
        raise ValueError('The AppAPI fixture path must remain inside the project')
    return path


def source_path(path, root):
    resolved, root = Path(path).resolve(), Path(root).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('An AppAPI source resolves outside its selected project')
    if any(part in {'danger', 'secrets', '.aws', 'ansible-vault-password.txt'} or part.startswith('.env')
           for part in resolved.relative_to(root).parts) or resolved.suffix.lower() in {'.env', '.key', '.p12', '.pfx'}:
        raise ValueError('An AppAPI source resolves to protected credential material')
    return resolved


def run(command, timeout=60, environment=None, standard_input=None):
    result = subprocess.run(command, cwd=TEST_ROOT, env=environment, capture_output=True,
                            text=True, timeout=timeout, input=standard_input)
    if result.returncode:
        diagnostic = (result.stdout + result.stderr).replace(SHARED_KEY, '[SYNTHETIC-KEY]')
        raise AssertionError(f'{command[0]} returned {result.returncode}: {diagnostic}')
    return result.stdout.strip()


def container_logs(identity, lines, timestamps=False):
    result = subprocess.run(['docker', 'logs', *(['--timestamps'] if timestamps else []), '--tail', str(lines), identity],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise AssertionError('The owned container log could not be read: ' + result.stderr)
    return (result.stdout + result.stderr).replace(SHARED_KEY, '[SYNTHETIC-KEY]')


def guest_evidence(fixture, receipt, address):
    """What the failed callback configuration of the private guest leaves: the guest-state receipt, the end of the log
    of the private VM and of the observer, and the free memory of the host."""
    try:
        from media_runtime import memory_available
        lines = ['Guest-state receipt: ' + json.dumps(receipt) + ', expected dns_address ' + address,
                 'MemAvailable of the host at the failure: ' + memory_available()]
        # with the time of every line: a guest that stopped writing differs from one whose requests succeed quietly
        lines.append('Failure observed at ' + datetime.datetime.now(datetime.timezone.utc).isoformat()
                     + ', load of the host: ' + Path('/proc/loadavg').read_text().strip())
        for name in ('vm', 'observer'):
            # the state Docker keeps: a stopped, paused or restarted container ends its log as a frozen guest does
            lines.append('State of the ' + name + ': ' + run(['docker', 'inspect', '--format',
                '{{json .State}} {{.RestartCount}} {{index .Config.Labels "com.docker.compose.project"}}', fixture.container(name)[0]]))
            lines.append('End of the log of the ' + name + ':\n' + container_logs(fixture.container(name)[0], 80, timestamps=True))
        # the files the observer serves to the guest, with their sizes: the guest asks `/guest/nextcloud-host`
        lines.append('Files in /run/harp/metadata of the observer: ' + run(
            ['docker', 'exec', fixture.container('observer')[0], 'python3', '-c',
             'import os;d="/run/harp/metadata";print(sorted((n,os.stat(os.path.join(d,n)).st_size) for n in os.listdir(d)))']))
        return '\n'.join(lines)
    except Exception as error:
        return 'The evidence of the private guest could not be read: ' + repr(error)


def disk_lines(log):
    """The readings of the disk of the engine in the log of the private guest, the first and the last four, and the
    lines the guest wrote when it could not prepare that disk."""
    lines = log.splitlines()
    readings = [line for line in lines if 'APPAPI_GUEST_DISK' in line]
    if len(readings) > 8:
        readings = readings[:4] + ['...'] + readings[-4:]
    failed = next((index for index, line in enumerate(lines) if 'data disk of the guest could not be prepared' in line), None)
    return readings + (lines[failed:failed + 6] if failed is not None else [])


def nextcloud_log(identity, entries):
    """The messages of the last error and warning entries of nextcloud.log in the container."""
    code = ('foreach (array_slice(@file("/app/data/nextcloud.log") ?: [], -400) as $line) { $e = json_decode($line, true); '
            'if (is_array($e) && ($e["level"] ?? 0) >= 2) { echo ($e["app"] ?? "") . ": " . substr((string) ($e["message"] ?? ""), 0, 400) . "\\n"; } }')
    result = subprocess.run(['docker', 'exec', identity, 'php', '-r', code], capture_output=True, text=True, timeout=30)
    lines = (result.stdout or result.stderr).splitlines()[-entries:]
    return '\n'.join(lines).replace(SHARED_KEY, '[SYNTHETIC-KEY]')


def local_image(image):
    result = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        if 'no such image' in result.stderr.lower():
            return None
        raise AssertionError('The fixture image inspection failed: ' + result.stderr)
    return result.stdout.strip()


def validate_attachment(attachment):
    """Verify a retained E2E creator before changing its network attachment."""
    from media_runtime import read_fixture_state
    required = ('container', 'network', 'owner', 'project', 'context', 'state')
    if not isinstance(attachment, dict) or any(not isinstance(attachment.get(name), str) or not attachment[name] for name in required):
        raise ValueError('The retained AppAPI attachment has no complete creator record')
    context = project_path(attachment['context']).resolve()
    state = project_path(attachment['state']).resolve()
    results = (TEST_ROOT / '.test-results').resolve()
    if context.name != 'context.json' or state.name != 'state.sh' or context.parent != state.parent or context.parent.parent != results or not re.fullmatch(r'e2e-fixture-[a-f0-9]{12}', context.parent.name):
        raise ValueError('The AppAPI attachment must identify its journal-specific E2E context')
    for path in (context, state):
        if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022:
            raise ValueError('The retained AppAPI attachment context permits external writes')
    labels = json.loads(run(['docker', 'inspect', '--format', '{{json .Config.Labels}}', attachment['container']]))
    if labels.get('claude.machine-run') != attachment['owner'] or labels.get('com.docker.compose.project') != attachment['project']:
        raise AssertionError('The retained AppAPI attachment belongs to another creator')
    creator = json.loads(context.read_text())
    values = read_fixture_state(SimpleNamespace(state=state, directory=state.parent))
    if creator.get('owner') != attachment['owner'] or values['NEXTCLOUD_TEST_OWNER'] != attachment['owner'] or values['COMPOSE_PROJECT_NAME'] != attachment['project']:
        raise AssertionError('The retained AppAPI attachment differs from its E2E creator context')
    queue_owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE')
    if queue_owner and queue_owner != attachment['owner']:
        raise AssertionError('The retained AppAPI attachment belongs to another queue caller')
    if not queue_owner and not re.fullmatch(r'local-e2e-[a-f0-9]{32}', attachment['owner']):
        raise AssertionError('The retained AppAPI attachment requires its original queue caller')


class HarpFixture:
    def __init__(self, options):
        self.root = options.product_root.resolve() if options.product_root else TEST_ROOT
        if not any(self.root.is_relative_to(base) for base in (TEST_ROOT, Path('/tmp') / ('claude-' + str(os.getuid())))):
            raise ValueError('The selected AppAPI product source lies outside the project or scratchpad')
        journal = str(options.journal or TEST_ROOT / '.test-results/appapi-runtime.json')
        suffix = hashlib.sha256(journal.encode()).hexdigest()[:12]
        self.directory = project_path(TEST_ROOT / '.test-results' / ('appapi-fixture-' + suffix))
        self.state_file = project_path(self.directory / 'state.json')
        self.compose_file = project_path(self.directory / 'compose.json')
        self.fixture_sources = project_path(TEST_ROOT / 'tests/appapi')
        files = {name: {'sha256': hashlib.sha256(source_path(self.fixture_sources / name, TEST_ROOT).read_bytes()).hexdigest(),
                        'mode': source_path(self.fixture_sources / name, TEST_ROOT).stat().st_mode}
                 for name in ('Dockerfile.observer', 'observer.py', 'Dockerfile.vm', 'vm-launch.py', 'guest-init', 'build-initramfs.py')}
        self.observer_definition = hashlib.sha256(json.dumps(
            {name: files[name] for name in ('Dockerfile.observer', 'observer.py')}, sort_keys=True).encode()).hexdigest()
        self.vm_definition = hashlib.sha256(json.dumps(
            {**{name: files[name] for name in ('Dockerfile.vm', 'vm-launch.py', 'guest-init', 'build-initramfs.py')},
             'pull': True}, sort_keys=True).encode()).hexdigest()
        self.definition = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        self.queue_owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE', '')
        self._state = None
        self.project = 'nextcloud-appapi-' + suffix

    def product_definition(self, role):
        names = ['docker-compose.yml', 'docker-compose.appapi.remote.yml',
                 'appapi-harp/docker-compose.yml', 'appapi-harp/Dockerfile']
        if role == 'proxy':
            names.append('nginx/Dockerfile')
            directory = self.root / 'nginx/conf'
            source_path(directory, self.root)
            for current, subdirectories, filenames in os.walk(directory):
                for name in subdirectories:
                    source_path(Path(current) / name, self.root)
                names.extend(str((Path(current) / name).relative_to(self.root)) for name in sorted(filenames))
        elif role != 'harp':
            raise ValueError('The AppAPI test requested an unknown product role')
        captured = {}
        for name in names:
            path = source_path(self.root / name, self.root)
            captured[name] = {'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'mode': path.stat().st_mode}
        return hashlib.sha256(json.dumps(captured, sort_keys=True).encode()).hexdigest()

    @property
    def state(self):
        if self._state is None:
            path = project_path(self.state_file)
            self._state = json.loads(path.read_text()) if path.is_file() else {
                'project': self.project, 'definition': self.definition}
            if not isinstance(self._state, dict) or self._state.get('project') != self.project:
                raise ValueError('The retained AppAPI fixture state identifies another project')
        return self._state

    @property
    def owner(self):
        if self.queue_owner:
            return self.queue_owner
        creator = self.state.get('local_creator')
        if creator is None:
            creator = {'id': 'local-appapi-' + uuid.uuid4().hex, 'uid': os.getuid()}
            self.state['local_creator'] = creator
        if not isinstance(creator, dict) or creator.get('uid') != os.getuid() or not re.fullmatch(r'local-appapi-[a-f0-9]{32}', creator.get('id', '')):
            raise ValueError('The retained local test creator does not identify this user')
        return creator['id']

    def save(self):
        write_atomic(project_path(self.state_file), self.state)

    def compose(self, *arguments, timeout=60):
        return run(['docker', 'compose', '--project-directory', str(TEST_ROOT),
                    '--project-name', self.state['project'], '-f', str(self.compose_file),
                    *arguments], timeout=timeout)

    def container(self, service):
        identity = self.compose('ps', '--all', '--quiet', service)
        if not identity or '\n' in identity:
            raise AssertionError('The owned fixture has no unique ' + service + ' container')
        labels = json.loads(run(['docker', 'inspect', '--format', '{{json .Config.Labels}}', identity]))
        if labels.get('com.docker.compose.project') != self.state['project'] or labels.get('claude.machine-run') != self.owner:
            raise AssertionError('The fixture container has another owner')
        actual = json.loads(run(['docker', 'inspect', '--format',
            '{"State":{{json .State}},"NetworkSettings":{{json .NetworkSettings}},"Image":{{json .Image}}}', identity]))
        return identity, actual

    def lifecycle_owner(self):
        project = self.state['project']
        rows = run(['docker', 'ps', '--all', '--filter', 'label=com.docker.compose.project=' + project,
                    '--format', '{"id":{{json .ID}},"owner":{{json (.Label "claude.machine-run")}}}'])
        for row in rows.splitlines():
            if json.loads(row).get('owner') != self.owner:
                raise AssertionError('An existing fixture container belongs to another caller')
        for resource in ('volume', 'network'):
            names = run(['docker', resource, 'ls', '--filter', 'label=com.docker.compose.project=' + project,
                         '--format', '{{.Name}}'])
            for name in names.splitlines():
                labels = json.loads(run(['docker', resource, 'inspect', '--format', '{{json .Labels}}', name]))
                if not labels or labels.get('claude.machine-run') != self.owner:
                    raise AssertionError('An existing fixture ' + resource + ' belongs to another caller')

    def recorded(self):
        if not self.queue_owner:
            return
        base = Path.home() / '.claude/locks/runs'
        path = base / (re.sub('[^A-Za-z0-9._-]', '_', self.owner) + '.json')
        if not path.resolve().is_relative_to((Path.home() / '.claude').resolve()):
            raise AssertionError('The queue record resolves outside its permitted directory')
        deadline = time.monotonic() + 50
        while True:
            if path.is_file():
                record = json.loads(path.read_text())
                if record.get('who') == self.owner and self.state['project'] in record.get('projects', []):
                    return
            if time.monotonic() >= deadline:
                break
            time.sleep(1)
        raise AssertionError('The queue did not record the attributed fixture before startup')

    def render_source(self):
        environment = {'PATH': os.environ.get('PATH', os.defpath),
                       'HOME': str(self.directory), 'HOST': 'cloud.example.test', 'WEBROOT': '',
                       'PROTOCOL': 'http', 'NEXTCLOUD_DB_PASSWORD': 'synthetic-db-password',
                       'NEXTCLOUD_ADMIN_PASSWORD': 'synthetic-admin-password',
                       'NEXTCLOUD_SIGNALING_SECRET': 's' * 64,
                       'NEXTCLOUD_TURN_SECRET': 't' * 64, 'NEXTCLOUD_HARP_SECRET': SHARED_KEY,
                       'APPAPI_FRP_BIND_ADDRESS': '127.0.0.1', 'APPAPI_FRP_PORT': '0'}
        empty = self.directory / 'fixture.env'
        empty.write_text('')
        result = run(['docker', 'compose', '--env-file', str(empty), '-f', str(self.root / 'docker-compose.yml'),
                      '-f', str(self.root / 'docker-compose.appapi.remote.yml'),
                      '--profile', 'appapi', 'config', '--no-env-resolution', '--format', 'json'],
                     environment=environment)
        source = json.loads(result)
        harp = source['services']['appapi-harp']
        if harp.get('user') != '65532:65532' or not harp.get('read_only'):
            raise AssertionError('The shipped HaRP runtime must run non-root with a read-only root filesystem')
        if any(volume.get('type') == 'bind' for volume in harp.get('volumes', [])):
            raise AssertionError('The runtime test never inherits a host bind mount')
        secret = self.directory / 'shared-key'
        secret.write_text(SHARED_KEY)
        secret.chmod(0o644)
        base_image = run(['docker', 'image', 'inspect', '--format', '{{.Id}}', harp['image']])
        observer_suffix = hashlib.sha256((self.observer_definition + base_image).encode()).hexdigest()[:12]
        vm_suffix = hashlib.sha256((self.vm_definition + base_image).encode()).hexdigest()[:12]
        observer_image = 'mwaeckerlin/nextcloud:appapi-observer-test-' + observer_suffix
        vm_image = 'mwaeckerlin/nextcloud:appapi-vm-test-' + vm_suffix
        labels = {'claude.machine-run': self.owner}
        harp.pop('profiles', None)
        harp.pop('build', None)
        harp.pop('depends_on', None)
        harp['networks'] = ['fixture']
        harp['labels'] = labels
        harp['volumes'] = ['harp-certs:/certs']
        harp['environment']['NC_INSTANCE_URL'] = 'http://observer:8088'
        harp['environment']['HP_VERBOSE_START'] = '0'
        harp['environment']['HP_EXAPP_BIND_MOUNTS_DISABLED'] = 'true'
        harp['restart'] = 'no'
        harp['mem_limit'] = '256m'
        proxy = {'image': source['services']['nextcloud-nginx']['image'],
                 'environment': {'APPAPI_HARP_HOST': 'appapi-harp', 'WEBROOT': ''},
                 'labels': labels, 'networks': ['fixture'], 'mem_limit': '256m',
                 'ports': [{'target': 8080, 'published': '0', 'host_ip': '127.0.0.1'}]}
        observer = {'image': observer_image, 'build': {'context': str(self.fixture_sources), 'dockerfile': 'Dockerfile.observer'},
                    'user': '65532:65532', 'read_only': True, 'labels': labels,
                    'cap_drop': ['ALL'], 'security_opt': ['no-new-privileges:true'],
                    'tmpfs': ['/run/harp:uid=65532,gid=65532,mode=0700'], 'mem_limit': '128m',
                    'ports': [{'target': 8088, 'published': '0', 'host_ip': '127.0.0.1'}],
                    'networks': ['fixture']}
        self.state['images'] = {'observer': observer_image, 'vm': vm_image}
        configuration = {'services': {'appapi-harp': harp, 'proxy': proxy, 'observer': observer},
                         'volumes': {'harp-certs': {'labels': labels}},
                         # docker connect --ip (the selected callback address of the legacy deployment) works only on a
                         # network with a configured subnet; the subnet derives from the owner so that fixtures do not collide
                         'networks': {'fixture': {'labels': labels, 'ipam': {'config': [{
                             'subnet': '10.201.' + str(int(hashlib.sha256(self.owner.encode()).hexdigest()[:4], 16) % 256) + '.0/24'}]}}},
                         'secrets': {'nextcloud_harp_secret': {'file': str(secret)}}}
        base_definition = hashlib.sha256(json.dumps(configuration, sort_keys=True).encode()).hexdigest()
        unchanged = self.state.get('base_definition') == base_definition and self.compose_file.is_file()
        if not unchanged:
            if self.compose_file.is_file():
                previous = json.loads(project_path(self.compose_file).read_text())
                for name in previous.get('volumes', {}):
                    if re.fullmatch(r'vm-disk-[a-f0-9]{12}', name):
                        configuration['volumes'][name] = {'labels': labels}
            write_atomic(self.compose_file, configuration)
        self.state['base_definition'] = base_definition
        self.save()
        return unchanged

    def startup(self):
        self.lifecycle_owner()
        project_path(self.directory).mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        unchanged = self.render_source()
        if unchanged and self.state.get('owner') == self.owner:
            try:
                ready = all(self.container(service)[1]['State']['Running'] for service in ('appapi-harp', 'proxy', 'observer'))
            except AssertionError:
                ready = False
            if ready:
                self.healthy()
                return 1, []
        self.ensure_image('observer')
        self.compose('create', '--no-build', timeout=120)
        self.recorded()
        for service in ('appapi-harp', 'proxy', 'observer'):
            self.container(service)
        self.compose('start', timeout=120)
        self.healthy()
        proxy = self.container('proxy')[1]
        bindings = proxy['NetworkSettings']['Ports']['8080/tcp']
        if len(bindings) != 1 or bindings[0]['HostIp'] != '127.0.0.1':
            raise AssertionError('The proxy test port must bind only to loopback')
        self.state['url'] = 'http://127.0.0.1:' + bindings[0]['HostPort']
        observer = self.container('observer')[1]
        metadata_bindings = observer['NetworkSettings']['Ports']['8088/tcp']
        if len(metadata_bindings) != 1 or metadata_bindings[0]['HostIp'] != '127.0.0.1':
            raise AssertionError('The synthetic metadata port must bind only to loopback')
        self.state['metadata_url'] = 'http://127.0.0.1:' + metadata_bindings[0]['HostPort']
        self.state['owner'] = self.owner
        self.save()
        print('HaRP fixture is healthy with its native health check', flush=True)
        return 4, []

    def ensure_image(self, service):
        image = self.state['images'][service]
        if not local_image(image):
            self.compose('build', *(['--pull'] if service == 'vm' else []), service, timeout=900)
        identity = run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image])
        self.state.setdefault('image_ids', {})[service] = identity
        self.save()
        return identity

    def healthy(self):
        deadline = time.monotonic() + 180
        while True:
            identity, actual = self.container('appapi-harp')
            state = actual['State']
            if state.get('Health', {}).get('Status') == 'healthy' and state.get('Running') and not state.get('Paused'):
                return
            if state.get('Status') in ('exited', 'dead'):
                logs = container_logs(identity, 80)
                raise AssertionError('HaRP exited during startup: ' + logs.replace(SHARED_KEY, '[SYNTHETIC-KEY]'))
            if time.monotonic() >= deadline:
                break
            time.sleep(2)
        raise AssertionError('HaRP did not pass its native health check before the startup deadline')

    def request(self, path, key=None, headers=None, method='GET', body=None):
        request_headers = dict(headers or {})
        if key is not None:
            request_headers['harp-shared-key'] = key
        content = json.dumps(body).encode() if body is not None else None
        if content is not None:
            request_headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.state['url'] + path, data=content,
                                         headers=request_headers, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as error:
            response = error
        return response.status, response.read()

    def publish_metadata(self, name, content):
        if name not in {'frpc.toml', 'client.crt', 'client.key', 'ca.crt', 'nextcloud-host', 'legacy-engine'}:
            raise ValueError('The AppAPI bootstrap resource has an unknown destination')
        identity, _ = self.container('observer')
        run(['docker', 'exec', '-i', identity, 'python3', '-c',
             '__import__("pathlib").Path(__import__("sys").argv[1]).write_text(__import__("sys").stdin.read())',
             '/run/harp/metadata/' + name], standard_input=content)

    def authentication(self):
        for key in (None, 'wrong-synthetic-key'):
            status, _ = self.request('/exapps/app_api/info', key)
            if status != 401:
                raise AssertionError('A missing or incorrect key reached the HaRP control API')
        status, payload = self.request('/exapps/app_api/info', SHARED_KEY)
        info = json.loads(payload)
        if status != 200 or not info.get('version') or info.get('docker') is not True:
            raise AssertionError('The correct key did not return actual HaRP control information')
        status, _ = self.request('/exapps/app_api/_ping', SHARED_KEY, {'docker-engine-port': '24000'})
        if status != 403:
            raise AssertionError('The remote HaRP configuration accepted an engine port outside its declared range')
        return 5, []

    @staticmethod
    def app_headers():
        return {'ex-app-id': 'fixture', 'ex-app-version': '1.0.0',
                'ex-app-host': 'observer', 'ex-app-port': '8088',
                'authorization-app-api': 'synthetic-signed-request'}

    def routing(self):
        nonce = uuid.uuid4().hex
        status, payload = self.request('/exapps/fixture/echo?nonce=' + nonce,
                                       SHARED_KEY, self.app_headers())
        if status != 200:
            raise AssertionError('The signed request did not reach the echo target: HTTP ' + str(status))
        observed = json.loads(payload)
        headers = {key.lower(): value for key, value in observed['headers'].items()}
        if observed['path'] != '/echo?nonce=' + nonce:
            raise AssertionError('The proxy changed the ExApp path or query string')
        if 'harp-shared-key' in headers:
            raise AssertionError('HaRP forwarded its administrative key to an ExApp')
        if headers.get('authorization-app-api') != 'synthetic-signed-request':
            raise AssertionError('The ExApp request lost its AppAPI authorization')
        return 4, []

    def websocket(self):
        address = urllib.parse.urlsplit(self.state['url'])
        key = base64.b64encode(os.urandom(16)).decode()
        headers = self.app_headers() | {'harp-shared-key': SHARED_KEY,
                    'Host': 'cloud.example.test', 'Upgrade': 'websocket', 'Connection': 'Upgrade',
                    'Sec-WebSocket-Key': key, 'Sec-WebSocket-Version': '13'}
        with socket.create_connection((address.hostname, address.port), timeout=20) as connection:
            request = 'GET /exapps/fixture/ws HTTP/1.1\r\n' + ''.join(name + ': ' + value + '\r\n' for name, value in headers.items()) + '\r\n'
            connection.sendall(request.encode())
            stream = connection.makefile('rb')
            status = stream.readline().decode().strip()
            received = {}
            while line := stream.readline():
                if line == b'\r\n':
                    break
                name, value = line.decode().split(':', 1)
                received[name.lower()] = value.strip()
            expected = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            if ' 101 ' not in status or received.get('sec-websocket-accept') != expected:
                raise AssertionError('NGINX and HaRP did not complete the WebSocket upgrade: ' + status)
            payload = uuid.uuid4().hex.encode()
            mask = os.urandom(4)
            connection.sendall(bytes((0x81, 0x80 | len(payload))) + mask + bytes(value ^ mask[index % 4] for index, value in enumerate(payload)))
            first, length = stream.read(2)
            echoed = stream.read(length)
            if first != 0x81 or echoed != payload:
                raise AssertionError('The upgraded connection did not echo the actual WebSocket frame')
        return 2, []

    def certificates(self):
        identity, _ = self.container('appapi-harp')
        def certificate_volume(container):
            mounts = json.loads(run(['docker', 'inspect', '--format', '{{json .Mounts}}', container]))
            volumes = [mount['Name'] for mount in mounts if mount.get('Type') == 'volume'
                       and mount.get('Destination') == '/certs' and mount.get('Name')]
            if len(volumes) != 1:
                raise AssertionError('The owned HaRP container has no unique persistent certificate volume')
            labels = json.loads(run(['docker', 'volume', 'inspect', '--format', '{{json .Labels}}', volumes[0]])) or {}
            if labels.get('claude.machine-run') != self.owner or labels.get('com.docker.compose.project') != self.project:
                raise AssertionError('The HaRP certificate volume belongs to another caller or project')
            return volumes[0]

        volume = certificate_volume(identity)
        certificates = ('ca.crt', 'client.crt', 'client.key')
        before = {}
        for name in certificates:
            destination = project_path(self.directory / ('before-' + name))
            run(['docker', 'cp', identity + ':/certs/frp/' + name, str(destination)])
            before[name] = hashlib.sha256(destination.read_bytes()).hexdigest()
        self.compose('stop', 'appapi-harp', timeout=90)
        self.compose('create', '--no-build', '--force-recreate', 'appapi-harp', timeout=120)
        replacement, actual = self.container('appapi-harp')
        if replacement == identity or actual['State'].get('Running'):
            raise AssertionError('The HaRP persistence test requires a new, stopped and attributed container')
        if certificate_volume(replacement) != volume:
            raise AssertionError('Replacing HaRP changed its owned persistent certificate volume')
        self.recorded()
        self.compose('start', 'appapi-harp', timeout=90)
        self.healthy()
        if self.container('appapi-harp')[0] != replacement:
            raise AssertionError('The replaced HaRP container changed during its startup')
        for name in certificates:
            after = project_path(self.directory / ('after-' + name))
            run(['docker', 'cp', replacement + ':/certs/frp/' + name, str(after)])
            if hashlib.sha256(after.read_bytes()).hexdigest() != before[name]:
                raise AssertionError('Replacing HaRP changed the persistent certificate resource ' + name)
        return len(certificates) + 2, []

    def vm_engine(self):
        self.healthy()
        self.state['host_runtime_observation'] = json.loads(run(['docker', 'info', '--format',
            '{"runtimes":{{json .Runtimes}},"securityOptions":{{json .SecurityOptions}}}']))
        self.save()
        existing_vm = self.compose('ps', '--all', '--quiet', 'vm') if 'vm' in json.loads(project_path(self.compose_file).read_text())['services'] else ''
        current_vm_image = local_image(self.state['images']['vm']) if existing_vm else None
        if existing_vm and self.state.get('engine_port') == 24001 and self.container('vm')[1]['Image'] == current_vm_image:
            status, payload = self.request('/exapps/app_api/_ping', SHARED_KEY,
                                           {'docker-engine-port': '24001'})
            if status == 200 and payload == b'OK':
                return 1, []
        configuration = json.loads(project_path(self.compose_file).read_text())
        harp_id, harp = self.container('appapi-harp')
        observer_id, observer = self.container('observer')
        harp_ip = next(iter(harp['NetworkSettings']['Networks'].values()))['IPAddress']
        observer_ip = next(iter(observer['NetworkSettings']['Networks'].values()))['IPAddress']
        for value in (harp_ip, observer_ip):
            if not ipaddress.ip_address(value).is_private:
                raise AssertionError('The fixture metadata and FRP addresses must remain private')
        metadata = self.directory / 'metadata'
        metadata.mkdir(exist_ok=True)
        for name in ('client.crt', 'client.key', 'ca.crt'):
            run(['docker', 'cp', harp_id + ':/certs/frp/' + name, str(metadata / name)])
        text = ('serverAddr = ' + json.dumps(harp_ip) + '\nserverPort = 8782\nloginFailExit = false\n'
                'transport.tls.certFile = "/etc/frp/client.crt"\ntransport.tls.keyFile = "/etc/frp/client.key"\n'
                'transport.tls.trustedCaFile = "/etc/frp/ca.crt"\ntransport.tls.serverName = "harp.nc"\n'
                'metadatas.token = ' + json.dumps(SHARED_KEY) + '\n[[proxies]]\nname = "private-guest-engine"\n'
                'type = "tcp"\nremotePort = 24001\n[proxies.plugin]\ntype = "unix_domain_socket"\nunixPath = "/run/docker.sock"\n')
        (metadata / 'frpc.toml').write_text(text)
        for path in metadata.iterdir():
            path.chmod(0o644)
        for name in ('client.crt', 'client.key', 'ca.crt', 'frpc.toml'):
            self.publish_metadata(name, project_path(metadata / name).read_text())
        volume = 'vm-disk-' + self.state['images']['vm'].rsplit('-', 1)[1]
        configuration['volumes'][volume] = {'labels': {'claude.machine-run': self.owner}}
        configuration['services']['vm'] = {
            'image': self.state['images']['vm'],
            'build': {'context': str(self.fixture_sources), 'dockerfile': 'Dockerfile.vm'},
            'user': '65532:65532', 'read_only': True,
            'cap_drop': ['ALL'], 'security_opt': ['no-new-privileges:true'],
            # QEMU holds the 1024MiB of the guest plus its translation cache and its own memory: during the pull of the
            # deployment image it reached 1.29GB and the limit of 1280m killed it (kernel log, 2026-12-14)
            'mem_limit': '2048m', 'cpus': '2',
            'environment': {'APPAPI_VM_METADATA': 'http://' + observer_ip + ':8088'},
            'volumes': [volume + ':/data'], 'tmpfs': ['/tmp:uid=65532,gid=65532,mode=1777'],
            'networks': {'fixture': {'aliases': ['legacy-engine']}}, 'labels': {'claude.machine-run': self.owner}}
        write_atomic(self.compose_file, configuration)
        expected_image = self.ensure_image('vm')
        if existing_vm and self.container('vm')[1]['Image'] != expected_image:
            self.compose('stop', 'vm', timeout=60)
            self.compose('rm', '--force', 'vm', timeout=60)
        self.compose('create', '--no-build', 'vm', timeout=120)
        self.recorded()
        self.container('vm')
        self.compose('start', 'vm', timeout=120)
        deadline = time.monotonic() + 600
        while True:
            identity, actual = self.container('vm')
            state = actual['State']
            if state.get('Status') in ('exited', 'dead'):
                log = container_logs(identity, 100)
                raise AssertionError('The private VM ' + str(state['Status']) + ' with exit code '
                                     + str(state.get('ExitCode')) + ' during startup:\n'
                                     + log.replace(SHARED_KEY, '[SYNTHETIC-KEY]'))
            log = container_logs(identity, 100)
            if 'Launching initramfs emergency recovery shell.' in log.splitlines():
                raise AssertionError('The private VM guest entered the initramfs recovery shell:\n'
                                     + log.replace(SHARED_KEY, '[SYNTHETIC-KEY]'))
            try:
                status, payload = self.request('/exapps/app_api/_ping', SHARED_KEY,
                                                {'docker-engine-port': '24001'})
                if status == 200 and payload == b'OK':
                    identity, _ = self.container('vm')
                    security = json.loads(run(['docker', 'inspect', '--format',
                        '{"privileged":{{json .HostConfig.Privileged}},"capAdd":{{json .HostConfig.CapAdd}},"devices":{{json .HostConfig.Devices}},"user":{{json .Config.User}},"pidMode":{{json .HostConfig.PidMode}},"networkMode":{{json .HostConfig.NetworkMode}}}', identity]))
                    if security['privileged'] or security['capAdd'] or security['devices'] or security['user'] != '65532:65532' or security['pidMode'] == 'host' or security['networkMode'] == 'host':
                        raise AssertionError('The actual VM container has host rights or runs as root')
                    executable = run(['docker', 'exec', identity, 'python3', '-c',
                                      'print(__import__("os").readlink("/proc/1/exe"))'])
                    if not executable.endswith('/qemu-system-x86_64'):
                        raise AssertionError('The private engine fixture is not executing QEMU as its main process')
                    observations = container_logs(identity, 200)
                    kernel = re.findall(r'^APPAPI_GUEST_KERNEL=(.+)$', observations, re.MULTILINE)
                    daemon = re.findall(r'^APPAPI_GUEST_DOCKER=(.+)$', observations, re.MULTILINE)
                    if len(kernel) != 1 or len(daemon) != 1:
                        raise AssertionError('The private guest did not report its actual kernel and Docker version')
                    self.state['engine_port'] = 24001
                    self.state['guest_runtime_observation'] = {'kernel': kernel[0], 'docker': daemon[0],
                                                                'container': identity, 'main_executable': executable,
                                                                'security': security}
                    self.save()
                    print('The real Docker Engine in the software-emulated private VM answers through authenticated HaRP', flush=True)
                    # the load runs while the cases before the deployment test run; that test waits for its end
                    self.load_deploy_image()
                    return 2, []
            except (OSError, urllib.error.URLError):
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        identity, actual = self.container('vm')
        log = container_logs(identity, 100)
        raise AssertionError('The private VM engine did not become reachable through HaRP: ' + str(actual['State']['Status']) + '\n' + log.replace(SHARED_KEY, '[SYNTHETIC-KEY]'))

    def guest_engine(self):
        """The VM container and the address of its port 2375, which QEMU forwards to the engine of the private guest."""
        identity, actual = self.container('vm')
        address = next(iter(actual['NetworkSettings']['Networks'].values()))['IPAddress']
        if not ipaddress.ip_address(address).is_private:
            raise AssertionError('The engine of the private guest must have a private address')
        return identity, address

    def guest_holds_deploy_image(self, address):
        connection = http.client.HTTPConnection(address, GUEST_ENGINE_PORT, timeout=60)
        try:
            connection.request('GET', '/images/' + DEPLOY_IMAGE + '/json')
            response = connection.getresponse()
            response.read()
            return response.status == 200
        finally:
            connection.close()

    def load_deploy_image(self):
        """Start streaming `docker save` of the amd64 deployment image into POST /images/load of the engine of the guest,
        unless a load into this guest runs already or the guest holds the image, such as a retained VM. The host store
        keeps uncompressed layers, so the emulated guest unpacks no gzip. The whole load ends after DEPLOY_IMAGE_SECONDS:
        then `docker save` is killed and the connection to the guest is shut down."""
        identity, address = self.guest_engine()
        running = DEPLOY_IMAGE_LOADS.get(identity)
        if running and running['thread'].is_alive():
            return
        if self.guest_holds_deploy_image(address):
            return
        result = {'started': time.monotonic(), 'bytes': 0}
        lock = threading.Lock()
        processes = {}

        def stop(reason):
            with lock:
                result.setdefault('stopped', reason)
                if processes.get('save') and processes['save'].poll() is None:
                    processes['save'].kill()
                sock = getattr(processes.get('connection'), 'sock', None)
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        def load():
            timer = threading.Timer(DEPLOY_IMAGE_SECONDS, stop,
                                    ('the load did not end within ' + str(DEPLOY_IMAGE_SECONDS) + ' seconds',))
            timer.daemon = True
            timer.start()
            try:
                with lock:
                    if 'stopped' in result:
                        return
                    save = processes['save'] = subprocess.Popen(['docker', 'save', '--platform', 'linux/amd64', DEPLOY_IMAGE],
                                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    connection = processes['connection'] = http.client.HTTPConnection(address, GUEST_ENGINE_PORT,
                                                                                      timeout=DEPLOY_IMAGE_SECONDS)

                def body():
                    while chunk := save.stdout.read(1 << 20):
                        result['bytes'] += len(chunk)
                        yield chunk
                connection.request('POST', '/images/load?quiet=1', body=body(),
                                   headers={'Content-Type': 'application/x-tar'}, encode_chunked=True)
                response = connection.getresponse()
                result['status'] = response.status
                result['answer'] = response.read().decode('utf-8', 'replace')
            except Exception as error:
                result['error'] = repr(error)
            finally:
                timer.cancel()
                stop_save = processes.get('save')
                if processes.get('connection'):
                    processes['connection'].close()
                if stop_save:
                    if stop_save.poll() is None:
                        stop_save.kill()
                    stop_save.wait(timeout=60)
                    result['save'] = stop_save.returncode
                    result['save_error'] = stop_save.stderr.read().decode('utf-8', 'replace')[-1500:]
                result['seconds'] = time.monotonic() - result['started']

        result['stop'] = stop
        result['thread'] = threading.Thread(target=load, name='deploy-image-load', daemon=True)
        DEPLOY_IMAGE_LOADS[identity] = result
        result['thread'].start()
        print('The host loads ' + DEPLOY_IMAGE + ' into the engine of the private guest', flush=True)

    def deploy_image_ready(self):
        """Wait for the load of the deployment image into the guest, at most until DEPLOY_IMAGE_SECONDS after its start;
        a guest that already holds it, such as a retained VM in a later run, needs none, and one without a load gets it now.
        A load of this process that failed is reported, not repeated."""
        identity, address = self.guest_engine()
        if identity not in DEPLOY_IMAGE_LOADS:
            self.load_deploy_image()
        result = DEPLOY_IMAGE_LOADS.get(identity)
        if result is None:
            return 'already held by the engine of the guest'
        # the timer of the load stops it at its deadline; the 90 seconds let `docker save` and the socket end
        result['thread'].join(max(0, result['started'] + DEPLOY_IMAGE_SECONDS - time.monotonic()) + 90)
        answer = result.get('answer', '')
        if (result['thread'].is_alive() or result.get('stopped') or result.get('error') or result.get('status') != 200
                or result.get('save') != 0 or '"error"' in answer or 'Loaded image: ' + DEPLOY_IMAGE not in answer):
            raise AssertionError('The host could not load ' + DEPLOY_IMAGE + ' into the engine of the private guest within '
                                 + str(DEPLOY_IMAGE_SECONDS) + ' seconds: '
                                 + json.dumps({name: result.get(name) for name in
                                               ('stopped', 'status', 'error', 'save', 'save_error', 'bytes')})
                                 + '\nRunning: ' + str(result['thread'].is_alive())
                                 + '\nAnswer of the engine: ' + answer[-1500:] + '\nThe readings of its disk:\n'
                                 + '\n'.join(disk_lines(container_logs(identity, 5000))))
        if not self.guest_holds_deploy_image(address):
            raise AssertionError('The engine of the private guest confirmed the load of ' + DEPLOY_IMAGE + ' but does not hold it')
        return ('loaded by the host in ' + str(round(result['seconds'])) + ' seconds, '
                + str(result['bytes'] // 2 ** 20) + ' MiB')

    def cleanup(self):
        self.lifecycle_owner()
        if self.compose_file.is_file():
            for attachment in list(self.state.get('attachments', [])):
                identity, network = attachment['container'], attachment['network']
                validate_attachment(attachment)
                networks = json.loads(run(['docker', 'inspect', '--format', '{{json .NetworkSettings.Networks}}', identity]))
                if network in networks:
                    run(['docker', 'network', 'disconnect', network, identity])
                self.state['attachments'].remove(attachment)
                self.save()
            self.compose('down', '--volumes', '--remove-orphans', timeout=120)
            for kind in ('container', 'volume', 'network'):
                command = ['docker', 'ps', '--all'] if kind == 'container' else ['docker', kind, 'ls']
                remaining = run([*command, '--filter', 'label=com.docker.compose.project=' + self.state['project'],
                                 '--format', '{{.ID}}' if kind != 'volume' else '{{.Name}}'])
                if remaining:
                    raise AssertionError('Owned AppAPI fixture ' + kind + ' resources remain after cleanup: ' + remaining)
            self.state['cleaned'] = True
            self.save()
        return 1, []


class TestDeploy:
    def __init__(self, options):
        self.fixture = HarpFixture(options)
        from e2e_cases import ShellJourney
        self.journey = ShellJourney(options)

    def settings(self):
        from media_runtime import read_fixture_state
        return read_fixture_state(self.journey)

    def target(self, project, service, owner):
        identity = run(['docker', 'ps', '--all', '--filter', 'label=com.docker.compose.project=' + project,
                        '--filter', 'label=com.docker.compose.service=' + service, '--format', '{{.ID}}'])
        if not identity or '\n' in identity:
            raise AssertionError('The real Nextcloud fixture has no unique ' + service)
        labels = json.loads(run(['docker', 'inspect', '--format', '{{json .Config.Labels}}', identity]))
        if labels.get('claude.machine-run') != owner or labels.get('com.docker.compose.project') != project:
            raise AssertionError('The Nextcloud fixture belongs to another queue caller')
        return identity

    def client_protocol(self, php, legacy=False):
        probe = r'''
define('OC_CONSOLE', true);
require '/app/lib/base.php';
\OC_App::loadApp('app_api');
$actions = \OC::$server->get(\OCA\AppAPI\DeployActions\DockerActions::class);
$daemon = new \OCA\AppAPI\Db\DaemonConfig([
    'name' => 'isolated-protocol-probe', 'display_name' => 'Isolated protocol probe',
    'accepts_deploy_id' => 'docker-install', 'protocol' => 'http', 'host' => 'appapi-harp:8780',
    'deploy_config' => __DEPLOY_CONFIG__,
]);
$url = $actions->buildDockerUrl($daemon);
$source = (new \ReflectionClass($actions))->getFileName();
$result = ['docker_url' => $url, 'source' => $source, 'source_sha256' => hash_file('sha256', $source),
    'auth_user' => $actions::APP_API_HAPROXY_USER];
if ($url === 'http://appapi-harp:8780') {
    $result['free_port'] = \OC::$server->get(\OCA\AppAPI\Service\ExAppService::class)->getExAppFreePort();
}
echo 'APPAPI_DEPLOY_PROTOCOL=' . json_encode($result, JSON_THROW_ON_ERROR) . "\n";
'''
        probe = probe.replace('__DEPLOY_CONFIG__', '[]' if legacy else "['harp' => ['docker_socket_port' => 24001]]")
        output = run(['docker', 'exec', php, '/usr/bin/php', '-r', probe])
        rows = [line.partition('=')[2] for line in output.splitlines() if line.startswith('APPAPI_DEPLOY_PROTOCOL=')]
        if len(rows) != 1:
            raise AssertionError('The actual AppAPI client did not report its deployment protocol: ' + output)
        result = json.loads(rows[0])
        if result.get('docker_url') not in ('http://appapi-harp:8780', 'http://appapi-harp:8780/exapps/app_api') \
                or not re.fullmatch(r'[a-f0-9]{64}', result.get('source_sha256', '')) \
                or not isinstance(result.get('source'), str) or not result['source'].endswith('/DeployActions/DockerActions.php'):
            raise AssertionError('The actual AppAPI client has an unrecognized deployment protocol: ' + output)
        print('Actual AppAPI deployment protocol: ' + json.dumps(result, sort_keys=True), flush=True)
        return result

    def legacy_engine(self, protocol, php):
        port = protocol.get('free_port')
        if type(port) is not int or not 23000 <= port <= 23999 \
                or not isinstance(protocol.get('auth_user'), str) \
                or not re.fullmatch(r'[A-Za-z0-9_-]+', protocol['auth_user']):
            raise AssertionError('The actual legacy AppAPI service returned no supported free port or Basic user')
        self.fixture.publish_metadata('legacy-engine', json.dumps({
            'port': port, 'user': protocol['auth_user'], 'shared_key': SHARED_KEY, 'engine_port': 24001}))
        identity, actual = self.fixture.container('vm')
        output = run(['docker', 'exec', identity, 'python3', '/usr/local/bin/appapi-vm-launch.py', '--forward', str(port)])
        if output != 'APPAPI_LEGACY_FORWARD=' + str(port):
            raise AssertionError('The private VM did not confirm its actual selected ExApp forwarding: ' + output)
        network = next(iter(actual['NetworkSettings']['Networks'].values()))
        resolved = run(['docker', 'exec', php, '/usr/bin/php', '-r',
                        'echo "APPAPI_LEGACY_HOST=" . gethostbyname("legacy-engine");'])
        if resolved != 'APPAPI_LEGACY_HOST=' + network['IPAddress']:
            raise AssertionError('The actual Nextcloud PHP container cannot resolve the private legacy engine')
        return port

    def callback_address(self, network, previous, project, participants):
        records = json.loads(run(['docker', 'network', 'inspect', network]))
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            raise AssertionError('The AppAPI callback network has no unique inspection result')
        actual = records[0]
        labels = actual.get('Labels') or {}
        if (actual.get('Name') != network or actual.get('Id') != self.fixture.state['native_callback_network']
                or labels.get('claude.machine-run') != self.fixture.owner
                or labels.get('com.docker.compose.project') != self.fixture.project):
            raise AssertionError('The AppAPI callback network belongs to another owner or project')
        subnets, occupied = [], {ipaddress.IPv4Address(previous)}
        for configuration in actual.get('IPAM', {}).get('Config') or []:
            subnet = ipaddress.ip_network(configuration['Subnet'])
            if subnet.version != 4:
                continue
            if not subnet.is_private or subnet.is_loopback or subnet.is_link_local:
                raise AssertionError('The AppAPI callback network requires a private IPv4 subnet')
            subnets.append(subnet)
            reserved = [configuration.get('Gateway'), *(configuration.get('AuxiliaryAddresses') or {}).values()]
            for value in reserved:
                if value:
                    address = ipaddress.IPv4Address(value)
                    if address not in subnet:
                        raise AssertionError('A callback network reservation lies outside its own subnet')
                    occupied.add(address)
        if not subnets or not any(ipaddress.IPv4Address(previous) in subnet for subnet in subnets):
            raise AssertionError('The retained native callback address belongs to another private network')
        for identity, endpoint in (actual.get('Containers') or {}).items():
            labels = json.loads(run(['docker', 'inspect', '--format', '{{json .Config.Labels}}', identity])) or {}
            expected_project = project if identity in participants else self.fixture.project
            if (labels.get('claude.machine-run') != self.fixture.owner
                    or labels.get('com.docker.compose.project') != expected_project):
                raise AssertionError('A callback network container belongs to another owner or project')
            if endpoint.get('IPv4Address'):
                address = ipaddress.ip_interface(endpoint['IPv4Address']).ip
                if address.version != 4 or not any(address in subnet for subnet in subnets):
                    raise AssertionError('A callback container address lies outside its private network')
                occupied.add(address)
        for subnet in subnets:
            # Docker hands out addresses from the bottom of the subnet; the selected address comes from the top, where no
            # endpoint of the native deployment (also a just disconnected one) can still hold it
            for address in reversed(list(subnet.hosts())):
                if address not in occupied:
                    return str(address)
        raise AssertionError('The owned callback network has no free IPv4 address distinct from the native callback')

    def execute(self, legacy=False):
        values = self.settings()
        project = values['COMPOSE_PROJECT_NAME']
        owner = values['NEXTCLOUD_TEST_OWNER']
        creator = json.loads(project_path(self.journey.context).read_text())
        if creator.get('owner') != owner or (self.fixture.queue_owner and owner != self.fixture.queue_owner):
            raise AssertionError('The actual E2E creator differs from its retained context or queue caller')
        if not self.fixture.queue_owner and not re.fullmatch(r'local-e2e-[a-f0-9]{32}', owner):
            raise AssertionError('The actual E2E fixture requires its original queue caller')
        nginx = self.target(project, 'nextcloud-nginx', owner)
        php = self.target(project, 'nextcloud-php-fpm', owner)
        protocol = self.client_protocol(php, legacy=legacy)
        base = values['nc_url']
        webroot = urllib.parse.urlsplit(base).path
        authorization = 'Basic ' + base64.b64encode((values['ADMIN_USER'] + ':' + values['ADMIN_PASS']).encode()).decode()

        def guest_pull():
            """The answer of the Docker engine of the private guest to a pull of the image of the deployment test, asked
            through HaRP as AppAPI asks; a socket that stays silent for 30 seconds is reported as such. A pull that succeeds leaves the
            image in the guest, so a retry on the retained fixture can pass: the answer of the first failure is the evidence."""
            query = '/exapps/app_api/images/create?fromImage=ghcr.io%2Fnextcloud%2Ftest-deploy&tag=release'
            try:
                status, payload = self.fixture.request(query, SHARED_KEY, {'docker-engine-port': '24001'}, 'POST')
            except Exception as error:
                return 'the pull of ghcr.io/nextcloud/test-deploy:release through HaRP gave no answer: ' + repr(error)
            return ('HTTP ' + str(status) + ' ' + payload.decode('utf-8', 'replace').replace(SHARED_KEY, '[SYNTHETIC-KEY]')[-1500:])

        def request(path, method='GET', body=None):
            headers = {'Authorization': authorization, 'OCS-APIRequest': 'true', 'Accept': 'application/json'}
            content = json.dumps(body).encode() if body is not None else None
            if content is not None:
                headers['Content-Type'] = 'application/json'
            query = urllib.request.Request(base + path, data=content, headers=headers, method=method)
            try:
                # the Docker engine runs in a software-emulated guest: its connection check and the pull of the
                # image of the deployment test take minutes
                response = urllib.request.urlopen(query, timeout=900 if '/test_deploy' in path else 300)
            except urllib.error.HTTPError as error:
                response = error
            except (TimeoutError, urllib.error.URLError) as error:
                raise AssertionError('The real Nextcloud AppAPI endpoint did not answer ' + method + ' ' + path
                                     + ' in time: ' + repr(error) + '\nNextcloud PHP fixture log:\n'
                                     + container_logs(php, 60)) from error
            payload = response.read()
            if response.status >= 400:
                pull = ('\nPull of the test image in the private guest: ' + guest_pull()) if '/test_deploy' in path else ''
                diagnostic = container_logs(php, 60)
                diagnostic = diagnostic.replace(SHARED_KEY, '[SYNTHETIC-KEY]').replace(values['ADMIN_PASS'], '[SYNTHETIC-PASSWORD]')
                raise AssertionError('The real Nextcloud AppAPI endpoint returned HTTP ' + str(response.status)
                                     + ': ' + path + '\nAnswer: ' + payload.decode('utf-8', 'replace')[:1500]
                                     .replace(SHARED_KEY, '[SYNTHETIC-KEY]').replace(values['ADMIN_PASS'], '[SYNTHETIC-PASSWORD]')
                                     + '\nWarnings and errors of nextcloud.log:\n' + nextcloud_log(php, 12)
                                     + '\nDisk of the engine of the private guest, size, used and free kilobytes, the first and the last '
                                     + 'readings, and what the guest said of preparing it:\n'
                                     + '\n'.join(disk_lines(container_logs(vm, 5000)))
                                     + '\nEnd of the log of the private VM:\n' + container_logs(vm, 40)
                                     + '\nEnd of the log of HaRP:\n'
                                     + container_logs(self.fixture.container('appapi-harp')[0], 30)
                                     + pull + '\nNextcloud PHP fixture log:\n' + diagnostic)
            return json.loads(payload)

        networks = self.fixture.container('appapi-harp')[1]['NetworkSettings']['Networks']
        network = next(iter(networks))
        network_id = networks[network].get('NetworkID')
        observer = self.fixture.container('observer')[0]
        vm = self.fixture.container('vm')[0]
        attached = []
        daemon = 'isolated-runtime-test-legacy' if legacy else 'isolated-runtime-test'
        registered = False
        def attachment(identity):
            return {'container': identity, 'network': network, 'owner': owner, 'project': project,
                    'context': str(self.journey.context), 'state': str(self.journey.state)}
        try:
            callback = None
            if legacy:
                if (self.fixture.state.get('native_callback_vm') != vm
                        or self.fixture.state.get('native_callback_observer') != observer
                        or self.fixture.state.get('native_callback_network') != network_id):
                    raise AssertionError('The legacy callback requires the same private VM, observer and network as the successful native deploy')
                callback = self.callback_address(network, self.fixture.state['native_callback_address'], project, (nginx, php))
            self.fixture.state.setdefault('attachments', []).append(attachment(nginx))
            self.fixture.save()
            run(['docker', 'network', 'connect', '--alias', 'nextcloud-nginx',
                 *(['--ip', callback] if callback else []), network, nginx])
            attached.append(nginx)
            self.fixture.state['attachments'].append(attachment(php))
            self.fixture.save()
            run(['docker', 'network', 'connect', network, php])
            attached.append(php)
            addresses = json.loads(run(['docker', 'inspect', '--format', '{{json .NetworkSettings.Networks}}', nginx]))
            address = addresses[network]['IPAddress']
            if legacy and (address != callback or address == self.fixture.state['native_callback_address']):
                raise AssertionError('The actual legacy callback did not receive its distinct selected IPv4 address')
            metadata = project_path(self.fixture.directory / 'nextcloud-host')
            metadata.write_text(address)
            metadata.chmod(0o644)
            self.fixture.publish_metadata('nextcloud-host', metadata.read_text())
            deadline = time.monotonic() + 60
            while True:
                with urllib.request.urlopen(self.fixture.state['metadata_url'] + '/guest-state', timeout=10) as response:
                    receipt = json.load(response)
                    if receipt.get('dns_ready') is True and receipt.get('dns_address') == address:
                        break
                if time.monotonic() >= deadline:
                    raise AssertionError('The private Docker guest did not configure the actual Nextcloud callback address\n'
                                         + guest_evidence(self.fixture, receipt, address))
                time.sleep(1)
            print('Actual AppAPI callback DNS: ' + json.dumps({'address': address, 'dns_address': receipt['dns_address'],
                'legacy': legacy, 'vm': vm, 'observer': observer, 'network': network_id}), flush=True)
            params = {'name': daemon, 'display_name': 'Isolated AppAPI runtime test',
                      'accepts_deploy_id': 'docker-install', 'protocol': 'http', 'host': 'appapi-harp:8780',
                      'deploy_config': {'net': 'host', 'nextcloud_url': 'http://nextcloud-nginx:8080' + webroot,
                          'haproxy_password': SHARED_KEY, 'computeDevice': {'id': 'cpu', 'label': 'CPU'},
                          'harp': {'frp_address': self.fixture.container('appapi-harp')[1]['NetworkSettings']['Networks'][network]['IPAddress'] + ':8782',
                                   'docker_socket_port': 24001, 'exapp_direct': False}}}
            legacy_port = None
            if protocol['docker_url'] == 'http://appapi-harp:8780':
                legacy_port = self.legacy_engine(protocol, php)
                params['host'] = 'observer:8088'
                params['deploy_config'].pop('harp')
                params['deploy_config']['additional_options'] = {'OVERRIDE_APP_HOST': 'legacy-engine'}
            saved = request('/index.php/apps/app_api/daemons', 'POST',
                            {'daemonConfigParams': params, 'defaultDaemon': False})
            if saved.get('success') is not True:
                raise AssertionError('The real Nextcloud instance refused the isolated HaRP deploy daemon')
            registered = True
            checked = request('/index.php/apps/app_api/daemons/' + daemon + '/check', 'POST')
            if checked.get('success') is not True:
                raise AssertionError('The actual Nextcloud daemon connection check failed')
            # the host loads the image of the deployment test into the guest from the start of its engine (vm_engine); the
            # container is created when that load has ended, because HaRP waits less for the creation than the emulated
            # guest needs to unpack the image
            print('Deployment image in the private guest: ' + self.fixture.deploy_image_ready(), flush=True)
            try:
                started = request('/index.php/apps/app_api/daemons/' + daemon + '/test_deploy', 'POST')
            except Exception as error:
                raise AssertionError('The real Test Deploy could not start: ' + str(error) + '\n'
                                     + guest_evidence(self.fixture, receipt, address)) from error
            if not isinstance(started.get('status'), dict):
                raise AssertionError('Test Deploy did not register a real ExApp status')
            # the pull of the image took 8 minutes on amd64 in the pipeline of 1.1.45 and 1.2 to 1.7 times as long on
            # arm64 for the parts that run in the emulated guest; the start of the ExApp in the guest is allowed twice
            # the longest of them
            deadline = time.monotonic() + 1200
            last = {}
            previous_progress = None
            while True:
                last = request('/index.php/apps/app_api/daemons/' + daemon + '/test_deploy/status')
                if last.get('error'):
                    raise AssertionError('The real Test Deploy failed: ' + str(last['error']).replace(SHARED_KEY, '[SYNTHETIC-KEY]'))
                if last.get('deploy') == 100 and last.get('init') == 100 and last.get('action') == '':
                    break
                progress = (last.get('action'), last.get('deploy', 0) // 10, last.get('init', 0) // 10)
                if progress != previous_progress:
                    print('Actual AppAPI Test Deploy progress: ' + json.dumps(last), flush=True)
                    previous_progress = progress
                if time.monotonic() >= deadline:
                    raise AssertionError('The real Test Deploy did not reach enabled state before its deadline')
                time.sleep(3)
            status, payload = self.fixture.request('/exapps/app_api/containers/nc_app_test-deploy/json', SHARED_KEY,
                                                    {'docker-engine-port': '24001'})
            actual_container = json.loads(payload) if status == 200 else {}
            if status != 200 or not actual_container['State']['Running']:
                raise AssertionError('Test Deploy reported completion without a running container in the private Docker guest')
            if legacy_port is not None:
                environment = actual_container.get('Config', {}).get('Env', [])
                if 'APP_HOST=legacy-engine' not in environment or 'APP_PORT=' + str(legacy_port) not in environment:
                    raise AssertionError('The actual legacy ExApp differs from its selected host or assigned port')
                expected_callback = 'NEXTCLOUD_URL=http://nextcloud-nginx:8080' + webroot
                configured = dict(value.split('=', 1) for value in environment if '=' in value)
                if expected_callback not in environment or configured.get('HP_SHARED_KEY'):
                    raise AssertionError('The actual legacy ExApp changed its callback or selected the HaRP Unix-socket runtime')
            removed = request('/index.php/apps/app_api/daemons/' + daemon + '/test_deploy', 'DELETE')
            if removed.get('success') is not True:
                raise AssertionError('The real Test Deploy could not unregister its test ExApp')
            status, _ = self.fixture.request('/exapps/app_api/containers/nc_app_test-deploy/json', SHARED_KEY,
                                              {'docker-engine-port': '24001'})
            if status != 404:
                raise AssertionError('Removing the test ExApp left its container in the private Docker guest')
            if legacy:
                self.fixture.state['legacy_callback_address'] = address
            else:
                if not isinstance(network_id, str) or not re.fullmatch(r'[a-f0-9]{64}', network_id):
                    raise AssertionError('The successful native callback has no immutable private network identity')
                self.fixture.state.update(native_callback_address=address, native_callback_vm=vm,
                                          native_callback_observer=observer, native_callback_network=network_id)
            self.fixture.save()
            return 7, []
        finally:
            original_error = sys.exc_info()[1]
            cleanup_errors = []
            if registered:
                try:
                    request('/index.php/apps/app_api/daemons/' + daemon, 'DELETE')
                except Exception as error:
                    cleanup_errors.append(str(error))
            for identity in reversed(attached):
                try:
                    validate_attachment(attachment(identity))
                    run(['docker', 'network', 'disconnect', network, identity])
                    self.fixture.state['attachments'].remove(attachment(identity))
                    self.fixture.save()
                except Exception as error:
                    cleanup_errors.append(str(error))
            try:
                run(['docker', 'exec', observer, 'python3', '-c',
                     '[__import__("pathlib").Path("/run/harp/metadata", name).unlink(missing_ok=True) for name in ("nextcloud-host", "legacy-engine")]'])
            except Exception as error:
                cleanup_errors.append(str(error))
            if cleanup_errors:
                previous = str(original_error) + '\n' if original_error else ''
                raise AssertionError(previous + 'AppAPI fixture cleanup remains incomplete: ' + '\n'.join(cleanup_errors))


def build_cases(options):
    fixture = HarpFixture(options)
    shared = ''.join(inspect.getsource(item) for item in (
        project_path, source_path, run, container_logs, local_image, HarpFixture.__init__, HarpFixture.state.fget, HarpFixture.owner.fget,
        HarpFixture.save, HarpFixture.compose, HarpFixture.container, HarpFixture.lifecycle_owner, HarpFixture.product_definition,
        HarpFixture.recorded, HarpFixture.render_source, HarpFixture.startup, HarpFixture.healthy,
        HarpFixture.ensure_image, HarpFixture.request, HarpFixture.publish_metadata)) + fixture.observer_definition

    def definition(action, extra='', role='proxy'):
        return hashlib.sha256((shared + inspect.getsource(action) + extra + fixture.product_definition(role)).encode()).hexdigest()

    return [
        Case('appapi.runtime.startup', fixture.startup, definition=definition(HarpFixture.startup)),
        Case('appapi.runtime.authentication', fixture.authentication,
             requires=('appapi.runtime.startup',), restore=('appapi.runtime.startup',), definition=definition(HarpFixture.authentication)),
        Case('appapi.runtime.signed-routing', fixture.routing,
             requires=('appapi.runtime.startup',), restore=('appapi.runtime.startup',), definition=definition(HarpFixture.routing, inspect.getsource(HarpFixture.app_headers))),
        Case('appapi.runtime.websocket', fixture.websocket,
             requires=('appapi.runtime.startup',), restore=('appapi.runtime.startup',), definition=definition(HarpFixture.websocket, inspect.getsource(HarpFixture.app_headers))),
        Case('appapi.runtime.certificates-persist', fixture.certificates,
             requires=('appapi.runtime.startup',), restore=('appapi.runtime.startup',), definition=definition(HarpFixture.certificates, role='harp')),
        Case('appapi.runtime.private-engine', fixture.vm_engine,
             requires=('appapi.runtime.startup',), restore=('appapi.runtime.startup',), definition=definition(HarpFixture.vm_engine, fixture.vm_definition)),
    ]


def build_deploy_cases(options, prerequisite):
    from media_runtime import checked, read_fixture_state, scalar
    journey = TestDeploy(options)
    parser_definition = ''.join(inspect.getsource(function) for function in (checked, read_fixture_state, scalar))
    definition = Path(__file__).read_text() + parser_definition + journey.fixture.definition + journey.fixture.product_definition('proxy')
    return [Case('appapi.runtime.actual-test-deploy', journey.execute,
                 requires=(prerequisite, 'appapi.runtime.private-engine'),
                 restore=(prerequisite, 'appapi.runtime.private-engine'),
                 definition=definition),
            Case('appapi.runtime.legacy-test-deploy', lambda: journey.execute(legacy=True),
                 requires=('appapi.runtime.actual-test-deploy', prerequisite, 'appapi.runtime.private-engine'),
                 restore=(prerequisite, 'appapi.runtime.private-engine'),
                 definition=definition + 'explicit-legacy-docker-protocol')]


def prepare_images(options):
    fixture = HarpFixture(options)
    fixture.lifecycle_owner()
    project_path(fixture.directory).mkdir(parents=True, exist_ok=True)
    fixture.directory.chmod(0o700)
    fixture.render_source()
    fixture.ensure_image('observer')
    configuration = json.loads(fixture.compose_file.read_text())
    configuration['services']['vm-build'] = {
        'image': fixture.state['images']['vm'],
        'build': {'context': str(fixture.fixture_sources), 'dockerfile': 'Dockerfile.vm'}}
    build_file = project_path(fixture.directory / 'build-compose.json')
    write_atomic(build_file, configuration)
    if not local_image(fixture.state['images']['vm']):
        run(['docker', 'compose', '--project-directory', str(TEST_ROOT), '--project-name', fixture.state['project'],
             '-f', str(build_file), 'build', '--pull', 'vm-build'], timeout=900)
    return fixture.state['images']


if __name__ == '__main__':
    if any(option in sys.argv[1:] for option in ('--prepare-images', '--cleanup')):
        parser = argparse.ArgumentParser(description='Prepare or clean up the owned HaRP runtime fixture')
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument('--prepare-images', action='store_true')
        action.add_argument('--cleanup', action='store_true')
        parser.add_argument('--product-root', type=Path)
        parser.add_argument('--journal', type=Path)
        options = parser.parse_args()
        if options.cleanup:
            print(json.dumps(HarpFixture(options).cleanup()))
        else:
            print(json.dumps(prepare_images(options)))
    else:
        from regression import main
        raise SystemExit(main(['--suite', 'appapi-runtime', *sys.argv[1:]]))

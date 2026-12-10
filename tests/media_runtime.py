"""Run both real media journeys in one attributed, persistent browser container."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
from urllib.parse import urlsplit
import uuid

from e2e_cases import ShellJourney
from prepare_images import IMAGES, source_hash
from regression_cycle import Case, write_atomic

ROOT = Path(__file__).resolve().parent.parent
IMAGE = IMAGES['media']
VARIABLES = {'HOST_VALUE', 'PROTOCOL_VALUE', 'ADMIN_USER', 'ADMIN_PASS', 'WEBROOT',
             'WEBROOT_PATH', 'COMPOSE_PROJECT_NAME', 'NEXTCLOUD_TEST_OWNER'}
CONTROLLERS = {}


def memory_available():
    """MemAvailable of the host from /proc/meminfo, to measure a loaded machine at a failure."""
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return line.split(':', 1)[1].strip()
        return 'not listed in /proc/meminfo'
    except OSError as error:
        return 'unreadable: ' + repr(error)


def checked(path):
    path = Path(path).resolve()
    root = ROOT.resolve()
    results = (root / '.test-results').resolve()
    if not results.is_relative_to(root) or not path.is_relative_to(results):
        raise ValueError('A media fixture file must remain inside this project test-results directory')
    for part in path.relative_to(root).parts:
        if part in {'danger', 'secrets', '.aws'} or part.startswith('.env'):
            raise ValueError('The media controller refuses protected credential material')
    return path


def scalar(value):
    """Decode declare -p scalar quoting without executing shell input."""
    if value.startswith('"') and value.endswith('"'):
        result = []
        offset = 1
        while offset < len(value) - 1:
            character = value[offset]
            if character == '"':
                raise ValueError('The synthetic E2E declaration has an unexpected quote')
            if character == '\\' and offset + 1 < len(value) - 1 and value[offset + 1] in '\\"$`':
                offset += 1
                character = value[offset]
            result.append(character)
            offset += 1
        return ''.join(result)
    if value.startswith("$'") and value.endswith("'"):
        escapes = {'a': '\a', 'b': '\b', 'e': '\x1b', 'E': '\x1b', 'f': '\f',
                   'n': '\n', 'r': '\r', 't': '\t', 'v': '\v', '\\': '\\', "'": "'", '"': '"', '?': '?'}
        result = []
        text = value[2:-1]
        offset = 0
        while offset < len(text):
            character = text[offset]
            offset += 1
            if character != '\\':
                if character == "'":
                    raise ValueError('The synthetic E2E declaration has an unexpected ANSI quote')
                result.append(character)
                continue
            if offset == len(text):
                raise ValueError('The synthetic E2E declaration has an incomplete escape')
            character = text[offset]
            offset += 1
            if character in escapes:
                result.append(escapes[character])
                continue
            if character in '01234567':
                digits = character
                while offset < len(text) and len(digits) < 3 and text[offset] in '01234567':
                    digits += text[offset]
                    offset += 1
                result.append(chr(int(digits, 8)))
                continue
            widths = {'x': 2, 'u': 4, 'U': 8}
            if character in widths:
                digits = ''
                while offset < len(text) and len(digits) < widths[character] and text[offset] in '0123456789abcdefABCDEF':
                    digits += text[offset]
                    offset += 1
                if not digits:
                    raise ValueError('The synthetic E2E declaration has an incomplete numeric escape')
                result.append(chr(int(digits, 16)))
                continue
            raise ValueError('The synthetic E2E declaration uses unsupported ANSI quoting')
        return ''.join(result)
    if len(value) >= 2 and value.startswith("'") and value.endswith("'") and "'" not in value[1:-1]:
        return value[1:-1]
    if re.fullmatch(r'[A-Za-z0-9_./:@+,-]*', value):
        return value
    raise ValueError('The synthetic E2E declaration uses unsupported scalar quoting')


def read_fixture_state(journey):
    path = checked(journey.state)
    if path.parent != checked(journey.directory) or path.name != 'state.sh':
        raise ValueError('The media fixture state resolves outside its journal-specific E2E directory')
    values = {}
    with path.open(encoding='utf-8') as source:
        for line in source:
            match = re.fullmatch(r'declare (?:-x|--) ([A-Za-z_][A-Za-z0-9_]*)=(.*)\n?', line)
            if match and match[1] in VARIABLES:
                if match[1] in values:
                    raise ValueError('The synthetic E2E state repeats a media setting')
                values[match[1]] = scalar(match[2])
    required = VARIABLES - {'WEBROOT', 'WEBROOT_PATH'}
    if not required.issubset(values):
        raise ValueError('The journal-specific E2E state lacks required synthetic media settings')
    for name in ('COMPOSE_PROJECT_NAME', 'NEXTCLOUD_TEST_OWNER'):
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', values[name]):
            raise ValueError('The isolated E2E caller identity is malformed')
    if values['PROTOCOL_VALUE'] not in ('http', 'https') or not values['ADMIN_USER'] or not values['ADMIN_PASS']:
        raise ValueError('The isolated E2E credentials or protocol are incomplete')
    webroot = values.get('WEBROOT_PATH', values.get('WEBROOT', '')).strip('/')
    if webroot and not re.fullmatch(r'[A-Za-z0-9_/-]+', webroot):
        raise ValueError('The isolated E2E webroot is malformed')
    url = values['PROTOCOL_VALUE'] + '://' + values['HOST_VALUE'] + ('/' + webroot if webroot else '')
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('The isolated Nextcloud media endpoint is malformed')
    values['nc_url'] = url
    return values


class MediaFixture:
    image = IMAGE
    create_options = ()
    worker_arguments = ()
    output_directory = '/tmp/talk-media-results'
    binding_name = 'janus'

    def __init__(self, options):
        self.journey = ShellJourney(options)
        suffix = hashlib.sha256(str(self.journey.state).encode()).hexdigest()[:12]
        self.directory = checked(ROOT / '.test-results' / ('media-fixture-' + suffix))
        self.state_file = checked(self.directory / 'state.json')
        self.project = 'nextcloud-media-' + suffix
        self.name = self.project + '-browser'
        self.queue_owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE', '')
        self.seconds = int(os.environ.get('NEXTCLOUD_MEDIA_TIMEOUT_SECONDS', '480'))
        if self.seconds <= 0:
            raise ValueError('The media case deadline must be positive')
        self.process = None
        self.stderr = None
        self.selector = None
        self.buffer = b''
        self.values = None
        self._state = None

    @property
    def state(self):
        if self._state is None:
            self._state = json.loads(self.state_file.read_text()) if self.state_file.is_file() else {
                'schema': 1, 'project': self.project, 'uid': os.getuid(), 'name': self.name}
            if self._state.get('project') != self.project or self._state.get('uid') != os.getuid() or self._state.get('name') != self.name:
                raise ValueError('The retained media record identifies another fixture or user')
        return self._state

    @property
    def owner(self):
        recorded = self.state.get('owner')
        if recorded:
            if self.queue_owner and recorded != self.queue_owner:
                raise ValueError('The retained media fixture belongs to another queue caller')
            if not self.queue_owner and not re.fullmatch(r'local-media-[a-f0-9]{32}', recorded):
                raise ValueError('The retained media fixture requires its original queue caller')
            return recorded
        self.state['owner'] = self.queue_owner or 'local-media-' + uuid.uuid4().hex
        return self.state['owner']

    @property
    def labels(self):
        return {'claude.machine-run': self.owner, 'com.docker.compose.project': self.project,
                'com.docker.compose.service': 'talk-media-browser',
                'com.docker.compose.project.working_dir': str(ROOT.resolve()),
                'nextcloud.test.uid': str(os.getuid())}

    def save(self):
        checked(self.directory).mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        write_atomic(checked(self.state_file), self.state)

    def redact(self, value):
        if self.values:
            value = value.replace(self.values['ADMIN_PASS'], '[synthetic credential]')
        return value

    def docker(self, *arguments, timeout=30):
        result = subprocess.run(['docker', *arguments], cwd=ROOT, capture_output=True,
                                text=True, timeout=timeout)
        if result.returncode:
            raise AssertionError('The owned media Docker operation failed: ' + self.redact(result.stdout + result.stderr))
        return result.stdout.strip()

    def janus_diagnostic(self):
        """The address the browser used and the end of the Janus log, appended to a failed media journey."""
        try:
            url, _, identity = self.janus()
            done = subprocess.run(['docker', 'logs', '--tail', '40', identity], cwd=ROOT,
                                  capture_output=True, text=True, timeout=30)
            return '\nJanus address ' + url + ', end of its log:\n' + self.redact((done.stdout + done.stderr)[-3000:])
        except (AssertionError, OSError, subprocess.SubprocessError) as error:
            return '\nNo Janus diagnostic: ' + str(error)

    def inspect_worker(self, missing_ok=False):
        identity = self.state.get('container', self.name)
        result = subprocess.run(['docker', 'container', 'inspect', identity], cwd=ROOT,
                                capture_output=True, text=True, timeout=30)
        if result.returncode:
            if missing_ok and ('no such container' in result.stderr.lower() or 'no such object' in result.stderr.lower()):
                return None
            raise AssertionError('The retained media container could not be inspected: ' + self.redact(result.stderr))
        records = json.loads(result.stdout)
        if len(records) != 1:
            raise AssertionError('Docker returned no unique owned media container')
        facts = records[0]
        labels = facts['Config'].get('Labels') or {}
        if any(labels.get(key) != value for key, value in self.labels.items()):
            raise AssertionError('The media container labels identify another caller or project')
        if self.state.get('container') and facts['Id'] != self.state['container']:
            raise AssertionError('The media container ID changed outside its retained lifecycle')
        if self.state.get('image') and facts['Image'] != self.state['image']:
            raise AssertionError('The retained media container uses another runtime image')
        return facts

    def verify_image(self):
        record = json.loads(checked(ROOT / '.test-results/runtime-images.json').read_text())
        component = record['components']['media']
        expected = {'source': source_hash(ROOT / 'tests/e2e/talk-media'),
                    'browser': self.docker('image', 'inspect', '--format', '{{.Id}}', IMAGES['browser'])}
        actual = self.docker('image', 'inspect', '--format', '{{.Id}}', self.image)
        if component['definition'] != expected or component['image'] != actual or record['images'].get(self.image) != actual:
            raise AssertionError('The media runtime image has no current preparation record for these exact sources')
        return actual

    def janus(self):
        project = self.values['COMPOSE_PROJECT_NAME']
        identities = self.docker('ps', '--all', '--quiet', '--filter', 'label=com.docker.compose.project=' + project,
                                 '--filter', 'label=com.docker.compose.service=janus').split()
        if len(identities) != 1:
            raise AssertionError('The retained E2E fixture has no unique Janus container')
        facts = json.loads(self.docker('container', 'inspect', identities[0]))[0]
        labels = facts['Config'].get('Labels') or {}
        if labels.get('com.docker.compose.project') != project or labels.get('claude.machine-run') != self.values['NEXTCLOUD_TEST_OWNER']:
            raise AssertionError('The E2E Janus container belongs to another caller')
        if Path(labels.get('com.docker.compose.project.working_dir', '')).resolve() != ROOT.resolve():
            raise AssertionError('The E2E Janus container identifies another project directory')
        if self.queue_owner and self.values['NEXTCLOUD_TEST_OWNER'] != self.queue_owner:
            raise AssertionError('The media queue caller differs from the retained E2E caller')
        if not facts['State'].get('Running') or facts['State'].get('Paused'):
            raise AssertionError('The owned E2E Janus container is not running')
        addresses = []
        for network in facts['NetworkSettings']['Networks'].values():
            for field in ('IPAddress', 'GlobalIPv6Address'):
                address = network.get(field)
                if address and ipaddress.ip_address(address).is_private:
                    addresses.append(address)
        addresses = sorted(set(addresses), key=lambda value: (ipaddress.ip_address(value).version, value))
        if not addresses:
            raise AssertionError('The owned Janus container has no inspected private address')
        host = addresses[0] if ':' not in addresses[0] else '[' + addresses[0] + ']'
        configured = [entry.split('=', 1)[1] for entry in facts['Config'].get('Env', []) or []
                      if entry.startswith('JANUS_PUBLIC_IP=')]
        if len(configured) > 1:
            raise ValueError('The owned Janus container has ambiguous JANUS_PUBLIC_IP settings')
        advertised = []
        if configured and configured[0]:
            for value in configured[0].split(','):
                try:
                    if '%' in value:
                        raise ValueError('A scoped address is not a numeric NAT mapping')
                    advertised.append(str(ipaddress.ip_address(value)))
                except ValueError as error:
                    raise ValueError('The owned Janus JANUS_PUBLIC_IP must contain numeric IPv4 or IPv6 addresses') from error
        self.janus_advertised_ips = sorted(set(advertised), key=lambda value: (ipaddress.ip_address(value).version, value))
        media_addresses = sorted(set(addresses + self.janus_advertised_ips),
                                 key=lambda value: (ipaddress.ip_address(value).version, value))
        return 'ws://' + host + ':8188', media_addresses, facts['Id']

    def queue_recorded(self):
        if not self.queue_owner:
            return
        base = (Path.home() / '.claude/locks/runs').resolve()
        path = (base / (re.sub(r'[^A-Za-z0-9._-]', '_', self.owner) + '.json')).resolve()
        if not path.is_relative_to(base):
            raise ValueError('The media queue record resolves outside its own directory')
        deadline = time.monotonic() + 60
        while True:
            self.inspect_worker()
            if path.is_file():
                record = json.loads(path.read_text())
                directory = Path(record.get('dir', '')).resolve()
                if record.get('who') != self.owner or not ROOT.resolve().is_relative_to(directory):
                    raise ValueError('The media queue record identifies another caller or directory')
                if self.project in record.get('projects', []):
                    return
            if time.monotonic() >= deadline:
                break
            time.sleep(1)
        raise AssertionError('The queue did not record the stopped and labelled media container before startup')

    def diagnostic(self):
        path = checked(self.directory / 'worker-stderr.log')
        if not path.is_file():
            return ''
        with path.open('rb') as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 8192))
            return self.redact(log.read().decode('utf-8', 'replace'))

    def receive(self, seconds, record=True):
        deadline = time.monotonic() + seconds
        while True:
            if b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeError) as error:
                    raise AssertionError('The media worker returned an invalid protocol frame') from error
                if not isinstance(value, dict):
                    raise AssertionError('The media worker returned a non-object protocol frame')
                if record:
                    self.state['frames_consumed'] = self.state.get('frames_consumed', 0) + 1
                    self.save()
                return value
            remaining = deadline - time.monotonic()
            ready = self.selector.select(max(0, min(1, remaining)))
            if not ready and remaining <= 0:
                break
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    raise AssertionError('The media worker closed its result stream: ' + self.diagnostic())
                self.buffer += chunk
                if len(self.buffer) > 1048576:
                    raise AssertionError('The media worker exceeded the result frame limit')
        raise AssertionError('The real media journey exceeded its bounded controller deadline: ' + self.diagnostic())

    def fixture_configuration(self):
        janus_url, addresses, janus_id = self.janus()
        fixture = {'isolated': True, 'owner': self.owner, 'compose_project': self.values['COMPOSE_PROJECT_NAME'],
                   'nc_url': self.values['nc_url'], 'admin_user': self.values['ADMIN_USER'],
                   'admin_password': self.values['ADMIN_PASS'], 'janus_url': janus_url, 'janus_ips': addresses,
                   'janus_advertised_ips': self.janus_advertised_ips,
                   'output_directory': self.output_directory, 'timeout_ms': min(self.seconds * 1000, 120000)}
        return fixture, janus_id

    def startup(self):
        self.values = read_fixture_state(self.journey)
        image = self.verify_image()
        fixture, binding = self.fixture_configuration()
        definition = hashlib.sha256(json.dumps(fixture, sort_keys=True).encode()).hexdigest()
        if self.process is not None and self.process.poll() is None:
            actual = self.inspect_worker()
            if actual['State'].get('Running') and self.state.get('fixture') == definition and self.state.get('image') == image:
                return 6, []
            raise AssertionError('The live media worker no longer matches its attributed fixture')
        retained = self.inspect_worker(missing_ok=True)
        if retained is not None and retained['State'].get('Running'):
            if self.state.get('fixture') != definition or self.state.get('image') != image or self.state.get(self.binding_name) != binding:
                raise AssertionError('The retained live media worker no longer matches its attributed fixture')
            if retained['State'].get('Paused'):
                raise AssertionError('The retained media worker is paused by its resource owner')
            self.stderr = checked(self.directory / 'worker-stderr.log').open('ab', buffering=0)
            self.process = subprocess.Popen(['docker', 'attach', '--logs', '--sig-proxy=false', '--interactive', retained['Id']],
                                            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr)
            self.selector = selectors.DefaultSelector()
            self.selector.register(self.process.stdout, selectors.EVENT_READ)
            self.buffer = b''
            last = None
            for _ in range(self.state.get('frames_consumed', 0)):
                last = self.receive(120, record=False)
            if not self.state.get('ready'):
                ready = last or self.receive(120)
                if ready != {'ready': True}:
                    raise AssertionError('The retained browser returned no initial startup acknowledgement')
                self.state['ready'] = True
            if self.state.get('pending'):
                pending = self.state['pending']
                consumed = self.state.get('frames_consumed', 0) > self.state.get('pending_after', self.state.get('frames_consumed', 0))
                result = last if consumed and last and last.get('case') == pending else self.receive(self.seconds)
                if result.get('case') != pending or type(result.get('passed')) is not bool:
                    raise AssertionError('The retained worker returned another interrupted media journey')
                recovered = checked(self.directory / ('recovered-' + pending + '.json'))
                write_atomic(recovered, result)
                self.state.setdefault('recovered', {})[pending] = {
                    'owner': self.owner, 'container': self.state['container'],
                    'image': self.state['image'], 'fixture': self.state['fixture'],
                    'binding': self.state[self.binding_name],
                    'result_sha256': hashlib.sha256(recovered.read_bytes()).hexdigest(),
                    'started': self.state.get('pending_started')}
                self.state.pop('pending', None)
                self.state.pop('pending_after', None)
                self.state.pop('pending_started', None)
            self.save()
            return 6, []
        if retained is not None:
            self.state.setdefault('reconstructions', []).append({
                'container': retained['Id'], 'reason': retained['State'].get('Status', 'not running'),
                'exit_code': retained['State'].get('ExitCode'), 'observed': time.time()})
            self.save()
            self.close()
        self.state['image'] = image
        self.state['fixture'] = definition
        self.state[self.binding_name] = binding
        self.state['stopped_before_start'] = True
        self.state['ready'] = False
        self.state['frames_consumed'] = 0
        self.save()
        fixture_file = checked(self.directory / 'fixture.json')
        write_atomic(fixture_file, fixture)
        # Its parent is private; the copied file must also be readable by pwuser in the container.
        fixture_file.chmod(0o644)
        command = ['create', '--interactive', '--init', '--name', self.name, '--network', 'host',
                   '--user', 'pwuser', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                   '--memory', '1g', '--pids-limit', '256']
        for key, value in self.labels.items():
            command.extend(['--label', key + '=' + value])
        command.extend(self.create_options)
        command.extend([self.image, *self.worker_arguments, '/tmp/media-fixture.json'])
        self.state['container'] = self.docker(*command, timeout=60)
        self.save()
        facts = self.inspect_worker()
        if facts['State']['Status'] != 'created' or facts['State'].get('Running'):
            raise AssertionError('The media browser was not stopped before attribution')
        self.queue_recorded()
        self.inspect_worker()
        self.docker('cp', str(fixture_file), self.state['container'] + ':/tmp/media-fixture.json')
        self.stderr = checked(self.directory / 'worker-stderr.log').open('ab', buffering=0)
        self.process = subprocess.Popen(['docker', 'start', '--attach', '--interactive', self.state['container']],
                                        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = b''
        self.state['started'] = True
        self.save()
        ready = self.receive(120)
        if ready != {'ready': True}:
            raise AssertionError('The attributed media browser did not become ready: ' + self.redact(json.dumps(ready)))
        self.inspect_worker()
        self.state['ready'] = True
        self.save()
        return 6, []

    def artifacts(self):
        if not self.state.get('ready'):
            return
        self.inspect_worker()
        directory = checked(self.directory / 'artifacts')
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        self.docker('cp', self.state['container'] + ':' + self.output_directory + '/.', str(directory))

    def measure(self, selected):
        self.startup()
        retained = self.state.get('recovered', {}).get(selected)
        binding = {'owner': self.owner, 'container': self.state['container'],
                   'image': self.state['image'], 'fixture': self.state['fixture'],
                   'binding': self.state[self.binding_name]}
        recovered = isinstance(retained, dict) and all(retained.get(name) == value for name, value in binding.items())
        beginning = retained.get('started') if recovered else time.time()
        path = checked(self.directory / (selected + '.json'))
        if not recovered:
            self.state['pending'] = selected
            self.state['pending_after'] = self.state.get('frames_consumed', 0)
            self.state['pending_started'] = beginning
            self.save()
        try:
            self.inspect_worker()
            if recovered:
                content = checked(self.directory / ('recovered-' + selected + '.json')).read_bytes()
                if hashlib.sha256(content).hexdigest() != retained['result_sha256']:
                    raise AssertionError('The recovered media response differs from its owned checkpoint')
                result = json.loads(content)
            else:
                self.process.stdin.write((json.dumps({'case': selected}) + '\n').encode())
                self.process.stdin.flush()
                result = self.receive(self.seconds)
            if result.get('case') != selected or type(result.get('passed')) is not bool:
                raise AssertionError('The media worker returned a result for a different journey')
            self.artifacts()
            if not result['passed']:
                raise AssertionError('The actual media journey failed: ' + self.redact(result.get('error', 'no diagnostic'))
                                     + self.janus_diagnostic()
                                     + '\nMemAvailable of the host at the failure: ' + memory_available())
            measured = result.get('measurement', {})
            talk = selected in ('talk', 'talk-relay')
            relay = selected == 'talk-relay'
            participants = measured.get('participants', []) if talk else [measured]
            if len(participants) != (2 if talk else 1):
                raise AssertionError('The media worker returned no complete participant measurements')
            for index, participant in enumerate(participants):
                required = ('sentBytes', 'receivedBytes', 'receivedSamples', 'audioEnergy',
                            'sentVideoBytes', 'receivedVideoBytes', 'framesDecoded')
                missing = {name: participant.get(name) for name in required
                           if not (isinstance(participant.get(name), (int, float)) and participant[name] > 0)}
                if missing:
                    raise AssertionError('The real media result requires non-silent decoded audio and decoded video; '
                                         'participant ' + str(index + 1) + ' of ' + str(len(participants))
                                         + ' measured no positive value for ' + json.dumps(missing, sort_keys=True)
                                         + ' of ' + json.dumps({name: participant.get(name) for name in required}, sort_keys=True)
                                         + '; every participant: ' + json.dumps(
                                             [{name: other.get(name) for name in required} for other in participants],
                                             sort_keys=True)
                                         + '; peer connections and their events of participant ' + str(index + 1) + ': '
                                         + json.dumps(participant.get('diagnostic'), sort_keys=True))
                if talk and not participant.get('remoteAddresses'):
                    raise AssertionError('The Talk audio measurements identify no actual Janus ICE candidate')
                if relay and (not participant.get('localCandidateTypes') or set(participant['localCandidateTypes']) != {'relay'}):
                    raise AssertionError('Both Talk audio participants must select actual TURN relay candidates')
            if talk and measured.get('authenticatedMediaHandshakes') != 2:
                raise AssertionError('The Talk journey did not authenticate both media participants')
            if relay and measured.get('relayRequired') is not True:
                raise AssertionError('The Talk relay journey did not force the actual ICE relay policy')
            identity = {'janus': 'janus', 'talk': 'calls', 'talk-relay': 'relay-calls'}[selected]
            record = {'case': 'talk.media.' + identity,
                      'owner': self.owner, 'container': self.state['container'], 'image': self.state['image'],
                      'fixture': self.state['fixture'], 'started': beginning,
                      'seconds': None if recovered else time.time() - beginning, 'recovered': recovered,
                      'outcome': 'passed', 'measurement': measured}
            write_atomic(path, record)
            self.state.pop('pending', None)
            self.state.pop('pending_after', None)
            self.state.pop('pending_started', None)
            self.state.get('recovered', {}).pop(selected, None)
            self.save()
            print(json.dumps(record, sort_keys=True), flush=True)
            return len(participants) * 4 + (3 if talk else 0) + (3 if relay else 0), []
        except Exception as error:
            write_atomic(path, {'case': selected, 'owner': self.owner, 'container': self.state.get('container'),
                                'started': beginning, 'seconds': None if recovered else time.time() - beginning,
                                'recovered': recovered,
                                'outcome': 'failed', 'error': self.redact(str(error))})
            if self.process is not None and self.process.poll() is None:
                self.close()
            raise

    def close(self):
        facts = self.inspect_worker(missing_ok=True)
        if facts is None:
            return {'project': self.project, 'removed': False}
        identity = facts['Id']
        if facts['State'].get('Running'):
            if self.process is None or self.process.poll() is not None:
                self.stderr = checked(self.directory / 'worker-stderr.log').open('ab', buffering=0)
                self.process = subprocess.Popen(['docker', 'attach', '--sig-proxy=false', identity], cwd=ROOT,
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr)
            try:
                self.process.stdin.write(b'{"case":"close"}\n')
                self.process.stdin.flush()
                self.process.stdin.close()
                self.process.wait(timeout=30)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                # Stop only the container whose complete ownership labels were checked above.
                self.inspect_worker()
                self.docker('stop', '--timeout', '10', identity, timeout=30)
                self.process.wait(timeout=30)
            facts = self.inspect_worker()
            if facts['State'].get('Running'):
                raise AssertionError('The owned media worker remained active after its close request')
        if self.state.get('started'):
            self.artifacts()
        self.inspect_worker()
        self.docker('rm', identity)
        if self.process is not None:
            self.process.wait(timeout=30)
            if self.process.stdout is not None:
                self.process.stdout.close()
        if self.selector is not None:
            self.selector.close()
        if self.stderr is not None:
            self.stderr.close()
        self.process = self.selector = self.stderr = None
        self.buffer = b''
        self.state.pop('container', None)
        self.state.pop('pending', None)
        self.state.pop('pending_after', None)
        self.state['started'] = False
        self.state['ready'] = False
        self.save()
        return {'project': self.project, 'owner': self.owner, 'container': identity, 'removed': True}


def controller(options):
    key = str(ShellJourney(options).state)
    if key not in CONTROLLERS:
        CONTROLLERS[key] = MediaFixture(options)
    return CONTROLLERS[key]


def build_cases(options, prerequisite):
    fixture = controller(options)
    definition = hashlib.sha256((Path(__file__).read_text() + source_hash(ROOT / 'tests/e2e/talk-media')).encode()).hexdigest()
    startup = 'talk.media.startup'
    return [Case(startup, fixture.startup, requires=(prerequisite,), restore=(prerequisite,), definition=definition),
            Case('talk.media.janus', lambda: fixture.measure('janus'), requires=(startup,), restore=(startup,), definition=definition),
            Case('talk.media.calls', lambda: fixture.measure('talk'), requires=(startup,), restore=(startup,), definition=definition),
            Case('talk.media.relay-calls', lambda: fixture.measure('talk-relay'), requires=(startup,), restore=(startup,), definition=definition)]


def cleanup(options):
    fixture = controller(options)
    if not fixture.state_file.exists():
        return {'project': fixture.project, 'removed': False}
    return fixture.close()

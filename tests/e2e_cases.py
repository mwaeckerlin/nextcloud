"""Checkpoint the existing E2E sections while retaining one isolated stack."""
import hashlib
import inspect
import json
import os
import ipaddress
from pathlib import Path
import re
import shlex
import subprocess
import socket
import uuid
import unittest
import time

import checkout_images
from regression_cycle import Case, write_atomic

ROOT = Path(__file__).resolve().parent.parent


def checked(path):
    resolved = path.resolve()
    if not resolved.is_relative_to(ROOT / '.test-results'):
        raise ValueError('The E2E fixture must remain inside its project result directory')
    return resolved


def free_port(host, count=1, udp=False, excluded=()):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        sockets = []
        try:
            first = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
            sockets.append(first)
            first.bind((host, 0))
            port = first.getsockname()[1]
            if port + count - 1 > 65535:
                continue
            if any(port <= high and port + count - 1 >= low for low, high in excluded):
                continue
            for value in range(port + 1, port + count):
                current = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
                sockets.append(current)
                current.bind((host, value))
            if not udp:
                probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sockets.append(probe)
                probe.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            for current in sockets:
                current.close()
    raise AssertionError('No isolated free port range could be reserved on the private Docker gateway')


class ShellJourney:
    def __init__(self, options=None):
        selected_product = getattr(options, 'product_root', None)
        self.product_root = selected_product.resolve() if selected_product else ROOT
        if not any(self.product_root.is_relative_to(base) for base in (ROOT, checkout_images.SCRATCHPAD)):
            raise ValueError('The E2E product source must remain inside the project or scratchpad')
        self.path = ROOT / 'tests/e2e/run-compose-e2e.sh'
        self.source = self.path.read_text()
        lines = self.source.splitlines(keepends=True)
        boundaries = [index for index, line in enumerate(lines) if line.startswith('# ---')]
        if len(boundaries) < 10:
            raise ValueError('The E2E script contains no complete section inventory')
        self.preamble = ''.join(lines[:boundaries[0]])
        self.preamble = self.preamble.replace('cd "$(dirname "$0")/../.."', 'cd ' + shlex.quote(str(ROOT)))
        self.preamble = self.preamble.replace('trap finish EXIT\n', '')
        self.sections = []
        for position, beginning in enumerate(boundaries):
            end = boundaries[position + 1] if position + 1 < len(boundaries) else len(lines)
            body = ''.join(lines[beginning:end])
            body = '\n'.join(line for line in body.split('\n') if not line.startswith('trap '))
            title = lines[beginning].removeprefix('# ---').strip(' -\n')
            identity = 'e2e.' + re.sub('[^a-z0-9]+', '-', title.lower()).strip('-')
            self.sections.append((identity, title, body))
        names = re.findall(r'\b([A-Za-z_][A-Za-z0-9_]*)=', self.source)
        sample = (ROOT / '.env.sample').read_text()
        names.extend(re.findall(r'^([A-Za-z_][A-Za-z0-9_]*)=', sample, re.MULTILINE))
        forbidden = ('BASH', 'EUID', 'UID', 'PPID', 'SHELLOPTS', 'BASHOPTS', 'LINENO',
                     'DIRSTACK', 'GROUPS', 'PIPESTATUS', 'RANDOM', 'SRANDOM', 'SECONDS', '_')
        self.variables = sorted({name for name in names if not name.startswith(forbidden)})
        self.functions = re.findall(r'^([a-z_][a-z0-9_]*)\(\)', self.source, re.MULTILINE)
        selected_journal = str(options.journal) if options and options.journal else '-'.join(options.suite or ['complete']) if options else 'complete'
        self.journal = checked(Path(options.journal)) if options and options.journal else checked(ROOT / '.test-results/complete.json')
        variant = hashlib.sha256(selected_journal.encode()).hexdigest()[:12]
        self.project = 'nextcloud-e2e-' + variant
        self.directory = checked(ROOT / '.test-results' / ('e2e-fixture-' + variant))
        self.state = checked(self.directory / 'state.sh')
        self.context = checked(self.directory / 'context.json')
        self.compose_file = checked(self.directory / 'compose.json')
        self.preamble = self.preamble.replace(
            'export COMPOSE_FILE=docker-compose.yml:tests/e2e/docker-compose.mail.yml:tests/e2e/docker-compose.office.yml',
            'export COMPOSE_FILE=' + shlex.quote(str(self.compose_file)))
        self.preamble = self.preamble.replace('cp .env.sample "$FIXTURE_ENV"',
            'cp ' + shlex.quote(str(self.product_root / '.env.sample')) + ' "$FIXTURE_ENV"')

    def prepare_product(self):
        empty = checked(self.directory / 'render.env')
        empty.write_text('')
        environment = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(self.directory),
                       'COMPOSE_DISABLE_ENV_FILE': '1'}
        command = ['docker', 'compose', '--project-name', self.project, '--env-file', str(empty),
                   '-f', str(self.product_root / 'docker-compose.yml'),
                   '-f', str(ROOT / 'tests/e2e/docker-compose.mail.yml'),
                   '-f', str(ROOT / 'tests/e2e/docker-compose.office.yml'),
                   'config', '--no-interpolate', '--no-env-resolution', '--format', 'json']
        result = subprocess.run(command, cwd=self.product_root, env=environment,
                                capture_output=True, text=True, timeout=60)
        if result.returncode or result.stderr.strip():
            raise AssertionError('The selected E2E product configuration could not be rendered: ' + result.stderr)
        configuration = json.loads(result.stdout)
        configuration['services']['office-browser']['build'] = {'context': str(ROOT / 'tests/e2e/office')}
        write_atomic(self.compose_file, configuration)

    def save_state(self):
        variables = ' '.join(shlex.quote(name) for name in self.variables)
        functions = ' '.join(shlex.quote(name) for name in self.functions)
        temporary = shlex.quote(str(self.directory / '.state-XXXXXXXXXX'))
        return ('\nSTATE_SNAPSHOT=$(mktemp ' + temporary + ')\n'
                + 'for variable in ' + variables + '; do declare -p "$variable" 2>/dev/null || true; done > "$STATE_SNAPSHOT"\n'
                + 'for STATE_FUNCTION in ' + functions + '; do if declare -F "$STATE_FUNCTION" >/dev/null; then declare -f "$STATE_FUNCTION"; fi; done >> "$STATE_SNAPSHOT"\n'
                + 'python3 tests/owned_compose.py publish-state "$STATE_SNAPSHOT"\n'
                + 'unset STATE_SNAPSHOT STATE_FUNCTION\n')

    def run(self, position):
        checked(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        identity, _, body = self.sections[position]
        if position == 0 and self.state.exists():
            check = subprocess.run(['bash', '-c', 'set -euo pipefail\nsource ' + shlex.quote(str(self.state))
                                   + '\npython3 tests/owned_compose.py refresh\npython3 tests/owned_compose.py verify'], cwd=ROOT,
                                   env=dict(os.environ, NEXTCLOUD_E2E_FIXTURE=str(self.directory)),
                                   capture_output=True, text=True, timeout=700)
            if check.returncode == 0:
                print(check.stdout, end='', flush=True)
                return 1, []
            raise AssertionError('The retained E2E fixture is unavailable or no longer owned/ready:\n' + check.stdout + check.stderr)
        if position == 0:
            self.prepare_product()
            if not self.context.exists():
                gateway = subprocess.run(['docker', 'network', 'inspect', 'bridge', '--format',
                                          '{{(index .IPAM.Config 0).Gateway}}'], capture_output=True, text=True, timeout=30)
                if gateway.returncode:
                    raise AssertionError('The private Docker gateway inspection failed: ' + gateway.stderr)
                address = gateway.stdout.strip()
                if not ipaddress.ip_address(address).is_private:
                    raise AssertionError('The E2E fixture requires a private Docker gateway')
                http = free_port(address)
                turn = free_port(address, excluded=((http, http),))
                janus = free_port(address, 9, udp=True, excluded=((turn, turn),))
                # Chrome asks the TURN server for a relay from every address of the host, about 20 on a runner with
                # its Docker networks, and a call opens 4 peer connections: the media journeys hold some 80 relay
                # ports each until their allocations expire. With 9 and with 41 ports coturn answered the TURN cases
                # and the relay call with error 508 and "no available ports" (pipelines of 1.1.41 and 1.1.44)
                relay = free_port(address, 301, udp=True, excluded=((turn, turn), (janus, janus + 8)))
                context = {'gateway': address, 'http': http, 'turn': turn,
                           'janus_min': janus, 'janus_max': janus + 8,
                           'turn_min': relay, 'turn_max': relay + 300,
                           'owner': os.environ.get('PACTA_LOCK_HOLDER_MACHINE') or 'local-e2e-' + uuid.uuid4().hex,
                           'project': self.project, 'journal': str(getattr(self, 'journal', ROOT / '.test-results/complete.json'))}
                write_atomic(self.context, context)
                self.context.chmod(0o600)
            # The flattened configuration retains resolved product paths while
            # Compose records this test project as its working directory.
            prefix = self.preamble.replace('docker compose ', 'docker compose --project-directory ' + shlex.quote(str(ROOT)) + ' ')
        else:
            if not self.state.exists():
                raise AssertionError('The isolated E2E stack has no retained fixture state')
            prefix = 'set -euo pipefail\nsource ' + shlex.quote(str(self.state)) + '\n'
        body = body.replace('docker compose ', 'docker compose --project-directory ' + shlex.quote(str(ROOT)) + ' ')
        script = self.directory / (str(position + 1) + '.sh')
        script.write_text(prefix + '\n' + body + '\n' + self.save_state())
        script.chmod(0o600)
        log = self.directory / (str(position + 1) + '.log')
        with log.open('w') as output:
            context = json.loads(checked(self.context).read_text())
            environment = dict(os.environ, **checkout_images.ENVIRONMENT, NEXTCLOUD_E2E_FIXTURE=str(self.directory),
                               NEXTCLOUD_RUNTIME_JOURNAL=str(self.journal),
                               NEXTCLOUD_TEST_GATEWAY=context['gateway'],
                               NEXTCLOUD_TEST_HTTP_PORT=str(context['http']),
                               NEXTCLOUD_TEST_TURN_PORT=str(context['turn']),
                               NEXTCLOUD_TEST_JANUS_MIN=str(context['janus_min']),
                               NEXTCLOUD_TEST_JANUS_MAX=str(context['janus_max']),
                               NEXTCLOUD_TEST_RELAY_MIN=str(context['turn_min']),
                               NEXTCLOUD_TEST_RELAY_MAX=str(context['turn_max']),
                               NEXTCLOUD_TEST_OWNER=context['owner'],
                               COMPOSE_PROJECT_NAME=self.project,
                               HOST=context['gateway'] + ':' + str(context['http']), PROTOCOL='http')
            observed = subprocess.run(['bash', str(script), '--internal-run'], cwd=ROOT,
                                      env=environment,
                                      stdout=output, stderr=subprocess.STDOUT)
        text = log.read_text()
        print(text, end='', flush=True)
        if observed.returncode:
            return 1, ['Exit ' + str(observed.returncode) + ' in ' + identity + ':\n' + text]
        return 1, []

    def cases(self):
        first = self.sections[0][0]
        result = []
        prerequisites_by_section = (
            (), (0,), (1,), (2,), (2,), (2,), (2,), (2,), (2,), (2,),
            (2,), (2,), (2,), (2,), (2,), (14,), (14,), (16, 6), (16,), (16,),
            (19,), (20,), (19,), (22,), (14, 16), (16,), (2,), (2,), (22,),
        )
        if len(prerequisites_by_section) != len(self.sections):
            raise ValueError('Every E2E section needs an explicit prerequisite declaration')
        product_inputs = {}
        for source in [self.product_root / 'docker-compose.yml', self.product_root / '.env.sample',
                       *self.product_root.glob('*/docker-compose.yml')]:
            if not source.resolve().is_relative_to(self.product_root):
                raise ValueError('An E2E product input resolves outside its selected source')
            product_inputs[str(source.relative_to(self.product_root))] = hashlib.sha256(source.read_bytes()).hexdigest()
        helper = inspect.getsource(ShellJourney) + inspect.getsource(checked) + inspect.getsource(free_port)
        fixture_inputs = ''.join((ROOT / path).read_text() for path in (
            'tests/e2e/docker-compose.mail.yml', 'tests/e2e/docker-compose.office.yml',
            'tests/e2e/talk-turn-config.php', 'tests/e2e/setup-findings.php', 'tests/image_docker.py', 'tests/owned_compose.py'))
        for position, (identity, title, body) in enumerate(self.sections):
            prerequisites = tuple(dict.fromkeys(
                ([first] if position else []) + [self.sections[index][0] for index in prerequisites_by_section[position]]))
            result.append(Case(identity, lambda position=position: self.run(position),
                               requires=prerequisites, restore=(first,) if position else (), definition=hashlib.sha256(
                                   (self.preamble + body + helper + fixture_inputs + json.dumps(product_inputs, sort_keys=True)).encode()).hexdigest()))
        return result

    def cleanup(self):
        if (self.directory / 'creator.json').exists():
            from cleanup_runtime import clean_e2e_creator
            return clean_e2e_creator(self.directory, self.journal, os.environ.get('PACTA_LOCK_HOLDER_MACHINE', ''))
        if not self.state.exists():
            if self.context.exists() or (self.directory / 'owner.json').exists():
                raise ValueError('The E2E fixture has incomplete creator metadata; its resources were preserved')
            return
        result = subprocess.run(['bash', '-c', 'source ' + shlex.quote(str(self.state)) + '\ncleanup'],
                                cwd=ROOT, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise RuntimeError('E2E cleanup failed:\n' + result.stdout + result.stderr)
        self.state.unlink()


def build_cases(options):
    journey = ShellJourney(options)
    cases = journey.cases()
    health = cases[2].id
    signaling = [case.id for case in cases if case.id.startswith('e2e.talk-high-performance-backend-')]
    if len(signaling) != 1:
        raise ValueError('The real Talk fixture requires one signaling registration case')
    from media_runtime import build_cases as media_cases
    from appapi_runtime import build_deploy_cases
    from office_runtime import controller as office_controller
    office = office_controller(options)
    for position, kind in ((21, 'office'), (23, 'admin')):
        cases[position].run = lambda kind=kind: office.run(kind, office_settings(journey, kind))
        cases[position].definition += ''.join((ROOT / path).read_text() for path in (
            'tests/office_runtime.py', 'tests/e2e/office/office_test.py',
            'tests/e2e/office/admin_pages_test.py', 'tests/e2e/office/worker.py')) + inspect.getsource(office_settings)
    cases.extend(media_cases(options, signaling[0]))
    cases.extend(turn_cases(journey, signaling[0]))
    cases.extend(build_deploy_cases(options, health))
    return cases


def office_settings(journey, kind):
    from media_runtime import read_fixture_state, scalar
    values = read_fixture_state(journey)
    context = json.loads(checked(journey.context).read_text())
    if values['NEXTCLOUD_TEST_OWNER'] != context['owner']:
        raise ValueError('The Office fixture belongs to another retained caller')
    extra = {}
    for line in checked(journey.state).read_text().splitlines():
        match = re.fullmatch(r'declare (?:-x|--) (FILE_ID|DAV_PUBLIC_BASE|TEST_DOC|LOG_ALLOWED|BROWSER_ALLOWED)=(.*)', line)
        if match:
            if match[1] in extra:
                raise ValueError('The Office fixture repeats a saved setting')
            extra[match[1]] = scalar(match[2])
    settings = {'NC_URL': values['nc_url'], 'NC_USER': values['ADMIN_USER'], 'NC_PASSWORD': values['ADMIN_PASS']}
    if kind == 'office':
        if not all(extra.get(name) for name in ('FILE_ID', 'DAV_PUBLIC_BASE', 'TEST_DOC')):
            raise ValueError('The Office fixture has no retained uploaded document')
        settings.update(FILE_ID=extra['FILE_ID'], DAV_URL=extra['DAV_PUBLIC_BASE'].rstrip('/') + '/' + extra['TEST_DOC'])
    else:
        # the script saved what the browser may show; without it only the base list applies
        settings['ALLOWED'] = extra.get('BROWSER_ALLOWED') or (
            'AppAPI|Enabling PDF scripting|do not support end-to-end encrypted calls|'
            'The version you are running is not maintained anymore' + extra.get('LOG_ALLOWED', ''))
    return settings


def turn_cases(journey, prerequisite):
    from e2e.talk_transport import TurnTransport
    from media_runtime import scalar
    source = (ROOT / 'tests/e2e/talk_transport.py').read_text()

    def probe(method):
        path = checked(journey.state)
        values = {}
        wanted = {'COMPOSE_PROJECT_NAME', 'NEXTCLOUD_TEST_OWNER', 'TURN_HOST', 'TURN_PORT', 'NEXTCLOUD_TURN_SECRET'}
        for line in path.read_text().splitlines():
            match = re.fullmatch(r'declare (?:-x|--) ([A-Za-z_][A-Za-z0-9_]*)=(.*)', line)
            if match and match[1] in wanted:
                if match[1] in values:
                    raise ValueError('The synthetic TURN fixture repeats a setting')
                values[match[1]] = scalar(match[2])
        if not wanted.issubset(values):
            raise ValueError('The retained TURN fixture lacks its generated settings')
        context = json.loads(checked(journey.context).read_text())
        if values['NEXTCLOUD_TEST_OWNER'] != context['owner']:
            raise ValueError('The TURN fixture belongs to another retained caller')
        observed = subprocess.run(['docker', 'ps', '--all', '--quiet',
            '--filter', 'label=com.docker.compose.project=' + values['COMPOSE_PROJECT_NAME'],
            '--filter', 'label=com.docker.compose.service=coturn'], capture_output=True, text=True, timeout=30)
        identities = observed.stdout.split()
        if observed.returncode or len(identities) != 1:
            raise AssertionError('The owned E2E fixture has no unique TURN service')
        ownership = subprocess.run(['docker', 'inspect', '--format', '{{json .Config.Labels}}', identities[0]],
                                   capture_output=True, text=True, timeout=30)
        if ownership.returncode:
            raise AssertionError('The TURN fixture ownership could not be inspected: ' + ownership.stderr)
        labels = json.loads(ownership.stdout)
        if (labels.get('claude.machine-run') != context['owner']
                or labels.get('com.docker.compose.project') != values['COMPOSE_PROJECT_NAME']
                or Path(labels.get('com.docker.compose.project.working_dir', '')).resolve() != ROOT.resolve()):
            raise AssertionError('The TURN service belongs to another caller or project')
        facts = subprocess.run(['docker', 'inspect', '--format',
                                '{"State":{{json .State}},"NetworkSettings":{{json .NetworkSettings}}}', identities[0]],
                               capture_output=True, text=True, timeout=30)
        if facts.returncode:
            raise AssertionError('The TURN fixture could not be inspected: ' + facts.stderr)
        container = json.loads(facts.stdout)
        if not container['State']['Running'] or container['State'].get('Paused'):
            raise AssertionError('The TURN service is unavailable or belongs to another caller')
        bindings = [binding for port, rows in container['NetworkSettings']['Ports'].items()
                    if port.endswith('/udp') for binding in rows or []]
        if not any(row['HostIp'] == values['TURN_HOST'] and row['HostPort'] == values['TURN_PORT'] for row in bindings):
            raise AssertionError('The TURN probe endpoint differs from its owned service publication')
        environment = {'TURN_TEST_HOST': values['TURN_HOST'], 'TURN_TEST_PORT': values['TURN_PORT'],
                       'TURN_TEST_PEER_HOST': context['gateway'], 'TURN_TEST_SHARED_SECRET': values['NEXTCLOUD_TURN_SECRET']}
        previous = {name: os.environ.get(name) for name in environment}
        try:
            os.environ.update(environment)
            result = unittest.TestResult()
            TurnTransport(method).run(result)
            errors = [text for _, text in result.errors + result.failures]
            errors.extend('Skipped TURN case: ' + reason for _, reason in result.skipped)
            if errors:
                # the log of the TURN service names why it refused a request
                log = subprocess.run(['docker', 'logs', '--tail', '60', identities[0]],
                                     capture_output=True, text=True, timeout=30)
                errors.append('End of the log of the TURN service:\n' + (log.stdout + log.stderr).replace(
                    values['NEXTCLOUD_TURN_SECRET'], '[SYNTHETIC-SECRET]'))
            return result.testsRun, errors
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    return [Case('talk.turn.' + identity, lambda method=method: probe(method),
                 requires=(prerequisite,), restore=(prerequisite,),
                 definition=source + inspect.getsource(turn_cases) + inspect.getsource(scalar) + method)
            for identity, method in (
                ('udp', 'test_udp_allocation_relays_payload_in_both_directions'),
                ('tcp', 'test_tcp_allocation_relays_payload_in_both_directions'),
                ('authentication', 'test_wrong_credentials_cannot_allocate_a_relay'))]

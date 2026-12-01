"""Share one owned Chromium worker between office and administration journeys."""
import hashlib
import json
from pathlib import Path
import time

import regression
from e2e_cases import ShellJourney
from media_runtime import MediaFixture, checked
from prepare_images import IMAGES, source_hash
from regression_cycle import write_atomic

ROOT = Path(__file__).resolve().parent.parent
CONTROLLERS = {}


class OfficeFixture(MediaFixture):
    image = IMAGES['browser']
    create_options = ('--entrypoint', 'python3')
    worker_arguments = ('/work/worker.py',)
    output_directory = '/tmp/office-results'
    binding_name = 'e2e'

    def __init__(self, options):
        super().__init__(options)
        suffix = hashlib.sha256(str(self.journey.state).encode()).hexdigest()[:12]
        self.directory = checked(ROOT / '.test-results' / ('office-fixture-' + suffix))
        self.state_file = checked(self.directory / 'state.json')
        self.project = 'nextcloud-office-' + suffix
        self.name = self.project + '-browser'

    @property
    def labels(self):
        values = super().labels
        values['com.docker.compose.service'] = 'office-browser'
        return values

    def verify_image(self):
        record = json.loads(checked(ROOT / '.test-results/runtime-images.json').read_text())
        component = record['components']['browser']
        expected = {'source': source_hash(ROOT / 'tests/e2e/office'), 'pull': True}
        actual = self.docker('image', 'inspect', '--format', '{{.Id}}', self.image)
        if component['definition'] != expected or component['image'] != actual or record['images'].get(self.image) != actual:
            raise AssertionError('The office browser image has no current preparation record for these exact sources')
        return actual

    def fixture_configuration(self):
        project = self.values['COMPOSE_PROJECT_NAME']
        caller = self.values['NEXTCLOUD_TEST_OWNER']
        if self.queue_owner and caller != self.queue_owner:
            raise AssertionError('The office queue caller differs from the retained E2E caller')
        containers = self.docker('ps', '--all', '--quiet', '--filter',
                                 'label=com.docker.compose.project=' + project).split()
        if not containers:
            raise AssertionError('The office journey has no retained E2E containers')
        services = set()
        for identity in containers:
            labels = json.loads(self.docker('inspect', '--format', '{{json .Config.Labels}}', identity)) or {}
            if labels.get('com.docker.compose.project') != project or labels.get('claude.machine-run') != caller:
                raise AssertionError('An office E2E container belongs to another caller')
            if Path(labels.get('com.docker.compose.project.working_dir', '')).resolve() != ROOT.resolve():
                raise AssertionError('An office E2E container belongs to another working directory')
            services.add(labels.get('com.docker.compose.service'))
        if not {'nextcloud-nginx', 'nextcloud-php-fpm'}.issubset(services):
            raise AssertionError('The office journey has no complete retained Nextcloud service pair')
        fixture = {'isolated': True, 'owner': self.owner, 'compose_project': project,
                   'nc_url': self.values['nc_url'], 'output_directory': self.output_directory,
                   'timeout_ms': min(self.seconds * 1000, 120000)}
        return fixture, project + ':' + caller

    def run(self, selected, settings):
        if selected not in ('office', 'admin'):
            raise ValueError('The persistent office worker supports office and admin')
        self.startup()
        if not isinstance(settings, dict) or any(not isinstance(value, str) for value in settings.values()):
            raise ValueError('The office worker requires string settings from its isolated E2E section')
        for name, expected in (('NC_URL', self.values['nc_url']), ('NC_USER', self.values['ADMIN_USER']),
                               ('NC_PASSWORD', self.values['ADMIN_PASS'])):
            if settings.get(name) != expected:
                raise ValueError('The office settings differ from the proven synthetic E2E setting ' + name)
        if selected == 'office':
            if not settings.get('FILE_ID', '').isdigit():
                raise ValueError('The office journey requires the actual fixture document ID')
            if not settings.get('DAV_URL', '').startswith(self.values['nc_url'] + '/remote.php/dav/files/'):
                raise ValueError('The office journey document lies outside its isolated Nextcloud fixture')
        beginning = time.time()
        self.state['pending'] = selected
        self.state['pending_after'] = self.state.get('frames_consumed', 0)
        self.save()
        proof = checked(self.directory / (selected + '.json'))
        try:
            self.inspect_worker()
            self.process.stdin.write((json.dumps({'case': selected, 'settings': settings}) + '\n').encode())
            self.process.stdin.flush()
            result = self.receive(self.seconds)
            if result.get('case') != selected or type(result.get('passed')) is not bool:
                raise AssertionError('The persistent office worker returned another journey')
            self.artifacts()
            output = self.redact(str(result.get('output', '')))
            if output:
                print(output, end='' if output.endswith('\n') else '\n', flush=True)
            if not result['passed']:
                raise AssertionError(self.redact(str(result.get('error', 'The actual office journey failed'))))
            record = {'case': selected, 'owner': self.owner, 'container': self.state['container'],
                      'image': self.state['image'], 'fixture': self.state['fixture'],
                      'started': beginning, 'seconds': time.time() - beginning,
                      'outcome': 'passed', 'output': output}
            write_atomic(proof, record)
            self.state.pop('pending', None)
            self.state.pop('pending_after', None)
            self.save()
            return 1, []
        except Exception as error:
            write_atomic(proof, {'case': selected, 'owner': self.owner, 'container': self.state.get('container'),
                                 'started': beginning, 'seconds': time.time() - beginning,
                                 'outcome': 'failed', 'error': self.redact(str(error))})
            if self.process is not None and self.process.poll() is None:
                self.close()
            raise


def controller(options):
    key = str(ShellJourney(options).state)
    if key not in CONTROLLERS:
        CONTROLLERS[key] = OfficeFixture(options)
    return CONTROLLERS[key]


def cleanup(options):
    fixture = controller(options)
    if not fixture.state_file.exists():
        return {'project': fixture.project, 'removed': False}
    return fixture.close()

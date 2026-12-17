"""Exercise the start of php-fpm on a fresh installation: maintenance mode stays off while php-fpm serves."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import checkout_images
from db_auth_runtime import write_atomic_private
from oidc_runtime import OidcFixture, check, project_path, run
from regression_cycle import Case

ROOT = Path(__file__).resolve().parent.parent
CASE = 'startup.maintenance-stays-off-while-serving'
SERVICES = ('nextcloud-nginx', 'nextcloud-php-fpm', 'nextcloud-db', 'redis', 'access-fix')
# starts a request for status.php through nginx every 0.08 seconds on a fixed schedule, from a pool of 10 threads,
# so a slow answer stays in flight and the next request starts on time; every answer is one JSON line with the times
# its request started and ended. The host name is one of the trusted domains of custom.config.php.
POLLER = '''import concurrent.futures
import json
import sys
import threading
import time
import urllib.error
import urllib.request
lock = threading.Lock()
def ask():
    started = time.time()
    try:
        with urllib.request.urlopen('http://nextcloud-nginx:8080/status.php', timeout=5) as answer:
            status, body = answer.status, answer.read()
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read()
    except OSError as error:
        status, body = 0, str(error).encode()
    try:
        maintenance = json.loads(body).get('maintenance')
    except (ValueError, AttributeError):
        maintenance = None
    line = json.dumps({'time': started, 'ended': time.time(), 'status': status, 'maintenance': maintenance,
                       'body': '' if maintenance is not None else body[:200].decode('utf-8', 'replace')})
    with lock:
        sys.stdout.write(line + chr(10))
        sys.stdout.flush()
pool = concurrent.futures.ThreadPoolExecutor(max_workers=10)
due = time.time()
while True:
    pool.submit(ask)
    due += 0.08
    time.sleep(max(0, due - time.time()))
'''
# nginx answers 502 while php-fpm does not listen yet, and 0 stands for no answer at all
NOT_SERVING = (0, 502)
# the setup checks of a fresh installation end within minutes; 900 s leave room for a loaded runner
SETUP_CHECK_SECONDS = 900
# On Nextcloud 35 with the images of 1.1.62 (2026-12-17), maintenance mode was on for answers that started from
# 75.4 to 75.7 s and from 39.8 to 40.2 s after the first answer of php-fpm (12 answers each), so the window lasted
# at least 0.3 seconds; a larger gap between two requests could hide it.
LARGEST_GAP_SECONDS = 0.25
# php-fpm writes it to the container log once it accepts requests
READY = 'NOTICE: ready to handle connections'


class StartupFixture(OidcFixture):
    creator_prefix = 'local-startup-'
    credential_names = ('database', 'admin')

    def __init__(self, options):
        super().__init__(options)
        journal = str(options.journal or ROOT / '.test-results/startup.json')
        suffix = hashlib.sha256(journal.encode()).hexdigest()[:12]
        self.directory = project_path(ROOT / '.test-results' / ('startup-fixture-' + suffix))
        self.state_file = project_path(self.directory / 'state.json')
        self.compose_file = project_path(self.directory / 'compose.json')
        self.project = 'nextcloud-startup-' + suffix

    def render(self):
        """nginx, php-fpm, MariaDB, Redis and access-fix of the delivered Compose file, and the poller beside nginx;
        the passwords reach php-fpm and MariaDB as container environment."""
        credentials = self.credentials
        labels = {'claude.machine-run': self.owner, 'nextcloud.e2e-owner': checkout_images.OWNER}
        empty = self.directory / 'render.env'
        empty.write_text('')
        environment = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(self.directory),
                       'HOST': 'localhost', 'WEBROOT': '', 'PROTOCOL': 'http',
                       'NEXTCLOUD_DB_PASSWORD': 'unused', 'NEXTCLOUD_ADMIN_PASSWORD': 'unused',
                       'NEXTCLOUD_SIGNALING_SECRET': 'unused', 'NEXTCLOUD_TURN_SECRET': 'unused',
                       'NEXTCLOUD_HARP_SECRET': 'unused'}
        product = json.loads(run(['docker', 'compose', '--env-file', str(empty), '-f', str(self.root / 'docker-compose.yml'),
                                  'config', '--no-env-resolution', '--format', 'json'], environment=environment))
        services = {}
        for name in SERVICES:
            service = product['services'][name]
            for key in ('profiles', 'ports', 'build', 'secrets', 'depends_on'):
                service.pop(key, None)
            service['labels'] = {**(service.get('labels') or {}), **labels}
            service['restart'] = 'no'
            services[name] = service
        php = services['nextcloud-php-fpm']
        php['image'] = self.php_image
        php['environment'].update({'MYSQL_PASSWORD': credentials['database'], 'ADMIN_PWD': credentials['admin'],
                                   'NOTIFY_PUSH_HOST': '', 'NOTIFY_PUSH_ENDPOINT': '',
                                   'TALK_SIGNALING_HOST': '', 'TALK_SIGNALING_URL': ''})
        php['networks'] = {'nxinx-php': None, 'php-db': None, 'php-redis': None}
        services['nextcloud-nginx']['networks'] = {'nxinx-php': None}
        database = services['nextcloud-db']
        database['environment'].pop('MYSQL_PASSWORD_FILE')
        database['environment']['MYSQL_PASSWORD'] = credentials['database']
        database['networks'] = {'php-db': None}
        services['redis']['networks'] = {'php-redis': None}
        services['access-fix']['networks'] = {'php-db': None}
        services['poller'] = {'image': 'python:latest', 'command': ['python', '-c', POLLER], 'labels': labels,
                              'networks': {'nxinx-php': None}, 'user': '65532:65532', 'read_only': True,
                              'restart': 'no'}
        configuration = {'services': services,
                         'volumes': {name: {'labels': labels} for name in ('data', 'config', 'apps', 'db', 'redis')},
                         'networks': {name: {'labels': labels} for name in ('nxinx-php', 'php-db', 'php-redis')}}
        write_atomic_private(self.compose_file, configuration)

    def fresh(self):
        """A new stack whose start installs Nextcloud; nginx and the poller run from the beginning, so the poller
        asks status.php before php-fpm is healthy."""
        self.lifecycle_owner()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        if self.compose_file.is_file():
            self.compose('down', '--volumes', '--remove-orphans', timeout=240)
        self.render()
        self.compose('create', '--no-build', timeout=300)
        self.recorded()
        self.state['owner'] = self.owner
        self.save()
        self.compose('start', 'nextcloud-db', 'redis', 'access-fix')
        self.wait_access_fix()
        self.compose('start', 'nextcloud-php-fpm', 'nextcloud-nginx', 'poller')

    def redacted(self, text):
        for value in self.secret_values():
            text = text.replace(value, '[synthetic credential]')
        return text

    def log_lines(self):
        log = self.compose('logs', '--no-color', '--no-log-prefix', 'nextcloud-php-fpm', timeout=60)
        return self.redacted(log).splitlines()

    def setup_check_lines(self, lines):
        """The lines setup-checks.php has written so far, once its last line is there, else None."""
        lines = [line for line in lines if 'nextcloud-setup-check: ' in line]
        if any(line.endswith('nextcloud-setup-check: no errors and no warnings') or 'errors and warnings remain' in line
               for line in lines):
            return lines
        return None

    def wait_setup_checks(self):
        """The time the last line of setup-checks.php was seen, its lines, and the whole log of php-fpm."""
        deadline = time.monotonic() + SETUP_CHECK_SECONDS
        while True:
            log = self.log_lines()
            lines = self.setup_check_lines(log)
            if lines is not None:
                return time.time(), lines, log
            _, state = self.container('nextcloud-php-fpm')
            check(state.get('Running'), 'nextcloud-php-fpm stopped before the setup checks ended:\n'
                  + self.logs('nextcloud-php-fpm', 60))
            check(time.monotonic() < deadline, f'setup-checks.php wrote no last line within {SETUP_CHECK_SECONDS}s:\n'
                  + self.logs('nextcloud-php-fpm', 60))
            time.sleep(2)

    def samples(self):
        _, state = self.container('poller')
        check(state.get('Running'), 'the poller of status.php stopped:\n' + self.logs('poller', 40))
        output = self.compose('logs', '--no-color', '--no-log-prefix', 'poller', timeout=60)
        return [json.loads(line) for line in output.splitlines() if line.startswith('{')]


class Journeys:
    def __init__(self, options):
        self.fixture = StartupFixture(options)

    def maintenance_stays_off_while_serving(self):
        """From the first answer of php-fpm until setup-checks.php wrote its last line, status.php through nginx
        answers 200 with maintenance off, and the container log shows every maintenance:repair of the start before
        php-fpm accepts requests and none beside it."""
        fixture = self.fixture
        try:
            fixture.fresh()
            fixture.wait('nextcloud-php-fpm', 900, 'Nextcloud')
            ended, lines, log = fixture.wait_setup_checks()
            setup_checks = '\nsetup-checks.php:\n' + '\n'.join(lines)
            samples = sorted((sample for sample in fixture.samples() if sample['time'] <= ended),
                             key=lambda sample: sample['time'])
            serving = [sample for sample in samples if sample['status'] not in NOT_SERVING]
            check(serving, 'status.php through nginx never answered from php-fpm before the last line of'
                  ' setup-checks.php' + setup_checks)
            first = serving[0]['time']
            window = [sample for sample in samples if sample['time'] >= first]
            ready = next((index for index, line in enumerate(log) if READY in line), None)
            check(ready is not None, f'php-fpm wrote no «{READY}» to the container log' + setup_checks)
            repairs = [(index, line) for index, line in enumerate(log) if 'maintenance:repair' in line]
            started = [line for index, line in repairs if 'nextcloud-office-bootstrap: ' in line and index < ready]
            check(started, 'the start logged no maintenance:repair before php-fpm accepted requests:\n'
                  + '\n'.join(log[max(0, ready - 60):ready]))
            # both findings are reported together: the answers of status.php can miss a short window, the log cannot
            findings = []
            wrong = [sample for sample in window if sample['status'] != 200 or sample['maintenance'] is not False]
            if wrong:
                findings.append(f'{len(wrong)} of {len(window)} answers of status.php through nginx in the'
                                f' {ended - first:.0f}s between the first answer of php-fpm and the last line of'
                                f' setup-checks.php were not 200 with maintenance off, from {wrong[0]["time"] - first:.1f}s'
                                f' to {wrong[-1]["time"] - first:.1f}s after the first answer; first: {json.dumps(wrong[0])}')
            late = [line for index, line in repairs if 'nextcloud-office-bootstrap: ' in line and index > ready]
            beside = [line for index, line in repairs
                      if 'nextcloud-setup-check: ' in line or 'nextcloud-cron: ' in line]
            if late or beside:
                findings.append('the container log shows maintenance:repair while php-fpm accepted requests:\n'
                                + '\n'.join(late + beside))
            check(not findings, '\n'.join(findings) + setup_checks)
            moments = [*(sample['time'] for sample in window), ended]
            gaps = sorted(((later - earlier, earlier - first) for earlier, later in zip(moments, moments[1:])),
                          reverse=True)
            largest = ', '.join(f'{gap:.2f}s at {offset:.1f}s' for gap, offset in gaps[:3])
            check(gaps[0][0] <= LARGEST_GAP_SECONDS,
                  f'no request for status.php through nginx started for {gaps[0][0]:.2f}s, {gaps[0][1]:.1f}s after the'
                  f' first answer of php-fpm ({len(window)} answers in {ended - first:.0f}s; largest gaps {largest})'
                  + setup_checks)
            # a check that remains is written with its class, as «warning <name> (<class>): <description>»
            remaining = [line for line in lines if 'MimeTypeMigrationAvailable' in line]
            check(not remaining, 'the setup check of the mimetype migrations still warns after the start' + setup_checks)
            print(f'{len(window)} answers in {ended - first:.0f}s, largest gaps {largest}; maintenance:repair of the'
                  f' start:\n' + '\n'.join(started) + setup_checks)
        finally:
            fixture.cleanup()
        return 6, []


def build_cases(options):
    journeys = Journeys(options)
    definition = hashlib.sha256(''.join(
        (ROOT / name).read_text() for name in ('tests/startup_runtime.py', 'tests/oidc_runtime.py',
                                               'tests/db_auth_runtime.py', 'php-fpm/office-bootstrap.php',
                                               'php-fpm/cron.php', 'php-fpm/setup-checks.php',
                                               'php-fpm/mimetype-migrations.php',
                                               # the services the fixture takes from the delivered stack
                                               'docker-compose.yml', 'php-fpm/docker-compose.yml',
                                               'nginx/docker-compose.yml')
        if (ROOT / name).is_file()).encode()).hexdigest()
    return [Case(CASE, journeys.maintenance_stays_off_while_serving, requires=('build.current-images',),
                 definition=definition)]


def cleanup(options):
    return StartupFixture(options).cleanup()


if __name__ == '__main__':
    from regression import main
    raise SystemExit(main(['--suite', 'startup', *sys.argv[1:]]))

"""Exercise the OpenID Connect login against a real Authentik with owned, isolated fixtures."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid

import checkout_images
from regression_cycle import Case, write_atomic

ROOT = Path(__file__).resolve().parent.parent
PROVIDER = 'Authentik Test'
# Both names are served on the standard HTTPS port. The TLS front of the image delivers the Host header
# without a port, so a name with another port would give Authentik an issuer and endpoint addresses that
# the clients could not follow.
NEXTCLOUD = 'nextcloud.test'
AUTHENTIK = 'authentik.test'
# a TCP forwarder from port 443, which the reverse proxy cannot bind without root, to its port 8443, and from
# port 80 to the plain http port of nginx, the way a cluster ingress without TLS delivers Nextcloud
PORT_FORWARD = '''import asyncio
import functools
async def pipe(source, target):
    try:
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
    except OSError:
        pass
    finally:
        target.close()
async def handle(host, port, source, target):
    try:
        upstream = await asyncio.open_connection(host, port)
    except OSError:
        target.close()
        return
    await asyncio.gather(pipe(source, upstream[1]), pipe(upstream[0], target), return_exceptions=True)
async def main():
    servers = [await asyncio.start_server(functools.partial(handle, host, port), '0.0.0.0', listen)
               for listen, host, port in ((443, 'reverse-proxy', 8443), (80, 'nextcloud-nginx', 8080))]
    await asyncio.gather(*(server.serve_forever() for server in servers))
asyncio.run(main())
'''
TLS_NAME = 'nextcloud.test'
TLS_NAMES = (TLS_NAME, 'authentik.test')
TEST_USER = 'oidc-user'
DISCOVERY = 'https://' + AUTHENTIK + '/application/o/nextcloud/.well-known/openid-configuration'
BASE = {'secret': 'correct', 'env': {'OIDC_DISCOVERY_URI': DISCOVERY, 'OIDC_PROVIDER_ID': PROVIDER,
                                    'OIDC_CLIENT_ID': 'nextcloud', 'OIDC_GROUPS': '1', 'OIDC_ONLY': '0'}}
FIRST = 'oidc.stack-without-variables'
SERVICES = ('nextcloud-nginx', 'nextcloud-php-fpm', 'nextcloud-db', 'redis', 'access-fix')
CREDENTIALS = ('database', 'admin', 'secret', 'wrong', 'user', 'authentik_key', 'authentik_database', 'bootstrap')


def project_path(path):
    path = Path(path)
    if not path.resolve().is_relative_to((ROOT / '.test-results').resolve()):
        raise ValueError('The OpenID Connect fixture path must remain inside the project result directory')
    return path


def run(command, timeout=60, environment=None, standard_input=None, redact=()):
    result = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True,
                            timeout=timeout, input=standard_input)
    if result.returncode:
        diagnostic = result.stdout + result.stderr
        for value in redact:
            diagnostic = diagnostic.replace(value, '[synthetic credential]')
        raise AssertionError(f'{command[0]} returned {result.returncode}: {diagnostic[-6000:]}')
    return result.stdout.strip()


def source_hash(directory):
    files = {}
    for current, subdirectories, filenames in os.walk(directory):
        subdirectories[:] = [name for name in subdirectories if name != '__pycache__']
        for name in filenames:
            path = Path(current) / name
            files[str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def local_image(image):
    result = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        if 'no such image' in result.stderr.lower():
            return None
        raise AssertionError('The fixture image inspection failed: ' + result.stderr)
    return result.stdout.strip()


class OidcFixture:
    creator_prefix = 'local-oidc-'
    credential_names = CREDENTIALS

    def __init__(self, options):
        self.root = options.product_root.resolve() if options.product_root else ROOT
        if not any(self.root.is_relative_to(base) for base in (ROOT, Path(tempfile.gettempdir()) / ('claude-' + str(os.getuid())))):
            raise ValueError('The selected OpenID Connect product source lies outside the project or scratchpad')
        journal = str(options.journal or ROOT / '.test-results/oidc.json')
        suffix = hashlib.sha256(journal.encode()).hexdigest()[:12]
        self.directory = project_path(ROOT / '.test-results' / ('oidc-fixture-' + suffix))
        self.state_file = project_path(self.directory / 'state.json')
        self.compose_file = project_path(self.directory / 'compose.json')
        self.project = 'nextcloud-oidc-' + suffix
        self.queue_owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE', '')
        self.php_image = (getattr(options, 'images', None)
                          or [os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm')])[0]
        self._state = None

    @property
    def state(self):
        if self._state is None:
            path = project_path(self.state_file)
            self._state = json.loads(path.read_text()) if path.is_file() else {'project': self.project}
            if not isinstance(self._state, dict) or self._state.get('project') != self.project:
                raise ValueError('The retained OpenID Connect fixture state identifies another project')
        return self._state

    @property
    def owner(self):
        if self.queue_owner:
            return self.queue_owner
        creator = self.state.get('local_creator')
        if creator is None:
            creator = {'id': self.creator_prefix + uuid.uuid4().hex, 'uid': os.getuid()}
            self.state['local_creator'] = creator
        if creator.get('uid') != os.getuid() or not re.fullmatch(re.escape(self.creator_prefix) + r'[a-f0-9]{32}', creator.get('id', '')):
            raise ValueError('The retained local test creator does not identify this user')
        return creator['id']

    def save(self):
        write_atomic(project_path(self.state_file), self.state)

    @property
    def credentials(self):
        stored = self.state.setdefault('credentials', {})
        for name in self.credential_names:
            stored.setdefault(name, secrets.token_hex(24))
        return stored

    def secret_values(self):
        return [value for value in self.credentials.values()]

    def compose(self, *arguments, timeout=120, standard_input=None):
        return run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                    '-f', str(self.compose_file), *arguments], timeout=timeout,
                   standard_input=standard_input, redact=self.secret_values())

    def container(self, service):
        identity = self.compose('ps', '--all', '--quiet', service)
        if not identity or '\n' in identity:
            raise AssertionError('The owned fixture has no unique ' + service + ' container')
        labels = json.loads(run(['docker', 'inspect', '--format', '{{json .Config.Labels}}', identity]))
        if labels.get('com.docker.compose.project') != self.project or labels.get('claude.machine-run') != self.owner:
            raise AssertionError('The fixture container has another owner')
        state = json.loads(run(['docker', 'inspect', '--format', '{{json .State}}', identity]))
        return identity, state

    def lifecycle_owner(self):
        rows = run(['docker', 'ps', '--all', '--filter', 'label=com.docker.compose.project=' + self.project,
                    '--format', '{"owner":{{json (.Label "claude.machine-run")}}}'])
        for row in rows.splitlines():
            if json.loads(row).get('owner') != self.owner:
                raise AssertionError('An existing fixture container belongs to another caller')
        for resource in ('volume', 'network'):
            names = run(['docker', resource, 'ls', '--filter', 'label=com.docker.compose.project=' + self.project,
                         '--format', '{{.Name}}'])
            for name in names.splitlines():
                labels = json.loads(run(['docker', resource, 'inspect', '--format', '{{json .Labels}}', name]))
                if not labels or labels.get('claude.machine-run') != self.owner:
                    raise AssertionError('An existing fixture ' + resource + ' belongs to another caller')

    def recorded(self):
        if not self.queue_owner:
            return
        path = Path.home() / '.claude/locks/runs' / (re.sub('[^A-Za-z0-9._-]', '_', self.owner) + '.json')
        deadline = time.monotonic() + 50
        while True:
            if path.is_file():
                record = json.loads(path.read_text())
                if record.get('who') == self.owner and self.project in record.get('projects', []):
                    return
            if time.monotonic() >= deadline:
                break
            time.sleep(1)
        raise AssertionError('The queue did not record the attributed fixture before startup')

    def images(self):
        authentik = 'mwaeckerlin/nextcloud:oidc-authentik-' + source_hash(ROOT / 'tests/e2e/authentik')[:12]
        base = local_image(checkout_images.BROWSER)
        if base is None:
            raise AssertionError('The office browser image is not prepared; run npm run test:runtime:prepare')
        browser = 'mwaeckerlin/nextcloud:oidc-browser-' + hashlib.sha256(
            (source_hash(ROOT / 'tests/e2e/oidc') + base).encode()).hexdigest()[:12]
        return authentik, browser

    def certificates(self):
        """A test CA and a certificate for the public host name, generated once per fixture; the browser
        trusts the CA through its SPKI hash, so no certificate error is ignored for any other CA."""
        directory = project_path(self.directory / 'tls')
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o755)
        if not (directory / 'fullchain.pem').is_file():
            def openssl(*arguments, standard_input=None):
                result = subprocess.run(['openssl', *arguments], cwd=directory, capture_output=True,
                                        timeout=300, input=standard_input)
                if result.returncode:
                    raise AssertionError('openssl ' + arguments[0] + ' failed: ' + result.stderr.decode())
                return result.stdout
            openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'ca.key', '-out', 'ca.crt',
                    '-days', '3', '-subj', '/CN=Nextcloud OpenID Connect test CA',
                    '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign,cRLSign')
            openssl('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'privkey.pem', '-out', 'leaf.csr',
                    '-subj', '/CN=' + TLS_NAME)
            (directory / 'leaf.ext').write_text('subjectAltName=' + ','.join('DNS:' + name for name in TLS_NAMES) + '\n')
            openssl('x509', '-req', '-in', 'leaf.csr', '-CA', 'ca.crt', '-CAkey', 'ca.key', '-CAcreateserial',
                    '-out', 'leaf.crt', '-days', '3', '-extfile', 'leaf.ext')
            (directory / 'fullchain.pem').write_bytes((directory / 'leaf.crt').read_bytes() + (directory / 'ca.crt').read_bytes())
            openssl('dhparam', '-out', 'dhparam.pem', '2048')
            for name in ('fullchain.pem', 'privkey.pem', 'dhparam.pem', 'ca.crt'):
                (directory / name).chmod(0o644)
        public = subprocess.run(['openssl', 'x509', '-in', 'ca.crt', '-pubkey', '-noout'], cwd=directory,
                                capture_output=True, timeout=60, check=True).stdout
        der = subprocess.run(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=public,
                             capture_output=True, timeout=60, check=True).stdout
        self.state['spki'] = base64.b64encode(hashlib.sha256(der).digest()).decode()
        return directory

    def render(self, settings):
        """Write the complete Compose model of the fixture; the settings are the
        OpenID Connect variables and the client secret of the next start."""
        credentials = self.credentials
        authentik_image, browser_image = self.images()
        owner = self.owner
        labels = {'claude.machine-run': owner, 'nextcloud.e2e-owner': checkout_images.OWNER}
        secrets_directory = project_path(self.directory / 'secrets')
        secrets_directory.mkdir(parents=True, exist_ok=True)
        secrets_directory.chmod(0o755)
        files = {'nextcloud_db_password': credentials['database'],
                 'nextcloud_admin_password': credentials['admin'],
                 # a newline ends the file as an editor or `echo` leaves it
                 'nextcloud_oidc_client_secret': (credentials['wrong'] if settings and settings['secret'] == 'wrong'
                                                  else credentials['secret']) + '\n'}
        for name, value in files.items():
            path = secrets_directory / name
            # replaced in place: the container sees the new content of its mounted file
            path.write_text(value)
            path.chmod(0o644)
        empty = self.directory / 'render.env'
        empty.write_text('')
        environment = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(self.directory),
                       'HOST': NEXTCLOUD, 'WEBROOT': '', 'PROTOCOL': 'https',
                       'NEXTCLOUD_DB_PASSWORD': 'unused', 'NEXTCLOUD_ADMIN_PASSWORD': 'unused',
                       'NEXTCLOUD_SIGNALING_SECRET': 'unused', 'NEXTCLOUD_TURN_SECRET': 'unused',
                       'NEXTCLOUD_HARP_SECRET': 'unused'}
        product = json.loads(run(['docker', 'compose', '--env-file', str(empty), '-f', str(self.root / 'docker-compose.yml'),
                                  'config', '--no-env-resolution', '--format', 'json'], environment=environment))
        services = {}
        for name in SERVICES:
            service = product['services'][name]
            service.pop('profiles', None)
            service.pop('ports', None)
            service['labels'] = {**(service.get('labels') or {}), **labels}
            services[name] = service
        php = services['nextcloud-php-fpm']
        php['image'] = self.php_image
        php.pop('build', None)
        php['depends_on'] = {'nextcloud-db': {'condition': 'service_started'},
                             'redis': {'condition': 'service_healthy'},
                             'authentik': {'condition': 'service_healthy'}}
        php['environment'].update({'NOTIFY_PUSH_HOST': '', 'NOTIFY_PUSH_ENDPOINT': '', 'TALK_SIGNALING_HOST': '',
                                   'TALK_SIGNALING_URL': '', 'NC_allow_local_remote_servers': 'true'})
        php['environment'].update((settings or {}).get('env', {}))
        php['secrets'] = [secret for secret in php.get('secrets', []) if secret['source'] in files]
        php['secrets'].extend([{'source': 'nextcloud_oidc_client_secret'}, {'source': 'tls_ca', 'mode': 292}])
        php['networks'] = {'nxinx-php': None, 'php-db': None, 'php-redis': None, 'fixture': None}
        nginx = services['nextcloud-nginx']
        nginx['networks'] = {'nxinx-php': None, 'fixture': None}
        tls = project_path(self.certificates())
        services['reverse-proxy'] = {
            'image': 'mwaeckerlin/reverse-proxy', 'labels': labels, 'networks': {'fixture': None},
            'environment': {'FORWARD': TLS_NAME + ' nextcloud-nginx:8080\nauthentik.test authentik:9000',
                            'DHPARAM_FILE': '/run/secrets/tls_dhparam'},
            'depends_on': {'nextcloud-nginx': {'condition': 'service_started'}},
            'secrets': [entry for name in TLS_NAMES for entry in (
                {'source': 'tls_fullchain', 'target': '/etc/letsencrypt/live/' + name + '/fullchain.pem', 'mode': 292},
                {'source': 'tls_privkey', 'target': '/etc/letsencrypt/live/' + name + '/privkey.pem', 'mode': 292})]
            + [{'source': 'tls_dhparam', 'mode': 292}]}
        services['port-forward'] = {
            'image': 'python:latest', 'command': ['python', '-c', PORT_FORWARD], 'labels': labels,
            'networks': {'fixture': {'aliases': list(TLS_NAMES)}}, 'user': '65532:65532', 'read_only': True,
            'sysctls': {'net.ipv4.ip_unprivileged_port_start': '0'}, 'restart': 'no',
            'depends_on': {'reverse-proxy': {'condition': 'service_started'}}}
        services['nextcloud-db']['networks'] = {'php-db': None}
        services['redis']['networks'] = {'php-redis': None}
        services['access-fix']['networks'] = {'php-db': None}
        authentik = {'image': authentik_image, 'build': {'context': str(ROOT / 'tests/e2e/authentik')},
                     'user': '1000:1000', 'labels': labels, 'networks': {'fixture': None},
                     'depends_on': {'authentik-db': {'condition': 'service_healthy'}},
                     'volumes': [{'type': 'volume', 'source': 'authentik-media', 'target': '/media'}],
                     'healthcheck': {'test': ['CMD', 'ak', 'healthcheck'], 'interval': '5s', 'timeout': '10s',
                                     'retries': 120, 'start_period': '30s'},
                     'environment': {
                         'AUTHENTIK_SECRET_KEY': credentials['authentik_key'],
                         'AUTHENTIK_POSTGRESQL__HOST': 'authentik-db', 'AUTHENTIK_POSTGRESQL__USER': 'authentik',
                         'AUTHENTIK_POSTGRESQL__NAME': 'authentik',
                         'AUTHENTIK_POSTGRESQL__PASSWORD': credentials['authentik_database'],
                         'AUTHENTIK_BOOTSTRAP_PASSWORD': credentials['bootstrap'],
                         'AUTHENTIK_ERROR_REPORTING__ENABLED': 'false', 'AUTHENTIK_DISABLE_UPDATE_CHECK': 'true',
                         'NEXTCLOUD_OIDC_SECRET': credentials['secret'],
                         # http for the case of a Nextcloud behind a plain http ingress
                         'NEXTCLOUD_REDIRECT_REGEX': 'https?://' + NEXTCLOUD.replace('.', '\\.') + '/.*',
                         'OIDC_TEST_USER': TEST_USER, 'OIDC_TEST_PASSWORD': credentials['user']}}
        services['authentik'] = {**authentik, 'command': 'server'}
        worker = {name: value for name, value in authentik.items() if name != 'build'}
        services['authentik-worker'] = {**worker, 'command': 'worker', 'networks': {'fixture': None}}
        services['authentik-db'] = {
            'image': 'postgres:latest', 'user': 'postgres:postgres', 'labels': labels,
            'networks': {'fixture': None},
            'environment': {'POSTGRES_USER': 'authentik', 'POSTGRES_PASSWORD': credentials['authentik_database'],
                            'POSTGRES_DB': 'authentik', 'PGDATA': '/var/lib/postgresql/data'},
            'volumes': [{'type': 'volume', 'source': 'authentik-db', 'target': '/var/lib/postgresql'}],
            'healthcheck': {'test': ['CMD-SHELL', 'pg_isready -U authentik -d authentik'],
                            'interval': '3s', 'timeout': '3s', 'retries': 40}}
        services['browser'] = {'image': browser_image,
                               'build': {'context': str(ROOT / 'tests/e2e/oidc'),
                                         'args': {'BASE_IMAGE': checkout_images.BROWSER}},
                               'profiles': ['tools'], 'labels': labels, 'networks': {'fixture': None},
                               'shm_size': '1gb', 'restart': 'no'}
        used_volumes = {'data', 'config', 'apps', 'db', 'redis', 'authentik-db', 'authentik-media'}
        configuration = {'services': services,
                         'volumes': {name: {'labels': labels} for name in sorted(used_volumes)},
                         'networks': {name: {'labels': labels} for name in ('nxinx-php', 'php-db', 'php-redis', 'fixture')},
                         'secrets': {**{name: {'file': str(secrets_directory / name)} for name in files},
                                     'tls_fullchain': {'file': str(tls / 'fullchain.pem')},
                                     'tls_privkey': {'file': str(tls / 'privkey.pem')},
                                     'tls_dhparam': {'file': str(tls / 'dhparam.pem')},
                                     'tls_ca': {'file': str(tls / 'ca.crt')}}}
        write_atomic(self.compose_file, configuration)
        self.compose_file.chmod(0o600)
        self.state['settings'] = settings
        self.state['images'] = {'authentik': authentik_image, 'browser': browser_image}
        self.save()

    def ensure_images(self):
        for service, image in (('authentik', self.state['images']['authentik']),
                               ('browser', self.state['images']['browser'])):
            if not local_image(image):
                self.compose('build', service, timeout=1800)

    def wait(self, service, seconds, description):
        deadline = time.monotonic() + seconds
        while True:
            identity, state = self.container(service)
            if state.get('Running') and state.get('Health', {}).get('Status', 'healthy') == 'healthy':
                return
            if state.get('Status') in ('exited', 'dead'):
                raise AssertionError(description + ' exited:\n' + self.logs(service, 60))
            if time.monotonic() >= deadline:
                break
            time.sleep(3)
        raise AssertionError(description + ' was not healthy in ' + str(seconds) + 's:\n' + self.logs(service, 60))

    def wait_access_fix(self):
        """access-fix keeps running after it changed the owner of every file below /app; it prints «done» once the
        recursive change has ended. 120 s: the volumes are new and nearly empty, so the change takes seconds."""
        deadline = time.monotonic() + 120
        while True:
            logs = subprocess.run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                                   '-f', str(self.compose_file), 'logs', '--no-color', '--no-log-prefix', 'access-fix'],
                                  cwd=ROOT, capture_output=True, text=True, timeout=60).stdout
            if 'done' in logs.splitlines():
                return
            _, state = self.container('access-fix')
            check(state.get('Status') != 'exited', 'access-fix ended without changing the owner:\n' + logs[-3000:])
            check(time.monotonic() < deadline, 'access-fix did not change the owner within 120s:\n' + logs[-3000:])
            time.sleep(2)

    def logs(self, service, lines, since=None):
        result = subprocess.run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                                 '-f', str(self.compose_file), 'logs', '--no-color', '--tail', str(lines),
                                 *(['--since', since] if since else []), service],
                                cwd=ROOT, capture_output=True, text=True, timeout=60)
        text = result.stdout + result.stderr
        for value in self.secret_values():
            text = text.replace(value, '[synthetic credential]')
        return text

    def occ(self, *arguments):
        return self.compose('exec', '-T', 'nextcloud-php-fpm', 'php', '/app/occ', *arguments,
                            '--no-warnings', '--no-ansi')

    def php_code(self, code):
        return self.compose('exec', '-T', 'nextcloud-php-fpm', 'php', '-r', code)

    def wait_discovery(self):
        code = ('$c = @file_get_contents("' + DISCOVERY + '", false, stream_context_create('
                '["ssl" => ["verify_peer" => false, "verify_peer_name" => false]])); '
                'echo $c === false ? "unreachable" : (json_decode($c, true)["issuer"] ?? "no issuer");')
        deadline = time.monotonic() + 300
        while True:
            answer = self.php_code(code)
            if answer.startswith('https://' + AUTHENTIK):
                return answer
            if time.monotonic() >= deadline:
                raise AssertionError('Authentik published no discovery document: ' + answer
                                     + ''.join('\n--- log of ' + service + ':\n' + self.logs(service, lines)
                                               for service, lines in (('authentik', 30), ('authentik-worker', 80),
                                                                      ('reverse-proxy', 30), ('port-forward', 10))))
            time.sleep(5)

    def fresh(self):
        self.lifecycle_owner()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        if self.compose_file.is_file():
            self.compose('down', '--volumes', '--remove-orphans', timeout=240)
        self.state.pop('settings', None)
        self.state.pop('user_password_set', None)
        self.render(None)
        self.ensure_images()
        self.compose('create', '--no-build', timeout=300)
        self.recorded()
        self.compose('start', 'authentik-db', 'nextcloud-db', 'redis', 'access-fix')
        self.compose('start', 'authentik', 'authentik-worker')
        self.wait('authentik', 600, 'Authentik')
        self.compose('start', 'nextcloud-php-fpm', 'nextcloud-nginx', 'reverse-proxy', 'port-forward')
        self.wait('nextcloud-php-fpm', 900, 'Nextcloud')
        self.wait_front()
        # Nextcloud trusts the test CA the way an administrator makes it trust a private CA
        self.occ('security:certificates:import', '/run/secrets/tls_ca')
        listing = self.occ('security:certificates')
        check('tls_ca' in listing, 'the test CA was not imported into Nextcloud: ' + listing)
        self.state['owner'] = self.owner
        self.save()

    def apply(self, settings, restart=False):
        """Start Nextcloud with the given OpenID Connect settings, as a restart of the operator would."""
        if not self.compose_file.is_file() or self.state.get('owner') != self.owner:
            raise AssertionError('The OpenID Connect fixture is not started')
        if self.state.get('settings') == settings and not restart:
            try:
                self.wait('nextcloud-php-fpm', 60, 'Nextcloud')
                self.wait('nextcloud-nginx', 60, 'nginx')
                return False
            except AssertionError:
                pass
        self.render(settings)
        self.compose('up', '--detach', '--no-deps', '--no-build', '--force-recreate',
                     'nextcloud-php-fpm', timeout=300)
        self.wait('nextcloud-php-fpm', 900, 'Nextcloud')
        self.wait_discovery()
        self.ensure_test_user()
        self.wait_front()
        return True

    def ensure_test_user(self):
        """The blueprint creates the user; its password is set here once, so a journey never depends on
        whether the blueprint format applied it."""
        if self.state.get('user_password_set'):
            return
        code = ('from authentik.core.models import User; u = User.objects.get(username="' + TEST_USER + '"); '
                'u.set_password("' + self.credentials['user'] + '"); u.save(); print("password set")')
        check('password set' in self.compose('exec', '-T', 'authentik', 'ak', 'shell', '-c', code),
              'the password of the test user could not be set')
        self.state['user_password_set'] = True
        self.save()

    def wait_front(self):
        """The TLS front answers for the public address, before any browser journey starts."""
        code = ('$c = @file_get_contents("https://' + NEXTCLOUD + '/status.php", false, stream_context_create('
                '["ssl" => ["verify_peer" => false, "verify_peer_name" => false]])); '
                'echo $c === false ? "unreachable" : $c;')
        deadline = time.monotonic() + 180
        while True:
            answer = self.php_code(code)
            if '"installed":true' in answer:
                return
            if time.monotonic() >= deadline:
                raise AssertionError('The TLS front does not deliver Nextcloud: ' + answer + '\n' + self.logs('reverse-proxy', 40))
            time.sleep(3)

    def journey(self, case, **extra):
        credentials = self.credentials
        payload = {'case': case, 'nextcloud': 'https://' + NEXTCLOUD, 'spki': self.state['spki'],
                   'authentik': AUTHENTIK, 'provider': PROVIDER,
                   'user': TEST_USER, 'password': credentials['user'], 'admin_password': credentials['admin'], **extra}
        output = run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                      '-f', str(self.compose_file), 'run', '--rm', '--no-deps', '-T', 'browser'],
                     timeout=600, standard_input=json.dumps(payload), redact=self.secret_values())
        answer = json.loads(output.splitlines()[-1])
        if not answer.get('passed'):
            raise AssertionError('The browser journey ' + case + ' failed: ' + str(answer.get('error')))
        return answer['result']

    def users(self):
        """The users created by the OpenID Connect app, with their user IDs."""
        rows = json.loads(self.occ('user:list', '--output=json'))
        return sorted(rows)

    def log_lines(self):
        return self.php_code('echo file_get_contents("/app/data/nextcloud.log");').splitlines()

    def provider_log(self):
        return '\n'.join(line for line in self.logs('nextcloud-php-fpm', 4000).splitlines()
                         if 'user_oidc' in line or 'allow_multiple_user_backends' in line or 'OpenID Connect' in line
                         or 'allow_insecure_http' in line or 'OIDC_ALLOW_INSECURE_HTTP' in line)

    def start_log(self):
        """Every line the current start of php-fpm wrote, the occ output of each step included. A restart keeps the
        container and its log, so the lines of earlier starts are cut off at the start time of the container."""
        _, state = self.container('nextcloud-php-fpm')
        return '\n'.join(line for line in self.logs('nextcloud-php-fpm', 'all', since=state['StartedAt']).splitlines()
                         if 'nextcloud-office-bootstrap:' in line)

    def check_start(self, condition, message):
        """An assertion about what the start did; its failure carries the lines of the start, so a CI log names the cause."""
        if not condition:
            try:
                lines = self.start_log()
            except AssertionError as error:
                lines = 'unavailable: ' + str(error)
            raise AssertionError(message + '\nThe start of php-fpm wrote:\n' + lines)

    def cleanup(self):
        self.lifecycle_owner()
        if self.compose_file.is_file():
            self.compose('down', '--volumes', '--remove-orphans', timeout=240)
            for kind in ('container', 'volume', 'network'):
                command = ['docker', 'ps', '--all'] if kind == 'container' else ['docker', kind, 'ls']
                remaining = run([*command, '--filter', 'label=com.docker.compose.project=' + self.project,
                                 '--format', '{{.ID}}' if kind != 'volume' else '{{.Name}}'])
                if remaining:
                    raise AssertionError('Owned OpenID Connect fixture ' + kind + ' resources remain: ' + remaining)
            self.state['cleaned'] = True
            self.save()
        return {'project': self.project, 'removed': True}


def known_log_errors():
    specification = importlib.util.spec_from_file_location('known_log_errors', ROOT / 'tests/e2e/known-log-errors.py')
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def readme_example():
    """The yaml example of the README section «OpenID Connect»: its environment and secret names."""
    text = (ROOT / 'README.md').read_text()
    block = text.split('### OpenID Connect', 1)[1].split('```yaml', 1)[1].split('```', 1)[0]
    environment, secrets_used, section = {}, [], None
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.endswith(':') and not stripped.startswith('-'):
            section = stripped[:-1]
        elif section == 'environment' and ': ' in stripped:
            name, _, value = stripped.partition(': ')
            environment[name] = value
        elif section == 'secrets' and stripped.startswith('- '):
            secrets_used.append(stripped[2:])
    return environment, secrets_used


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class Journeys:
    def __init__(self, options):
        self.fixture = OidcFixture(options)

    def stack_without_variables(self):
        fixture = self.fixture
        fixture.fresh()
        apps = json.loads(fixture.occ('app:list', '--output=json'))
        fixture.check_start('user_oidc' not in apps.get('enabled', {}) and 'user_oidc' not in apps.get('disabled', {}),
                            'the app user_oidc is installed although no OIDC variable is set')
        fixture.check_start(not fixture.provider_log(),
                            'the start logged OpenID Connect steps without any OIDC variable:\n' + fixture.provider_log())
        page = fixture.journey('login-page')
        fixture.check_start(page == {'oidc_link': False, 'local_form': True},
                            'the login page without OIDC variables differs from the plain login form: ' + json.dumps(page))
        return 3, []

    def provider_registered(self):
        fixture = self.fixture
        environment, secrets_used = readme_example()
        check(secrets_used == ['nextcloud_oidc_client_secret'], 'the README example mounts another secret: ' + str(secrets_used))
        for name, value in environment.items():
            check(name in BASE['env'] and (name == 'OIDC_DISCOVERY_URI' or BASE['env'][name] == value),
                  'the stack does not run the README example variable ' + name + ': ' + value)
        fixture.apply(BASE)
        apps = json.loads(fixture.occ('app:list', '--output=json'))
        fixture.check_start('user_oidc' in apps.get('enabled', {}), 'the start did not install and enable user_oidc')
        log = fixture.provider_log()
        fixture.check_start(re.search(r'user_oidc:provider ' + PROVIDER + r' returned 0', log), 'the start logged no registered provider:\n' + log)
        providers = json.loads(fixture.occ('user_oidc:provider', '--output=json'))
        fixture.check_start([row['discoveryEndpoint'] for row in providers if row['identifier'] == PROVIDER] == [DISCOVERY],
                            'the provider is not registered: ' + json.dumps(providers))
        fixture.apply(BASE, restart=True)
        again = json.loads(fixture.occ('user_oidc:provider', '--output=json'))
        fixture.check_start(len(again) == 1 and again[0]['clientId'] == 'nextcloud',
                            'a restart registered the provider twice or changed it: ' + json.dumps(again))
        page = fixture.journey('login-page')
        fixture.check_start(page == {'oidc_link': True, 'local_form': True},
                            'the login page offers no provider beside the login form: ' + json.dumps(page))
        return 5, []

    def login_creates_user(self):
        fixture = self.fixture
        fixture.apply(BASE)
        before = fixture.users()
        logged = len(fixture.log_lines())
        session = fixture.journey('oidc-login')
        after = fixture.users()
        verdict = known_log_errors().verdict(fixture.log_lines()[logged:], 35, False)
        check(verdict[0] == 2, 'the log shows errors after the login: ' + json.dumps(verdict[1]))
        check(session['uid'] not in before and session['uid'] in after,
              'the login created no user: ' + json.dumps({'before': before, 'after': after, 'session': session}))
        check(session['displayname'] == 'OIDC Test User' and session['email'] == 'oidc-test-user@example.test',
              'the user has not the name and mail of the identity provider: ' + json.dumps(session))
        # with unique IDs the group ID is derived from provider and name; its display name is the claim value
        listing = json.dumps(json.loads(fixture.occ('group:list', '--info', '--output=json')))
        check(len(session['groups']) == 1 and session['groups'][0] in listing and 'nextcloud-staff' in listing,
              'the group of the identity provider is not provisioned: ' + json.dumps(session) + ' ' + listing[:500])
        return 5, []

    def second_login_reuses_user(self):
        fixture = self.fixture
        fixture.apply(BASE)
        first = fixture.journey('oidc-login')
        users = fixture.users()
        second = fixture.journey('oidc-login')
        check(second['uid'] == first['uid'], 'the second login is another user: ' + json.dumps([first, second]))
        check(fixture.users() == users, 'the second login created a user: ' + json.dumps([users, fixture.users()]))
        return 3, []

    def local_login_beside_oidc(self):
        fixture = self.fixture
        fixture.apply(BASE)
        session = fixture.journey('local-login')
        check(session['uid'] == 'admin', 'the local administrator did not log in: ' + json.dumps(session))
        return 2, []

    def only_login_with_direct(self):
        fixture = self.fixture
        fixture.apply({**BASE, 'env': {**BASE['env'], 'OIDC_ONLY': '1'}})
        fixture.check_start(fixture.occ('config:app:get', 'user_oidc', 'allow_multiple_user_backends') == '0',
                            'allow_multiple_user_backends is not 0')
        result = fixture.journey('only-login')
        check(result['session']['uid'] == 'admin', 'unexpected result ' + json.dumps(result))
        return 3, []

    def plain_http_login(self):
        """Nextcloud behind a plain http ingress: user_oidc refuses the login until OIDC_ALLOW_INSECURE_HTTP=1."""
        fixture = self.fixture
        plain = 'http://' + NEXTCLOUD

        def details():
            return json.loads(fixture.occ('config:app:get', 'user_oidc', 'allow_insecure_http', '--details', '--output=json'))

        refused = {**BASE, 'env': {**BASE['env'], 'PROTOCOL': 'http', 'OIDC_ALLOW_INSECURE_HTTP': '0'}}
        fixture.apply(refused)
        off = details()
        fixture.check_start(off.get('type') == 'boolean' and off.get('lazy') is True and str(off.get('value')).lower() in ('0', 'false', ''),
                            'OIDC_ALLOW_INSECURE_HTTP=0 did not store allow_insecure_http as a lazy boolean that is off: ' + json.dumps(off))
        result = fixture.journey('insecure-refused', nextcloud=plain)
        check('You must access Nextcloud with HTTPS to use OpenID Connect' in result['text'],
              'the login over plain http without the setting names no cause: ' + result['text'])
        fixture.apply({**refused, 'env': {**refused['env'], 'OIDC_ALLOW_INSECURE_HTTP': '1'}})
        on = details()
        fixture.check_start(on.get('type') == 'boolean' and on.get('lazy') is True and str(on.get('value')).lower() in ('1', 'true'),
                            'OIDC_ALLOW_INSECURE_HTTP=1 did not store allow_insecure_http as a lazy boolean that is on: ' + json.dumps(on))
        log = fixture.provider_log()
        fixture.check_start('allow_insecure_http 1 set returned 0' in log and 'warning: OIDC_ALLOW_INSECURE_HTTP is on' in log,
                            'the start logged no setting or no warning for OIDC_ALLOW_INSECURE_HTTP=1:\n' + log)
        session = fixture.journey('oidc-login', nextcloud=plain)
        check(session['uid'] and session['displayname'] == 'OIDC Test User',
              'the login over plain http did not reach the files of the user of the identity provider: ' + json.dumps(session))
        return 6, []

    def wrong_client_secret(self):
        fixture = self.fixture
        fixture.apply({**BASE, 'secret': 'wrong'})
        result = fixture.journey('refused-login')
        check('Failed to contact the OIDC provider token endpoint' in result['text'] and 'Client authentication failed' in result['text'],
              'the refused login names no cause: ' + result['text'])
        fixture.apply(BASE)
        session = fixture.journey('oidc-login')
        check(session['uid'], 'the login does not work after the secret is corrected and Nextcloud restarted')
        return 4, []

    def restart_applies_changed_settings(self):
        fixture = self.fixture
        fixture.apply(BASE)
        def settings():
            return json.loads(fixture.occ('user_oidc:provider', PROVIDER, '--output=json'))['settings']
        fixture.apply({**BASE, 'env': {**BASE['env'], 'OIDC_UNIQUE_UID': '1'}}, restart=True)
        unique = settings()
        fixture.check_start(unique['uniqueUid'] is True, 'OIDC_UNIQUE_UID=1 did not switch the unique user ID on: ' + json.dumps(unique))
        fixture.apply({**BASE, 'env': {**BASE['env'], 'OIDC_UNIQUE_UID': '0'}})
        unique = settings()
        fixture.check_start(unique['uniqueUid'] is False, 'the restart with OIDC_UNIQUE_UID=0 did not switch it off: ' + json.dumps(unique))
        fixture.occ('user_oidc:provider', PROVIDER, '--mapping-display-name=given_name')
        fixture.apply(BASE, restart=True)
        after = settings()
        fixture.check_start(after['mappingDisplayName'] == 'given_name' and after['uniqueUid'] is False,
                            'a restart changed a setting that no variable names: ' + json.dumps(after))
        fixture.check_start(after['groupProvisioning'] is True, 'OIDC_GROUPS=1 did not switch group provisioning on: ' + json.dumps(after))
        return 5, []


def build_cases(options):
    journeys = Journeys(options)
    definition = hashlib.sha256((
        Path(__file__).read_text() + (ROOT / 'php-fpm/office-bootstrap.php').read_text()
        + source_hash(ROOT / 'tests/e2e/oidc') + source_hash(ROOT / 'tests/e2e/authentik')).encode()).hexdigest()
    runtime = 'build.current-images'
    specification = (
        (FIRST, journeys.stack_without_variables, ()),
        ('oidc.provider-registered', journeys.provider_registered, (FIRST,)),
        ('oidc.login-creates-user', journeys.login_creates_user, (FIRST,)),
        ('oidc.second-login-reuses-user', journeys.second_login_reuses_user, (FIRST,)),
        ('oidc.local-login-beside-oidc', journeys.local_login_beside_oidc, (FIRST,)),
        ('oidc.only-login-with-direct', journeys.only_login_with_direct, (FIRST,)),
        ('oidc.plain-http-login', journeys.plain_http_login, (FIRST,)),
        ('oidc.wrong-client-secret', journeys.wrong_client_secret, (FIRST,)),
        ('oidc.restart-applies-changed-settings', journeys.restart_applies_changed_settings, (FIRST,)),
    )
    cases = []
    for identity, action, requires in specification:
        cases.append(Case(identity, action, requires=requires, restore=requires,
                          definition=hashlib.sha256((definition + identity).encode()).hexdigest()))
    cases[0].requires = (runtime,)
    return cases


def cleanup(options):
    return OidcFixture(options).cleanup()


if __name__ == '__main__':
    from regression import main
    raise SystemExit(main(['--suite', 'oidc', *sys.argv[1:]]))

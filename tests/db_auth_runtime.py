"""Exercise the login method switch of the php-fpm start against real MySQL and MariaDB servers with owned, isolated fixtures."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import checkout_images
from oidc_runtime import OidcFixture, check, project_path, run
from regression_cycle import Case, write_atomic

ROOT = Path(__file__).resolve().parent.parent
# installs Nextcloud on MySQL 8.4 with the account of Nextcloud on the old method; every case starts from it
FIRST = 'db-auth.startup'
NATIVE = 'mysql_native_password'
TARGET = 'caching_sha2_password'
# the historical MySQL of the measured production stack: 8.4, which loads the old method only with this option
MYSQL = 'mysql:8.4'
OPTION = '--mysql-native-password=ON'
# without the check of the login method the start waits WAIT_SECONDS_FOR_MYSQL, 300 seconds by default, and then
# as long again for the installation; with it the start ends within seconds of its first database login
EARLY_END_SECONDS = 60


class DbAuthFixture(OidcFixture):
    creator_prefix = 'local-dbauth-'
    # 'other' is a password of the account of Nextcloud that config.php does not hold
    credential_names = ('database', 'admin', 'root', 'other')

    def __init__(self, options):
        super().__init__(options)
        journal = str(options.journal or ROOT / '.test-results/db-auth.json')
        suffix = hashlib.sha256(journal.encode()).hexdigest()[:12]
        self.directory = project_path(ROOT / '.test-results' / ('db-auth-fixture-' + suffix))
        self.state_file = project_path(self.directory / 'state.json')
        self.compose_file = project_path(self.directory / 'compose.json')
        self.project = 'nextcloud-dbauth-' + suffix

    def render(self, settings):
        """Write the complete Compose model: MySQL with or without the old method, and php-fpm of the delivered
        Compose file with or without MYSQL_ROOT_PASSWORD; MariaDB and a probe of the image for the MariaDB case."""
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
        # access-fix of the delivered stack, as the OpenID Connect fixture runs it: the config volume takes the root
        # owner of its image path, and php-fpm cannot write config.php without it
        for name in ('nextcloud-php-fpm', 'access-fix'):
            service = product['services'][name]
            for key in ('profiles', 'ports', 'build', 'secrets', 'depends_on'):
                service.pop(key, None)
            service['labels'] = {**(service.get('labels') or {}), **labels}
            service['networks'] = {'php-db': None}
            service['restart'] = 'no'
            services[name] = service
        php = services['nextcloud-php-fpm']
        php['image'] = self.php_image
        php['environment'].update({'MYSQL_PASSWORD': credentials['database'], 'ADMIN_PWD': credentials['admin'],
                                   'REDIS_HOST': '', 'NOTIFY_PUSH_HOST': '', 'NOTIFY_PUSH_ENDPOINT': '',
                                   'TALK_SIGNALING_HOST': '', 'TALK_SIGNALING_URL': ''})
        if settings['root']:
            php['environment']['MYSQL_ROOT_PASSWORD'] = credentials['root']
        services['nextcloud-db'] = {
            'image': MYSQL, 'user': 'mysql', 'labels': labels, 'restart': 'no', 'networks': {'php-db': None},
            'command': [OPTION] if settings['option'] else ['mysqld'],
            'environment': {'MYSQL_ROOT_PASSWORD': credentials['root'], 'MYSQL_DATABASE': 'nextcloud'},
            'volumes': [{'type': 'volume', 'source': 'db', 'target': '/var/lib/mysql'}]}
        services['mariadb'] = {
            'image': 'mariadb:latest', 'user': 'mysql', 'labels': labels, 'restart': 'no', 'networks': {'php-db': None},
            'environment': {'MARIADB_ROOT_PASSWORD': credentials['root'], 'MARIADB_DATABASE': 'nextcloud',
                            'MARIADB_USER': 'nextcloud', 'MARIADB_PASSWORD': credentials['database']},
            'volumes': [{'type': 'volume', 'source': 'mariadb', 'target': '/var/lib/mysql'}]}
        # the image itself, running the db-auth.php of the start with MYSQL_ROOT_PASSWORD against MariaDB
        services['probe'] = {
            'image': self.php_image, 'entrypoint': ['/usr/bin/php'], 'labels': labels, 'restart': 'no',
            'networks': {'php-db': None}, 'tmpfs': ['/tmp:mode=1777'],
            'volumes': [{'type': 'volume', 'source': name, 'target': target}
                        for name, target in (('data', '/app/data'), ('config', '/app/config'), ('apps', '/app/custom_apps'))],
            'environment': {'MYSQL_ROOT_PASSWORD': credentials['root'], 'NEXTCLOUD_TEST_DB_PASSWORD': credentials['database']}}
        configuration = {'services': services,
                         'volumes': {name: {'labels': labels} for name in ('data', 'config', 'apps', 'db', 'mariadb')},
                         'networks': {'php-db': {'labels': labels}}}
        write_atomic_private(self.compose_file, configuration)
        self.state['settings'] = settings
        self.save()

    def sql(self, statements, service='nextcloud-db'):
        """Statements of root over the socket of the server; the statements and passwords travel on standard input."""
        client, variable = ('mysql', 'MYSQL_ROOT_PASSWORD') if service == 'nextcloud-db' else ('mariadb', 'MARIADB_ROOT_PASSWORD')
        return self.compose('exec', '-T', service, 'sh', '-c', 'MYSQL_PWD="$' + variable + '" exec ' + client + ' -uroot -N -B',
                            standard_input=statements)

    def tcp_login(self, user, password):
        """The account MySQL matches for a login over TCP, as php-fpm logs in, with the given password."""
        return self.compose('exec', '-T', 'nextcloud-db', 'sh', '-c',
                            # the service name: over 127.0.0.1 MySQL matches root@localhost, which a case keeps on the old method
                            'read -r password; MYSQL_PWD="$password" exec mysql --protocol=tcp -hnextcloud-db -u' + user
                            + ' -N -B -e "SELECT CURRENT_USER()"', standard_input=password + '\n')

    def accounts(self):
        rows = self.sql('SELECT user, host, plugin, HEX(authentication_string) FROM mysql.user ORDER BY user, host;')
        return {(row.split('\t')[0], row.split('\t')[1]): row.split('\t')[2:] for row in rows.splitlines()}

    def wait_server(self, service, command):
        # 300 s: the first start of the MySQL image initialises its data directory and restarts before it listens on TCP
        deadline = time.monotonic() + 300
        while True:
            result = subprocess.run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                                     '-f', str(self.compose_file), 'exec', '-T', service, *command],
                                    cwd=ROOT, capture_output=True, text=True, timeout=60)
            if result.returncode == 0:
                return
            if time.monotonic() >= deadline:
                raise AssertionError(service + ' does not answer over TCP:\n' + self.logs(service, 40))
            time.sleep(2)

    def database(self, option):
        """MySQL with or without the old method; the server is recreated when the option changes."""
        settings = self.state.get('settings')
        if settings and settings['option'] == option:
            return
        self.render({'option': option, 'root': settings['root'] if settings else False})
        self.compose('up', '--detach', '--no-deps', '--no-build', '--force-recreate', 'nextcloud-db', timeout=300)
        # over TCP: the entrypoint first runs a temporary server without networking; ping answers once the
        # server runs, whatever the login
        self.wait_server('nextcloud-db', ['mysqladmin', '--protocol=tcp', '-h127.0.0.1', 'ping'])

    def start(self, root, healthy=True):
        """Recreate php-fpm, as a deployment does, with or without MYSQL_ROOT_PASSWORD."""
        self.render({'option': self.state['settings']['option'], 'root': root})
        started = time.monotonic()
        self.compose('up', '--detach', '--no-deps', '--no-build', '--force-recreate', 'nextcloud-php-fpm', timeout=300)
        if healthy:
            self.wait('nextcloud-php-fpm', 900, 'Nextcloud')
        return started

    def raw_log(self):
        result = subprocess.run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                                 '-f', str(self.compose_file), 'logs', '--no-color', 'nextcloud-php-fpm'],
                                cwd=ROOT, capture_output=True, text=True, timeout=60)
        return result.stdout + result.stderr

    def start_log(self):
        """The lines of the login method check and of the end of the start, without any credential."""
        raw = self.raw_log()
        leaked = [name for name, value in self.credentials.items() if value in raw]
        check(not leaked, 'the log of nextcloud-php-fpm carries the password ' + ', '.join(leaked))
        return '\n'.join(line for line in raw.splitlines()
                         if 'nextcloud-db-auth' in line or 'The start ends' in line or 'Waiting for the database' in line)

    def works(self):
        status = json.loads(self.occ('status', '--output=json'))
        check(status.get('installed') is True, 'Nextcloud is not installed: ' + json.dumps(status))
        users = json.loads(self.occ('user:list', '--output=json'))
        check('admin' in users, 'Nextcloud reads no user from its database: ' + json.dumps(users))

    def fresh(self):
        """MySQL 8.4 with the old method, the account of Nextcloud on mysql_native_password, and Nextcloud installed
        on it by the start without MYSQL_ROOT_PASSWORD."""
        self.lifecycle_owner()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        if self.compose_file.is_file():
            self.compose('down', '--volumes', '--remove-orphans', timeout=240)
        self.state.pop('settings', None)
        self.render({'option': True, 'root': False})
        self.compose('create', '--no-build', timeout=300)
        self.recorded()
        self.compose('start', 'nextcloud-db', 'access-fix')
        self.wait_server('nextcloud-db', ['mysqladmin', '--protocol=tcp', '-h127.0.0.1', 'ping'])
        self.sql(f"CREATE USER 'nextcloud'@'%' IDENTIFIED WITH {NATIVE} BY '{self.credentials['database']}';"
                 " GRANT ALL ON nextcloud.* TO 'nextcloud'@'%';")
        # access-fix keeps running after it changed the owner of every file below /app; it prints «done» once the
        # recursive change has ended. 120 s: the volumes are new and nearly empty, so the change takes seconds.
        deadline = time.monotonic() + 120
        while True:
            logs = subprocess.run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', self.project,
                                   '-f', str(self.compose_file), 'logs', '--no-color', '--no-log-prefix', 'access-fix'],
                                  cwd=ROOT, capture_output=True, text=True, timeout=60).stdout
            if 'done' in logs.splitlines():
                break
            _, state = self.container('access-fix')
            check(state.get('Status') != 'exited', 'access-fix ended without changing the owner:\n' + logs[-3000:])
            check(time.monotonic() < deadline, 'access-fix did not change the owner within 120s:\n' + logs[-3000:])
            time.sleep(2)
        self.compose('start', 'nextcloud-php-fpm')
        self.wait('nextcloud-php-fpm', 900, 'Nextcloud')
        self.state['owner'] = self.owner
        self.save()

    def accounts_on(self, nextcloud, root_any, root_local, nextcloud_password='database'):
        """Set the login method of the three accounts of the fixture, each with its own password unless another
        credential is named for the account of Nextcloud, over the socket of root@localhost; the old method needs the
        option, so the server runs with it."""
        self.database(True)
        credentials = self.credentials
        self.sql(f"ALTER USER 'root'@'%' IDENTIFIED WITH {root_any} BY '{credentials['root']}';"
                 f" ALTER USER 'nextcloud'@'%' IDENTIFIED WITH {nextcloud} BY '{credentials[nextcloud_password]}';"
                 f" ALTER USER 'root'@'localhost' IDENTIFIED WITH {root_local} BY '{credentials['root']}';")


def write_atomic_private(path, value):
    write_atomic(project_path(path), value)
    path.chmod(0o600)


class Journeys:
    def __init__(self, options):
        self.fixture = DbAuthFixture(options)

    def started(self):
        fixture = self.fixture
        if not fixture.compose_file.is_file() or fixture.state.get('owner') != fixture.owner:
            raise AssertionError('The login method fixture is not started')
        return fixture

    def startup(self):
        fixture = self.fixture
        fixture.fresh()
        fixture.works()
        return 1, []

    def warning_without_root_password(self):
        fixture = self.started()
        fixture.accounts_on(NATIVE, TARGET, TARGET)
        fixture.start(root=False)
        log = fixture.start_log()
        check("warning: MySQL 8.4" in log and f"ALTER USER 'nextcloud'@'%' IDENTIFIED WITH {TARGET}" in log
              and 'MYSQL_ROOT_PASSWORD, set on nextcloud-php-fpm for one start, lets the start switch it' in log,
              'the start without MYSQL_ROOT_PASSWORD names no ALTER USER and no MYSQL_ROOT_PASSWORD:\n' + log)
        check('switched' not in log and 'can now be removed' not in log, 'the start switched without MYSQL_ROOT_PASSWORD:\n' + log)
        accounts = fixture.accounts()
        check(accounts[('nextcloud', '%')][0] == NATIVE, 'the account of Nextcloud changed: ' + str(accounts[('nextcloud', '%')][0]))
        fixture.works()
        return 5, []

    def root_password_switches_accounts(self):
        fixture = self.started()
        fixture.accounts_on(NATIVE, NATIVE, NATIVE)
        before = fixture.accounts()
        fixture.start(root=True)
        after = fixture.accounts()
        log = fixture.start_log()
        check(after[('nextcloud', '%')][0] == TARGET and after[('root', '%')][0] == TARGET,
              'the start did not switch the account of Nextcloud and its root account: ' + str(after))
        unchanged = {account: row for account, row in before.items() if account not in (('nextcloud', '%'), ('root', '%'))}
        check(all(after.get(account) == row for account, row in unchanged.items()),
              'the start changed another account: ' + str(sorted(account for account, row in unchanged.items() if after.get(account) != row)))
        check(f"switched 'nextcloud'@'%' and 'root'@'%' from {NATIVE} to {TARGET}" in log
              and 'MYSQL_ROOT_PASSWORD can now be removed from nextcloud-php-fpm' in log,
              'the start logged no switch or no removal of MYSQL_ROOT_PASSWORD:\n' + log)
        check(f"ALTER USER 'root'@'localhost' IDENTIFIED WITH {TARGET}" in log
              and "--mysql-native-password=ON stays on the MySQL service while 'root'@'localhost' log in with" in log,
              'the start names no command for root@localhost or removes the option while it still logs in with it:\n' + log)
        credentials = fixture.credentials
        check(fixture.tcp_login('nextcloud', credentials['database']) == 'nextcloud@%'
              and fixture.tcp_login('root', credentials['root']) == 'root@%',
              'an account switched by the start does not log in with its unchanged password')
        fixture.works()
        return 6, []

    def nothing_to_switch_names_removal(self):
        fixture = self.started()
        fixture.accounts_on(TARGET, TARGET, TARGET)
        before = fixture.accounts()
        fixture.start(root=True)
        log = fixture.start_log()
        check(fixture.accounts() == before, 'the start changed an account although none logs in with ' + NATIVE)
        check(f'no account of the start logs in with {NATIVE}, nothing to switch; MYSQL_ROOT_PASSWORD can now be removed'
              ' from nextcloud-php-fpm; --mysql-native-password=ON can now be removed from the MySQL service' in log,
              'the start does not name the removal of MYSQL_ROOT_PASSWORD and of the option:\n' + log)
        check('warning' not in log, 'the start warns although no account logs in with ' + NATIVE + ':\n' + log)
        fixture.works()
        return 4, []

    def mysql_84_without_option_ends_early(self):
        fixture = self.started()
        fixture.accounts_on(NATIVE, TARGET, TARGET)
        fixture.database(False)
        before = fixture.accounts()[('nextcloud', '%')]
        started = fixture.start(root=False, healthy=False)
        while True:
            _, state = fixture.container('nextcloud-php-fpm')
            if state.get('Status') == 'exited':
                break
            check(time.monotonic() - started < EARLY_END_SECONDS,
                  f'the start still runs {EARLY_END_SECONDS}s after the refused login:\n' + fixture.logs('nextcloud-php-fpm', 40))
            time.sleep(1)
        log = fixture.start_log()
        check(state.get('ExitCode') == 1, 'the start did not end with exit code 1: ' + json.dumps(state))
        check(f"[1524] Plugin '{NATIVE}' is not loaded" in log and 'start the MySQL service once with --mysql-native-password=ON' in log
              and 'set MYSQL_ROOT_PASSWORD on nextcloud-php-fpm' in log and 'The start ends with exit code 1' in log,
              'the start names no cause or no remedy:\n' + log)
        check('Waiting for the database' not in log, 'the start waited for the database instead of ending:\n' + log)
        check(fixture.accounts()[('nextcloud', '%')] == before, 'the start changed the account without MYSQL_ROOT_PASSWORD')
        return 5, []

    def mysql_84_root_password_switches_without_option(self):
        fixture = self.started()
        fixture.accounts_on(NATIVE, TARGET, TARGET)
        fixture.database(False)
        started = fixture.start(root=True, healthy=False)
        # the switch comes before the first occ call; a start that does not switch waits for the database instead
        while 'MYSQL_ROOT_PASSWORD can now be removed' not in fixture.start_log():
            check(time.monotonic() - started < EARLY_END_SECONDS,
                  f'the start logged no switch within {EARLY_END_SECONDS}s:\n' + fixture.logs('nextcloud-php-fpm', 40))
            time.sleep(1)
        fixture.wait('nextcloud-php-fpm', 900, 'Nextcloud')
        log = fixture.start_log()
        check(fixture.accounts()[('nextcloud', '%')][0] == TARGET, 'the start did not switch the account of Nextcloud')
        check(f"switched 'nextcloud'@'%' from {NATIVE} to {TARGET}" in log
              and 'MYSQL_ROOT_PASSWORD can now be removed from nextcloud-php-fpm' in log,
              'the start logged no switch or no removal of MYSQL_ROOT_PASSWORD:\n' + log)
        check('--mysql-native-password=ON' not in log, 'the start names the option, which the server does not run with:\n' + log)
        fixture.works()
        return 4, []

    def refused_login_wrong_password_switches_nothing(self):
        fixture = self.started()
        fixture.accounts_on(NATIVE, TARGET, TARGET, nextcloud_password='other')
        fixture.database(False)
        before = fixture.accounts()[('nextcloud', '%')]
        # MySQL refuses the old method before it checks the password; a start that switched with dbpassword of
        # config.php would set a password the account did not have
        started = fixture.start(root=True, healthy=False)
        while True:
            _, state = fixture.container('nextcloud-php-fpm')
            if state.get('Status') == 'exited':
                break
            check(time.monotonic() - started < EARLY_END_SECONDS,
                  f'the start still runs {EARLY_END_SECONDS}s after the refused login:\n' + fixture.logs('nextcloud-php-fpm', 40))
            time.sleep(1)
        log = fixture.start_log()
        check(fixture.accounts()[('nextcloud', '%')] == before,
              'the start changed the account of Nextcloud although dbpassword is not its password')
        # db-auth.php ends with 78, on which the start ends with exit code 1
        check(state.get('ExitCode') == 1, 'the start did not end with exit code 1: ' + json.dumps(state))
        check("dbpassword of config.php is not the password of the account 'nextcloud'@'%', so the start switches nothing" in log
              and 'The start ends with exit code 1' in log and 'switched' not in log,
              'the start names no mismatch of the password, or switched:\n' + log)
        return 4, []

    def mariadb_untouched(self):
        fixture = self.started()
        fixture.compose('up', '--detach', '--no-deps', '--no-build', 'mariadb', timeout=300)
        fixture.wait_server('mariadb', ['sh', '-c', 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb --protocol=tcp -h127.0.0.1 -uroot -e "SELECT 1"'])
        query = "SELECT User, Host, Priv FROM mysql.global_priv ORDER BY User, Host;"
        before = fixture.sql(query, 'mariadb')
        check(f'"plugin":"{NATIVE}"' in before.replace(' ', '') and 'nextcloud' in before,
              'the account nextcloud of MariaDB does not log in with ' + NATIVE)
        code = ('file_put_contents("/tmp/config.php", "<?php\\n\\$CONFIG = " . var_export(["dbtype" => "mysql", '
                '"dbhost" => "mariadb", "dbname" => "nextcloud", "dbuser" => "nextcloud", '
                '"dbpassword" => getenv("NEXTCLOUD_TEST_DB_PASSWORD")], true) . ";\\n"); '
                '$argv = ["db-auth.php", "/tmp/config.php"]; include "/usr/local/bin/db-auth.php";')
        result = subprocess.run(['docker', 'compose', '--project-directory', str(ROOT), '--project-name', fixture.project,
                                 '-f', str(fixture.compose_file), 'run', '--rm', '--no-deps', '-T', 'probe', '-r', code],
                                cwd=ROOT, capture_output=True, text=True, timeout=300)
        output = result.stdout + result.stderr
        leaked = [name for name, value in fixture.credentials.items() if value in output]
        check(not leaked, 'the check on MariaDB printed the password ' + ', '.join(leaked))
        check(result.returncode == 0, 'the check on MariaDB returned ' + str(result.returncode) + ':\n' + output[-3000:])
        check('MYSQL_ROOT_PASSWORD can be removed' in output and 'switched' not in output and 'warning' not in output,
              'the check on MariaDB did more than name MYSQL_ROOT_PASSWORD as removable:\n' + output[-3000:])
        check(fixture.sql(query, 'mariadb') == before, 'the check changed an account of MariaDB')
        return 5, []


def build_cases(options):
    journeys = Journeys(options)
    definition = hashlib.sha256(''.join(
        (ROOT / name).read_text() for name in ('tests/db_auth_runtime.py', 'tests/oidc_runtime.py', 'php-fpm/db-auth.php',
                                               'php-fpm/office-bootstrap.php', 'php-fpm/cron.php',
                                               # the services the fixture takes from the delivered stack
                                               'docker-compose.yml', 'php-fpm/docker-compose.yml')).encode()).hexdigest()
    specification = (
        (FIRST, journeys.startup, ()),
        ('db-auth.warning-without-root-password', journeys.warning_without_root_password, (FIRST,)),
        ('db-auth.root-password-switches-accounts', journeys.root_password_switches_accounts, (FIRST,)),
        ('db-auth.nothing-to-switch-names-removal', journeys.nothing_to_switch_names_removal, (FIRST,)),
        ('db-auth.mysql-84-without-option-ends-early', journeys.mysql_84_without_option_ends_early, (FIRST,)),
        ('db-auth.mysql-84-root-password-switches-without-option', journeys.mysql_84_root_password_switches_without_option, (FIRST,)),
        ('db-auth.refused-login-wrong-password-switches-nothing', journeys.refused_login_wrong_password_switches_nothing, (FIRST,)),
        ('db-auth.mariadb-untouched', journeys.mariadb_untouched, (FIRST,)),
    )
    cases = [Case(identity, action, requires=requires, restore=requires,
                  definition=hashlib.sha256((definition + identity).encode()).hexdigest())
             for identity, action, requires in specification]
    cases[0].requires = ('build.current-images',)
    return cases


def cleanup(options):
    return DbAuthFixture(options).cleanup()


if __name__ == '__main__':
    from regression import main
    raise SystemExit(main(['--suite', 'db-auth', *sys.argv[1:]]))

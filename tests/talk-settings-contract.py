#!/usr/bin/env python3
"""Run the shipped Talk registration script with an isolated AppConfig store."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parent.parent
PROJECT = ROOT
DEFINITION_INPUTS = ('php-fpm/talk-signaling.php',)
IMAGE = os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm')
STUB = r'''<?php
namespace OCP {
    interface IAppConfig {
        public const VALUE_SENSITIVE = 1;
        public const VALUE_MIXED = 2;
        public const VALUE_STRING = 4;
        public const VALUE_ARRAY = 64;
    }
    class FakeAppConfig implements IAppConfig {
        public array $values;
        public function __construct() {
            $this->values = json_decode(file_get_contents('/tmp/saved.json'), true);
        }
        public function getValueString($app, $key, $default = '') {
            if ($key === 'turn_servers' && getenv('TEST_TURN_ARRAY') === '1') {
                throw new \RuntimeException('The TURN lexicon requires ARRAY, not STRING');
            }
            return $this->values[$key] ?? $default;
        }
        public function setValueString($app, $key, $value) {
            if ($app !== 'spreed') { throw new \RuntimeException('Wrong application'); }
            if ($key === 'turn_servers' && getenv('TEST_TURN_ARRAY') === '1') {
                throw new \RuntimeException('The TURN lexicon requires ARRAY, not STRING');
            }
            $this->values[$key] = $value;
            file_put_contents('/tmp/observed.json', json_encode((object) $this->values));
        }
        public function getValueType($app, $key, $lazy = null) {
            if ($key === 'turn_servers' && getenv('TEST_TURN_UNKNOWN') === '1') {
                throw new \OCP\Exceptions\AppConfigUnknownKeyException('Unknown legacy TURN key');
            }
            return $key === 'turn_servers' && getenv('TEST_TURN_ARRAY') === '1'
                ? self::VALUE_ARRAY | self::VALUE_SENSITIVE : self::VALUE_STRING;
        }
        public function getValueArray($app, $key, $default = [], $lazy = false) {
            if ($app !== 'spreed' || $key !== 'turn_servers' || getenv('TEST_TURN_ARRAY') !== '1') {
                throw new \RuntimeException('The array API requires the typed TURN setting');
            }
            return $this->values[$key] ?? $default;
        }
        public function setValueArray($app, $key, $value, $lazy = false, $sensitive = false) {
            if ($app !== 'spreed' || $key !== 'turn_servers' || getenv('TEST_TURN_ARRAY') !== '1'
                || !is_array($value)) {
                throw new \RuntimeException('The array API requires the typed TURN setting');
            }
            $this->values[$key] = $value;
            file_put_contents('/tmp/observed.json', json_encode((object) $this->values));
        }
    }
    class Server {
        private static $config;
        public static function get($class) {
            if ($class !== IAppConfig::class) { throw new \RuntimeException('Wrong service'); }
            return self::$config ??= new FakeAppConfig();
        }
    }
}
namespace OCP\Exceptions {
    class AppConfigUnknownKeyException extends \RuntimeException {}
}
namespace {
    register_shutdown_function(static function() {
        echo "\nAPP_CONFIG_RESULT=" . json_encode((object) \OCP\Server::get(\OCP\IAppConfig::class)->values) . "\n";
    });
}
'''


class TalkSettings(unittest.TestCase):
    def run_registration(self, environment, saved=None, turn_secret='turn-test-shared-secret'):
        container = 'nextcloud-talk-settings-' + uuid.uuid4().hex[:12]
        owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE') or 'nextcloud-talk-settings-' + str(os.getpid())
        project = 'nextcloud-talk-settings-' + hashlib.sha256(owner.encode()).hexdigest()[:12]
        arguments = ['docker', 'create', '--name', container, '--pull=never',
                     '--label', 'claude.machine-run=' + owner,
                     '--label', 'com.docker.compose.project=' + project,
                     '--label', 'com.docker.compose.project.working_dir=' + str(PROJECT),
                     '--label', 'com.docker.compose.service=talk-settings',
                     '--entrypoint', '/usr/bin/php']
        for key, value in environment.items():
            arguments.extend(['--env', key + '=' + value])
        arguments.extend([IMAGE, '/tmp/talk-signaling.php', 'https://cloud.example.test/standalone-signaling'])
        created = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
        self.assertEqual(created.returncode, 0, created.stderr)
        try:
            with tempfile.TemporaryDirectory(prefix='nextcloud-talk-settings-') as folder:
                temporary = Path(folder)
                (temporary / 'run/secrets').mkdir(parents=True)
                files = {
                    'base.php': ('/app/lib/base.php', STUB),
                    'saved.json': ('/tmp/saved.json', json.dumps(saved or {})),
                }
                (temporary / 'run/secrets/nextcloud_signaling_secret').write_text('signaling-test-shared-secret')
                if turn_secret is not None:
                    (temporary / 'run/secrets/nextcloud_turn_secret').write_text(turn_secret)
                for path in (temporary / 'run/secrets').iterdir():
                    path.chmod(0o644)
                copied_secrets = subprocess.run(['docker', 'cp', str(temporary / 'run'), container + ':/'],
                                                capture_output=True, text=True, timeout=30)
                self.assertEqual(copied_secrets.returncode, 0, copied_secrets.stderr)
                for name, (destination, content) in files.items():
                    path = temporary / name
                    path.write_text(content)
                    path.chmod(0o644)
                    copied = subprocess.run(['docker', 'cp', str(path), container + ':' + destination],
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(copied.returncode, 0, copied.stderr)
                copied = subprocess.run(['docker', 'cp', str(ROOT / 'php-fpm/talk-signaling.php'),
                                         container + ':/tmp/talk-signaling.php'],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(copied.returncode, 0, copied.stderr)
                queued = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / 'owned_compose.py'), 'wait'],
                                        env=dict(os.environ, COMPOSE_PROJECT_NAME=project, NEXTCLOUD_TEST_OWNER=owner),
                                        capture_output=True, text=True)
                self.assertEqual(queued.returncode, 0, queued.stdout + queued.stderr)
                result = subprocess.run(['docker', 'start', '--attach', container],
                                        capture_output=True, text=True, timeout=45)
                status = subprocess.run(['docker', 'inspect', '--format', '{{.State.ExitCode}}', container],
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(status.returncode, 0, status.stderr)
                states = [line.split('=', 1)[1] for line in result.stdout.splitlines()
                          if line.startswith('APP_CONFIG_RESULT=')]
                self.assertEqual(len(states), 1, result.stdout + result.stderr)
                return int(status.stdout.strip()), json.loads(states[0]), result.stdout + result.stderr
        finally:
            cleaned = subprocess.run(['docker', 'rm', '--force', container],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(cleaned.returncode, 0, cleaned.stderr)

    def test_registers_turn_with_the_shared_secret(self):
        code, settings, output = self.run_registration({'TURN_HOST': 'turn.example.test', 'TURN_PORT': '3478',
                                                       'TURN_PROTOCOLS': 'udp,tcp'})
        self.assertEqual(code, 0, output)
        servers = json.loads(settings['turn_servers'])
        self.assertIn({'schemes': 'turn', 'server': 'turn.example.test:3478', 'secret': 'turn-test-shared-secret',
                       'protocols': 'udp,tcp'}, servers)

    def test_public_http_port_does_not_become_part_of_the_turn_hostname(self):
        code, settings, output = self.run_registration(
            {'HOST': 'cloud.example.test:8824', 'TURN_HOST': 'cloud.example.test:8824',
             'TURN_PORT': '3478', 'TURN_PROTOCOLS': 'udp,tcp'})
        self.assertEqual(code, 0, output)
        self.assertIn({'schemes': 'turn', 'server': 'cloud.example.test:3478',
                       'secret': 'turn-test-shared-secret', 'protocols': 'udp,tcp'},
                      json.loads(settings['turn_servers']))

    def test_registers_turn_using_the_sensitive_array_lexicon(self):
        code, settings, output = self.run_registration(
            {'TEST_TURN_ARRAY': '1', 'TURN_HOST': 'turn.example.test', 'TURN_PORT': '3478',
             'TURN_PROTOCOLS': 'udp,tcp'})
        self.assertEqual(code, 0, output)
        self.assertEqual(settings['turn_servers'], [
            {'schemes': 'turn', 'server': 'turn.example.test:3478',
             'secret': 'turn-test-shared-secret', 'protocols': 'udp,tcp'}])
        self.assertIsInstance(settings['signaling_servers'], str)

    def test_unknown_legacy_turn_key_retains_json_string_storage(self):
        code, settings, output = self.run_registration(
            {'TEST_TURN_UNKNOWN': '1', 'TURN_HOST': 'turn.example.test', 'TURN_PORT': '3478',
             'TURN_PROTOCOLS': 'udp,tcp'})
        self.assertEqual(code, 0, output)
        self.assertIsInstance(settings['turn_servers'], str)
        self.assertEqual(json.loads(settings['turn_servers']), [
            {'schemes': 'turn', 'server': 'turn.example.test:3478',
             'secret': 'turn-test-shared-secret', 'protocols': 'udp,tcp'}])

    def test_sensitive_array_lexicon_preserves_manual_servers_when_managed_port_changes(self):
        manual = {'schemes': 'turns', 'server': 'manual.example.test:443',
                  'secret': 'manual-test-secret', 'protocols': 'tcp'}
        old = {'schemes': 'turn', 'server': 'turn.example.test:3478',
               'secret': 'old-managed-test-secret', 'protocols': 'udp,tcp'}
        code, settings, output = self.run_registration(
            {'TEST_TURN_ARRAY': '1', 'TURN_HOST': 'turn.example.test', 'TURN_PORT': '443',
             'TURN_PROTOCOLS': 'udp,tcp'},
            {'turn_servers': [manual, old], 'docker_managed_turn_server': 'turn.example.test:3478'})
        self.assertEqual(code, 0, output)
        self.assertEqual(settings['turn_servers'], [manual,
            {'schemes': 'turn', 'server': 'turn.example.test:443',
             'secret': 'turn-test-shared-secret', 'protocols': 'udp,tcp'}])
        self.assertIsInstance(settings['signaling_servers'], str)

    def test_preserves_other_turn_servers_and_updates_the_matching_one(self):
        other = {'server': 'other.example.test:443', 'secret': 'other-test-secret', 'protocols': 'tcp'}
        same = {'server': 'turn.example.test:3478', 'secret': 'old-test-secret', 'protocols': 'udp'}
        code, settings, output = self.run_registration(
            {'TURN_HOST': 'turn.example.test', 'TURN_PORT': '3478', 'TURN_PROTOCOLS': 'udp,tcp'},
            {'turn_servers': json.dumps([other, same])})
        self.assertEqual(code, 0, output)
        servers = json.loads(settings['turn_servers'])
        self.assertIn(other, servers)
        self.assertEqual(sum(server['server'] == 'turn.example.test:3478' for server in servers), 1)
        self.assertIn({'schemes': 'turn', 'server': 'turn.example.test:3478', 'secret': 'turn-test-shared-secret',
                       'protocols': 'udp,tcp'}, servers)

    def test_unset_turn_host_preserves_existing_settings(self):
        saved = {'turn_servers': json.dumps([{'server': 'existing.example.test:3478',
                                            'secret': 'existing-test-secret', 'protocols': 'udp'}])}
        code, settings, output = self.run_registration({}, saved, turn_secret=None)
        self.assertEqual(code, 0, output)
        self.assertEqual(settings['turn_servers'], saved['turn_servers'])

    def test_changed_managed_port_replaces_the_previous_endpoint_and_preserves_manual_servers(self):
        manual = {'schemes': 'turns', 'server': 'manual.example.test:443',
                  'secret': 'manual-test-secret', 'protocols': 'tcp'}
        old = {'schemes': 'turn', 'server': 'turn.example.test:3478',
               'secret': 'old-managed-test-secret', 'protocols': 'udp,tcp'}
        code, settings, output = self.run_registration(
            {'TURN_HOST': 'turn.example.test', 'TURN_PORT': '443', 'TURN_PROTOCOLS': 'udp,tcp'},
            {'turn_servers': json.dumps([manual, old]),
             'docker_managed_turn_server': 'turn.example.test:3478'})
        self.assertEqual(code, 0, output)
        servers = json.loads(settings['turn_servers'])
        self.assertIn(manual, servers)
        self.assertEqual([server['server'] for server in servers],
                         ['manual.example.test:443', 'turn.example.test:443'])
        self.assertEqual(settings['docker_managed_turn_server'], 'turn.example.test:443')

    def test_missing_turn_secret_refuses_before_writing_any_setting(self):
        code, settings, output = self.run_registration({'TURN_HOST': 'turn.example.test'}, turn_secret=None)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(settings, {})

    def test_invalid_turn_port_refuses_before_writing_any_setting(self):
        code, settings, output = self.run_registration({'TURN_HOST': 'turn.example.test', 'TURN_PORT': '70000'})
        self.assertNotEqual(code, 0, output)
        self.assertEqual(settings, {})

    def test_invalid_turn_protocol_refuses_before_writing_any_setting(self):
        code, settings, output = self.run_registration({'TURN_HOST': 'turn.example.test', 'TURN_PROTOCOLS': 'udp,invalid'})
        self.assertNotEqual(code, 0, output)
        self.assertEqual(settings, {})


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('talk-settings', sys.modules[__name__])

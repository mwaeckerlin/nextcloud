"""Inspect session keys emitted by the actual signaling image entrypoint."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / 'tests/image_docker.py'


def execute(*arguments, required=True):
    result = subprocess.run([sys.executable, str(HELPER), *arguments], cwd=ROOT,
                            capture_output=True, text=True,
                            timeout=None if arguments and arguments[0] in ('run', 'start') else 90)
    if required and result.returncode:
        raise AssertionError('The attributed signaling fixture operation failed: ' + result.stderr)
    return result


def verify(identity, image):
    owner = os.environ['NEXTCLOUD_TEST_OWNER']
    suffix = hashlib.sha256((owner + image).encode()).hexdigest()[:16]
    expected = {'claude.machine-run': owner, 'com.docker.compose.project': 'nextcloud-image-' + suffix,
                'com.docker.compose.project.working_dir': str(ROOT),
                'com.docker.compose.service': 'image-contract'}
    labels = json.loads(execute('container', 'inspect', '--format', '{{json .Config.Labels}}', identity).stdout)
    if not labels or any(labels.get(key) != value for key, value in expected.items()):
        raise AssertionError('The session-key fixture container belongs to another caller or project')


def main(image):
    if os.environ.get('NEXTCLOUD_CONTRACT_IMAGE') != image:
        raise ValueError('The signaling image must match the parent image-contract selection')
    base = (ROOT / '.test-results').resolve()
    if not base.is_relative_to(ROOT.resolve()):
        raise ValueError('The signaling fixture directory resolves outside the project')
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='signaling-session-', dir=base) as temporary:
        directory = Path(temporary)
        secret_directory = directory / 'secrets'
        secret_directory.mkdir(mode=0o755)
        # Synthetic test material is copied privately; no credential is passed on a command line.
        secret = secret_directory / 'nextcloud_signaling_secret'
        secret.write_text(os.urandom(32).hex(), encoding='ascii')
        secret.chmod(0o644)
        identity = execute('create', '--pull=never', '--network', 'none',
                           '--env', 'NATS_URL=nats://127.0.0.1:4222',
                           '--env', 'JANUS_URL=ws://127.0.0.1:8188', image).stdout.strip()
        original_error = None
        try:
            verify(identity, image)
            state = json.loads(execute('container', 'inspect', '--format', '{{json .State}}', identity).stdout)
            if state.get('Running') or state.get('Status') != 'created':
                raise AssertionError('The session-key fixture was not stopped before ownership verification')
            execute('cp', str(secret_directory), identity + ':/run/secrets')
            # The helper waits for queue attribution, when present, before starting this container.
            execute('start', identity)
            generated = directory / 'server.conf'
            deadline = time.monotonic() + 30
            last_error = ''
            while True:
                verify(identity, image)
                copied = execute('cp', identity + ':/run/signaling/server.conf', str(generated), required=False)
                if copied.returncode == 0:
                    break
                last_error = copied.stderr
                if time.monotonic() >= deadline:
                    raise AssertionError('The actual signaling entrypoint generated no session configuration: ' + last_error)
                time.sleep(0.1)
            config = configparser.ConfigParser(interpolation=None)
            config.read(generated, encoding='ascii')
            block = config.get('sessions', 'blockkey')
            if re.fullmatch(r'[0-9a-f]{32}', block) is None:
                raise AssertionError('The generated session block key must contain 32 hexadecimal characters representing 128 random bits')
            for section, key in (('sessions', 'hashkey'), ('clients', 'internalsecret')):
                if re.fullmatch(r'[0-9a-f]{64}', config.get(section, key)) is None:
                    raise AssertionError('The generated ' + section + '.' + key + ' must retain its 64-character hexadecimal key')
            if generated.stat().st_mode & 0o777 != 0o600:
                raise AssertionError('The generated session configuration must remain readable only by its container user')
            print('Signaling session contract: generated block key has 128 random bits; hash/internal keys and private mode preserved')
        except Exception as error:
            original_error = error
            raise
        finally:
            try:
                verify(identity, image)
                execute('rm', '--force', identity)
            except Exception as error:
                prefix = str(original_error) + '\n' if original_error else ''
                raise AssertionError(prefix + 'The attributed session-key fixture could not be removed: ' + str(error)) from error


if __name__ == '__main__':
    try:
        if len(sys.argv) != 2:
            raise ValueError('Pass the selected signaling image to the runtime contract')
        main(sys.argv[1])
    except Exception as error:
        print('Signaling session contract failed: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

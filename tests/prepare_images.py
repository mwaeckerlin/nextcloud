#!/usr/bin/env python3
"""Prepare immutable test counterparts once before the runtime regression."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checkout_images

ROOT = Path(__file__).resolve().parent.parent
IMAGES = {'browser': checkout_images.BROWSER, 'media': checkout_images.MEDIA}


def checked(path):
    path = Path(path).resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError('A runtime preparation file resolves outside the project')
    for part in path.relative_to(ROOT).parts:
        if part in {'danger', 'secrets', '.aws'} or (part.startswith('.env') and not part.endswith(('.sample', '.example'))):
            raise ValueError('A runtime preparation file resolves to protected material')
    return path


def write(path, value):
    path = checked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path = checked(path)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as output:
            json.dump(value, output, indent=2, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def source_hash(directory):
    files = {}
    for current, subdirectories, filenames in os.walk(checked(directory)):
        subdirectories[:] = [name for name in subdirectories if name not in
                             {'__pycache__', 'node_modules', 'vendor', '.git', '.test-results', 'danger', 'secrets'}]
        for name in filenames:
            if name.startswith('.env'):
                continue
            path = checked(Path(current) / name)
            files[str(path.relative_to(ROOT))] = {'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                                                  'mode': path.stat().st_mode}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def execute(command, timeout=60, log=None):
    if log:
        path = checked(log)
        path.parent.mkdir(parents=True, exist_ok=True)
        with checked(path).open('w') as output:
            result = subprocess.run(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            with path.open('rb') as output:
                output.seek(0, os.SEEK_END)
                output.seek(max(0, output.tell() - 8192))
                diagnostic = output.read().decode('utf-8', 'replace')
            raise RuntimeError('Runtime image build failed:\n' + diagnostic)
        return ''
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def inspect_image(docker, image, missing_ok=False):
    result = subprocess.run([docker, 'image', 'inspect', '--format', '{{.Id}}', image],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    if result.returncode:
        if missing_ok and 'no such image' in result.stderr.lower():
            return None
        raise RuntimeError('The runtime image inspection failed: ' + result.stderr)
    identity = result.stdout.strip()
    if not identity.startswith('sha256:'):
        raise ValueError('Docker returned no valid runtime image identity')
    return identity


def active_images(record):
    components = record['components']
    images = {image: components[name]['image']
              for name, image in IMAGES.items() if name in components}
    images.update(components.get('appapi', {}).get('images', {}))
    return images


def prepare_browser(name, options, record):
    directory = ROOT / ('tests/e2e/office' if name == 'browser' else 'tests/e2e/talk-media')
    definition = {'source': source_hash(directory)}
    if name == 'browser':
        definition['pull'] = True
    if name == 'media':
        definition['browser'] = inspect_image(options.docker, IMAGES['browser'])
    previous = record['components'].get(name)
    current = inspect_image(options.docker, IMAGES[name], missing_ok=True)
    if previous and previous['definition'] == definition and previous['image'] == current:
        print('Runtime image unchanged: ' + IMAGES[name], flush=True)
        return
    if options.check:
        raise ValueError('Runtime preparation required for ' + name)
    overlays = [ROOT / 'tests/e2e/docker-compose.office.yml']
    if name == 'media':
        overlays.append(ROOT / 'tests/e2e/talk-media/docker-compose.yml')
    command = [options.docker, 'compose', '--parallel', '2', '--env-file', str(ROOT / '.env.sample'),
               '-f', str(ROOT / 'docker-compose.yml')]
    for overlay in overlays:
        command.extend(['-f', str(checked(overlay))])
    command.extend(['--profile', 'tools', 'build'])
    if name == 'browser':
        command.append('--pull')
    command.append('office-browser' if name == 'browser' else 'talk-media-browser')
    log = ROOT / '.test-results' / ('build-' + name + '.log')
    print('Preparing ' + name + '; log: ' + str(log), flush=True)
    execute(command, timeout=1800, log=log)
    identity = inspect_image(options.docker, IMAGES[name])
    if source_hash(directory) != definition['source']:
        raise ValueError('Runtime fixture sources changed during the build')
    record['components'][name] = {'definition': definition, 'image': identity}


def prepare_appapi(options, record):
    definition = {'source': source_hash(ROOT / 'tests/appapi'),
                  'adapter': hashlib.sha256(checked(ROOT / 'tests/appapi_runtime.py').read_bytes()).hexdigest(),
                  'base': inspect_image(options.docker, 'mwaeckerlin/nextcloud:appapi-harp')}
    previous = record['components'].get('appapi')
    if previous and previous['definition'] == definition:
        valid = all(inspect_image(options.docker, image, missing_ok=True) == identity
                    for image, identity in previous['images'].items())
        if valid:
            print('Runtime images unchanged: AppAPI observer and private VM', flush=True)
            return
    if options.check:
        raise ValueError('Runtime preparation required for AppAPI')
    if options.docker != 'docker':
        raise ValueError('The full AppAPI preparer uses its explicitly owned Docker entry point')
    path = checked(ROOT / 'tests/appapi_runtime.py')
    spec = importlib.util.spec_from_file_location('nextcloud_appapi_preparation', path)
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    images = module.prepare_images(options)
    measured = {image: inspect_image(options.docker, image) for image in images.values()}
    record['components']['appapi'] = {'definition': definition, 'images': measured}


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docker', default='docker')
    parser.add_argument('--only', action='append', choices=['browser', 'media', 'appapi'])
    parser.add_argument('--journal', type=Path)
    parser.add_argument('--product-root', type=Path)
    parser.add_argument('--check', action='store_true')
    options = parser.parse_args(arguments)
    allowed = {'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'DOCKER_HOST', 'DOCKER_CONTEXT',
               'DOCKER_CONFIG', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH', 'DOCKER_BUILDKIT',
               'BUILDKIT_HOST', 'BUILDKIT_PROGRESS', 'BUILDX_BUILDER', 'SSH_AUTH_SOCK',
               'PACTA_LOCK_HOLDER_MACHINE', 'MACHINE_LOCK_DOCKER_OWNER'}
    environment = {name: value for name, value in os.environ.items() if name in allowed}
    environment.update(checkout_images.ENVIRONMENT)
    environment['COMPOSE_DISABLE_ENV_FILE'] = '1'
    environment['COMPOSE_ENV_FILES'] = str(ROOT / '.env.sample')
    os.environ.clear()
    os.environ.update(environment)
    selected = options.only or ['browser', 'media', 'appapi']
    if 'media' in selected and 'browser' not in selected:
        selected.insert(0, 'browser')
    path = checked(ROOT / '.test-results/runtime-images.json')
    record = json.loads(path.read_text()) if path.is_file() else {'schema': 1, 'components': {}, 'images': {}}
    images = active_images(record)
    if options.check and record['images'] != images:
        raise ValueError('The active runtime image mapping differs from its current components; run runtime preparation')
    record['images'] = images
    for name in ('browser', 'media', 'appapi'):
        if name not in selected:
            continue
        if name == 'appapi':
            prepare_appapi(options, record)
        else:
            prepare_browser(name, options, record)
        record['images'] = active_images(record)
        if not options.check:
            write(path, record)
    print('Runtime images verified: ' + str(len(record['images'])), flush=True)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError) as error:
        print('Nextcloud runtime preparation: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

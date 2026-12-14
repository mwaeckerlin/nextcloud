#!/usr/bin/env python3
"""Build the Compose images and record their actual source and image identities."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
EXCLUDED_DIRECTORIES = {'.git', '.claude', '.codex', '.Codex', '.aws', 'node_modules',
                        'vendor', 'build', 'dist', 'out', '.test-results', '__pycache__',
                        'danger', 'secrets'}


def safe_source(path, root):
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('A build source resolves outside the project: ' + str(path.relative_to(root)))
    for part in resolved.relative_to(root).parts:
        if part in {'danger', 'secrets', '.aws'} or part in {'.env', 'ansible-vault-password.txt'}:
            raise ValueError('A build source resolves to protected material')
        if part.startswith('.env') and not part.endswith(('.sample', '.example')):
            raise ValueError('A build source resolves to protected environment settings')
    if resolved.suffix in {'.key', '.p12', '.pfx'}:
        raise ValueError('A build source resolves to private key material')
    return resolved


def safe_output(path, root, suffix='.json'):
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('The build record resolves outside the project')
    if resolved.suffix != suffix:
        raise ValueError('The build output has an unexpected file type')
    return resolved


def source_record(path, root):
    source = safe_source(path, root)
    return {'sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'mode': stat.S_IMODE(source.stat().st_mode),
            'resolved': str(source.relative_to(root))}


def source_snapshot(root, configuration):
    result = {}
    for name in ('docker-compose.yml', '.env.sample'):
        path = root / name
        result[name] = source_record(path, root)
    for name, service in configuration['services'].items():
        build = service.get('build')
        if not build or not service.get('image'):
            continue
        context = Path(build if isinstance(build, str) else build['context'])
        if not context.is_absolute():
            context = root / context
        context = safe_source(context, root)
        for directory, subdirectories, files in os.walk(context):
            subdirectories[:] = [value for value in subdirectories if value not in EXCLUDED_DIRECTORIES]
            for filename in files:
                if filename.startswith('.env') and not filename.endswith(('.sample', '.example')):
                    continue
                if filename in {'ansible-vault-password.txt'} or Path(filename).suffix in {'.key', '.p12', '.pfx'}:
                    continue
                path = Path(directory) / filename
                result[str(path.relative_to(root))] = source_record(path, root)
        compose = context / 'docker-compose.yml'
        if compose.is_file():
            result[str(compose.relative_to(root))] = source_record(compose, root)
    return result


def command(arguments, root, environment):
    if 'build' in arguments:
        log = safe_output(root / '.test-results/build.log', root, suffix='.log')
        log.parent.mkdir(parents=True, exist_ok=True)
        log = safe_output(log, root, suffix='.log')
        print('Build log: ' + str(log), flush=True)
        with log.open('w') as output:
            result = subprocess.run(arguments, cwd=root, env=environment, text=True, timeout=7200,
                                    stdout=output, stderr=subprocess.STDOUT)
        if result.returncode:
            with log.open('rb') as output:
                output.seek(0, os.SEEK_END)
                output.seek(max(0, output.tell() - 8192))
                diagnostic = output.read().decode('utf-8', 'replace')
            raise RuntimeError('Build command exited ' + str(result.returncode) + ':\n' + diagnostic)
        warnings = []
        with log.open(encoding='utf-8', errors='replace') as output:
            for line in output:
                if re.search(r'(?i)(?:\bwarning\s*:|\bnotice\s*:|\blevel=warning\b|\bWARN\[|\btar:\s)', line):
                    warnings.append(line.rstrip())
        if warnings:
            raise RuntimeError('Build diagnostics require correction:\n' + '\n'.join(warnings))
        return ''
    result = subprocess.run(arguments, cwd=root, env=environment, capture_output=True,
                            text=True, timeout=7200 if 'build' in arguments else 60)
    if result.returncode:
        raise RuntimeError('Command exited ' + str(result.returncode) + ':\n' + result.stdout + result.stderr)
    if re.search(r'(?i)(?:\bwarning\s*:|\bnotice\s*:|\blevel=warning\b|\bWARN\[)', result.stderr):
        raise RuntimeError('Command diagnostics require correction:\n' + result.stderr)
    return result.stdout


def php_image(root):
    """The PHP image for the build of php-fpm: the one the caller exports in PHP_FPM_IMAGE (the pre-build command of the
    workflow does), else the one scripts/php-image.py derives from the release; None where the Dockerfile pins its own."""
    given = os.environ.get('PHP_FPM_IMAGE')
    script = root / 'scripts/php-image.py'
    if given or not script.is_file():
        return given or None
    try:
        result = subprocess.run([sys.executable, str(script), '--dockerfile', str(root / 'php-fpm/Dockerfile')],
                                capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError('The PHP image of php-fpm cannot be chosen: no answer within 900 seconds') from error
    if result.returncode:
        raise RuntimeError('The PHP image of php-fpm cannot be chosen:\n' + result.stdout + result.stderr)
    for line in result.stdout.splitlines():
        if line.startswith('PHP_FPM_IMAGE='):
            return line.split('=', 1)[1]
    return None


def compose_configuration(root, docker, environment):
    prefix = [docker, 'compose', '--parallel', '2', '--env-file', str(root / '.env.sample'),
              '-f', str(root / 'docker-compose.yml'), '--profile', 'appapi']
    data = command([*prefix, 'config', '--no-interpolate', '--no-env-resolution', '--format', 'json'],
                   root, environment)
    configuration = json.loads(data)
    if not any(service.get('build') and service.get('image') for service in configuration.get('services', {}).values()):
        raise ValueError('Compose defines no images to build')
    return prefix, configuration


def image_identities(configuration, docker, root, environment):
    result = {}
    for service in configuration['services'].values():
        if not service.get('build') or not service.get('image'):
            continue
        image = service['image']
        identity = command([docker, 'image', 'inspect', '--format', '{{.Id}}', image],
                           root, environment).strip()
        if not identity.startswith('sha256:'):
            raise ValueError('Docker returned no image identity for ' + image)
        result[image] = identity
    return result


def publish(path, value, root):
    path = safe_output(path, root)
    path.parent.mkdir(parents=True, exist_ok=True)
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


def main(arguments=None):
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument('--root', type=Path, default=ROOT)
    options.add_argument('--docker', default='docker')
    options.add_argument('--check', action='store_true')
    # a test job of the pipeline pulls the images the job build pushed under their compose names; it records those
    # images and builds none, so the tests run on exactly the images the deploy publishes
    options.add_argument('--pulled', action='store_true')
    selected = options.parse_args(arguments)
    if selected.check and selected.pulled:
        raise ValueError('Use --check or --pulled, not both')
    root = selected.root.resolve()
    allowed = {'PATH', 'HOME', 'TMPDIR', 'TMP', 'TEMP', 'LANG', 'LC_ALL', 'TERM', 'NO_COLOR',
               'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_API_VERSION',
               'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH', 'DOCKER_BUILDKIT', 'DOCKER_DEFAULT_PLATFORM',
               'BUILDKIT_HOST', 'BUILDKIT_PROGRESS', 'BUILDX_BUILDER', 'SSH_AUTH_SOCK',
               'COMPOSE_DOCKER_CLI_BUILD'}
    environment = {key: value for key, value in os.environ.items() if key in allowed}
    environment['COMPOSE_DISABLE_ENV_FILE'] = '1'
    prefix, configuration = compose_configuration(root, selected.docker, environment)
    sources = source_snapshot(root, configuration)
    path = safe_output(root / '.test-results/build.json', root)
    if selected.check:
        if not path.is_file():
            raise ValueError('Build required: run npm run build before testing images')
        saved = json.loads(path.read_text())
        if saved.get('sources') != sources:
            raise ValueError('Build required: the current Compose or image sources differ from the last build')
        images = image_identities(configuration, selected.docker, root, environment)
        if saved.get('images') != images:
            raise ValueError('Build required: the locally selected image identities differ from the recorded build')
        print('Build verified: ' + str(len(images)) + ' images match their recorded build inputs')
        return 0
    if selected.pulled:
        images = image_identities(configuration, selected.docker, root, environment)
        publish(path, {'schema': 1, 'sources': sources, 'images': images, 'command': 'pulled', 'project': str(root)},
                root)
        print('Pulled images recorded: ' + str(len(images)) + ' images in .test-results/build.json')
        return 0
    image = php_image(root)
    if image:
        environment['PHP_FPM_IMAGE'] = image
        print('PHP image of php-fpm: ' + image, flush=True)
    print('Building the Compose images from .env.sample with the optional AppAPI image', flush=True)
    output = command([*prefix, 'build', '--pull'], root, environment)
    print(output, end='', flush=True)
    images = image_identities(configuration, selected.docker, root, environment)
    after = source_snapshot(root, configuration)
    if sources != after:
        raise ValueError('Build inputs changed during the build; the prior successful record stays intact')
    publish(path, {'schema': 1, 'sources': sources, 'images': images,
                   'command': [*prefix, 'build', '--pull'], 'project': str(root)}, root)
    print('Build recorded: ' + str(len(images)) + ' images in .test-results/build.json')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError) as error:
        print('Nextcloud build: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

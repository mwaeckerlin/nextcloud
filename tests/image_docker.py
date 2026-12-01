"""Run image-contract containers with explicit, recorded resource ownership."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from regression_cycle import exclusive, write_atomic

ROOT = Path(__file__).resolve().parent.parent


def execute(arguments, capture=False):
    return subprocess.run(['docker', *arguments], cwd=ROOT, capture_output=capture,
                          text=True, timeout=300)


def checked(path):
    resolved = path.resolve()
    if not resolved.is_relative_to(ROOT / '.test-results'):
        raise ValueError('The image resource journal must remain inside the project')
    return resolved


def labels(kind, identity, missing_ok=False):
    observed = execute([kind, 'inspect', '--format', '{{json .Labels}}' if kind == 'network' else '{{json .Config.Labels}}', identity], True)
    if observed.returncode:
        if missing_ok and kind == 'container' and re.fullmatch(
                r'(?:error response from daemon: |error: )?no such (?:container|object):? '
                + re.escape(identity.lower()) + r'\n?', observed.stderr.lower()):
            return None
        raise RuntimeError(observed.stderr)
    return json.loads(observed.stdout) or {}


def verify(kind, identity, owner, project, missing_ok=False):
    actual = labels(kind, identity, missing_ok)
    if actual is None and missing_ok:
        return False
    if actual.get('claude.machine-run') != owner or actual.get('com.docker.compose.project') != project:
        raise ValueError('The image-contract resource belongs to another caller')
    return True


def wait(owner, project):
    # owned_compose bounds discovery and its observation loop. A second parent
    # deadline would count a queue pause before the child can report its result.
    observed = subprocess.run([sys.executable, str(ROOT / 'tests/owned_compose.py'), 'wait'],
                              cwd=ROOT, env=dict(os.environ, NEXTCLOUD_TEST_OWNER=owner,
                                                COMPOSE_PROJECT_NAME=project),
                              capture_output=True, text=True)
    if observed.returncode:
        raise RuntimeError(observed.stdout + observed.stderr)


def target(arguments):
    options_with_values = {'--env', '-e', '--user', '-u', '--workdir', '-w', '--detach-keys'}
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if not argument.startswith('-'):
            return argument
        index += 2 if argument in options_with_values else 1
    raise ValueError('The Docker action requires a container identity')


def run_arguments(arguments):
    valued = {'--name', '--network', '--network-alias', '--entrypoint', '-e', '--env',
              '--user', '-u', '--workdir', '-w', '--hostname', '--label', '--platform'}
    kept = []
    detached = remove = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if not argument.startswith('-') or argument == '--':
            kept.extend(arguments[index:])
            break
        if argument in {'-d', '--detach'}:
            detached = True
        elif argument == '--rm':
            remove = True
        elif argument in {'-v', '--volume', '--mount', '--volumes-from'} or argument.startswith(('--volume=', '--mount=', '--volumes-from=')):
            raise ValueError('Image contracts use only image-declared anonymous volumes and copied fixture files')
        elif argument in valued:
            kept.extend(arguments[index:index + 2])
            index += 1
        else:
            kept.append(argument)
        index += 1
    return kept, detached, remove


def rollup(path, owner):
    journal = os.environ.get('NEXTCLOUD_RUNTIME_JOURNAL')
    names = [('image-owner-' + hashlib.sha256(owner.encode()).hexdigest()[:12] + '.json', None)]
    if journal:
        selected = Path(journal).resolve()
        if not selected.is_relative_to(ROOT):
            raise ValueError('The image fixture journal must remain inside the project')
        names.append(('image-rollup-' + hashlib.sha256(str(selected).encode()).hexdigest()[:12] + '.json', str(selected)))
    for name, selected in names:
        record_path = checked(ROOT / '.test-results' / name)
        with exclusive(checked(record_path.with_suffix('.lock'))):
            record = json.loads(record_path.read_text()) if record_path.is_file() else {
                'schema': 1, 'journal': selected, 'owner': owner, 'uid': os.getuid(), 'records': []}
            if record.get('uid') != os.getuid() or record.get('journal') != selected:
                raise ValueError('The image fixture rollup identifies another logical run')
            entry = {'owner': owner, 'path': str(path)}
            if entry not in record['records']:
                record['records'].append(entry)
                write_atomic(checked(record_path), record)


def record_removed(state, path, identity):
    state['containers'] = [value for value in state['containers'] if value != identity]
    retained, failures = [], []
    for volume in state['volumes']:
        if volume['container'] != identity:
            retained.append(volume)
            continue
        observed = execute(['volume', 'inspect', '--format', '{{.CreatedAt}}', volume['name']], True)
        diagnostic = observed.stderr.strip()
        if observed.returncode and 'no such volume' in diagnostic.lower() and volume['name'] in diagnostic:
            continue
        retained.append(volume)
        failures.append('The image-contract volume remains: ' + volume['name'] if observed.returncode == 0 else diagnostic)
    state['volumes'] = retained
    write_atomic(checked(path), state)
    if failures:
        raise RuntimeError('\n'.join(failures))


def main(arguments):
    owner = os.environ['NEXTCLOUD_TEST_OWNER']
    variant = os.environ.get('NEXTCLOUD_CONTRACT_IMAGE', 'image-contract')
    suffix = hashlib.sha256((owner + variant).encode()).hexdigest()[:16]
    project = 'nextcloud-image-' + suffix
    path = checked(ROOT / '.test-results' / ('image-resources-' + suffix + '.json'))
    lock = checked(path.with_suffix('.lock'))
    with exclusive(lock):
        state = json.loads(path.read_text()) if path.is_file() else {
            'owner': owner, 'project': project, 'containers': [], 'networks': []}
        if state['owner'] != owner or state['project'] != project:
            raise ValueError('The image resource journal identifies another caller')
        state.setdefault('volumes', [])
        write_atomic(checked(path), state)
        rollup(path, owner)
        action, *rest = arguments
        common = ['--label', 'claude.machine-run=' + owner,
                  '--label', 'com.docker.compose.project=' + project,
                  '--label', 'com.docker.compose.project.working_dir=' + str(ROOT),
                  '--label', 'com.docker.compose.service=image-contract']
        if action in {'run', 'create'}:
            create_arguments, detached, remove = run_arguments(rest)
            created = execute(['create', *common, *create_arguments], True)
            if created.returncode:
                sys.stderr.write(created.stderr)
                return created.returncode
            identity = created.stdout.strip()
            state['containers'].append(identity)
            write_atomic(checked(path), state)
            mounts = execute(['container', 'inspect', '--format', '{{json .Mounts}}', identity], True)
            if mounts.returncode:
                raise RuntimeError(mounts.stderr)
            for mount in json.loads(mounts.stdout):
                if mount.get('Type') == 'volume':
                    created_at = execute(['volume', 'inspect', '--format', '{{.CreatedAt}}', mount['Name']], True)
                    if created_at.returncode:
                        raise RuntimeError(created_at.stderr)
                    state['volumes'].append({'name': mount['Name'], 'container': identity,
                                             'destination': mount['Destination'], 'created_at': created_at.stdout.strip()})
            write_atomic(checked(path), state)
            if action == 'create':
                print(identity)
                return 0
            try:
                verify('container', identity, owner, project)
                wait(owner, project)
                result = execute(['start', *([] if detached else ['--attach']), identity], detached)
                if detached:
                    if result.returncode:
                        sys.stderr.write(result.stderr)
                    else:
                        print(identity)
                return result.returncode
            finally:
                if remove and not detached:
                    verify('container', identity, owner, project)
                    removed = execute(['rm', '--force', '--volumes', identity], True)
                    if removed.returncode:
                        raise RuntimeError(removed.stderr)
                    record_removed(state, path, identity)
        if action in {'start', 'exec', 'export', 'logs', 'rm'}:
            identity = target(rest)
            if not verify('container', identity, owner, project, missing_ok=action == 'rm'):
                return 0
            inspected = execute(['container', 'inspect', '--format', '{{.Id}}', identity], True)
            if inspected.returncode:
                raise RuntimeError(inspected.stderr)
            resolved = inspected.stdout.strip()
            if not resolved:
                raise RuntimeError('Docker returned no container identity for ' + identity)
            if resolved not in state['containers']:
                raise ValueError('The container has no creation record from this caller; matching labels cannot authorise its use or removal')
            if action == 'start':
                wait(owner, project)
            effective = [action, '--volumes', *rest] if action == 'rm' and '--volumes' not in rest and '-v' not in rest else arguments
            result = execute(effective)
            if result.returncode == 0 and action == 'rm':
                record_removed(state, path, resolved)
            return result.returncode
        if action == 'network' and rest[0] == 'create':
            result = execute(['network', 'create', *common, *rest[1:]], True)
            if result.returncode:
                sys.stderr.write(result.stderr)
                return result.returncode
            identity = rest[-1]
            state['networks'].append(identity)
            write_atomic(checked(path), state)
            print(result.stdout, end='')
            return 0
        if action == 'network' and rest[0] == 'rm':
            for identity in rest[1:]:
                if not identity.startswith('-'):
                    verify('network', identity, owner, project)
            result = execute(arguments)
            if result.returncode == 0:
                state['networks'] = [value for value in state['networks'] if value not in rest[1:]]
                write_atomic(checked(path), state)
            return result.returncode
        return execute(arguments).returncode


if __name__ == '__main__':
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (ValueError, RuntimeError, OSError) as error:
        print('Image-contract resource: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

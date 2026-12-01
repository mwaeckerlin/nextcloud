"""Attribute stopped test containers before queue observation and startup."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent


def publish_state(source):
    """Publish one complete shell checkpoint inside its private E2E fixture."""
    source = Path(source).absolute()
    root = ROOT.resolve()
    results = root / '.test-results'
    directory = source.parent
    if (results.is_symlink() or directory.is_symlink() or directory.parent != results
        or not re.fullmatch(r'e2e-fixture-[a-f0-9]{12}', directory.name)
        or not re.fullmatch(r'\.state-[A-Za-z0-9_-]{6,}', source.name)):
        raise ValueError('The checkpoint source must identify its private E2E fixture')
    if source.resolve() != source or directory.resolve() != directory:
        raise ValueError('The checkpoint source must not use a symbolic link')
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(directory_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise ValueError('The E2E checkpoint directory must be owned by this user with mode 0700')
        descriptor = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            incoming = os.fstat(descriptor)
            if not stat.S_ISREG(incoming.st_mode) or incoming.st_nlink != 1 or incoming.st_uid != os.getuid() or stat.S_IMODE(incoming.st_mode) != 0o600:
                raise ValueError('The completed E2E checkpoint must be an owned regular file with mode 0600')
            try:
                previous = os.stat('state.sh', dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                previous = None
            if previous is not None and (not stat.S_ISREG(previous.st_mode) or previous.st_uid != os.getuid() or previous.st_mode & 0o022):
                raise ValueError('The previous E2E checkpoint is not an owned, protected regular file')
            os.fsync(descriptor)
            retained = os.stat(source.name, dir_fd=directory_fd, follow_symlinks=False)
            if (retained.st_dev, retained.st_ino) != (incoming.st_dev, incoming.st_ino):
                raise ValueError('The completed E2E checkpoint changed before publication')
            os.replace(source.name, 'state.sh', src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(descriptor)
    finally:
        os.close(directory_fd)


def docker(*arguments, timeout=30, environment=None):
    result = subprocess.run(['docker', *arguments], cwd=ROOT, env=environment,
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('Docker inspection failed:\n' + result.stderr)
    return result.stdout


def owner():
    value = os.environ.get('PACTA_LOCK_HOLDER_MACHINE') or os.environ.get('NEXTCLOUD_TEST_OWNER')
    if not value:
        raise ValueError('The isolated test fixture has no owner identity')
    return value


def inspect_owned():
    wanted = owner()
    project = os.environ['COMPOSE_PROJECT_NAME']
    identities = docker('ps', '--all', '--quiet', '--filter', 'label=com.docker.compose.project=' + project).split()
    if not identities:
        raise ValueError('No container exists for the recorded test project')
    facts = []
    for identity in identities:
        labels = json.loads(docker('inspect', '--format', '{{json .Config.Labels}}', identity))
        if labels.get('claude.machine-run') != wanted or labels.get('com.docker.compose.project') != project:
            raise ValueError('A container of the test project belongs to a different caller')
        if Path(labels.get('com.docker.compose.project.working_dir', '')).resolve() != ROOT:
            raise ValueError('A test container records another working directory')
        state = json.loads(docker('inspect', '--format', '{{json .State}}', identity))
        facts.append((identity, labels.get('com.docker.compose.service'), state))
    return facts


OWNER_LABEL = 'nextcloud.e2e-owner'


def checkout_owner():
    """The owner of every resource this checkout creates: 8 hex digits of the hash of its path."""
    return hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]


def verify_stack():
    """Before a stack is removed: its containers, volumes and networks were listed, and every one of them
    carries the exact owner label of this checkout. A resource without the label or with another value, and
    a listing that fails, keep the stack. Volumes and networks are found by the Compose project label and by
    the name prefix `<project>_`; the name filter matches inside a name, so only names that start with the
    prefix count."""
    wanted = checkout_owner()
    project = os.environ['COMPOSE_PROJECT_NAME']
    listings = [('container', ['ps', '--all', '--filter', 'label=com.docker.compose.project=' + project,
                               '--format', '{{.ID}} {{.Label "' + OWNER_LABEL + '"}}'], None)]
    for kind in ('volume', 'network'):
        for selection in ('label=com.docker.compose.project=' + project, 'name=' + project + '_'):
            listings.append((kind, [kind, 'ls', '--filter', selection,
                                    '--format', '{{.Name}} {{.Label "' + OWNER_LABEL + '"}}'],
                             project + '_' if selection.startswith('name=') else None))
    for kind, command, prefix in listings:
        try:
            listing = docker(*command)
        except (RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError('The ' + kind + 's of the stack ' + project + ' could not be listed, so the stack stays: '
                             + str(error)) from error
        for line in listing.splitlines():
            name, _, label = line.strip().partition(' ')
            if not name or (prefix and not name.startswith(prefix)):
                continue
            if label.strip() != wanted:
                raise ValueError('The stack ' + project + ' holds the ' + kind + ' ' + name
                                 + ' of another owner or without an owner label and stays')


def prepare(path):
    path = path.resolve()
    if not path.is_relative_to(ROOT / '.test-results'):
        raise ValueError('The ownership overlay must remain in the private fixture directory')
    configuration = json.loads(docker('compose', 'config', '--no-env-resolution', '--format', 'json'))
    caller = owner()
    project = os.environ['COMPOSE_PROJECT_NAME']
    attribution = {'claude.machine-run': caller, OWNER_LABEL: checkout_owner()}
    labels = {'services': {name: {'labels': dict(attribution)} for name in configuration['services']}}
    for collection, kind in (('networks', 'network'), ('volumes', 'volume')):
        labels[collection] = {}
        for name, definition in configuration.get(collection, {}).items():
            actual_name = definition.get('name', project + '_' + name)
            observed = subprocess.run(['docker', kind, 'inspect', '--format', '{{json .Labels}}', actual_name],
                                      cwd=ROOT, capture_output=True, text=True, timeout=30)
            if observed.returncode:
                if 'no such ' + kind not in observed.stderr.lower() and 'not found' not in observed.stderr.lower():
                    raise RuntimeError('The existing fixture resource inspection failed: ' + observed.stderr)
                if definition.get('external'):
                    raise ValueError('A declared external fixture resource does not exist')
            else:
                actual = json.loads(observed.stdout) or {}
                if (actual.get('claude.machine-run') != caller or actual.get('com.docker.compose.project') != project
                        or actual.get(OWNER_LABEL) != checkout_owner()):
                    raise ValueError('An existing fixture resource belongs to another caller')
            if not definition.get('external'):
                labels[collection][name] = {'labels': dict(attribution)}
    path.write_text(json.dumps(labels))
    path.chmod(0o600)


def record_creator():
    directory = Path(os.environ['NEXTCLOUD_E2E_FIXTURE']).absolute()
    results = ROOT.resolve() / '.test-results'
    if (directory.resolve() != directory or directory.parent != results
            or not re.fullmatch(r'e2e-fixture-[a-f0-9]{12}', directory.name)
            or directory.stat().st_uid != os.getuid()
            or stat.S_IMODE(directory.stat().st_mode) != 0o700):
        raise ValueError('The creator record requires its owned private E2E directory')
    caller, project = owner(), os.environ['COMPOSE_PROJECT_NAME']
    journal = Path(os.environ['NEXTCLOUD_RUNTIME_JOURNAL']).resolve()
    if not journal.is_relative_to(results) or journal.suffix != '.json':
        raise ValueError('The creator record requires its project result journal')
    suffix = hashlib.sha256(str(journal).encode()).hexdigest()[:12]
    if directory.name != 'e2e-fixture-' + suffix or project != 'nextcloud-e2e-' + suffix:
        raise ValueError('The creator record identifies another result journal')
    configuration = json.loads(docker('compose', 'config', '--no-env-resolution', '--format', 'json'))
    if configuration.get('name', project) != project:
        raise ValueError('The effective Compose model identifies another project')
    configuration['name'] = project
    for definition in configuration.get('services', {}).values():
        if ((definition.get('labels') or {}).get('claude.machine-run') != caller
                or (definition.get('labels') or {}).get(OWNER_LABEL) != checkout_owner()):
            raise ValueError('The effective service configuration lost its caller label')
    for collection in ('networks', 'volumes'):
        for definition in configuration.get(collection, {}).values():
            if not definition.get('external') and ((definition.get('labels') or {}).get('claude.machine-run') != caller
                                                  or (definition.get('labels') or {}).get(OWNER_LABEL) != checkout_owner()):
                raise ValueError('The effective resource configuration lost its caller label')
            if not isinstance(definition.get('name'), str) or '${' in definition['name']:
                raise ValueError('The effective resource configuration contains an unresolved name')

    def publish(path, content):
        if path.resolve() != path:
            raise ValueError('The creator publication refuses symbolic paths')
        if path.exists() and (not path.is_file() or path.stat().st_uid != os.getuid()
                              or stat.S_IMODE(path.stat().st_mode) != 0o600):
            raise ValueError('The existing creator publication is not an owned private file')
        descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=directory)
        try:
            with os.fdopen(descriptor, 'wb') as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    manifest = directory / 'effective-compose.json'
    creator = directory / 'creator.json'
    if creator.resolve() != creator or creator.exists() and (
            not creator.is_file() or creator.stat().st_uid != os.getuid()
            or stat.S_IMODE(creator.stat().st_mode) != 0o600):
        raise ValueError('The existing creator record is not an owned private regular file')
    if creator.exists():
        previous = json.loads(creator.read_text())
        if previous.get('owner') != caller or previous.get('project') != project or previous.get('journal') != str(journal):
            raise ValueError('The existing creator record identifies another caller')
    content = json.dumps(configuration, sort_keys=True).encode()
    publish(manifest, content)
    publish(creator, json.dumps({'schema': 1, 'uid': os.getuid(), 'journal': str(journal),
        'owner': caller, 'project': project, 'compose_file': str(manifest),
        'compose_sha256': hashlib.sha256(content).hexdigest()}).encode())
    print('The complete E2E creator and effective Compose model were recorded before create', flush=True)


def wait_for_queue():
    inspect_owned()
    wanted = os.environ.get('PACTA_LOCK_HOLDER_MACHINE')
    if not wanted:
        return
    base = (Path.home() / '.claude/locks/runs').resolve()
    path = (base / (re.sub(r'[^A-Za-z0-9._-]', '_', wanted) + '.json')).resolve()
    if not path.is_relative_to(base):
        raise ValueError('The queue record resolves outside its own directory')
    deadline = time.monotonic() + 60
    while True:
        if path.is_file():
            record = json.loads(path.read_text())
            if record.get('who') != wanted or not ROOT.is_relative_to(Path(record.get('dir', '')).resolve()):
                raise ValueError('The queue record identifies another caller or project')
            if os.environ['COMPOSE_PROJECT_NAME'] in record.get('projects', []):
                print('The queue recorded the stopped, caller-labelled test project', flush=True)
                return
        if time.monotonic() >= deadline:
            break
        time.sleep(1)
    raise ValueError('The queue has not recorded the stopped test project within its observation window')


def refresh():
    """Replace only built components whose running image differs from their local tag."""
    facts = inspect_owned()
    caller = owner()
    project = os.environ['COMPOSE_PROJECT_NAME']
    environment = dict(os.environ, COMPOSE_DISABLE_ENV_FILE='1')
    environment.pop('COMPOSE_ENV_FILES', None)
    configuration = json.loads(docker('compose', 'config', '--no-env-resolution', '--format', 'json',
                                     environment=environment))
    services = configuration['services']
    by_service = {}
    for identity, service, state in facts:
        by_service.setdefault(service, []).append((identity, state))
    # Check only resources used by the retained stack; unused profile resources need not exist.
    used_networks = set()
    used_volumes = set()
    for name in by_service:
        definition = services.get(name, {})
        used_networks.update(definition.get('networks', {}))
        for volume in definition.get('volumes', []):
            if isinstance(volume, dict) and volume.get('type') == 'volume' and volume.get('source'):
                used_volumes.add(volume['source'])
    for collection, kind, names in (('networks', 'network', used_networks), ('volumes', 'volume', used_volumes)):
        for name in sorted(names):
            resource = configuration.get(collection, {}).get(name, {})
            actual_name = resource.get('name', project + '_' + name)
            labels = json.loads(docker(kind, 'inspect', '--format', '{{json .Labels}}', actual_name)) or {}
            if labels.get('claude.machine-run') != caller or labels.get('com.docker.compose.project') != project:
                raise ValueError('A retained fixture ' + kind + ' belongs to a different caller')
    expected = {}
    before = {}
    changed = []
    active_profiles = {profile.strip() for profile in os.environ.get('COMPOSE_PROFILES', '').split(',') if profile.strip()}
    for name, definition in services.items():
        if not definition.get('build') or not definition.get('image'):
            continue
        profiles = set(definition.get('profiles', []))
        if profiles and '*' not in active_profiles and profiles.isdisjoint(active_profiles):
            continue
        if name not in by_service:
            raise ValueError('The retained fixture has no container for built service ' + name)
        wanted = docker('image', 'inspect', '--format', '{{.Id}}', definition['image']).strip()
        if not wanted.startswith('sha256:'):
            raise ValueError('The local built image has no valid image identity')
        expected[name] = wanted
        actual = [docker('inspect', '--format', '{{.Image}}', identity).strip() for identity, _ in by_service[name]]
        before[name] = actual
        if any(identity != wanted for identity in actual):
            if (definition.get('labels') or {}).get('claude.machine-run') != caller:
                raise ValueError('The replacement configuration would lose the fixture caller label')
            changed.append(name)
    location = os.environ.get('NEXTCLOUD_E2E_FIXTURE')
    path = None
    proof = None
    if location:
        directory = Path(location).resolve()
        if not directory.is_relative_to((ROOT / '.test-results').resolve()) or not directory.is_relative_to(ROOT):
            raise ValueError('The retained refresh evidence resolves outside the test fixture')
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'refreshed-images.json'
        if not path.resolve().is_relative_to(directory):
            raise ValueError('The retained refresh evidence resolves outside its fixture directory')
        proof = json.loads(path.read_text()) if path.is_file() else {'owner': caller, 'project': project, 'events': []}
        if proof.get('owner') != caller or proof.get('project') != project:
            raise ValueError('The retained refresh evidence belongs to a different caller')
    seconds = float(os.environ.get('NEXTCLOUD_REFRESH_TIMEOUT_SECONDS', '600'))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('The retained fixture refresh deadline must be finite and positive')
    if changed:
        inspect_owned()
        docker('compose', '--project-directory', str(ROOT), 'up', '-d', '--no-deps', '--no-build', *changed,
               timeout=max(30, seconds), environment=environment)
        deadline = time.monotonic() + seconds
        while True:
            observed = inspect_owned()
            seen = {name: [] for name in changed}
            healthy = True
            for identity, service, state in observed:
                if service not in seen:
                    continue
                image = docker('inspect', '--format', '{{.Image}}', identity).strip()
                if image != expected[service]:
                    raise ValueError('The refreshed service still uses another image: ' + service)
                seen[service].append(identity)
                if state.get('Status') in ('exited', 'dead'):
                    raise ValueError('The refreshed service exited before becoming healthy: ' + service)
                healthy = healthy and state.get('Status') == 'running' and not state.get('Paused', False)
                healthy = healthy and state.get('Health', {}).get('Status', 'healthy') == 'healthy'
            if healthy and all(seen.values()):
                break
            if time.monotonic() >= deadline:
                raise ValueError('The refreshed fixture services did not become healthy before their deadline')
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    if path is not None:
        proof['events'].append({'observed': time.time(), 'changed': changed, 'before': before, 'images': expected})
        descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=directory)
        try:
            with os.fdopen(descriptor, 'w') as output:
                json.dump(proof, output, indent=2)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    print('Retained fixture images refreshed: ' + (', '.join(changed) if changed else 'already current'), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'wait', 'verify', 'verify-stack', 'ready', 'refresh',
                                           'publish-state', 'record-creator'])
    parser.add_argument('path', nargs='?', type=Path)
    options = parser.parse_args()
    if options.action == 'prepare':
        prepare(options.path)
    elif options.action == 'wait':
        wait_for_queue()
    elif options.action == 'verify':
        inspect_owned()
    elif options.action == 'verify-stack':
        verify_stack()
    elif options.action == 'refresh':
        refresh()
    elif options.action == 'record-creator':
        record_creator()
    elif options.action == 'publish-state':
        if options.path is None:
            parser.error('publish-state requires a completed private temporary checkpoint')
        publish_state(options.path)
    else:
        facts = inspect_owned()
        for identity, service, state in facts:
            if service == 'access-fix' and state.get('Status') == 'exited':
                if state.get('ExitCode') != 0:
                    raise ValueError('The volume permission fixture did not complete successfully')
                continue
            if state.get('Status') != 'running' or state.get('Paused', False):
                raise ValueError('A test service is not running: ' + str(service))
            elif state.get('Health', {}).get('Status', 'healthy') != 'healthy':
                raise ValueError('A test service is not healthy: ' + str(service))
        print('Every retained test container belongs to its caller and is ready', flush=True)


if __name__ == '__main__':
    main()

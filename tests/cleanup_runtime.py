"""Remove only the retained resources created by one isolated runtime run."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import stat

from regression_cycle import exclusive, write_atomic

ROOT = Path(__file__).resolve().parent.parent
COMPONENTS = ('nginx', 'php-fpm', 'notify-push', 'janus', 'coturn', 'signaling', 'appapi-harp')
MISSING = object()


def checked(path):
    root = ROOT.resolve()
    results = root / '.test-results'
    if results.resolve() != results:
        raise ValueError('The runtime result directory must remain inside this project')
    path = Path(path).absolute()
    resolved = path.resolve()
    if not path.is_relative_to(results) or not resolved.is_relative_to(results):
        raise ValueError('The runtime cleanup path must remain inside its project result directory')
    if any(part in ('danger', 'secrets', '.aws') or part.startswith('.env')
           for part in resolved.relative_to(results).parts):
        raise ValueError('The runtime cleanup refuses protected credential material')
    return resolved


def read_record(path):
    path = checked(path)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022:
        raise ValueError('The retained runtime record must belong to this user and refuse external writes')
    result = json.loads(path.read_text())
    if not isinstance(result, dict):
        raise ValueError('The retained runtime record must contain an object')
    return result


def docker(*arguments, environment=None):
    result = subprocess.run(['docker', *arguments], cwd=ROOT, capture_output=True,
                            text=True, timeout=120, env=environment)
    if result.returncode:
        raise RuntimeError('The owned runtime Docker operation failed: ' + result.stderr.strip())
    return result.stdout.strip()


def inspected(kind, identity, template):
    result = subprocess.run(['docker', kind, 'inspect', '--format', template, identity],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    if result.returncode:
        message = result.stderr.lower()
        if re.fullmatch(r'(?:error response from daemon: |error: )?(?:no such (?:container|network|volume|object):? .+|(?:network|volume) .+ not found|get [^\n]+: no such volume)\n?', message):
            return MISSING
        raise RuntimeError('The retained runtime resource could not be inspected: ' + result.stderr.strip())
    return json.loads(result.stdout)


def owned(kind, identity, owner, project):
    template = '{{json .Config.Labels}}' if kind == 'container' else '{{json .Labels}}'
    labels = inspected(kind, identity, template)
    if labels is MISSING:
        return False
    if not isinstance(labels, dict) or labels.get('claude.machine-run') != owner or labels.get('com.docker.compose.project') != project:
        raise ValueError('The retained runtime resource belongs to another caller or project')
    return True


def project_resources(project):
    resources = {}
    for kind in ('container', 'network', 'volume'):
        command = ['ps', '--all'] if kind == 'container' else [kind, 'ls']
        template = '{{.ID}}' if kind != 'volume' else '{{.Name}}'
        resources[kind] = docker(*command, '--filter', 'label=com.docker.compose.project=' + project,
                                 '--format', template).splitlines()
    return resources


def verify_project(project, owner, attachments=()):
    resources = project_resources(project)
    allowed = {(row['container'], row['network']): row for row in attachments}
    for kind, identities in resources.items():
        for identity in identities:
            if not owned(kind, identity, owner, project):
                raise RuntimeError('A listed runtime resource disappeared before ownership inspection')
            if kind == 'network':
                containers = inspected('network', identity, '{{json .Containers}}')
                if containers is MISSING:
                    raise RuntimeError('The retained runtime network disappeared during inspection')
                name = inspected('network', identity, '{{json .Name}}')
                for container in containers:
                    if (container, name) in allowed:
                        from appapi_runtime import validate_attachment
                        validate_attachment(allowed[(container, name)])
                    elif not owned('container', container, owner, project):
                        raise ValueError('The retained runtime network has an unknown attachment')
    return resources


def verify_absent(project):
    remaining = project_resources(project)
    if any(remaining.values()):
        raise RuntimeError('The owned runtime project still has resources: ' + json.dumps(remaining))


def fixture_owner(record, queue_owner, local_prefix):
    owner = record.get('owner')
    if not owner and local_prefix == 'local-appapi-':
        creator = record.get('local_creator') or {}
        if creator.get('uid') != os.getuid():
            raise ValueError('The retained local AppAPI creator identifies another user')
        owner = creator.get('id')
    if queue_owner:
        if owner and owner != queue_owner:
            raise ValueError('The retained runtime fixture belongs to another queue caller')
        return queue_owner
    if not isinstance(owner, str) or not re.fullmatch(re.escape(local_prefix) + '[a-f0-9]{32}', owner):
        raise ValueError('The retained runtime fixture requires its original caller')
    return owner


def image_records(queue_owner, journal, suffix):
    records = {}
    if queue_owner:
        records.update({checked(ROOT / '.test-results' / ('image-resources-' + hashlib.sha256(
            (queue_owner + 'mwaeckerlin/nextcloud:' + component).encode()).hexdigest()[:16] + '.json')):
            queue_owner for component in COMPONENTS})
    indexes = [(checked(ROOT / '.test-results' / ('image-rollup-' + suffix + '.json')), str(journal))]
    if queue_owner:
        owner_suffix = hashlib.sha256(queue_owner.encode()).hexdigest()[:12]
        indexes.append((checked(ROOT / '.test-results' / ('image-owner-' + owner_suffix + '.json')), None))
    for rollup, expected_journal in indexes:
        if not rollup.is_file():
            continue
        data = read_record(rollup)
        if data.get('schema') != 1 or data.get('uid') != os.getuid() or data.get('journal') != expected_journal or not isinstance(data.get('records'), list):
            raise ValueError('The image resource rollup identifies another runtime journal')
        if expected_journal is None and data.get('owner') != queue_owner:
            raise ValueError('The image resource caller index identifies another owner')
        for record in data['records']:
            if not isinstance(record, dict):
                raise ValueError('The image resource rollup contains an invalid record')
            path = checked(record.get('path', ''))
            owner = record.get('owner', '')
            if not re.fullmatch(r'image-resources-[a-f0-9]{16}\.json', path.name) or path.parent != checked(ROOT / '.test-results'):
                raise ValueError('The image resource rollup identifies another resource directory')
            if (queue_owner and owner != queue_owner) or (not queue_owner and not re.fullmatch(r'local-(?:image|e2e|office-selectors)-[a-f0-9]{32}', owner)):
                raise ValueError('The image resource rollup requires its original caller; the record names '
                                 + repr(owner) + ' and the cleanup runs as ' + repr(queue_owner or 'a local caller'))
            records[path] = owner
    return records.items()


def clean_image_record(path, owner):
    path = checked(path)
    with exclusive(checked(path.with_suffix('.lock'))):
        record = read_record(path)
        project = record.get('project', '')
        if record.get('owner') != owner or not re.fullmatch(r'nextcloud-image-[a-f0-9]{16}', project):
            raise ValueError('The image resource record identifies another caller or project')
        volumes = record.get('volumes', [])
        if not isinstance(volumes, list) or any(not isinstance(volume, dict)
            or not re.fullmatch(r'[a-f0-9]{64}', volume.get('name', ''))
            or not isinstance(volume.get('container'), str)
            or not isinstance(volume.get('destination'), str) for volume in volumes):
            raise ValueError('The image resource record contains invalid anonymous volume identities')
        for kind, field in (('container', 'containers'), ('network', 'networks')):
            identities = record.get(field, [])
            if not isinstance(identities, list) or any(not isinstance(value, str) for value in identities):
                raise ValueError('The image resource record contains invalid resource identities')
            for identity in list(identities):
                if not owned(kind, identity, owner, project):
                    identities.remove(identity)
                    write_atomic(path, record)
                    continue
                if kind == 'network':
                    attached = inspected(kind, identity, '{{json .Containers}}')
                    if attached is MISSING or attached:
                        raise ValueError('The retained image network has unknown attachments')
                    docker('network', 'rm', identity)
                else:
                    exact = inspected(kind, identity, '{{json .Id}}')
                    if exact is MISSING or not exact:
                        raise RuntimeError('The owned image container disappeared before removal')
                    mounts = inspected(kind, exact, '{{json .Mounts}}')
                    for volume in volumes:
                        if volume['container'] == exact and not any(mount.get('Type') == 'volume'
                            and mount.get('Name') == volume['name'] and mount.get('Destination') == volume['destination']
                            for mount in mounts):
                            raise ValueError('The retained anonymous volume is no longer mounted by its creator')
                    active = inspected(kind, exact, '{{json .State.Running}}')
                    if active:
                        docker('stop', '--time', '10', exact)
                    if not owned(kind, exact, owner, project):
                        raise RuntimeError('The owned image container disappeared before removal')
                    docker('rm', '--volumes', exact)
                if inspected(kind, identity, '{{json .Id}}') is not MISSING:
                    raise RuntimeError('The owned image resource remained after removal')
                identities.remove(identity)
                write_atomic(path, record)
        for volume in list(volumes):
            name = volume['name']
            facts = inspected('volume', name, '{"created":{{json .CreatedAt}},"labels":{{json .Labels}}}')
            if facts is not MISSING:
                if not volume.get('created_at') or facts.get('created') != volume['created_at']:
                    raise ValueError('The retained anonymous volume has no matching creation record')
                labels = facts.get('labels') or {}
                if labels and (labels.get('claude.machine-run') != owner or labels.get('com.docker.compose.project') != project):
                    raise ValueError('The retained anonymous volume belongs to another caller')
                if docker('ps', '--all', '--filter', 'volume=' + name, '--format', '{{.ID}}'):
                    raise ValueError('The retained anonymous volume still has an attachment')
                docker('volume', 'rm', name)
                if inspected('volume', name, '{{json .Name}}') is not MISSING:
                    raise RuntimeError('The owned anonymous volume remained after removal')
            volumes.remove(volume)
            record['volumes'] = volumes
            write_atomic(path, record)
        verify_absent(project)
        record['cleaned'] = True
        write_atomic(path, record)
    return {'project': project, 'removed': True}


def clean_e2e_creator(directory, journal, queue_owner):
    directory, journal = checked(directory), checked(journal)
    suffix = hashlib.sha256(str(journal).encode()).hexdigest()[:12]
    if directory != checked(ROOT / '.test-results' / ('e2e-fixture-' + suffix)):
        raise ValueError('The E2E creator directory identifies another journal')
    creator_path = directory / 'creator.json'
    if creator_path.is_symlink() or not creator_path.is_file():
        raise ValueError('The E2E fixture has incomplete creator metadata; its resources were preserved')
    creator = read_record(creator_path)
    if (creator.get('schema') != 1 or creator.get('uid') != os.getuid()
            or creator.get('journal') != str(journal)
            or stat.S_IMODE(creator_path.stat().st_mode) != 0o600):
        raise ValueError('The private E2E creator record identifies another journal or user')
    owner = fixture_owner(creator, queue_owner, 'local-e2e-')
    project = 'nextcloud-e2e-' + suffix
    if creator.get('project') != project:
        raise ValueError('The E2E creator record identifies another project')
    manifest = Path(creator.get('compose_file', '')).absolute()
    expected = directory / 'effective-compose.json'
    if manifest != expected or manifest.is_symlink() or checked(manifest) != expected:
        raise ValueError('The E2E creator record identifies another effective manifest')
    facts = manifest.stat()
    if (not stat.S_ISREG(facts.st_mode) or facts.st_nlink != 1 or facts.st_uid != os.getuid()
            or stat.S_IMODE(facts.st_mode) != 0o600):
        raise ValueError('The effective E2E manifest must remain an owned private regular file')
    content = manifest.read_bytes()
    if hashlib.sha256(content).hexdigest() != creator.get('compose_sha256'):
        raise ValueError('The effective E2E manifest differs from its creator record')
    configuration = json.loads(content)
    if configuration.get('name') != project or not isinstance(configuration.get('services'), dict):
        raise ValueError('The effective E2E model identifies another project')
    for collection in ('services', 'networks', 'volumes'):
        for definition in configuration.get(collection, {}).values():
            if not definition.get('external') and (definition.get('labels') or {}).get('claude.machine-run') != owner:
                raise ValueError('The effective E2E model lost its caller labels')
            if collection != 'services' and (not isinstance(definition.get('name'), str) or '${' in definition['name']):
                raise ValueError('The effective E2E model contains an unresolved resource name')
    context_path = directory / 'context.json'
    if context_path.exists():
        context = read_record(context_path)
        if context.get('owner') != owner or context.get('project', project) != project:
            raise ValueError('The E2E context and creator record identify different callers')
    state = directory / 'state.sh'
    if state.exists() and (state.is_symlink() or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o022):
        raise ValueError('The retained E2E state permits writes by another user')
    verify_project(project, owner)
    environment = {name: value for name, value in os.environ.items() if name in {
        'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'DOCKER_HOST', 'DOCKER_CONTEXT',
        'DOCKER_CONFIG', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'}}
    environment['COMPOSE_DISABLE_ENV_FILE'] = '1'
    docker('compose', '--project-name', project, '--env-file', '/dev/null', '-f', str(manifest),
           'down', '--volumes', '--remove-orphans', environment=environment)
    verify_absent(project)
    if state.exists():
        state.unlink()
    creator['cleaned'] = True
    write_atomic(checked(creator_path), creator)
    return {'project': project, 'removed': True}


def cleanup(options):
    options.journal = checked(options.journal)
    if options.journal.suffix != '.json':
        raise ValueError('The runtime cleanup requires a JSON result journal')
    if options.product_root:
        selected = options.product_root.resolve()
        if not any(selected.is_relative_to(base) for base in (ROOT.resolve(), Path('/tmp') / ('claude-' + str(os.getuid())))):
            raise ValueError('The runtime product source must remain inside the project or scratchpad')
        options.product_root = selected
    queue_owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE', '')
    if queue_owner and not re.fullmatch(r'[A-Za-z0-9_.:-]+', queue_owner):
        raise ValueError('The runtime queue caller identity is malformed')
    suffix = hashlib.sha256(str(options.journal).encode()).hexdigest()[:12]
    e2e_directory = checked(ROOT / '.test-results' / ('e2e-fixture-' + suffix))
    e2e_state = checked(e2e_directory / 'state.sh')
    media_suffix = hashlib.sha256(str(e2e_state).encode()).hexdigest()[:12]
    media_state = checked(ROOT / '.test-results' / ('media-fixture-' + media_suffix) / 'state.json')
    office_state = checked(ROOT / '.test-results' / ('office-fixture-' + media_suffix) / 'state.json')
    harp_state = checked(ROOT / '.test-results' / ('appapi-fixture-' + suffix) / 'state.json')
    result = {'journal': str(options.journal), 'removed': [], 'failures': []}

    def attempt(name, action):
        try:
            result['removed'].append({'fixture': name, 'result': action()})
        except Exception as error:
            result['failures'].append({'fixture': name, 'error': str(error)})

    for worker_kind, worker_state in (('office', office_state), ('media', media_state)):
        if not worker_state.is_file():
            continue
        def worker(worker_kind=worker_kind, worker_state=worker_state):
            record = read_record(worker_state)
            owner = fixture_owner(record, queue_owner, 'local-media-')
            project = 'nextcloud-' + worker_kind + '-' + media_suffix
            if record.get('project') != project:
                raise ValueError('The browser state identifies another journal')
            verify_project(project, owner)
            if worker_kind == 'office':
                import office_runtime
                outcome = office_runtime.cleanup(options)
            else:
                import media_runtime
                outcome = media_runtime.cleanup(options)
            verify_absent(project)
            return outcome
        attempt(worker_kind, worker)
    oidc_state = checked(ROOT / '.test-results' / ('oidc-fixture-' + suffix) / 'state.json')
    if oidc_state.is_file():
        def oidc():
            record = read_record(oidc_state)
            owner = fixture_owner(record, queue_owner, 'local-oidc-')
            project = 'nextcloud-oidc-' + suffix
            if record.get('project') != project:
                raise ValueError('The OpenID Connect state identifies another journal')
            verify_project(project, owner)
            import oidc_runtime
            outcome = oidc_runtime.cleanup(options)
            verify_absent(project)
            return outcome
        attempt('oidc', oidc)
    db_auth_state = checked(ROOT / '.test-results' / ('db-auth-fixture-' + suffix) / 'state.json')
    if db_auth_state.is_file():
        def db_auth():
            record = read_record(db_auth_state)
            owner = fixture_owner(record, queue_owner, 'local-dbauth-')
            project = 'nextcloud-dbauth-' + suffix
            if record.get('project') != project:
                raise ValueError('The login method state identifies another journal')
            verify_project(project, owner)
            import db_auth_runtime
            outcome = db_auth_runtime.cleanup(options)
            verify_absent(project)
            return outcome
        attempt('db-auth', db_auth)
    startup_state = checked(ROOT / '.test-results' / ('startup-fixture-' + suffix) / 'state.json')
    if startup_state.is_file():
        def startup():
            record = read_record(startup_state)
            owner = fixture_owner(record, queue_owner, 'local-startup-')
            project = 'nextcloud-startup-' + suffix
            if record.get('project') != project:
                raise ValueError('The start state identifies another journal')
            verify_project(project, owner)
            import startup_runtime
            outcome = startup_runtime.cleanup(options)
            verify_absent(project)
            return outcome
        attempt('startup', startup)
    if harp_state.is_file():
        def harp():
            record = read_record(harp_state)
            owner = fixture_owner(record, queue_owner, 'local-appapi-')
            project = 'nextcloud-appapi-' + suffix
            if record.get('project') != project:
                raise ValueError('The AppAPI state identifies another journal')
            verify_project(project, owner, record.get('attachments', []))
            from appapi_runtime import HarpFixture
            outcome = HarpFixture(options).cleanup()
            verify_absent(project)
            return outcome
        attempt('appapi', harp)
    try:
        images = list(image_records(queue_owner, options.journal, suffix))
    except Exception as error:
        result['failures'].append({'fixture': 'image-rollup', 'error': str(error)})
        images = []
    for path, owner in images:
        if path.is_file():
            attempt(path.name, lambda path=path, owner=owner: clean_image_record(path, owner))
    creator_path = checked(e2e_directory / 'creator.json')
    if creator_path.is_file() or not e2e_state.is_file() and (
            (e2e_directory / 'context.json').exists() or (e2e_directory / 'owner.json').exists()):
        attempt('e2e', lambda: clean_e2e_creator(e2e_directory, options.journal, queue_owner))
    elif e2e_state.is_file():
        def e2e():
            context = read_record(checked(e2e_directory / 'context.json'))
            owner = fixture_owner(context, queue_owner, 'local-e2e-')
            if e2e_state.stat().st_uid != os.getuid() or e2e_state.stat().st_mode & 0o022:
                raise ValueError('The retained E2E state permits writes by another user')
            from media_runtime import scalar
            variables = {}
            for line in e2e_state.read_text().splitlines():
                match = re.fullmatch(r'declare (?:-x|--) (COMPOSE_PROJECT_NAME|NEXTCLOUD_TEST_OWNER)=(.*)', line)
                if match:
                    if match[1] in variables:
                        raise ValueError('The retained E2E state repeats its caller identity')
                    variables[match[1]] = scalar(match[2])
            project = variables.get('COMPOSE_PROJECT_NAME', '')
            if variables.get('NEXTCLOUD_TEST_OWNER') != owner or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', project):
                raise ValueError('The retained E2E state identifies another caller or project')
            verify_project(project, owner)
            from e2e_cases import ShellJourney
            ShellJourney(options).cleanup()
            verify_absent(project)
            return {'project': project, 'removed': True}
        attempt('e2e', e2e)
    report = checked(ROOT / '.test-results' / ('cleanup-' + suffix + '.json'))
    write_atomic(report, result)
    return result


def main(arguments=None):
    parser = argparse.ArgumentParser(description='Clean up one attributed runtime regression fixture')
    parser.add_argument('--journal', type=Path, required=True)
    parser.add_argument('--product-root', type=Path)
    result = cleanup(parser.parse_args(arguments))
    print(json.dumps(result, sort_keys=True))
    return 1 if result['failures'] else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError) as error:
        print('Runtime cleanup refused: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

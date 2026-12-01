"""Render optional HaRP deployment files with isolated, synthetic settings."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = {
    'optional_harp_is_explicitly_selected': ('docker-compose.yml', 'docker-compose.appapi.yml',
        'example/docker-compose.yml', 'example/docker-compose.appapi.yml', 'nginx/docker-compose.yml',
        'php-fpm/docker-compose.yml', 'notify-push/docker-compose.yml', 'janus/docker-compose.yml',
        'coturn/docker-compose.yml', 'signaling/docker-compose.yml', 'appapi-harp/docker-compose.yml'),
    'proxy_routes_exapps_to_internal_harp': ('nginx/conf/server.d/default.conf',),
    'remote_harp_root': ('docker-compose.yml', 'docker-compose.appapi.remote.yml',
        'appapi-harp/docker-compose.yml', 'nginx/docker-compose.yml', 'php-fpm/docker-compose.yml',
        'notify-push/docker-compose.yml', 'janus/docker-compose.yml',
        'coturn/docker-compose.yml', 'signaling/docker-compose.yml'),
    'remote_harp_example': ('example/docker-compose.yml', 'example/docker-compose.appapi.remote.yml'),
}


def rendered(example, optional):
    with tempfile.TemporaryDirectory(prefix='nextcloud-harp-compose-') as directory:
        fixture = Path(directory)
        entries = ['docker-compose.yml', 'docker-compose.talk.yml', 'docker-compose.appapi.yml',
                   'docker-compose.appapi.remote.yml',
                   'nginx/docker-compose.yml', 'php-fpm/docker-compose.yml',
                   'notify-push/docker-compose.yml', 'janus/docker-compose.yml',
                   'coturn/docker-compose.yml', 'signaling/docker-compose.yml',
                   'appapi-harp/docker-compose.yml',
                   'example/docker-compose.yml', 'example/docker-compose.appapi.yml',
                   'example/docker-compose.appapi.remote.yml',
                   'example/traefik/dynamic.yml']
        for entry in entries:
            source = ROOT / entry
            if source.is_file():
                destination = fixture / entry
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
        environment = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(fixture),
                       'HOST': 'cloud.example.test', 'WEBROOT': '', 'PROTOCOL': 'https',
                       'LETSENCRYPT_EMAIL': 'admin@example.test',
                       'NEXTCLOUD_DB_PASSWORD': 'synthetic-database',
                       'NEXTCLOUD_ADMIN_PASSWORD': 'synthetic-admin',
                       'NEXTCLOUD_SIGNALING_SECRET': 's' * 64,
                       'NEXTCLOUD_TURN_SECRET': 't' * 64,
                       'NEXTCLOUD_HARP_SECRET': 'h' * 64,
                       'DOCKER_SOCKET_GID': '65532',
                       'TALK_PUBLIC_IP': '192.0.2.10'}
        if optional == 'remote':
            environment.pop('DOCKER_SOCKET_GID')
            environment.update(APPAPI_FRP_BIND_ADDRESS='192.0.2.20', APPAPI_FRP_PORT='18782')
        env_file = fixture / 'fixture.env'
        env_file.write_text('')
        prefix = 'example/' if example else ''
        command = ['docker', 'compose', '--env-file', str(env_file),
                   '-f', str(fixture / (prefix + 'docker-compose.yml'))]
        if optional:
            overlay = 'docker-compose.appapi.remote.yml' if optional == 'remote' else 'docker-compose.appapi.yml'
            command.extend(['-f', str(fixture / (prefix + overlay))])
            command.extend(['--profile', 'appapi'])
        result = subprocess.run([*command, 'config', '--no-env-resolution', '--format', 'json'],
                                cwd=fixture, env=environment, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(result.stderr)
        if result.stderr.strip():
            raise AssertionError('Compose reported a warning: ' + result.stderr)
        return json.loads(result.stdout)


def optional_harp_is_explicitly_selected():
    for example in (False, True):
        standard = rendered(example, False)['services']
        if 'appapi-harp' in standard:
            assert 'appapi' in standard['appapi-harp'].get('profiles', []), 'HaRP starts only by explicit opt-in'
        services = rendered(example, True)['services']
        assert 'appapi-harp' in services, 'The selected AppAPI overlay supplies HaRP'
        harp = services['appapi-harp']
        assert harp['image'].startswith('mwaeckerlin/nextcloud:appapi-harp')
        assert str(harp['user']).split(':')[0] not in ('0', 'root')
        assert harp.get('read_only') is True
        assert not harp.get('ports'), 'The HaRP management/tunnel ports stay internal'
        assert any(volume.get('target') == '/certs' and volume.get('type') == 'volume'
                   for volume in harp.get('volumes', [])), 'HaRP certificates persist across restarts'
        networks = set(harp.get('networks', {}))
        assert networks.intersection(services['nextcloud-nginx'].get('networks', {}))
        assert networks.intersection(services['nextcloud-php-fpm'].get('networks', {}))
        assert any(secret.get('source') == 'nextcloud_harp_secret' if isinstance(secret, dict)
                   else secret == 'nextcloud_harp_secret' for secret in harp.get('secrets', []))


def proxy_routes_exapps_to_internal_harp():
    path = ROOT / 'nginx/conf/server.d/default.conf'
    configuration = path.read_text()
    assert 'location ^~ /exapps/' in configuration
    assert '${APPAPI_HARP_HOST}' in configuration
    assert '8780' in configuration
    assert 'proxy_http_version 1.1' in configuration


def remote_harp(example):
    services = rendered(example, 'remote')['services']
    harp = services['appapi-harp']
    assert harp['image'].startswith('mwaeckerlin/nextcloud:appapi-harp')
    assert 'appapi' in harp['profiles'], 'Remote HaRP also requires explicit opt-in'
    assert str(harp['user']).split(':')[0] not in ('0', 'root')
    assert harp['read_only'] is True
    assert 'ALL' in harp['cap_drop']
    assert 'no-new-privileges:true' in harp['security_opt']
    assert not harp.get('privileged') and not harp.get('devices')
    assert not harp.get('group_add'), 'A remote engine requires no local socket group'
    for name, service in services.items():
        for volume in service.get('volumes', []):
            assert volume.get('target') != '/var/run/docker.sock', name + ' receives a local Docker socket'
    assert all(volume.get('type') != 'bind' for volume in harp.get('volumes', []))
    assert any(volume.get('target') == '/certs' and volume.get('type') == 'volume'
               for volume in harp.get('volumes', [])), 'Remote FRP certificates persist'
    assert harp['environment']['HP_SHARED_KEY_FILE'] == '/run/secrets/nextcloud_harp_secret'
    assert harp['environment']['HP_FRP_DISABLE_TLS'] == 'false'
    assert harp['environment']['HP_DOCKER_ENGINE_PORTS'] == '24001-24099'
    assert harp['environment']['HP_EXAPP_BIND_MOUNTS_DISABLED'] == 'true'
    networks = set(harp['networks'])
    for name in ('nextcloud-nginx', 'nextcloud-php-fpm'):
        assert networks.intersection(services[name]['networks']), name + ' must reach remote HaRP'
    assert len(harp['ports']) == 1, 'Only authenticated TLS FRP is published'
    port = harp['ports'][0]
    assert (port['host_ip'], str(port['published']), port['target'], port['protocol']) == (
        '192.0.2.20', '18782', 8782, 'tcp')


def remote_harp_root():
    remote_harp(False)


def remote_harp_example():
    remote_harp(True)


CASES = {'appapi.optional-compose': optional_harp_is_explicitly_selected,
         'appapi.proxy-route': proxy_routes_exapps_to_internal_harp,
         'appapi.remote-root': remote_harp_root,
         'appapi.remote-example': remote_harp_example}


if __name__ == '__main__':
    import sys
    from regression import main
    raise SystemExit(main(['--suite', 'appapi-compose', *sys.argv[1:]]))

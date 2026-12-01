"""Effective deployment contracts for the standard and example stacks."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

import regression


ROOT = Path(__file__).resolve().parent.parent
COMPOSE_INPUTS = ('docker-compose.yml', 'docker-compose.talk.yml', 'example/docker-compose.yml',
                     'nginx/docker-compose.yml', 'php-fpm/docker-compose.yml',
                     'notify-push/docker-compose.yml', 'janus/docker-compose.yml',
                     'coturn/docker-compose.yml', 'signaling/docker-compose.yml',
                     'appapi-harp/docker-compose.yml')
DEFINITION_INPUTS = {'*': COMPOSE_INPUTS, 'private_secret_recipe': ('README.md',)}


def compose_config(example=False, webroot=""):
    """Render a private fixture so Compose never reads a live .env file."""
    with tempfile.TemporaryDirectory(prefix="nextcloud-compose-contract-") as directory:
        fixture = Path(directory)
        for name in ("docker-compose.yml", "docker-compose.talk.yml",
                     "nginx/docker-compose.yml", "php-fpm/docker-compose.yml",
                     "notify-push/docker-compose.yml", "janus/docker-compose.yml",
                     "coturn/docker-compose.yml", "signaling/docker-compose.yml",
                     "appapi-harp/docker-compose.yml",
                     "example/docker-compose.yml", "example/traefik/dynamic.yml"):
            source = ROOT / name
            if source.is_file():
                target = fixture / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        env_file = fixture / "fixture.env"
        env_file.write_text("", encoding="utf-8")
        environment = {
            "PATH": os.defpath,
            "HOME": str(fixture),
            "HOST": "cloud.example.test",
            "WEBROOT": "",
            "PROTOCOL": "https",
            "LETSENCRYPT_EMAIL": "admin@example.test",
            "NEXTCLOUD_DB_PASSWORD": "isolated-database-fixture",
            "NEXTCLOUD_ADMIN_PASSWORD": "isolated-admin-fixture",
            "NEXTCLOUD_SIGNALING_SECRET": "s" * 64,
            "NEXTCLOUD_TURN_SECRET": "t" * 64,
            "NEXTCLOUD_HARP_SECRET": "h" * 64,
            "TALK_SIGNALING_CONFIG": "[http]\nlisten = 0.0.0.0:8080\n",
            "TALK_BIND_ADDRESS": "127.0.0.1",
            "TALK_PUBLIC_IP": "192.0.2.10",
            "JANUS_RTP_MIN_PORT": "21000",
            "JANUS_RTP_MAX_PORT": "21008",
            "TURN_MIN_PORT": "51000",
            "TURN_MAX_PORT": "51008",
            "TURN_PORT": "43478",
        }
        if webroot is None:
            environment.pop("WEBROOT")
        else:
            environment["WEBROOT"] = webroot
        entry = "example/docker-compose.yml" if example else "docker-compose.yml"
        result = subprocess.run(
            ["docker", "compose", "--env-file", str(env_file), "-f", str(fixture / entry),
             "config", "--no-env-resolution", "--format", "json"],
            cwd=fixture, env=environment, capture_output=True, text=True, timeout=60,
        )
        if result.returncode:
            raise AssertionError(f"Compose fixture failed with exit {result.returncode}: {result.stderr}")
        if result.stderr.strip():
            raise AssertionError('Compose reported a warning: ' + result.stderr)
        return json.loads(result.stdout)


def secret_names(service):
    return {item["source"] if isinstance(item, dict) else item for item in service.get("secrets", [])}


def shared_network(left, right):
    return set(left.get("networks", {})).intersection(right.get("networks", {}))


def complete_talk(config):
    services = config["services"]
    for name in ("signaling", "nats", "janus", "coturn"):
        assert name in services, f"Missing Talk service {name}"
    php = services["nextcloud-php-fpm"]
    assert php["environment"]["TALK_SIGNALING_HOST"] == "signaling"
    assert php["environment"]["TURN_HOST"] == "cloud.example.test"
    assert int(php["environment"]["TURN_PORT"]) == 43478
    for name in ("nextcloud_signaling_secret", "nextcloud_turn_secret"):
        assert name in secret_names(php), f"PHP-FPM cannot register {name}"
    assert "nextcloud_signaling_secret" in secret_names(services["signaling"])
    assert "nextcloud_turn_secret" in secret_names(services["coturn"])
    assert shared_network(services["signaling"], services["nats"])
    assert shared_network(services["signaling"], services["janus"])
    assert shared_network(services["nextcloud-nginx"], services["signaling"])


def standard_talk():
    complete_talk(compose_config())


def example_talk_and_redis():
    config = compose_config(example=True)
    complete_talk(config)
    services = config["services"]
    assert services["nextcloud-php-fpm"]["environment"]["REDIS_HOST"] == "redis"
    assert "redis" in services
    assert shared_network(services["nextcloud-php-fpm"], services["redis"])
    assert "notify-push" in services
    assert shared_network(services["notify-push"], services["redis"])
    assert shared_network(services["notify-push"], services["nextcloud-nginx"])


def published_media_ports():
    for example in (False, True):
        services = compose_config(example)["services"]
        janus = services["janus"]
        turn = services["coturn"]
        assert janus["environment"]["JANUS_PUBLIC_IP"] == "192.0.2.10"
        assert turn["environment"]["TURN_EXTERNAL_IP"] == "192.0.2.10"
        assert str(janus["environment"]["JANUS_RTP_MIN_PORT"]) == "21000"
        assert str(janus["environment"]["JANUS_RTP_MAX_PORT"]) == "21008"
        assert str(turn["environment"]["TURN_MIN_PORT"]) == "51000"
        assert str(turn["environment"]["TURN_MAX_PORT"]) == "51008"
        for service in (janus, turn):
            ports = service.get("ports", [])
            assert ports, "Media services must publish their media ports"
            assert all(port["host_ip"] == "127.0.0.1" for port in ports)
        assert {port.get("protocol", "tcp") for port in turn["ports"]} == {"tcp", "udp"}
        assert all(port["target"] != 8188 for port in janus["ports"])


def database_latest():
    for example in (False, True):
        image = compose_config(example)["services"]["nextcloud-db"]["image"]
        assert image == "mariadb:latest", f"Database image is {image}"


def empty_webroot_default(example):
    services = compose_config(example=example, webroot=None)["services"]
    for service in ("nextcloud-nginx", "nextcloud-php-fpm"):
        assert services[service]["environment"].get("WEBROOT", "") == "", \
            f"{service} must retain the empty WEBROOT default when the setting is absent"
    assert services["signaling"]["environment"]["NEXTCLOUD_URL"] == "http://nextcloud-nginx:8080"
    assert services["notify-push"]["environment"]["NEXTCLOUD_URL"] == "http://nextcloud-nginx:8080"


def standard_unset_webroot():
    empty_webroot_default(False)


def example_unset_webroot():
    empty_webroot_default(True)


def private_secret_recipe():
    source = regression.inside_root(ROOT / 'README.md', ROOT.resolve())
    section = source.read_text().split('### Creating secrets\n', 1)[1]
    selected = re.search(r'```sh\n(.*?)\n```', section, re.S)
    assert selected, 'The settings creation instructions must provide a runnable shell recipe'
    with tempfile.TemporaryDirectory(prefix='nextcloud-secret-recipe-') as folder:
        fixture = Path(folder)
        binaries = fixture / 'bin'
        binaries.mkdir()
        generator = binaries / 'openssl'
        # Only random output is synthetic; the copied recipe and file permissions are real.
        generator.write_text('#!' + sys.executable + '\n' + '''from pathlib import Path
import sys
if sys.argv[1:] != ['rand', '-hex', '32']:
    raise SystemExit('The recipe changed its random-value generation arguments')
counter = Path('synthetic-rand-calls')
number = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(number))
print(format(number, '064x'))
''')
        generator.chmod(0o755)
        environment = {'PATH': str(binaries) + os.pathsep + os.defpath, 'HOME': str(fixture)}
        completed = subprocess.run(['bash', '-c', selected[1]], cwd=fixture, env=environment,
            preexec_fn=lambda: os.umask(0o022), capture_output=True, text=True, timeout=10)
        assert completed.returncode == 0, 'The copied settings recipe failed: ' + completed.stderr
        settings = fixture / '.env'
        observed = dict(line.split('=', 1) for line in settings.read_text().splitlines())
        names = ('NEXTCLOUD_DB_PASSWORD', 'NEXTCLOUD_ADMIN_PASSWORD',
                 'NEXTCLOUD_SIGNALING_SECRET', 'NEXTCLOUD_TURN_SECRET')
        assert observed == {name: format(index, '064x') for index, name in enumerate(names, 1)}, \
            'The copied recipe must retain all four independently generated synthetic settings'
        assert (fixture / 'synthetic-rand-calls').read_text() == '4'
        mode = stat.S_IMODE(settings.stat().st_mode)
        print('Actual copied secret recipe: ' + str(source) + ' mode=' + oct(mode)
              + ' synthetic_generation_calls=4', flush=True)
        assert mode == 0o600, 'The copied settings recipe exposes its private file with mode ' + oct(mode)


CASES = {
    "compose.standard-talk": standard_talk,
    "compose.example-talk-redis": example_talk_and_redis,
    "compose.media-publishing": published_media_ports,
    "compose.database-latest": database_latest,
    "compose.standard-unset-webroot": standard_unset_webroot,
    "compose.example-unset-webroot": example_unset_webroot,
    "compose.private-secret-recipe": private_secret_recipe,
}


if __name__ == '__main__':
    import sys
    from regression import main
    raise SystemExit(main(['--suite', 'backend-compose', *sys.argv[1:]]))

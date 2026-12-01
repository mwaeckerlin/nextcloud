<?php
declare(strict_types=1);

// Started by office-bootstrap.php: registers the signaling server of the Talk
// high-performance backend, as `occ talk:signaling:add` does, but without the
// shared secret on a command line, where every process of the container sees
// it. The secret comes from the Docker secret nextcloud_signaling_secret; the
// address from TALK_SIGNALING_URL, or <public URL>/standalone-signaling.

require_once '/app/lib/base.php';

use OCP\IAppConfig;
use OCP\Server;

$secretFile = '/run/secrets/nextcloud_signaling_secret';
$secret = is_readable($secretFile) ? trim((string) file_get_contents($secretFile)) : '';
$url = (string) ($argv[1] ?? '');
if ($secret === '' || $url === '') {
    fwrite(STDERR, "nextcloud-talk: no secret nextcloud_signaling_secret or no address, the signaling server stays as it is\n");
    exit(1);
}

$appConfig = Server::get(IAppConfig::class);
$turnHost = trim((string) getenv('TURN_HOST'));
$turnServers = null;
if ($turnHost !== '') {
    $parts = parse_url('tcp://' . $turnHost);
    $hostname = is_array($parts) ? ($parts['host'] ?? '') : '';
    if ($hostname === '' || isset($parts['path']) || isset($parts['user']) || isset($parts['pass'])
        || isset($parts['query']) || isset($parts['fragment'])
        || !preg_match('/^(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])$/', $hostname)) {
        throw new RuntimeException('TURN_HOST must contain a hostname or IP address without a path.');
    }
    $port = (string) (getenv('TURN_PORT') ?: '3478');
    if (!ctype_digit($port) || (int) $port < 1 || (int) $port > 65535) {
        throw new RuntimeException('TURN_PORT must be a port from 1 to 65535.');
    }
    $protocols = (string) (getenv('TURN_PROTOCOLS') ?: 'udp,tcp');
    if (!in_array($protocols, ['udp', 'tcp', 'udp,tcp'], true)) {
        throw new RuntimeException('TURN_PROTOCOLS must be udp, tcp or udp,tcp.');
    }
    $turnSecretFile = '/run/secrets/nextcloud_turn_secret';
    $turnSecret = is_readable($turnSecretFile) ? trim((string) file_get_contents($turnSecretFile)) : '';
    if ($turnSecret === '') {
        throw new RuntimeException('Set the Docker secret nextcloud_turn_secret before configuring TURN_HOST.');
    }
    $turnArrayStorage = false;
    try {
        $turnArrayStorage = ($appConfig->getValueType('spreed', 'turn_servers') & ~IAppConfig::VALUE_SENSITIVE)
            === IAppConfig::VALUE_ARRAY;
    } catch (\OCP\Exceptions\AppConfigUnknownKeyException) {
        // Earlier Talk releases create this JSON string setting on first use.
    }
    $turnServers = $turnArrayStorage
        ? $appConfig->getValueArray('spreed', 'turn_servers', [])
        : json_decode($appConfig->getValueString('spreed', 'turn_servers', '[]'), true, 512, JSON_THROW_ON_ERROR);
    if (!is_array($turnServers) || !array_is_list($turnServers)) {
        throw new RuntimeException('The saved Talk TURN server list must be an array.');
    }
    $turnAddress = $hostname . ':' . (int) $port;
    $turnWanted = ['schemes' => 'turn', 'server' => $turnAddress, 'secret' => $turnSecret, 'protocols' => $protocols];
    $previousAddress = $appConfig->getValueString('spreed', 'docker_managed_turn_server', '');
    $foundTurn = false;
    $updatedServers = [];
    foreach ($turnServers as $server) {
        if (!is_array($server)) {
            throw new RuntimeException('Every saved Talk TURN server must be an object.');
        }
        if (in_array($server['server'] ?? '', array_filter([$turnAddress, $previousAddress]), true)
            && ($server['schemes'] ?? 'turn') === 'turn') {
            if (!$foundTurn) {
                $updatedServers[] = $turnWanted;
            }
            $foundTurn = true;
        } else {
            $updatedServers[] = $server;
        }
    }
    if (!$foundTurn) {
        $updatedServers[] = $turnWanted;
    }
    $turnServers = $updatedServers;
}

$wanted = ['servers' => [['server' => $url, 'verify' => true]], 'secret' => $secret];
$saved = json_decode($appConfig->getValueString('spreed', 'signaling_servers', ''), true);
if ($saved !== $wanted) {
    $appConfig->setValueString('spreed', 'signaling_servers', json_encode($wanted, JSON_THROW_ON_ERROR));
}
fwrite(STDERR, "nextcloud-talk: signaling server {$url} registered\n");
if ($turnServers !== null) {
    if ($turnArrayStorage) {
        if ($appConfig->getValueArray('spreed', 'turn_servers', []) !== $turnServers) {
            $appConfig->setValueArray('spreed', 'turn_servers', $turnServers, false, true);
        }
    } else {
        $encoded = json_encode($turnServers, JSON_THROW_ON_ERROR);
        if ($appConfig->getValueString('spreed', 'turn_servers', '') !== $encoded) {
            $appConfig->setValueString('spreed', 'turn_servers', $encoded);
        }
    }
    if ($appConfig->getValueString('spreed', 'docker_managed_turn_server', '') !== $turnAddress) {
        $appConfig->setValueString('spreed', 'docker_managed_turn_server', $turnAddress);
    }
    fwrite(STDERR, "nextcloud-talk: TURN server {$turnAddress} registered\n");
}

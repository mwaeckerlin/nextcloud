<?php
declare(strict_types=1);

// Runs only inside the caller-verified, synthetic Compose E2E fixture.
if (PHP_SAPI !== 'cli' || getenv('NEXTCLOUD_TURN_CONTRACT') !== 'isolated') {
    throw new RuntimeException('The TURN consumer contract requires the isolated E2E fixture.');
}
fwrite(STDOUT, "The isolated TURN consumer is starting the real Nextcloud bootstrap.\n");
require_once '/app/lib/base.php';
set_exception_handler(static function (Throwable $error): void {
    fwrite(STDERR, get_class($error) . ': ' . $error->getMessage() . "\n");
    exit(1);
});
fwrite(STDOUT, "The real Nextcloud bootstrap completed for the isolated TURN consumer.\n");

use OCP\IAppConfig;
use OCP\Server;

Server::get(\OCP\App\IAppManager::class)->loadApp('spreed');

function turnContractExpected(): array {
    $host = parse_url('tcp://' . (string) getenv('TURN_HOST'), PHP_URL_HOST);
    $secret = trim((string) file_get_contents('/run/secrets/nextcloud_turn_secret'));
    if (!is_string($host) || $host === '' || $secret === '') {
        throw new RuntimeException('The synthetic TURN endpoint and shared secret are required.');
    }
    return ['schemes' => 'turn', 'server' => $host . ':' . (int) (getenv('TURN_PORT') ?: '3478'),
        'secret' => $secret, 'protocols' => (getenv('TURN_PROTOCOLS') ?: 'udp,tcp')];
}

function turnContractRead(bool $manual): array {
    $config = Server::get(\OCA\Talk\Config::class);
    $servers = $config->getTurnServers(false);
    if (!in_array(turnContractExpected(), $servers, true)) {
        throw new RuntimeException('The real Talk consumer did not read the configured TURN endpoint, secret and protocols.');
    }
    if ($manual && !in_array(turnContractManual(), $servers, true)) {
        throw new RuntimeException('The real Talk consumer lost the manual TURN endpoint during registration.');
    }
    $appConfig = Server::get(IAppConfig::class);
    $type = $appConfig->getValueType('spreed', 'signaling_servers') & ~IAppConfig::VALUE_SENSITIVE;
    if ($type !== IAppConfig::VALUE_STRING) {
        throw new RuntimeException('Signaling configuration must retain its STRING type.');
    }
    return $servers;
}

function turnContractManual(): array {
    return ['schemes' => 'turns', 'server' => 'manual-turn-contract.invalid:443',
        'secret' => 'isolated-manual-turn-contract-secret', 'protocols' => 'tcp'];
}

function turnContractWrite(array $servers): void {
    $appConfig = Server::get(IAppConfig::class);
    $type = $appConfig->getValueType('spreed', 'turn_servers') & ~IAppConfig::VALUE_SENSITIVE;
    if ($type === IAppConfig::VALUE_ARRAY) {
        $appConfig->setValueArray('spreed', 'turn_servers', $servers, false, true);
    } else {
        // Talk 24 (Nextcloud 34) reads this string without decryption, so the list stays plain JSON, as
        // talk-signaling.php writes it; an encrypted value reads there as no server at all
        $appConfig->setValueString('spreed', 'turn_servers', json_encode($servers, JSON_THROW_ON_ERROR));
    }
}

function turnContractRun(array $arguments): void {
    $process = proc_open(array_merge(['/usr/bin/php'], $arguments),
        [0 => ['pipe', 'r'], 1 => STDOUT, 2 => STDERR], $pipes, '/app');
    if (!is_resource($process)) {
        throw new RuntimeException('The synthetic TURN child process could not start.');
    }
    fclose($pipes[0]);
    if (proc_close($process) !== 0) {
        throw new RuntimeException('The actual TURN registration or fresh Talk consumer failed.');
    }
}

if (($argv[1] ?? '') === 'verify-manual') {
    turnContractRead(true);
    fwrite(STDOUT, "The real Talk consumer preserved the manual TURN endpoint.\n");
    exit(0);
}

$url = (string) getenv('TALK_SIGNALING_URL');
if ($url === '') {
    throw new RuntimeException('The isolated fixture requires its public signaling URL.');
}
$before = turnContractRead(false);
if (in_array(turnContractManual(), $before, true)) {
    throw new RuntimeException('The synthetic manual TURN fixture already exists.');
}
turnContractWrite([...$before, turnContractManual()]);
try {
    turnContractRun(['/usr/local/bin/talk-signaling.php', $url]);
    turnContractRun([__FILE__, 'verify-manual']);
} finally {
    turnContractWrite($before);
}
fwrite(STDOUT, "The real Talk consumer read the managed TURN endpoint and retained STRING signaling configuration.\n");

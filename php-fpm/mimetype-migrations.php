<?php
declare(strict_types=1);

// Started by office-bootstrap.php before php-fpm serves: runs the setup check
// «Mimetype migrations available» of Administration settings › Overview
// through its class, without a request over HTTP. Exit code 3 means the check
// warns, so the start runs `occ maintenance:repair --include-expensive`, which
// switches on maintenance mode until it ends; 0 means nothing is pending or the
// release has no such check; 1 means the check failed.

require_once '/app/lib/base.php';

use OCA\Settings\SetupChecks\MimeTypeMigrationAvailable;
use OCP\Server;
use OCP\SetupCheck\ISetupCheck;
use OCP\SetupCheck\SetupResult;

const MIGRATIONS_AVAILABLE = 3;

function logMessage(string $message): void
{
    fwrite(STDERR, "nextcloud-mimetype-migrations: {$message}\n");
}

if (!class_exists(MimeTypeMigrationAvailable::class)) {
    exit(0);
}
try {
    $check = Server::get(MimeTypeMigrationAvailable::class);
    if (!$check instanceof ISetupCheck) {
        logMessage(MimeTypeMigrationAvailable::class . ' is no setup check');
        exit(1);
    }
    $result = $check->run();
} catch (\Throwable $e) {
    logMessage('the setup check failed: ' . $e->getMessage());
    exit(1);
}
exit($result->getSeverity() === SetupResult::WARNING ? MIGRATIONS_AVAILABLE : 0);

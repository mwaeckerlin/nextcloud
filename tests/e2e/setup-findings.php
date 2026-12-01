<?php
declare(strict_types=1);

/** Capture the actual database check without changing its result. */
function setupDatabaseContext(string $image): array {
    require '/app/lib/base.php';
    $connection = \OCP\Server::get(\OCP\IDBConnection::class);
    $check = \OCP\Server::get(\OCA\Settings\SetupChecks\SupportedDatabase::class);
    $reflection = new \ReflectionClass($check);
    $source = $reflection->getFileName();
    if (!is_string($source)) {
        throw new \RuntimeException('The actual database check has no source file');
    }
    $query = $connection->prepare("SHOW VARIABLES LIKE 'version';")->execute();
    $resultMethod = method_exists($query, 'fetchAssociative') ? 'fetchAssociative' : 'fetch';
    $row = $query->$resultMethod();
    $strictSupported = (new \ReflectionMethod($connection, 'getDatabaseProvider'))->getNumberOfParameters() > 0;
    $result = $check->run();
    $result->setName($check->getName());
    return [
        'class' => $check::class,
        'source' => $source,
        'source_sha256' => hash_file('sha256', $source),
        'provider' => $connection->getDatabaseProvider(),
        'provider_strict_supported' => $strictSupported,
        'strict_provider' => $strictSupported ? $connection->getDatabaseProvider(true) : null,
        'result_method' => $resultMethod,
        'version' => $row['Value'],
        'minimum' => $reflection->getReflectionConstant('MIN_MARIADB')->getValue(),
        'maximum' => $reflection->getReflectionConstant('MAX_MARIADB')->getValue(),
        'image' => $image,
        'result' => $result->jsonSerialize(),
    ];
}

if (($argv[1] ?? '') !== 'capture') {
    throw new \RuntimeException('The setup check capture requires its explicit capture action');
}
echo json_encode(setupDatabaseContext($argv[2] ?? ''), JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), "\n";

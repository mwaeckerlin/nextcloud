<?php
declare(strict_types=1);

const DATABASE_CHECK = 'OCA\\Settings\\SetupChecks\\SupportedDatabase';
const LATEST_IMAGES = ['mariadb', 'mariadb:latest'];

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

/** The «major.minor» a version string starts with, or null. */
function majorMinor(string $version): ?string {
    return preg_match('/^(\d+\.\d+)/', $version, $match) === 1 ? $match[1] : null;
}

/**
 * The warning of the database check about a MariaDB newer than the newest one
 * this Nextcloud supports counts as known only for the unpinned image
 * `mariadb:latest`, which the compose setup follows on purpose. The measured
 * context must come from the same check class, report MariaDB, a version above
 * the maximum of the check, and the very result the settings route delivered.
 */
function knownDatabaseWarning(string $class, array $result, array $context): bool {
    if ($class !== DATABASE_CHECK || ($context['class'] ?? null) !== DATABASE_CHECK) {
        return false;
    }
    if (($result['severity'] ?? null) !== 'warning' || ($context['provider'] ?? null) !== 'mysql') {
        return false;
    }
    if (!in_array($context['image'] ?? null, LATEST_IMAGES, true)) {
        return false;
    }
    foreach (['severity', 'name', 'description'] as $field) {
        if (!isset($context['result'][$field]) || ($context['result'][$field] !== ($result[$field] ?? null))) {
            return false;
        }
    }
    $version = (string)($context['version'] ?? '');
    $isMariaDb = ($context['provider_strict_supported'] ?? false) === true
        ? ($context['strict_provider'] ?? null) === 'mariadb'
        : str_contains($version, 'MariaDB');
    $maximum = $context['maximum'] ?? null;
    $current = majorMinor($version);
    if (!$isMariaDb || !is_string($maximum) || majorMinor($maximum) === null || $current === null) {
        return false;
    }
    return version_compare($current, majorMinor($maximum), '>');
}

/**
 * Print every error and warning of the settings route that the allowed list
 * does not waive. An allowed entry «class» or «class|text» waives warnings only;
 * an error of the same class is reported.
 */
function filterFindings(string $allowedList, array $context): void {
    $allowed = array_map(fn (string $line) => explode('|', $line, 2) + [1 => ''], explode("\n", $allowedList));
    $all = json_decode(stream_get_contents(STDIN), true);
    if (!is_array($all)) {
        echo "no JSON answer\n";
        return;
    }
    foreach ($all as $checks) {
        foreach ($checks as $class => $result) {
            if (!in_array($result['severity'], ['error', 'warning'], true)) {
                continue;
            }
            foreach ($allowed as [$allowedClass, $text]) {
                // an entry with a text waives what carries that text; an entry without one waives warnings only
                if ($class === $allowedClass && str_contains($result['description'], $text)
                    && ($result['severity'] === 'warning' || $text !== '')) {
                    continue 2;
                }
            }
            if ($result['severity'] === 'warning') {
                if (knownDatabaseWarning($class, $result, $context)) {
                    fwrite(STDERR, 'known database warning accepted: ' . $result['description'] . ' ' . json_encode([
                        'strict_provider' => $context['strict_provider'] ?? null,
                        'version' => $context['version'],
                        'minimum' => $context['minimum'] ?? null,
                        'maximum' => $context['maximum'],
                        'image' => $context['image'],
                    ], JSON_UNESCAPED_SLASHES) . "\n");
                    continue;
                }
            }
            echo "{$result['severity']} {$class} ({$result['name']}): {$result['description']}\n";
        }
    }
}

/** Print the description of every database warning that knownDatabaseWarning accepts. */
function printKnownDatabaseWarnings(array $context): void {
    $all = json_decode(stream_get_contents(STDIN), true);
    foreach (is_array($all) ? $all : [] as $checks) {
        foreach ($checks as $class => $result) {
            if (knownDatabaseWarning($class, $result, $context)) {
                echo $result['description'], "\n";
            }
        }
    }
}

$action = $argv[1] ?? '';
if ($action === 'capture') {
    echo json_encode(setupDatabaseContext($argv[2] ?? ''), JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), "\n";
} elseif ($action === 'database') {
    printKnownDatabaseWarnings(json_decode($argv[2] ?? '{}', true, 512, JSON_THROW_ON_ERROR));
} elseif ($action === 'filter') {
    filterFindings($argv[2] ?? '', json_decode($argv[3] ?? '{}', true, 512, JSON_THROW_ON_ERROR));
} else {
    throw new \RuntimeException('The setup findings helper requires its explicit capture or filter action');
}

<?php
declare(strict_types=1);

// Run by office-bootstrap.php at every start, before the first occ call: the
// login method of the account Nextcloud logs in to MySQL with. MySQL 8.0 marks
// mysql_native_password as deprecated, 8.4 no longer loads it by default and 9.0
// removes it, so an account that still uses it locks Nextcloud out after an
// upgrade of the database. Switching the method needs the privilege CREATE USER,
// measured on MySQL 8.4 (error 1227), which Nextcloud does not have. With
// MYSQL_ROOT_PASSWORD the script logs in as root and switches the account of
// Nextcloud and the root account of that login, each with the password it logs
// in with; without it, it warns with the statement an administrator runs.
// MariaDB keeps mysql_native_password as its default and is left as it is. PHP
// logs in with caching_sha2_password without TLS as well.
//
// Usage: php db-auth.php [<config.php>]   (default /app/config/config.php)
// Exit 0: done, or nothing to do; 75: the database refused the login for another
// reason, e.g. it is not running yet; 78: MySQL refuses the account of Nextcloud
// because of its login method, which no retry changes.

// no password reaches a stack trace through the arguments of a call
ini_set('zend.exception_ignore_args', '1');

const NATIVE = 'mysql_native_password';
const TARGET = 'caching_sha2_password';
const EXIT_RETRY = 75;
const EXIT_REFUSED = 78;

// every value a log line must not carry, replaced in logMessage()
$passwords = [];

function logMessage(string $message): void
{
    global $passwords;
    foreach ($passwords as $password) {
        $message = str_replace($password, '[password]', $message);
    }
    fwrite(STDERR, "nextcloud-db-auth: {$message}\n");
}

function connect(array $server, string $user, string $password, string $database = ''): PDO
{
    $dsn = $server['socket'] !== '' ? "mysql:unix_socket={$server['socket']}" : "mysql:host={$server['host']};port={$server['port']}";
    return new PDO($dsn . ($database !== '' ? ";dbname={$database}" : ''), $user, $password,
        [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::ATTR_TIMEOUT => 10]);
}

// MySQL 8.4 answers the login of an account whose method it does not load with
// error 1524, «Plugin 'mysql_native_password' is not loaded»
function nativeNotLoaded(PDOException $error): bool
{
    return (bool) preg_match("/\\[1524\\] Plugin '" . NATIVE . "' is not loaded/", $error->getMessage());
}

function account(PDO $db, string $user, string $host): string
{
    return $db->quote($user) . '@' . $db->quote($host);
}

// [user, host] as MySQL stores the account it matched for this connection
function currentAccount(PDO $db): array
{
    $account = (string) $db->query('SELECT CURRENT_USER()')->fetchColumn();
    $at = (int) strrpos($account, '@');
    return [substr($account, 0, $at), substr($account, $at + 1)];
}

function method(PDO $db): string
{
    $definition = (string) $db->query('SHOW CREATE USER CURRENT_USER()')->fetchColumn();
    return preg_match("/IDENTIFIED WITH '([a-z0-9_]+)'/", $definition, $match) ? $match[1] : '';
}

function refused(string $user, string $message): void
{
    logMessage("error: MySQL refuses the login of the account {$user} of Nextcloud: {$message}. The account still logs in with "
        . NATIVE . ', which MySQL 8.4 no longer loads by default and MySQL 9 removes, so Nextcloud cannot reach its database,'
        . ' and the start ends instead of waiting WAIT_SECONDS_FOR_MYSQL. To switch the account: start the MySQL service once with'
        . ' --mysql-native-password=ON, set MYSQL_ROOT_PASSWORD on nextcloud-php-fpm and deploy it; the start switches the account to '
        . TARGET . ' with its password from config.php; then remove MYSQL_ROOT_PASSWORD from nextcloud-php-fpm and'
        . ' --mysql-native-password=ON from the MySQL service, and deploy both again.');
}

function warnNative(string $version, string $user, string $host): void
{
    logMessage("warning: MySQL {$version}: the account {$user} logs in with " . NATIVE . ', which MySQL 9 removes; '
        . "an administrator of the database runs: ALTER USER '{$user}'@'{$host}' IDENTIFIED WITH " . TARGET
        . " BY '<password of nextcloud_db_password>'; and removes --mysql-native-password from the command of the server before MySQL 9;"
        . ' or MYSQL_ROOT_PASSWORD, set on nextcloud-php-fpm for one start, lets the start switch it');
}

$CONFIG = [];
$configFile = $argv[1] ?? '/app/config/config.php';
if (!is_file($configFile)) {
    exit(0);
}
include $configFile;
if (($CONFIG['dbtype'] ?? '') !== 'mysql') {
    exit(0);
}
// dbhost is host, host:port or host:socket, as Nextcloud reads it
$server = ['host' => (string) ($CONFIG['dbhost'] ?? 'localhost'), 'port' => (string) ($CONFIG['dbport'] ?? ''), 'socket' => ''];
if (str_contains($server['host'], ':')) {
    [$server['host'], $rest] = explode(':', $server['host'], 2);
    $server[ctype_digit($rest) ? 'port' : 'socket'] = $rest;
}
$server['port'] = $server['port'] !== '' ? $server['port'] : '3306';
$user = (string) ($CONFIG['dbuser'] ?? '');
$password = (string) ($CONFIG['dbpassword'] ?? '');
$rootPassword = (string) getenv('MYSQL_ROOT_PASSWORD');
foreach ([$password, $rootPassword] as $value) {
    if ($value !== '') {
        array_push($passwords, $value, addslashes($value));
    }
}

$db = null;
$refusal = '';
try {
    $db = connect($server, $user, $password, (string) ($CONFIG['dbname'] ?? ''));
} catch (PDOException $error) {
    if (!nativeNotLoaded($error)) {
        // occ status of the start waits for the database and names the reason
        exit(EXIT_RETRY);
    }
    $refusal = $error->getMessage();
}
$method = '';
$accountHost = '';
if ($db !== null) {
    $version = (string) $db->query('SELECT VERSION()')->fetchColumn();
    if (stripos($version, 'mariadb') !== false) {
        if ($rootPassword !== '') {
            logMessage("MariaDB {$version} keeps " . NATIVE . ', nothing to switch; MYSQL_ROOT_PASSWORD can be removed from nextcloud-php-fpm');
        }
        exit(0);
    }
    $method = method($db);
    if ($method === '') {
        logMessage("MySQL {$version}: cannot read the login method of the account {$user}");
        exit(0);
    }
    $accountHost = currentAccount($db)[1];
}

// without root, or where root cannot log in: the warning, or the end of the start
$withoutRoot = static function () use (&$db, &$refusal, &$method, &$version, $user, &$accountHost): int {
    if ($db === null) {
        refused($user, $refusal);
        return EXIT_REFUSED;
    }
    if ($method === NATIVE) {
        warnNative($version, $user, $accountHost);
    } else {
        logMessage("MySQL {$version}: the account {$user} logs in with {$method}");
    }
    return 0;
};
if ($rootPassword === '') {
    exit($withoutRoot());
}

try {
    $root = connect($server, 'root', $rootPassword);
} catch (PDOException $error) {
    logMessage(nativeNotLoaded($error)
        ? 'warning: MySQL refuses the login of root with MYSQL_ROOT_PASSWORD: ' . $error->getMessage() . '. The root account itself still'
            . ' uses ' . NATIVE . ', so the start switches no account; start the MySQL service once with --mysql-native-password=ON'
            . ' and deploy nextcloud-php-fpm again'
        : 'warning: cannot log in to the database as root with MYSQL_ROOT_PASSWORD, so the start switches no account: ' . $error->getMessage());
    exit($withoutRoot());
}
// a message of MySQL may carry a password as PDO::quote() escapes it
foreach ([$password, $rootPassword] as $value) {
    if ($value !== '') {
        $passwords[] = substr($root->quote($value), 1, -1);
    }
}
$version = (string) $root->query('SELECT VERSION()')->fetchColumn();
$switched = [];
$failed = false;
$switch = static function (string $accountUser, string $accountHost, string $accountPassword) use ($root, &$switched, &$failed, $version): void {
    try {
        $root->exec('ALTER USER ' . account($root, $accountUser, $accountHost) . ' IDENTIFIED WITH ' . TARGET . ' BY ' . $root->quote($accountPassword));
        $switched[] = "'{$accountUser}'@'{$accountHost}'";
    } catch (PDOException $error) {
        $failed = true;
        logMessage("warning: MySQL {$version}: switching the account '{$accountUser}'@'{$accountHost}' to " . TARGET . ' failed: ' . $error->getMessage());
    }
};
$native = static function (string $accountUser) use ($root): array {
    $query = $root->prepare('SELECT host FROM mysql.user WHERE user = ? AND plugin = ? ORDER BY host');
    $query->execute([$accountUser, NATIVE]);
    return $query->fetchAll(PDO::FETCH_COLUMN);
};

// the account of Nextcloud: the one MySQL matched for its login, or, where
// MySQL refused that login, its only entry on the old method in mysql.user;
// MySQL refuses that login before it checks the password, so the start
// switches it only where the stored hash proves dbpassword of config.php
if ($db === null) {
    $hosts = $native($user);
    if (count($hosts) === 1) {
        $query = $root->prepare('SELECT authentication_string FROM mysql.user WHERE user = ? AND host = ?');
        $query->execute([$user, $hosts[0]]);
        $expected = $password === '' ? '' : '*' . strtoupper(sha1(sha1($password, true)));
        if (hash_equals($expected, (string) $query->fetchColumn())) {
            $accountHost = $hosts[0];
            $method = NATIVE;
        } else {
            $failed = true;
            logMessage("warning: MySQL {$version}: dbpassword of config.php is not the password of the account '{$user}'@'{$hosts[0]}',"
                . ' so the start switches nothing; an administrator of the database runs: ALTER USER '
                . "'{$user}'@'{$hosts[0]}' IDENTIFIED WITH " . TARGET . " BY '<password of nextcloud_db_password>';");
        }
    } else {
        $failed = true;
        logMessage("warning: MySQL {$version}: the user {$user} has " . count($hosts) . ' accounts on ' . NATIVE
            . (count($hosts) ? " ('" . implode("', '", $hosts) . "')" : '') . ', so the start cannot tell which one Nextcloud logs in with and switches none');
    }
}
if ($method === NATIVE) {
    $switch($user, $accountHost, $password);
}

// the root account of this login, with the password it just logged in with;
// every other root account is named, its password is unknown here
[$rootUser, $rootHost] = currentAccount($root);
$query = $root->prepare('SELECT plugin FROM mysql.user WHERE user = ? AND host = ?');
$query->execute([$rootUser, $rootHost]);
if ($query->fetchColumn() === NATIVE) {
    $switch($rootUser, $rootHost, $rootPassword);
}
foreach ($native($rootUser) as $otherHost) {
    logMessage("warning: MySQL {$version}: the account '{$rootUser}'@'{$otherHost}' logs in with " . NATIVE . ', which MySQL 9 removes;'
        . " the start leaves it as it is; an administrator of the database runs: ALTER USER '{$rootUser}'@'{$otherHost}' IDENTIFIED WITH "
        . TARGET . " BY '<password of '{$rootUser}'@'{$otherHost}'>';");
}

if ($db === null || in_array("'{$user}'@'{$accountHost}'", $switched, true)) {
    try {
        $db = connect($server, $user, $password, (string) ($CONFIG['dbname'] ?? ''));
        logMessage("MySQL {$version}: the account {$user} logs in with " . method($db));
    } catch (PDOException $error) {
        if (!nativeNotLoaded($error)) {
            logMessage("warning: MySQL {$version}: the account {$user} cannot log in after the switch: " . $error->getMessage());
            exit(EXIT_RETRY);
        }
        refused($user, $error->getMessage());
        exit(EXIT_REFUSED);
    }
}
if ($failed) {
    exit(0);
}

// MySQL 8.4 and later load the old method only with --mysql-native-password=ON,
// which MySQL 9 does not know; before 8.4 it is built in
$remaining = array_map(static fn (array $row): string => "'{$row[0]}'@'{$row[1]}'",
    $root->query("SELECT user, host FROM mysql.user WHERE plugin = '" . NATIVE . "' ORDER BY user, host")->fetchAll(PDO::FETCH_NUM));
$option = '';
if (version_compare($version, '8.4', '>=')
    && $root->query("SELECT PLUGIN_STATUS FROM information_schema.PLUGINS WHERE PLUGIN_NAME = '" . NATIVE . "'")->fetchColumn() === 'ACTIVE') {
    $option = $remaining === []
        ? '; --mysql-native-password=ON can now be removed from the MySQL service, MySQL 9 does not start with it'
        : '; --mysql-native-password=ON stays on the MySQL service while ' . implode(', ', $remaining) . ' log in with ' . NATIVE
            . ', and goes once they are switched, MySQL 9 does not start with it';
}
logMessage("MySQL {$version}: " . ($switched !== []
        ? 'switched ' . implode(' and ', $switched) . ' from ' . NATIVE . ' to ' . TARGET . ', each with the password it logs in with'
        : 'no account of the start logs in with ' . NATIVE . ', nothing to switch')
    . '; MYSQL_ROOT_PASSWORD can now be removed from nextcloud-php-fpm' . $option);

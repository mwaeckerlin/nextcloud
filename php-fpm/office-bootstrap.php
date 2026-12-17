<?php
declare(strict_types=1);

// Only these explicitly registered background resources are reaped here.
// An inline caller may register its own child before including this script.
$bootstrapBackgroundProcesses ??= [];
const BOOTSTRAP_CHILD_POLL_SECONDS = 1;

function reapBackgroundProcesses(): void
{
    global $bootstrapBackgroundProcesses;
    foreach ($bootstrapBackgroundProcesses as $key => $process) {
        if (!is_resource($process)) {
            unset($bootstrapBackgroundProcesses[$key]);
            continue;
        }
        $status = proc_get_status($process);
        if (!$status['running']) {
            unset($bootstrapBackgroundProcesses[$key]);
            proc_close($process);
        }
    }
}

function waitForProcess($process): int
{
    do {
        $status = proc_get_status($process);
        reapBackgroundProcesses();
        if ($status['running']) {
            usleep(BOOTSTRAP_CHILD_POLL_SECONDS * 1_000_000);
        }
    } while ($status['running']);
    $code = proc_close($process);
    // PHP before 8.3 does not cache the status read by proc_get_status.
    return $code >= 0 ? $code : ($status['signaled'] ? $status['termsig'] : $status['exitcode']);
}

function logMessage(string $message): void
{
    fwrite(STDERR, "nextcloud-office-bootstrap: {$message}\n");
}

function getSecretOrEnv(string $envName, string $secretFile): string
{
    $value = getenv($envName);
    if (is_string($value) && $value !== '') {
        return $value;
    }

    if (is_file($secretFile)) {
        $secret = trim((string) file_get_contents($secretFile));
        if ($secret !== '') {
            return $secret;
        }
    }

    return '';
}

// An empty variable takes the default, as in the legacy image.
function envOrDefault(string $envName, string $default): string
{
    $value = trim((string) getenv($envName));
    return $value !== '' ? $value : $default;
}

// Runs occ and returns [exit code, stdout, stderr]. With $live, every line
// occ prints goes to the container log the moment it arrives, so a long
// upgrade shows that it runs.
function runOcc(array $args, bool $live = false): array
{
    $cmd = array_merge(['php', '/app/occ'], $args);
    $descriptorSpec = [
        0 => ['pipe', 'r'],
        1 => ['pipe', 'w'],
        2 => ['pipe', 'w'],
    ];
    $proc = proc_open($cmd, $descriptorSpec, $pipes);
    if (!is_resource($proc)) {
        return [1, '', 'failed to start process'];
    }

    fclose($pipes[0]);
    // fread takes what a pipe holds, also a line without its end, so neither
    // pipe fills up while the other one is read
    $output = [1 => '', 2 => ''];
    $partial = [1 => '', 2 => ''];
    $open = [1 => $pipes[1], 2 => $pipes[2]];
    while ($open !== []) {
        reapBackgroundProcesses();
        $read = array_values($open);
        $write = $except = null;
        if (stream_select($read, $write, $except, BOOTSTRAP_CHILD_POLL_SECONDS) === false) {
            break;
        }
        foreach ($open as $channel => $pipe) {
            if (!in_array($pipe, $read, true)) {
                continue;
            }
            $chunk = fread($pipe, 65536);
            if ($chunk === false || ($chunk === '' && feof($pipe))) {
                fclose($pipe);
                unset($open[$channel]);
                $chunk = "\n";
            } else {
                $output[$channel] .= $chunk;
            }
            if ($live) {
                $lines = explode("\n", $partial[$channel] . $chunk);
                $partial[$channel] = array_pop($lines);
                foreach ($lines as $line) {
                    if (trim($line) !== '') {
                        logMessage('  ' . rtrim($line));
                    }
                }
            }
        }
    }
    $code = waitForProcess($proc);

    return [$code, $output[1], $output[2]];
}

function isInstalled(): bool
{
    [, $stdout,] = runOcc(['status', '--no-ansi']);
    return strpos($stdout, 'installed: true') !== false;
}

// the exit codes of db-auth.php: the database refused the login for a reason a
// retry can change, or because of the login method of the account
const DB_AUTH_RETRY = 75;
const DB_AUTH_REFUSED = 78;

// The login method of the database account (db-auth.php), which alone gets
// MYSQL_ROOT_PASSWORD; returns its exit code.
function checkDatabaseLogin(): int
{
    global $databaseRootPassword;
    $environment = getenv();
    if ($databaseRootPassword !== '') {
        $environment['MYSQL_ROOT_PASSWORD'] = $databaseRootPassword;
    }
    $proc = proc_open(['/usr/bin/php', '/usr/local/bin/db-auth.php'], [0 => STDIN, 1 => STDOUT, 2 => STDERR], $pipes, null, $environment);
    if (!is_resource($proc)) {
        logMessage('Failed to check the login method of the database account');
        return 0;
    }
    return waitForProcess($proc);
}

// Asks `occ status` until it answers, for at most WAIT_SECONDS_FOR_MYSQL: an
// installed Nextcloud cannot answer before its database does, and deciding
// between install and upgrade on that failure skipped the upgrade. Before the
// first occ call that reaches the database, db-auth.php checks the login method
// of its account; where MySQL refuses that method, the start ends at once.
// Returns true or false once occ answers, null when the database never did.
function waitForStatus(): ?bool
{
    $waitSeconds = (int) envOrDefault('WAIT_SECONDS_FOR_MYSQL', '300');
    $started = time();
    $loginChecked = false;
    while (true) {
        if (!$loginChecked) {
            $check = checkDatabaseLogin();
            if ($check === DB_AUTH_REFUSED) {
                logMessage('The start ends with exit code 1: MySQL refuses the login method of the database account, see nextcloud-db-auth: error');
                exit(1);
            }
            $loginChecked = $check !== DB_AUTH_RETRY;
        }
        [, $stdout, $stderr] = runOcc(['status', '--no-ansi', '--no-warnings']);
        if (strpos($stdout, 'installed: true') !== false) {
            return true;
        }
        if (strpos($stdout, 'installed: false') !== false) {
            return false;
        }
        $waited = time() - $started;
        $reason = strtok(trim($stdout . "\n" . $stderr), "\n") ?: 'no answer';
        if ($waited + 5 > $waitSeconds) {
            logMessage("Nextcloud did not answer within {$waitSeconds}s: {$reason}");
            return null;
        }
        logMessage("Waiting for the database, {$waited}s of {$waitSeconds}s: {$reason}");
        sleep(5);
    }
}

function ensureAutoconfig(): void
{
    if (is_file('/app/config/config.php') || is_file('/app/config/autoconfig.php')) {
        return;
    }

    if (is_file('/usr/local/share/nextcloud/autoconfig.php')) {
        copy('/usr/local/share/nextcloud/autoconfig.php', '/app/config/autoconfig.php');
        logMessage('Installed autoconfig.php into mounted config volume');
    }
}

function ensureRuntimeConfig(): void
{
    $source = '/usr/local/share/nextcloud/custom.config.php';
    $target = '/app/config/custom.config.php';

    if (!is_file($source)) {
        return;
    }

    if (!is_dir('/app/config')) {
        mkdir('/app/config', 0770, true);
    }

    $sourceHash = @hash_file('sha256', $source);
    $targetHash = is_file($target) ? @hash_file('sha256', $target) : false;

    if ($sourceHash !== false && $sourceHash === $targetHash) {
        return;
    }

    if (!copy($source, $target)) {
        logMessage('Failed to sync custom.config.php into mounted config volume');
        return;
    }

    logMessage(is_string($targetHash) ? 'Updated custom.config.php in mounted config volume' : 'Installed custom.config.php into mounted config volume');
}

function listVisibleEntries(string $path): array
{
    $entries = @scandir($path);
    if ($entries === false) {
        return [];
    }

    return array_values(array_filter(
        $entries,
        static fn(string $entry): bool => $entry !== '.' && $entry !== '..'
    ));
}

function copyTree(string $source, string $target): void
{
    if (is_file($source)) {
        $parent = dirname($target);
        if (!is_dir($parent)) {
            mkdir($parent, 0775, true);
        }
        copy($source, $target);
        return;
    }

    if (!is_dir($target)) {
        mkdir($target, 0775, true);
    }

    foreach (listVisibleEntries($source) as $entry) {
        copyTree($source . '/' . $entry, $target . '/' . $entry);
    }
}

function seedCustomAppsIfEmpty(): void
{
    $seedDir = '/usr/local/share/nextcloud/seed/custom_apps';
    $targetDir = '/app/custom_apps';

    if (!is_dir($seedDir)) {
        return;
    }

    $seedEntries = listVisibleEntries($seedDir);
    if ($seedEntries === []) {
        return;
    }

    if (!is_dir($targetDir)) {
        mkdir($targetDir, 0775, true);
    }

    if (listVisibleEntries($targetDir) !== []) {
        return;
    }

    foreach ($seedEntries as $entry) {
        copyTree($seedDir . '/' . $entry, $targetDir . '/' . $entry);
    }

    logMessage('Seeded custom_apps into mounted apps volume (first run)');
}

function installNextcloudIfNeeded(): void
{
    if (isInstalled()) {
        return;
    }

    $adminUser = getenv('ADMIN_USER') ?: 'admin';
    $adminPass = getSecretOrEnv('ADMIN_PWD', '/run/secrets/nextcloud_admin_password');
    // MYSQL_ENV_MYSQL_* are the variables of a docker link to a container
    // named mysql, read by the legacy image before MYSQL_*
    $dbHost = getenv('MYSQL_HOST') ?: 'mysql';
    $dbName = getenv('MYSQL_ENV_MYSQL_DATABASE') ?: (getenv('MYSQL_DATABASE') ?: 'nextcloud');
    $dbUser = getenv('MYSQL_ENV_MYSQL_USER') ?: (getenv('MYSQL_USER') ?: 'nextcloud');
    $dbPass = getenv('MYSQL_ENV_MYSQL_PASSWORD') ?: getSecretOrEnv('MYSQL_PASSWORD', '/run/secrets/nextcloud_db_password');
    $dataDir = '/app/data';

    if ($adminPass === '' || $dbPass === '') {
        logMessage('Missing admin/db credentials, skipping unattended installation');
        return;
    }

    // the database may still be starting: retry for WAIT_SECONDS_FOR_MYSQL
    $waitSeconds = (int) envOrDefault('WAIT_SECONDS_FOR_MYSQL', '300');
    $deadline = time() + $waitSeconds;
    logMessage("Nextcloud not installed yet, starting unattended installation, waiting up to {$waitSeconds}s for the database");

    while (true) {
        [$code, $stdout, $stderr] = runOcc([
            'maintenance:install',
            '--database=mysql',
            '--database-host=' . $dbHost,
            '--database-name=' . $dbName,
            '--database-user=' . $dbUser,
            '--database-pass=' . $dbPass,
            '--admin-user=' . $adminUser,
            '--admin-pass=' . $adminPass,
            '--data-dir=' . $dataDir,
            '--no-interaction',
            '--no-ansi',
        ]);

        // occ maintenance:install exits 0 also when the database refused the
        // connection, so only `occ status` tells whether it worked
        if (isInstalled()) {
            logMessage('Unattended installation completed');
            // Nextcloud 33 enables its shipped app twofactor_totp when it is
            // installed; 30 to 32 ship it disabled, and their admin overview
            // warns that no second factor provider is available
            if (is_dir('/app/apps/twofactor_totp')) {
                logOcc('app:enable twofactor_totp', ['app:enable', 'twofactor_totp']);
            }
            return;
        }

        $combined = trim($stdout . "\n" . $stderr);
        if ($combined !== '') {
            logMessage('Install retry: ' . preg_replace('/\s+/', ' ', $combined));
        }
        if (time() + 5 > $deadline) {
            break;
        }
        usleep(5_000_000);
    }

    logMessage('Installation did not complete within retry window');
}

// One step of the start: announced, its occ output shown as it comes, and
// its result with the time it took.
function logOcc(string $step, array $args): int
{
    logMessage("{$step} …");
    $started = time();
    [$code] = runOcc(array_merge($args, ['--no-interaction', '--no-ansi', '--no-warnings']), true);
    logMessage("{$step} returned {$code} after " . (time() - $started) . 's');
    return $code;
}

// Sets a string value of an app. From Nextcloud 33 on, occ confirms the edit of
// a value the app marks internal with --internal; Nextcloud 30 to 32 refuse the
// unknown option and set nothing.
function setAppString(string $app, string $key, string $value): array
{
    static $internal = null;
    if ($internal === null) {
        $internal = str_contains(runOcc(['config:app:set', '--help', '--no-ansi'])[1], '--internal');
    }
    return runOcc(array_merge(
        ['config:app:set', $app, $key, '--value=' . $value, '--type=string'],
        $internal ? ['--internal'] : [],
        ['--no-interaction', '--no-warnings', '--no-ansi'],
    ));
}

function removeTree(string $path): void
{
    if (is_dir($path) && !is_link($path)) {
        foreach (listVisibleEntries($path) as $entry) {
            removeTree($path . '/' . $entry);
        }
        rmdir($path);
        return;
    }
    unlink($path);
}

// MIGRATIONS_AVAILABLE of mimetype-migrations.php: the setup check «Mimetype
// migrations available» warns
const MIMETYPE_MIGRATIONS_AVAILABLE = 3;

// The setup check «Mimetype migrations available» asks for
// `occ maintenance:repair --include-expensive`, which switches on maintenance
// mode until it ends; here php-fpm does not serve yet. The repair runs only
// while the check warns, because it takes long on a large installation.
function migrateMimetypes(): void
{
    $proc = proc_open(['/usr/bin/php', '/usr/local/bin/mimetype-migrations.php'], [0 => STDIN, 1 => STDOUT, 2 => STDERR], $pipes);
    if (!is_resource($proc)) {
        logMessage('Failed to run the setup check for mimetype migrations');
        return;
    }
    $code = waitForProcess($proc);
    if ($code === MIMETYPE_MIGRATIONS_AVAILABLE) {
        logMessage('Mimetype migrations are available');
        logOcc('maintenance:repair --include-expensive', ['maintenance:repair', '--include-expensive']);
    } elseif ($code !== 0) {
        logMessage("setup check for mimetype migrations returned {$code}, repair skipped");
    }
}

// On every start of an installed Nextcloud, as the legacy image does: leave
// maintenance mode, upgrade, repair, complete the database, reinstall apps
// that an update left nested in themselves.
function upgradeNextcloud(): void
{
    logMessage('Upgrading and repairing the installation');
    logOcc('maintenance:mode --off', ['maintenance:mode', '--off']);
    logOcc('upgrade', ['upgrade']);
    if (logOcc('maintenance:repair', ['maintenance:repair']) !== 0
        && logOcc('maintenance:repair --include-expensive', ['maintenance:repair', '--include-expensive']) !== 0) {
        logOcc('upgrade', ['upgrade']);
    }
    migrateMimetypes();
    logOcc('db:add-missing-indices', ['db:add-missing-indices']);
    logOcc('db:add-missing-columns', ['db:add-missing-columns']);
    logOcc('db:convert-filecache-bigint', ['db:convert-filecache-bigint']);
    logOcc('db:convert-mysql-charset', ['db:convert-mysql-charset']);
    logOcc('db:add-missing-primary-keys', ['db:add-missing-primary-keys']);
    foreach (listVisibleEntries('/app/custom_apps') as $app) {
        if (is_dir("/app/custom_apps/{$app}/{$app}")) {
            logMessage("Reinstalling broken app {$app}");
            removeTree("/app/custom_apps/{$app}");
            logOcc("app:install {$app}", ['app:install', $app]);
        }
    }
    logOcc('maintenance:mode --off', ['maintenance:mode', '--off']);
}

function appendWebroot(string $url, string $webroot): string
{
    if ($webroot === '' || $url === '') {
        return $url;
    }
    $webroot = '/' . trim($webroot, '/');
    // Don't double-add the webroot if it's already present
    $path = parse_url($url, PHP_URL_PATH) ?? '';
    if ($path === $webroot || str_starts_with($path, $webroot . '/')) {
        return $url;
    }
    return rtrim($url, '/') . $webroot;
}

function resolveWopiUrl(string $configuredWopiUrl): string
{
    // Use the configured URL as-is for discovery (internal container networking)
    // Don't validate at bootstrap time - Collabora may not be ready yet
    // Richdocuments app will validate when actually needed at token generation
    return $configuredWopiUrl;
}

function resolvePublicHost(): string
{
    $host = trim((string) (getenv('HOST') ?: ''));
    if ($host !== '') {
        return $host;
    }

    // URL is the same setting as HOST, as in the legacy image
    $url = trim((string) (getenv('URL') ?: ''));
    if ($url !== '') {
        return $url;
    }

    // Backward-compatible alias for older compose setups.
    $domain = trim((string) (getenv('DOMAIN') ?: ''));
    if ($domain !== '') {
        return $domain;
    }

    $selfCheckUrl = trim((string) (getenv('SELF_CHECK_URL') ?: ''));
    if ($selfCheckUrl !== '') {
        $selfCheckHost = (string) (parse_url($selfCheckUrl, PHP_URL_HOST) ?: '');
        if ($selfCheckHost !== '') {
            $selfCheckPort = parse_url($selfCheckUrl, PHP_URL_PORT);
            return $selfCheckPort ? $selfCheckHost . ':' . $selfCheckPort : $selfCheckHost;
        }
    }

    return 'localhost:8824';
}

function getPublicBaseUrl(string $webroot): string
{
    $protocol = getenv('PROTOCOL') ?: 'https';
    $host = resolvePublicHost();

    return appendWebroot($protocol . '://' . $host, $webroot);
}

function getInternalBaseUrl(string $webroot): string
{
    return appendWebroot('http://nextcloud-nginx:8080', $webroot);
}

function isValidUrl(string $url): bool
{
    // Check if URL has a hostname/host component (not just protocol)
    // Reject incomplete URLs like 'https://' or 'http://'
    $parsed = parse_url($url);
    if ($parsed === false || !isset($parsed['host']) || $parsed['host'] === '') {
        return false;
    }
    return true;
}

function applyOfficeConfig(): void
{
    // All Collabora URLs are auto-derived from HOST and PROTOCOL only
    // No external env vars for OFFICE_PUBLIC_WOPI_URL or OFFICE_CALLBACK_URL

    $webroot = trim(getenv('WEBROOT') ?: '', '/');
    $protocol = getenv('PROTOCOL') ?: 'https';
    $publicHost = resolvePublicHost();

    // OFFICE_WOPI_URL: can be overridden, defaults to local Collabora service
    $wopiUrl = getenv('OFFICE_WOPI_URL') ?: 'http://collabora:9980';

    // Public and callback URLs: always auto-derived from HOST/PROTOCOL
    $publicWopiUrl = appendWebroot($protocol . '://' . $publicHost, $webroot);
    $callbackUrl = appendWebroot('http://nextcloud-nginx:8080', $webroot);

    logMessage("Collabora config auto-derived: WOPI={$wopiUrl}, PUBLIC={$publicWopiUrl}, CALLBACK={$callbackUrl}");

    if (!isInstalled()) {
        logMessage('Nextcloud still not installed, skipping Office configuration');
        return;
    }

    logMessage('Applying Office configuration from environment');

    $wopiDiscoveryUrl = resolveWopiUrl($wopiUrl);
    $wopiUrlForAppConfig = $wopiDiscoveryUrl;

    if ($publicWopiUrl !== '' && $publicWopiUrl !== $wopiDiscoveryUrl) {
        logMessage("Using '{$wopiDiscoveryUrl}' for discovery and '{$publicWopiUrl}' as public WOPI URL");
    }

    // The app store index (apps.json) is ~12 MB; on slow connections the
    // default fetcher timeout of 120 s aborts mid-download and app:install
    // fails with "not found on the appstore". Raise it before installing.
    $appstoreTimeout = getenv('APPSTORE_TIMEOUT') ?: '600';
    [$code, , $stderr] = runOcc(['config:app:set', 'settings', 'appstore-timeout', '--value=' . $appstoreTimeout, '--no-interaction', '--no-ansi']);
    logMessage("appstore-timeout set to {$appstoreTimeout} returned {$code}" . ($stderr ? " error: {$stderr}" : ''));

    // A previously failed fetch blocks all app store requests for 300 s
    // (appstore-fetcher-lastFailure); clear it so the install can retry now.
    runOcc(['config:app:delete', 'settings', 'appstore-fetcher-lastFailure', '--no-ansi']);

    [$code, $stdout, $stderr] = runOcc(['app:install', 'richdocuments', '--no-ansi']);
    logMessage("app:install returned {$code}" . ($code !== 0 ? ' output: ' . preg_replace('/\s+/', ' ', trim($stdout . ' ' . $stderr)) : ''));

    [$code, $stdout, $stderr] = runOcc(['app:enable', 'richdocuments', '--no-ansi']);
    logMessage("app:enable returned {$code}" . ($code !== 0 ? ' output: ' . preg_replace('/\s+/', ' ', trim($stdout . ' ' . $stderr)) : ''));

    // Collabora is the office of the image: a second office app (ONLYOFFICE)
    // claims the same file types, so a document opens in whichever app wins
    if (str_contains(runOcc(['app:list', '--enabled', '--output=json', '--no-warnings'])[1], '"onlyoffice"')) {
        logOcc('app:disable onlyoffice', ['app:disable', 'onlyoffice']);
    }

    [$code, , $stderr] = runOcc(['richdocuments:activate-config', '--wopi-url=' . $wopiUrlForAppConfig, '--callback-url=' . $callbackUrl, '--no-ansi']);
    logMessage("richdocuments:activate-config returned {$code}" . ($stderr ? " error: {$stderr}" : ''));

    [$code, , $stderr] = setAppString('richdocuments', 'wopi_url', $wopiDiscoveryUrl);
    logMessage("wopi_url set returned {$code}" . ($stderr ? " error: {$stderr}" : ''));

    [$code, , $stderr] = setAppString('richdocuments', 'wopi_callback_url', $callbackUrl);
    logMessage("wopi_callback_url set returned {$code}" . ($stderr ? " error: {$stderr}" : ''));

    [$code, , $stderr] = setAppString('richdocuments', 'public_wopi_url', $publicWopiUrl);
    logMessage("public_wopi_url set returned {$code}" . ($stderr ? " error: {$stderr}" : ''));

    // Only Collabora may fetch documents over WOPI. Without an allowlist any
    // host may, and Nextcloud Office warns; Collabora runs in a network of the
    // stack, so the private networks of Docker are the default.
    $wopiAllowlist = getenv('OFFICE_WOPI_ALLOWLIST') ?: '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16';
    [$code, , $stderr] = setAppString('richdocuments', 'wopi_allowlist', $wopiAllowlist);
    logMessage("wopi_allowlist {$wopiAllowlist} set returned {$code}" . ($stderr ? " error: {$stderr}" : ''));

    logMessage('Office configuration applied');
}

// Client Push: where NOTIFY_PUSH_HOST names the push server of the stack
// (image mwaeckerlin/nextcloud:notify-push), the app notify_push is installed
// and sends the clients to <public URL>/push, which nginx forwards to that
// server. NOTIFY_PUSH_ENDPOINT sets another address.
function applyNotifyPushConfig(): void
{
    if (trim((string) getenv('NOTIFY_PUSH_HOST')) === '' || !isInstalled()) {
        return;
    }
    $endpoint = getenv('NOTIFY_PUSH_ENDPOINT') ?: getPublicBaseUrl(trim(getenv('WEBROOT') ?: '', '/')) . '/push';
    if (!is_dir('/app/custom_apps/notify_push')) {
        logOcc('app:install notify_push', ['app:install', 'notify_push']);
    }
    logOcc('app:enable notify_push', ['app:enable', 'notify_push']);
    logOcc("notify_push base_endpoint {$endpoint}", ['config:app:set', 'notify_push', 'base_endpoint', '--value=' . $endpoint]);
}

// Talk high-performance backend: where TALK_SIGNALING_HOST names the signaling
// server of the standard stack, Talk is installed and the server is
// registered at <public URL>/standalone-signaling, which nginx forwards to it.
// TALK_SIGNALING_URL sets another address.
function applyTalkConfig(): void
{
    if (trim((string) getenv('TALK_SIGNALING_HOST')) === '' || !isInstalled()) {
        return;
    }
    $url = getenv('TALK_SIGNALING_URL') ?: getPublicBaseUrl(trim(getenv('WEBROOT') ?: '', '/')) . '/standalone-signaling';
    if (!is_dir('/app/custom_apps/spreed')) {
        logOcc('app:install spreed', ['app:install', 'spreed']);
    }
    logOcc('app:enable spreed', ['app:enable', 'spreed']);
    $proc = proc_open(['/usr/bin/php', '/usr/local/bin/talk-signaling.php', $url], [0 => STDIN, 1 => STDOUT, 2 => STDERR], $pipes);
    if (is_resource($proc)) {
        waitForProcess($proc);
    }
}

// A switch variable: null while unset, otherwise 1 or 0. Anything else is an
// error that stops the whole OpenID Connect configuration.
function readSwitch(string $name, array &$errors): ?string
{
    $value = strtolower(trim((string) getenv($name)));
    if ($value === '') {
        return null;
    }
    if (in_array($value, ['1', 'true', 'yes', 'on'], true)) {
        return '1';
    }
    if (in_array($value, ['0', 'false', 'no', 'off'], true)) {
        return '0';
    }
    $errors[] = "{$name} is '{$value}', expected 1 or 0";
    return null;
}

// OpenID Connect: where OIDC_DISCOVERY_URI names an identity provider, the app
// user_oidc is installed and one provider is registered or updated at every
// start. A variable that is unset leaves the setting as an administrator
// saved it. Without OIDC_DISCOVERY_URI nothing is installed or changed.
function applyOidcConfig(): void
{
    $discovery = trim((string) getenv('OIDC_DISCOVERY_URI'));
    if ($discovery === '') {
        return;
    }
    if (!isInstalled()) {
        logMessage('OpenID Connect is not configured: Nextcloud is not installed');
        return;
    }
    $errors = [];
    $scheme = strtolower((string) parse_url($discovery, PHP_URL_SCHEME));
    if (!isValidUrl($discovery) || !in_array($scheme, ['http', 'https'], true)) {
        $errors[] = "OIDC_DISCOVERY_URI '{$discovery}' is no http or https address";
    } elseif ($scheme === 'http') {
        logMessage('warning: OIDC_DISCOVERY_URI is an http address, so the login data of the provider travel unencrypted');
    }
    $provider = trim((string) getenv('OIDC_PROVIDER_ID')) ?: 'oidc';
    if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9 ._-]{0,127}$/', $provider)) {
        $errors[] = "OIDC_PROVIDER_ID '{$provider}' may hold letters, digits, space, dot, dash and underscore, at most 128 characters";
    }
    $clientId = trim((string) getenv('OIDC_CLIENT_ID'));
    if ($clientId === '') {
        $errors[] = 'OIDC_CLIENT_ID is empty';
    }
    $secretFile = trim((string) getenv('OIDC_CLIENT_SECRET_FILE')) ?: '/run/secrets/nextcloud_oidc_client_secret';
    $secret = '';
    if (!is_file($secretFile)) {
        $errors[] = "the client secret file {$secretFile} is missing";
    } elseif (($content = @file_get_contents($secretFile)) === false) {
        $errors[] = "the client secret file {$secretFile} is unreadable";
    } elseif (($secret = trim($content)) === '') {
        $errors[] = "the client secret file {$secretFile} is empty";
    }
    $uniqueUid = readSwitch('OIDC_UNIQUE_UID', $errors);
    $groups = readSwitch('OIDC_GROUPS', $errors);
    $only = readSwitch('OIDC_ONLY', $errors);
    $insecureHttp = readSwitch('OIDC_ALLOW_INSECURE_HTTP', $errors);
    if ($errors !== []) {
        logMessage('OpenID Connect is not configured: ' . implode('; ', $errors));
        return;
    }

    if (!is_dir('/app/apps/user_oidc') && !is_dir('/app/custom_apps/user_oidc')) {
        logOcc('app:install user_oidc', ['app:install', 'user_oidc']);
    }
    if (logOcc('app:enable user_oidc', ['app:enable', 'user_oidc']) !== 0) {
        logMessage('OpenID Connect is not configured: the app user_oidc could not be enabled');
        return;
    }

    // the options differ between releases of user_oidc, so only the ones its
    // command lists are passed
    $help = runOcc(['user_oidc:provider', '--help', '--no-ansi'])[1];
    // the secret goes to the command as a file, never as an argument that the process list shows
    if (!str_contains($help, '--clientsecret-file')) {
        logMessage('OpenID Connect is not configured: this Nextcloud release has no --clientsecret-file');
        return;
    }
    $arguments = ['user_oidc:provider', $provider, '--clientid=' . $clientId,
        '--clientsecret-file=' . $secretFile, '--discoveryuri=' . $discovery];
    foreach ([['--unique-uid', $uniqueUid, 'OIDC_UNIQUE_UID'], ['--group-provisioning', $groups, 'OIDC_GROUPS']] as [$option, $value, $name]) {
        if ($value === null) {
            continue;
        }
        if (!str_contains($help, $option)) {
            logMessage("the installed user_oidc has no {$option}, {$name} is ignored");
            continue;
        }
        $arguments[] = $option . '=' . $value;
    }
    logMessage("user_oidc:provider {$provider} …");
    [$code, $stdout, $stderr] = runOcc(array_merge($arguments, ['--no-interaction', '--no-ansi', '--no-warnings']));
    $output = preg_replace('/\s+/', ' ', str_replace($secret, '[client secret]', trim($stdout . ' ' . $stderr)));
    logMessage("user_oidc:provider {$provider} returned {$code}" . ($output !== '' ? ': ' . $output : ''));
    if ($code !== 0) {
        return;
    }
    if ($only !== null) {
        // 1 makes OpenID Connect the only login; administrators still reach
        // the login form at <public URL>/index.php/login?direct=1
        [$code, , $stderr] = setAppString('user_oidc', 'allow_multiple_user_backends', $only === '1' ? '0' : '1');
        logMessage('allow_multiple_user_backends ' . ($only === '1' ? '0' : '1') . " set returned {$code}" . ($stderr ? " error: {$stderr}" : ''));
    }
    if ($insecureHttp !== null) {
        applyOidcInsecureHttp($insecureHttp);
    }
}

// user_oidc refuses a login over plain http unless its lazy boolean app config
// allow_insecure_http is on (LoginController::isSecure); releases before that
// key do not read it, so the start sets nothing there and says so
function applyOidcInsecureHttp(string $value): void
{
    $controller = null;
    foreach (['/app/custom_apps', '/app/apps'] as $root) {
        if (is_file($root . '/user_oidc/lib/Controller/LoginController.php')) {
            $controller = $root . '/user_oidc/lib/Controller/LoginController.php';
            break;
        }
    }
    if ($controller === null || !str_contains((string) file_get_contents($controller), "'allow_insecure_http'")) {
        logMessage('the installed user_oidc has no allow_insecure_http, OIDC_ALLOW_INSECURE_HTTP is ignored');
        return;
    }
    if ($value === '1') {
        logMessage('warning: OIDC_ALLOW_INSECURE_HTTP is on, so user_oidc accepts a login over plain http, where the session cookie and the authorization code travel unencrypted');
    }
    [$code, , $stderr] = runOcc(['config:app:set', 'user_oidc', 'allow_insecure_http', '--value=' . $value,
        '--type=boolean', '--lazy', '--no-interaction', '--no-warnings', '--no-ansi']);
    logMessage("allow_insecure_http {$value} set returned {$code}" . ($stderr ? " error: {$stderr}" : ''));
}

// Nextcloud's log file on to the container log, kept below LOG_MAX_SIZE; it
// starts first, so the log of the installation and the upgrade arrives too.
// The root password of the database serves only db-auth.php, so no other child
// process of the start, this one, php-fpm and the background jobs included,
// inherits it.
$databaseRootPassword = (string) getenv('MYSQL_ROOT_PASSWORD');
putenv('MYSQL_ROOT_PASSWORD');
$logFollow = proc_open(['/usr/bin/php', '/usr/local/bin/log-follow.php'], [0 => STDIN, 1 => STDOUT, 2 => STDERR], $logFollowPipes);
if (!is_resource($logFollow)) {
    logMessage('Failed to pass nextcloud.log on to the container log');
} else {
    $bootstrapBackgroundProcesses[] = $logFollow;
}

ensureAutoconfig();
seedCustomAppsIfEmpty();
ensureRuntimeConfig();
// The decision waits for the database; after an install the upgrade path
// runs as well and runs the mimetype migrations while their setup check warns.
if (waitForStatus() !== true) {
    installNextcloudIfNeeded();
}
if (isInstalled()) {
    upgradeNextcloud();
} else {
    logMessage('Nextcloud is not installed, nothing to upgrade');
}
applyOfficeConfig();
applyNotifyPushConfig();
applyTalkConfig();
applyOidcConfig();
if (isInstalled()) {
    // before the first background job, see theming-appdata.php
    $theming = proc_open(['/usr/bin/php', '/usr/local/bin/theming-appdata.php'], [0 => STDIN, 1 => STDOUT, 2 => STDERR], $themingPipes);
    if (is_resource($theming)) {
        waitForProcess($theming);
    }
}

// The background jobs of the legacy image: cron.php every 15 minutes and a
// daily file scan, in a process of its own beside php-fpm.
$cron = proc_open(['/usr/bin/php', '/usr/local/bin/cron.php'], [0 => STDIN, 1 => STDOUT, 2 => STDERR], $cronPipes);
if (!is_resource($cron)) {
    logMessage('Failed to start the background jobs');
} else {
    $bootstrapBackgroundProcesses[] = $cron;
}

// The PHP limits of the legacy image: UPLOAD_MAX_FILESIZE bounds uploads and
// POST bodies, MAX_INPUT_TIME the time to read and run a request, and
// MEMORY_LIMIT falls back to UPLOAD_MAX_FILESIZE when empty.
$uploadMaxFilesize = envOrDefault('UPLOAD_MAX_FILESIZE', '8G');
$maxInputTime = envOrDefault('MAX_INPUT_TIME', '3600');
$memoryLimit = envOrDefault('MEMORY_LIMIT', $uploadMaxFilesize);
// zz-nextcloud.conf reads it; php-fpm refuses to start on an empty value
putenv('MAX_REQUEST_WORKERS=' . envOrDefault('MAX_REQUEST_WORKERS', '100'));

// No shell fallback: run php-fpm directly as a process.
$proc = proc_open([
    '/usr/sbin/php-fpm',
    '-F',
    '-R',
    '-O',
    '-d', 'upload_max_filesize=' . $uploadMaxFilesize,
    '-d', 'post_max_size=' . $uploadMaxFilesize,
    '-d', 'memory_limit=' . $memoryLimit,
    '-d', 'max_input_time=' . $maxInputTime,
    '-d', 'max_execution_time=' . $maxInputTime,
], [
    0 => STDIN,
    1 => STDOUT,
    2 => STDERR,
], $pipes);

if (!is_resource($proc)) {
    fwrite(STDERR, "nextcloud-office-bootstrap: failed to start php-fpm\n");
    exit(1);
}

$exitCode = waitForProcess($proc);
exit(is_int($exitCode) ? $exitCode : 1);

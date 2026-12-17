# Minimalistic Secure Nextcloud Docker Images

Nextcloud stack with separate HTTP, PHP-FPM, push and Talk services:

- [mwaeckerlin/nextcloud:nginx]: NGINX Nextcloud frontend with browser assets
- [mwaeckerlin/nextcloud:php-fpm]: PHP-FPM Nextcloud backend with PHP code

This splitting is in accordance to Docker philosophy of having only one server process per image and to NGINX which splits PHP processing into a separate service. It therefore also follows strong microservice architecture.

The HTTP and PHP-FPM images provide:
 - extremely small size, minimalistic dependencies
 - no shell, only the server command
 - small attack surface
 - starts as non-root user
 - configuration and secrets hidden in the backend service only
 - shipped Nextcloud PHP files are empty stubs in the NGINX frontend
 - the standard stack injects password files through Docker secrets

Each image keeps the part its server reads: `nginx` the files a browser requests, `php-fpm` the PHP code with empty JavaScript and CSS files. Both retain `apps/settings/js/map-test.js.map` for the administration setup check and omit the other source maps. Image sizes depend on the selected Nextcloud release and base images.

All features are listed in [FEATURES.md](FEATURES.md), all tests in [TESTS.md](TESTS.md), open and fixed defects in [BUGS.md](BUGS.md), the architecture is described in [ARCHITECTURE.md](ARCHITECTURE.md); `npm run build:doc` renders its diagrams with PlantUML.

Compared to the official [nextcloud] image, this package has:
 - Less attack surface.
 - Better encapsulation.
 - Running as non-privileged user.
 - Each runtime omits the parts of the shipped distribution served by the other image.
 - Separate networks limit access to PHP and the database; PHP-FPM and Client Push share the database network.
 - Headless: no shell, no package manager at runtime.
 - Configurable via environment (NGINX through envwrap templates, Nextcloud via `custom.config.php` reading `getenv()`).
 - Shipped Nextcloud PHP files are emptied in the NGINX frontend; the shared custom-apps volume still contains installed app files.
 - The standard Compose files grant each service only its required secret files.


## Volumes / Persistence

All mutable data of the stack lives in the volumes of `docker-compose.yml`:

| Service | Mount in container | Docker volume | Content |
| --- | --- | --- | --- |
| `nextcloud-php-fpm` | `/app/data` | `data` | User files and uploads |
| `nextcloud-php-fpm` | `/app/config` | `config` | `config.php` and fragments |
| `nextcloud-php-fpm` | `/app/custom_apps` | `apps` | User-installed apps |
| `nextcloud-db` | `/var/lib/mysql` | `db` | The database |
| `redis` | `/data` | `redis` | Data of `mwaeckerlin/redis` |

`nextcloud-nginx` mounts `apps` read-only, `notify-push` mounts `config` read-only.

### Permissions

The runtime user comes from the base images and is not root. The helper service `access-fix` (based on `mwaeckerlin/allow-write-access`) runs once at startup to set the correct ownership of the volumes; after that the volumes keep their owner.

### First-run initialization

On first start, Docker initializes the `config` volume from the image content of `/app/config`. This seeds these PHP config files:

- `autoconfig.php`: first-request installer when the bootstrap CLI installation has not completed; reads database and administrator credentials from secret files before environment fallbacks and generates an administrator password when empty.
- `custom.config.php`: a persistent config fragment always loaded alongside `config.php`; reads `HOST`, `PROTOCOL`, `WEBROOT`, `DEBUG` from environment variables at every request.


## Secrets

The standard Compose files inject passwords as files under `/run/secrets/` and keep their values out of the container's configured environment. [Docker Compose delivers each secret through a file bind mount](https://docs.docker.com/compose/how-tos/use-secrets/). [Docker Swarm secrets](https://docs.docker.com/engine/swarm/secrets/) use encrypted storage and transport and an in-memory mount for Linux service tasks.

During unattended installation, the bootstrap passes the database and administrator passwords to `occ maintenance:install` as process arguments. An operator with access to those processes can inspect their arguments. The generated administrator-password fallback also writes its value to the container log, as described below.

The stack needs these secrets:

| Secret name              | Used by                               | Purpose                        |
|--------------------------|---------------------------------------|--------------------------------|
| `nextcloud_db_password`  | `nextcloud-php-fpm`, `nextcloud-db`   | MariaDB password               |
| `nextcloud_admin_password` | `nextcloud-php-fpm`                 | Initial Nextcloud admin password |
| `nextcloud_smtp_password` | `nextcloud-php-fpm`, optional        | Password of an external mail server; see [Mail server](#mail-server) |
| `nextcloud_redis_password` | `nextcloud-php-fpm`, optional       | Password of Redis, where `REDIS_PASSWORD` of `mwaeckerlin/redis` sets one |
| `nextcloud_oidc_client_secret` | `nextcloud-php-fpm`, optional | Client secret of the identity provider; see [OpenID Connect](#openid-connect) |
| `nextcloud_signaling_secret` | `nextcloud-php-fpm`, with Talk    | Secret Nextcloud shares with the signaling server; see [Talk high-performance backend](#talk-backend) |
| `nextcloud_turn_secret` | `nextcloud-php-fpm`, `coturn` | Shared TURN authentication secret |
| `talk_signaling_config` | `signaling`, optional legacy overlay | Operator-supplied signaling configuration |
| `nextcloud_harp_secret` | `appapi-harp`, optional | Shared key entered when registering the AppAPI daemon |

### Creating secrets

In production on a Docker Swarm, use external secrets. For `docker compose`, Compose reads secret values from the host environment or `.env` and injects the files described above. For a new installation, copy `.env.sample` to `.env`, run `chmod 600 .env` before entering credentials, and set the four required values. Alternatively, this command creates a fresh private settings file. Retain an existing `.env` and its credentials:

```sh
(umask 077; printf "NEXTCLOUD_DB_PASSWORD=%s\nNEXTCLOUD_ADMIN_PASSWORD=%s\nNEXTCLOUD_SIGNALING_SECRET=%s\nNEXTCLOUD_TURN_SECRET=%s\n" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env)
```

Keep `.env` out of version control (added to `.gitignore`). Docker Compose picks it up automatically on `docker compose up`.

Generate additional shared keys with `openssl rand -hex 32`.

If `nextcloud_admin_password` is absent or empty, a random password is generated and written to the container log:

```sh
docker compose logs nextcloud-php-fpm | grep 'generated admin password'
```

#### Docker Swarm secrets

For multi-node or high-security deployments, use Docker Swarm secrets instead. Change the `secrets:` block in `docker-compose.yml` to:

```yaml
secrets:
  nextcloud_db_password:
    external: true
  nextcloud_admin_password:
    external: true
```

Then initialize Swarm and create the secrets (once per swarm):

```sh
docker swarm init
docker secret create nextcloud_db_password    - <<<$(openssl rand -hex 32)
docker secret create nextcloud_admin_password - <<<$(openssl rand -hex 32)
```

The Bash `<<<` here-string adds a trailing newline; Nextcloud's PHP secret readers trim surrounding whitespace. Create `nextcloud_signaling_secret` and `nextcloud_turn_secret` in the same way, mark all four as `external: true`, and retain their values across upgrades. `docker secret inspect` returns the Swarm secret's metadata rather than its value.


## Environment Variables

- **nextcloud-nginx**
  - `PHP_FPM_HOST` (default `nextcloud-php-fpm`): upstream FastCGI host.
  - `PHP_FPM_PORT` (default `9000`): upstream FastCGI port.
  - `ROOT` (default `/app`): document root served by NGINX.
  - `WEBROOT`: optional URL prefix such as `/nextcloud`; must match the PHP-FPM `WEBROOT` value.
  - `MAX_INPUT_TIME` (default `3600`): seconds NGINX waits for php-fpm (`fastcgi_read_timeout`, `fastcgi_send_timeout`); set it to the same value as on `nextcloud-php-fpm`.
  - `NOTIFY_PUSH_HOST` (default `notify-push`): push server of [Client Push](#client-push) behind `/push/`; NGINX answers 502 there while none runs.
  - `TALK_SIGNALING_HOST` (default `signaling`): signaling server of the [Talk backend](#talk-backend) behind `/standalone-signaling/`; 502 while none runs.
  - `APPAPI_HARP_HOST` (default `appapi-harp`): optional HaRP service behind `/exapps/`.

- **nextcloud-php-fpm**
  - `ADMIN_USER`: Nextcloud admin login name; default `admin`.
  - `ADMIN_PWD`: admin password for the first installation. The bootstrap CLI installer uses a nonempty variable before `nextcloud_admin_password`; the first-request installer in `autoconfig.php` reads an available secret file before the variable. If the first-request installer receives an empty password, it generates one and writes it to the container log.
  - `HOST`: public hostname (e.g. `cloud.example.com`); always extends `trusted_domains` and is the base for generated public URLs. Empty together with `URL`, it is `localhost:8824`.
  - `URL`: the same setting as `HOST`, the name of the legacy image; `HOST` takes precedence when both are set.
  - `DOMAIN`: legacy alias for `HOST` (kept for backwards compatibility in startup/runtime fallback logic).
  - `UPLOAD_MAX_FILESIZE` (default `8G`): largest upload; sets `upload_max_filesize` and `post_max_size` of PHP.
  - `MEMORY_LIMIT` (default `1000M`): `memory_limit` of PHP; empty, it takes the value of `UPLOAD_MAX_FILESIZE`.
  - `MAX_INPUT_TIME` (default `3600`): seconds a request may take to arrive and to run; sets `max_input_time` and `max_execution_time` of PHP.
  - `MAX_REQUEST_WORKERS` (default `100`): most PHP processes at the same time, `pm.max_children` of php-fpm; see [Database connections](#database-connections).
  - `WAIT_SECONDS_FOR_MYSQL` (default `300`): seconds the first installation retries while the database does not answer; then php-fpm starts without it. A MySQL that refuses the login method of the account of Nextcloud ends the start at once; see [Login method of the database account](#login-method-of-the-database-account).
  - `OPCACHE_INTERNED_STRINGS_BUFFER` (default `32`) and `OPCACHE_MEMORY_CONSUMPTION` (default `128`): megabytes of OPcache for interned strings and for compiled code, variables of the base image `mwaeckerlin/php-fpm`; the admin overview warns at the PHP default of `8` for interned strings.
  - `SERVER_ID`: number from `0` to `511` that Nextcloud writes into the IDs it generates; every php-fpm on the same database needs its own. Unset, each container derives one from its host name.
  - `PROTOCOL`: public protocol; default `https`.
  - `SELF_CHECK_URL`: optional override for the generated CLI/self-check URL; by default it is derived from `PROTOCOL://HOST[/WEBROOT]`.
  - `WEBROOT`: URL sub-path if Nextcloud is not at `/` (e.g. `/nextcloud`); sets `overwritewebroot` and must match the NGINX `WEBROOT` value.
  - `DEBUG`: set to `1` to enable Nextcloud debug mode; default `0`.
  - `MYSQL_HOST`: database hostname; default `mysql`, set to `nextcloud-db` in the compose setup.
  - `MYSQL_USER`: database user; default `nextcloud`.
  - `MYSQL_DATABASE`: database name; default `nextcloud`.
  - `MYSQL_PASSWORD`: database password. After the legacy link variable below, the bootstrap CLI installer uses a nonempty variable before `nextcloud_db_password`; `autoconfig.php` reads an available secret file before the variable. An empty password in the first-request installer selects SQLite.
  - `MYSQL_ROOT_PASSWORD`: root password of MySQL, the name the MySQL image uses, set for one deployment only; with it the start switches the account of Nextcloud and the root account of its login from `mysql_native_password` to `caching_sha2_password`; see [Login method of the database account](#login-method-of-the-database-account).
  - `MYSQL_ENV_MYSQL_USER`, `MYSQL_ENV_MYSQL_PASSWORD`, `MYSQL_ENV_MYSQL_DATABASE`: set by a docker link to a container named `mysql`; they take precedence over `MYSQL_USER`, `MYSQL_PASSWORD` and `MYSQL_DATABASE`, as in the legacy image.
  - `OFFICE_WOPI_URL`: internal Collabora endpoint; default `http://collabora:9980`.
  - `OFFICE_PUBLIC_WOPI_URL`: optional override for the public WOPI URL; by default it is derived from `PROTOCOL://HOST[/WEBROOT]`.
  - `OFFICE_CALLBACK_URL`: optional override for the internal callback URL; by default it is derived from `http://nextcloud-nginx:8080[/WEBROOT]`.
  - `OFFICE_WOPI_ALLOWLIST`: addresses or networks, separated by commas, that may fetch documents over WOPI, the allowlist of Nextcloud Office; empty, the private networks `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`, in which Collabora of the stack runs. Without an allowlist any host may fetch documents, and Nextcloud Office warns about it.
  - `APPSTORE_TIMEOUT`: app-store fetch timeout in seconds for installing `richdocuments`; default `600` (the ~12 MB store index aborts at Nextcloud's 120 s default on slow connections).
  - `MAIL_FROM_ADDRESS` (default `nextcloud`) and `MAIL_DOMAIN` (default: `HOST` without port): the sender of mails, `mail_from_address@mail_domain`.
  - `LOGLEVEL`: Nextcloud log level, `0` debug to `4` fatal; set, it overrides a level saved in `config.php`, e.g. a debug level `0` an earlier installation left there; unset, the saved level applies, otherwise `2`.
  - `LOG_MAX_SIZE` (default `100M`): largest size of `/app/data/nextcloud.log`. Nextcloud writes its log there, whatever `log_type` and `logfile` an earlier installation saved, so the log stays readable under Administration settings › Logging. `/usr/local/bin/log-follow.php` passes every line on to the container log and empties the file once it reaches this size; no rotated copy stays behind. Units `K`, `M`, `G`.
  - `TRUSTED_PROXIES`: addresses or networks, separated by spaces or commas, whose `X-Forwarded-For` Nextcloud reads as the client address. Unset, a list saved in `config.php` applies, otherwise the private networks `10.0.0.0/8 172.16.0.0/12 192.168.0.0/16`, in which Docker creates its networks. Trade-off: every container in these networks could claim another client address. A reverse proxy in front of `nginx` adds the real address on the right of `X-Forwarded-For`, and Nextcloud takes that one. Where clients reach the port of `nginx` directly and arrive with a private address, they can claim any address and so bypass the brute-force protection of the login. This happens through the routing mesh of a swarm (`ports` in mode `ingress`) and through `docker-proxy`. In that case `TRUSTED_PROXIES` names the address of the proxy, or the port is published in mode `host`.
  - `REDIS_HOST`, `REDIS_PORT` (default `6379`), secret `nextcloud_redis_password` or `REDIS_PASSWORD`: Redis for file locking and the cache all php-fpm containers share; the compose setup sets `REDIS_HOST: redis`. Unset, Nextcloud locks files in the database.
  - `NOTIFY_PUSH_HOST`: the push server of [Client Push](#client-push); set, the start installs the app `notify_push` and sends the clients to `<public URL>/push`. `NOTIFY_PUSH_ENDPOINT` sets another address.
  - `TALK_SIGNALING_HOST`: the signaling server of the [Talk backend](#talk-backend); set, the start installs Talk and registers it at `<public URL>/standalone-signaling`. `TALK_SIGNALING_URL` sets another address.
  - `TURN_HOST`, `TURN_PORT` (default `3478`), `TURN_PROTOCOLS` (default `udp,tcp`): public TURN endpoint registered with the Docker secret `nextcloud_turn_secret`. An unset `TURN_HOST` leaves saved TURN settings in effect.
  - `MAIL_SMTPHOST`, `MAIL_SMTPPORT`, `MAIL_SMTPSECURE`, `MAIL_SMTPNAME`, `MAIL_SMTPPASSWORD`: an external mail server; see [Mail server](#mail-server).
  - `OIDC_DISCOVERY_URI`, `OIDC_PROVIDER_ID` (default `oidc`), `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET_FILE` (default `/run/secrets/nextcloud_oidc_client_secret`), `OIDC_UNIQUE_UID`, `OIDC_GROUPS`, `OIDC_ONLY`, `OIDC_ALLOW_INSECURE_HTTP`: login with an identity provider; see [OpenID Connect](#openid-connect).
  - `NC_<key>`: Nextcloud itself reads every setting of `config.php` from a variable of that name, e.g. `NC_mail_smtpauthtype`; such a variable takes precedence over every config file.

- **collabora**
  - `COLLABORA_SERVER_NAME`: browser-visible host name for the office frontend; defaults to `HOST`.
  - `aliasgroup1`: allowlist of accepted WOPI origins. In this setup it must include both the internal Nextcloud URL and, if needed, the browser-facing local URL.

### Mail server

Nextcloud sends mails over SMTP to `smtp-relay:25`, the relay of the compose setup. Another server, an own Postfix, SendGrid or Gmail, is set in one of two ways:

- **Administration settings › Basic settings › Email server**, with «Send email» to test it. The server saved there stays in effect across restarts and new images; so does the mail server a legacy image left in `config.php`.
- **Variables of `nextcloud-php-fpm`**, which take precedence over what is saved:

| Variable | Meaning |
| --- | --- |
| `MAIL_SMTPHOST` | SMTP server, e.g. `smtp.gmail.com` |
| `MAIL_SMTPPORT` | its port, e.g. `587` for STARTTLS, `465` for TLS |
| `MAIL_SMTPSECURE` | `ssl` for TLS from the first byte (port 465); empty, Nextcloud uses STARTTLS where the server offers it |
| `MAIL_SMTPNAME` | user name; set, it switches the login on |
| secret `nextcloud_smtp_password` | password of that user; `MAIL_SMTPPASSWORD` where no secret is used |

```yaml
  nextcloud-php-fpm:
    environment:
      MAIL_SMTPHOST: smtp.sendgrid.net
      MAIL_SMTPPORT: 587
      MAIL_SMTPNAME: apikey
    secrets:
      - nextcloud_smtp_password
```

For Gmail it is `smtp.gmail.com`, port `465` with `MAIL_SMTPSECURE: ssl`, the Gmail address as `MAIL_SMTPNAME` and an app password of that Google account. For an own Postfix it is its host name and the port and login it offers.

Any other mail setting, and any setting of `config.php`, is set by the variable `NC_<key>` that Nextcloud reads itself, e.g. `NC_mail_smtpauthtype`; it takes precedence over everything above. The same order — variable, then saved value, then image default — holds for `default_phone_region` (default `CH`) and `maintenance_window_start` (default `1`).

### OpenID Connect

Setting `OIDC_DISCOVERY_URI` adds a login with an identity provider such as Authentik, Keycloak or Entra ID beside the normal login. At every start the image installs the official app `user_oidc` from the App Store and registers or updates one provider with `occ user_oidc:provider`. Register the redirect URI `<public URL>/apps/user_oidc/code` at the provider; the login uses the authorization code flow.

| Variable | Meaning |
| --- | --- |
| `OIDC_DISCOVERY_URI` | discovery address of the provider, ending in `/.well-known/openid-configuration`; without it the image installs and changes nothing |
| `OIDC_PROVIDER_ID` | identifier of the provider, default `oidc`; the login page shows it on its button (`Log in with <identifier>`). Another value registers a second provider and leaves the first in place; `occ user_oidc:provider <identifier> --delete` removes it |
| `OIDC_CLIENT_ID` | client ID registered at the provider; required |
| `OIDC_CLIENT_SECRET_FILE` | file with the client secret, default `/run/secrets/nextcloud_oidc_client_secret`; required |
| `OIDC_UNIQUE_UID` | `1` builds the user ID of Nextcloud from provider and subject, `0` uses the subject alone; unset keeps the setting of the provider (`1` for a new provider) |
| `OIDC_GROUPS` | `1` creates the groups of the `groups` claim and puts the user into them at every login, `0` stops it; unset keeps the setting of the provider (`0` for a new provider) |
| `OIDC_ONLY` | `1` makes the provider the only login (`allow_multiple_user_backends` `0`): the login page forwards to the provider, and administrators sign in with the password at `<public URL>/index.php/login?direct=1`; `0` restores the login form beside the provider; unset keeps the saved setting |
| `OIDC_ALLOW_INSECURE_HTTP` | `1` lets `user_oidc` accept a login over plain http, for a Nextcloud behind an ingress without TLS that runs with `PROTOCOL: http` (app setting `allow_insecure_http`); `0` refuses it again; unset keeps the saved setting; a release of `user_oidc` that does not know the setting leaves it unset and logs `the installed user_oidc has no allow_insecure_http` |

```yaml
  nextcloud-php-fpm:
    environment:
      OIDC_DISCOVERY_URI: https://auth.example.com/application/o/nextcloud/.well-known/openid-configuration
      OIDC_CLIENT_ID: nextcloud
      OIDC_GROUPS: 1
    secrets:
      - nextcloud_oidc_client_secret

secrets:
  nextcloud_oidc_client_secret:
    environment: NEXTCLOUD_OIDC_CLIENT_SECRET
```

A variable that is set takes effect at the next start; one that is unset leaves the setting as an administrator saved it under Administration settings › OpenID Connect. A switch takes `1`, `true`, `yes` or `on` for on and `0`, `false`, `no` or `off` for off, in any case. A missing client ID, a missing, unreadable or empty secret file, an address that is no http or https URL, an identifier with other characters than letters, digits, space, dot, dash and underscore, and any other switch value stop the configuration as a whole, and so does an installation that is not finished: the start log names the cause in a line `OpenID Connect is not configured: …` and no setting changes. An `http` discovery address works and logs a line `warning:` that the login data of the provider travel unencrypted. A newline at the end of the secret file is harmless, because `user_oidc` trims the secret. The log line `user_oidc:provider <identifier> returned 0` confirms the registration. The start hands the secret to `user_oidc` as `--clientsecret-file`, so no command line carries it. A release of `user_oidc` without that option, which a Nextcloud major version without the newer app would install, logs `OpenID Connect is not configured: this Nextcloud release has no --clientsecret-file`; the app stays installed and enabled, and the provider and the login setting stay as they were. A provider with a certificate of a private CA needs that CA imported into Nextcloud with `occ security:certificates:import`; the suite does this for its test CA.

Trade-offs: the app `user_oidc` answers a login over plain http with «You must access Nextcloud with HTTPS to use OpenID Connect», so Nextcloud sits behind a TLS front such as [mwaeckerlin/reverse-proxy] with `PROTOCOL: https`; the suite runs it that way, with a test CA. `OIDC_ALLOW_INSECURE_HTTP: 1` accepts the login over plain http, and the start logs a `warning:` line for it. The session cookie, the authorization code that the provider sends back through the browser, and every file then travel unencrypted between the browser and the ingress, so anyone on that network path can read them and take over the session. Use it only where that path is a private network or carries its own encryption; the suite tests it with Nextcloud on plain http and the provider on https. A provider on a private address needs `NC_allow_local_remote_servers: "true"`, which also lets every app of this Nextcloud fetch internal addresses, so a provider on a public address with HTTPS is the default recommendation. `OIDC_ONLY=1` locks everyone out whose account does not exist at the provider; keep a local administrator and note the `?direct=1` address. The session of an OpenID Connect login authenticates the OCS API like a local one (the suite checks this), so an app service that asks Nextcloud who owns a session cookie needs no password for these users.

### Further PHP settings

The base image `mwaeckerlin/php-fpm` also knows `POST_MAX_SIZE`, `MAX_EXECUTION_TIME` and `MAX_CHILDREN`. In this image they follow the variables of the legacy image and are not set on their own: `UPLOAD_MAX_FILESIZE` sets `post_max_size`, `MAX_INPUT_TIME` sets `max_execution_time`, `MAX_REQUEST_WORKERS` sets `pm.max_children`.

The base image `mwaeckerlin/php-fpm` declares `exec`, `shell_exec`, `system` and `passthru` off. The image runs without a shell on purpose, and PHP would still report these functions as available, so Talk and Nextcloud would take the failing call instead of their own way around it, logging «Unable to fork» and reporting an incompatible Apache; declared off, they skip them. A PHP setting without a variable above goes into an `.ini` file mounted into `/usr/local/etc/php/conf.d/` of `nextcloud-php-fpm`. The five limits that `UPLOAD_MAX_FILESIZE`, `MEMORY_LIMIT` and `MAX_INPUT_TIME` set reach php-fpm as `-d` options, which take precedence over every `.ini` file, so they change only through the variables.

### Database connections

Every PHP process holds one database connection while it answers a request and closes it when the request ends. php-fpm starts at most `MAX_REQUEST_WORKERS` processes, 100 by default, set as `pm.max_children` in `/usr/local/etc/php-fpm.d/zz-nextcloud.conf`, so Nextcloud never opens more than that many connections for requests, plus one for each running background job. The database accepts `max_connections` connections, 151 by default in MariaDB and MySQL.

The two limits work together:

- Requests above `MAX_REQUEST_WORKERS` wait in the queue of `php-fpm` until a process is free; NGINX answers with 504 only after `MAX_INPUT_TIME` seconds.
- Connections above `max_connections` fail at once, and Nextcloud shows «Too many connections» (error 1040).

So `max_connections` must stay above `MAX_REQUEST_WORKERS` with room for background jobs, backups and administration. Nextcloud never changes the limit of the database; the root password that `MYSQL_ROOT_PASSWORD` hands to one start serves only the [switch of the login method](#login-method-of-the-database-account). Where the database also serves other clients, its limit is raised as an option of its own server:

```yaml
  nextcloud-db:
    image: mariadb:latest
    command: --max-connections=500
```

Every open connection takes memory in the database server, so a higher limit needs the memory for it where the database runs with a memory limit.

### Login method of the database account

MySQL 8.0 marks the login method `mysql_native_password` as deprecated, MySQL 8.4 loads it only when the server starts with `--mysql-native-password=ON`, and MySQL 9 knows neither the method nor the option and does not start with the option. An account created on an older MySQL keeps its method through every upgrade, so Nextcloud loses its database the moment its MySQL runs 8.4 without the option. Switching an account to `caching_sha2_password` needs the privilege `CREATE USER`, which the account of Nextcloud does not have. With the root password of MySQL in `MYSQL_ROOT_PASSWORD`, the name the MySQL image uses, the start of `nextcloud-php-fpm` switches it itself.

At every start, before the first `occ` call, `/usr/local/bin/db-auth.php` logs in with `dbuser` and `dbpassword` of `config.php` and writes lines `nextcloud-db-auth: …` into the container log:

- **MariaDB** keeps `mysql_native_password` as its default and stays as it is; with `MYSQL_ROOT_PASSWORD` set, one line says that the variable can be removed.
- **The account logs in with `caching_sha2_password`:** one line says so.
- **The account logs in with `mysql_native_password`, without `MYSQL_ROOT_PASSWORD`:** a line `warning:` names the `ALTER USER` for that account and `MYSQL_ROOT_PASSWORD`.
- **With `MYSQL_ROOT_PASSWORD`:** the start logs in as `root` and switches two accounts, each only while it uses `mysql_native_password` and each with the password it logs in with, so no password changes: the account of Nextcloud as MySQL stores it in `mysql.user`, such as `'nextcloud'@'%'`, with `dbpassword` of `config.php`, and the root account MySQL matched for this login (`SELECT CURRENT_USER()`), such as `'root'@'%'`, with `MYSQL_ROOT_PASSWORD`. Every other root account on `mysql_native_password`, such as `'root'@'localhost'`, gets a line `warning:` with its `ALTER USER`; the start does not know its password and leaves it, and it touches no other account. A last line names what the start switched and that `MYSQL_ROOT_PASSWORD` can now be removed. On MySQL 8.4 and later, where the server loads `mysql_native_password`, the same line says that `--mysql-native-password=ON` can be removed from the MySQL service, or names the accounts that still log in with the old method and keep the option needed.
- **MySQL refuses the login with error 1524, `Plugin 'mysql_native_password' is not loaded`:** the account still uses the old method on a MySQL 8.4 without the option. Without `MYSQL_ROOT_PASSWORD`, or where the switch fails, the start ends at once with exit code 1 and a line `nextcloud-db-auth: error: …` that names the cause and the remedy, instead of waiting `WAIT_SECONDS_FOR_MYSQL`. With `MYSQL_ROOT_PASSWORD`, and a root account on `caching_sha2_password`, the start switches the account and goes on. MySQL refuses this login before it checks the password, so the start first compares the hash MySQL stores for the account with `dbpassword` of `config.php`; where they differ, it switches nothing, writes a line `warning:` and ends as without `MYSQL_ROOT_PASSWORD`. A root account that itself still uses `mysql_native_password` is refused in the same way, and its line says so.

The switch, with the variable set for one deployment:

1. Set `MYSQL_ROOT_PASSWORD` on `nextcloud-php-fpm` to the root password of MySQL.
2. Deploy `nextcloud-php-fpm`, such as with `docker compose up -d nextcloud-php-fpm`.
3. Find the switch in the log: `docker compose logs nextcloud-php-fpm | grep nextcloud-db-auth` shows a line such as `switched 'nextcloud'@'%' and 'root'@'%' from mysql_native_password to caching_sha2_password, each with the password it logs in with; MYSQL_ROOT_PASSWORD can now be removed from nextcloud-php-fpm`.
4. Remove `MYSQL_ROOT_PASSWORD` from `nextcloud-php-fpm`.
5. Deploy `nextcloud-php-fpm` again.
6. Where the line says that `--mysql-native-password=ON` can be removed, remove the option from the MySQL service and deploy it again.

```yaml
  nextcloud-php-fpm:
    environment:
      MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD}
```

A MySQL 8.4 that runs without the old method refuses the root account as well where it still uses `mysql_native_password`, as root accounts from older versions do. Start the MySQL service once with the option, then follow the steps above; step 6 removes the option again:

```yaml
  nextcloud-db:
    command: --mysql-native-password=ON
```

The upgrade path from an older MySQL is the same in the other order: switch the accounts while MySQL still runs 8.0 to 8.3, or 8.4 with the option, then move MySQL to 8.4 and later versions.

Trade-off: with `MYSQL_ROOT_PASSWORD` the start may do anything in the database. It uses the password only to log in as root for the switch and the `ALTER USER` statements above, and hands it to no other process: `occ`, the background jobs and php-fpm start without it. While the variable is set, it stands in the compose file or the deployment settings, `docker inspect` shows it to everyone with access to the Docker API, and every process of the container under its user, Nextcloud and its apps included, can read it from the environment of process 1. Each `ALTER USER` carries the password of its account in clear text over the database connection, which in the standard stack runs without TLS on the network `php-db`. So the variable stays set for one deployment only. No log line carries a password: the lines name accounts as `'user'@'host'`, write `<password of …>` in place of a password, and replace both passwords with `[password]` in every message of MySQL they pass on.

### Health check

The image `mwaeckerlin/nextcloud:php-fpm` carries a `HEALTHCHECK`, so Docker Compose and Docker Swarm use it without a `healthcheck` block in the compose file. Every 10 seconds `/usr/local/bin/health.php` sends a FastCGI request for `status.php` to the local php-fpm, the way NGINX does. As in the legacy image, it reports healthy when php-fpm answers and Nextcloud is installed, not in maintenance mode, and needs no database upgrade; otherwise it prints the reason, e.g. `unhealthy: Nextcloud is in maintenance mode`. The image has no shell and no HTTP client, so PHP itself speaks FastCGI, through `/usr/local/bin/fastcgi.php` of the base image `mwaeckerlin/php-fpm`; this check replaces the ping check of that base image.

The start period is 60 minutes, one and a half times an upgrade of 40 minutes, so Docker Swarm does not replace a task in the middle of a long upgrade. During the start period the check runs every 5 seconds, so a start without upgrade is healthy within seconds; checks that fail during it do not count, and the first healthy check ends it. The interval of 5 seconds needs Docker 25 or newer; an older Docker checks every 10 seconds from the start. After the start period, six failed checks in a row, one minute, mark the container unhealthy, and Docker Swarm then replaces it. A check without an answer within 5 seconds counts as failed; a php-fpm that answers at all answers within that time, and a single slow answer under load leaves the container healthy. The start logs every step with its duration, so the log of an upgrade shows how long it took. `nextcloud-nginx` waits with `depends_on: condition: service_healthy` until php-fpm is healthy. A `healthcheck` block in the compose file overrides any of the values:

```yaml
  nextcloud-php-fpm:
    healthcheck:
      start_period: 120m
```

The result of the last checks stands in `docker inspect --format '{{json .State.Health}}' <container>`.

### Integrity check

Nextcloud compares every file of core and of each app with the hashes in `core/signature.json` and `appinfo/signature.json`, which a certificate signs, and reports a difference under Administration settings › Overview. The `php-fpm` image changes files of the release, so the build signs it again:

1. `sign-release.php` creates a CA and a certificate named `core` in a build stage of its own.
2. It appends the CA to `resources/codesigning/root.crt`, after the Nextcloud CA. Nextcloud loads every certificate in that file as a CA, in the integrity check and in the installer of the App Store.
3. It signs core and every shipped app with `occ integrity:sign-core` and `occ integrity:sign-app`; a certificate named `core` may sign apps too.
4. The private keys stay in that build stage; nobody can sign with them afterwards.

The check stays active: `occ integrity:check-core` and `occ integrity:check-app` for every signed app pass, apps from the App Store still verify against the Nextcloud CA, and a changed file is reported.

### Start and background jobs

The start first waits up to `WAIT_SECONDS_FOR_MYSQL` until `occ status` answers, logging every attempt, and only then decides between installation and upgrade. Before the first `occ` call that reaches the database, it checks the [login method of the database account](#login-method-of-the-database-account), switches it where `MYSQL_ROOT_PASSWORD` is set, and ends at once where MySQL refuses it. Every step is logged when it begins, with the output of `occ` as it comes, and with its result and duration when it ends. Every start of an installed Nextcloud runs, as the legacy image does and before php-fpm answers: `maintenance:mode --off`, `upgrade`, `maintenance:repair` (with `--include-expensive` and another `upgrade` when it fails), `maintenance:repair --include-expensive` while the setup check «Mimetype migrations available» warns, `db:add-missing-indices`, `db:add-missing-columns`, `db:convert-filecache-bigint`, `db:convert-mysql-charset`, `db:add-missing-primary-keys`, and it reinstalls an app in `custom_apps` that an update left nested in itself. A new image of the next major version therefore upgrades the installation when it starts.

The paths of the legacy image lead to the same place: `/var/www/nextcloud` is a link to `/app`, so the `datadirectory` `/var/www/nextcloud/data` in a `config.php` of the legacy image and a volume mounted at `/var/www/nextcloud/data` or `/var/www/nextcloud/config` work unchanged. The `apps` volume of the legacy image holds the shipped apps of its old version beside the installed ones; it is mounted at `/app/custom_apps`, because at `/var/www/nextcloud/apps` it would hide the shipped apps of the new version.

Beside php-fpm, `/usr/local/bin/cron.php` runs `/app/cron.php` every 15 minutes and `occ files:scan --all` once a day; the first run switches Nextcloud's background jobs to cron mode. Once per start it also runs, while Nextcloud already answers, `occ db:add-missing-indices` again, `/usr/local/bin/row-format.php` and `/usr/local/bin/setup-checks.php`. The last one runs the setup checks of the admin overview with `occ setupchecks`, repairs what an `occ` command repairs without switching on maintenance mode, runs them again and writes every error and warning that stays into the container log, as lines `nextcloud-setup-check: …`, ending with `no errors and no warnings` or the number that remains.

The bootstrap reaps registered background processes after they exit while retaining each synchronous command's exit code and complete stdout and stderr. A derived PHP entrypoint registers each background `proc_open` resource in `$bootstrapBackgroundProcesses` before including `/usr/local/bin/office-bootstrap.php`. The bootstrap leaves unregistered child processes to their caller.

### Admin overview

Administration settings › Overview lists the setup checks of Nextcloud. The tests run every check through the route this page calls and fail on every error and warning, except the ones below that need a service outside these images.

The images settle these checks themselves:

| Check | What the images do |
| --- | --- |
| MySQL row format | Tables created before MariaDB 10.2.2 and MySQL 5.7.9 kept `ROW_FORMAT=COMPACT`. The migrations of Nextcloud never change the format of an existing table, and its collation repair touches only tables with a wrong collation, so no `occ` command fixes them. `row-format.php` converts each such table with `ALTER TABLE … ROW_FORMAT=DYNAMIC, ALGORITHM=INPLACE, LOCK=NONE` and logs every table with its duration; Nextcloud reads and writes the table meanwhile. |
| Database missing indices, columns, primary keys, big integer conversion, system address book | `occ db:add-missing-indices` at the start and once more beside php-fpm; the others through `setup-checks.php` with the `occ` command each check names. |
| Mimetype migrations available | The start runs this check before php-fpm answers and, while it warns, `occ maintenance:repair --include-expensive`, as a fresh installation of Nextcloud 34 or 35 needs. The repair switches on maintenance mode until it ends, so it never runs beside php-fpm: a user would see the maintenance page and `occ` would refuse its commands. On a large installation the first start after an upgrade that brings new mimetypes takes longer by the time of this repair. |
| JavaScript source maps | Both images keep `apps/settings/js/map-test.js.map`: PHP builds its URL and NGINX serves it. |
| PHP OPcache | `OPCACHE_INTERNED_STRINGS_BUFFER`, default `32`. |
| Configuration server ID | `SERVER_ID`, or a value derived from the host name of the container. |
| Forwarded for headers | `TRUSTED_PROXIES`, default the private networks of Docker. |
| Transactional file locking | Redis with `REDIS_HOST`, the service `redis` of the compose setup. |
| Client Push | the image `mwaeckerlin/nextcloud:notify-push`, see [Client Push](#client-push). |
| High-performance backend | Signaling, Janus and TURN in the standard stack; see [Talk backend](#talk-backend). |
| Errors in the log of a fresh installation | The start creates `appdata/theming/global`, without which the background job `MigrateBackgroundImages` of Nextcloud fails once. |
| Errors in the log, code integrity, memory cache | the log file for `logreader` with `LOG_MAX_SIZE`, the build signs the release again, APCu as local cache. |
| Database version | Every compose setup follows `mariadb:latest`, including version branches. A newer MariaDB may precede Nextcloud's declared support and leave this warning visible. Existing data needs the database release's supported upgrade path. |
| Version not maintained | Nextcloud 30 and 31 are past their end of life: the overview of `nginx-nc30`, `php-fpm-nc30` and of 31 says «The version you are running is not maintained anymore», from the answer of the update server of Nextcloud. The lines 30 to 32 are no longer built; their last published images stay on Docker Hub, so that an installation on them can upgrade to 33 and on. |
| Errors in the log on Nextcloud 31 | richdocuments of the Nextcloud 31 line writes an error into `nextcloud.log` on every preview of an office file: `RemoteService::convertFileTo()` closes the stream with `fclose()` in line 71 after the HTTP client has already closed it, and PHP throws a `TypeError`. richdocuments fixed it in commit `02f87c2a9c` for issue #5743 and backported the fix to `stable32`, `stable33` and `stable34`; `stable31` has no backport. The image cannot patch the app, which comes from the App Store with the signature of Nextcloud. The tests of `new-31`, while the line was built, converted an office file to a preview themselves and accepted the warning only while every error in the log was this one. |
| Second factor configuration | The installation enables the shipped app `twofactor_totp`, as Nextcloud enables it from 33 on; Nextcloud 30 to 32 ship it disabled and warn that no second factor provider is available. Two-factor authentication stays optional for the users. |
| Database configuration (app `serverinfo`) | The compose setup starts MariaDB with `--innodb-log-file-size=256M`; the image default of 96M is below the 128M the check asks for. A database outside this stack needs the same setting. The checks of `serverinfo` that count events wait for 24 hours of uptime of the database. |
| Login method of the database account | MySQL 8.0 deprecates `mysql_native_password`, 8.4 switches it off by default and 9.0 removes it. At every start `db-auth.php` reads the method of its own account on MySQL and, while it is `mysql_native_password`, writes a line `nextcloud-db-auth: warning: …` into the container log with the `ALTER USER` for that account; with `MYSQL_ROOT_PASSWORD`, set for one deployment, the start switches the account itself, see [Login method of the database account](#login-method-of-the-database-account). PHP then logs in with `caching_sha2_password` without TLS as well. MariaDB is left as it is. |

These need the administrator:

- **Reverse proxy:** `.well-known` URLs and `Strict-Transport-Security` are answered by the proxy in front of `nginx`. It forwards every `/.well-known` path except `acme-challenge` to `nginx` and sets HSTS on forwarded HTTPS responses with `max-age=15552000` or greater; [mwaeckerlin/reverse-proxy] handles these paths and HSTS from version 2.0.7. Configure the header where TLS terminates, including when using another reverse proxy.
- **MySQL 9:** an installation on MySQL whose accounts still log in with `mysql_native_password` needs, before the upgrade to MySQL 9, every account on `caching_sha2_password` and the option `--mysql-native-password` removed from the command of the server, because MySQL 9 knows neither the method nor the option. `MYSQL_ROOT_PASSWORD`, set for one deployment, lets the start switch the account of Nextcloud and the root account of its login and name the others, such as `'root'@'localhost'`, with their `ALTER USER`; see [Login method of the database account](#login-method-of-the-database-account).
- **Saved debug level:** an installation of the legacy image may hold `loglevel` `0` in `config.php`, which writes every debug line into the log. `LOGLEVEL=2` overrides it.
- **Code integrity of an earlier scan:** Nextcloud shows the result of the last full scan until **Rescan** runs it again; an app that was updated since appears with files it no longer has.
- **AppAPI deploy daemon** (check `OCA\AppAPI\SetupChecks\DaemonCheck`): enable the optional [HaRP profile](#appapi), register its daemon and run Test Deploy when external apps are needed. AppAPI can be disabled when external apps are not used.

### Client Push

Desktop and mobile clients of Nextcloud learn about changed files from a push server instead of asking every few seconds, and the app Talk delivers its notifications at once. The image `mwaeckerlin/nextcloud:notify-push` holds the push server of the app `notify_push` («Client Push»), the static binary of its latest release and nothing else.

1. Run the service `notify-push` of `docker-compose.yml`: it mounts the `config` volume read-only and reads the database from `config.php`, takes Redis from `REDIS_URL` (default `redis://redis`) and checks its clients against Nextcloud at `NEXTCLOUD_URL` (default `http://nextcloud-nginx:8080`; with a `WEBROOT` it ends with it, as `docker-compose.yml` sets it). It needs the networks of the database, of Redis and of `nginx`.
2. Set `NOTIFY_PUSH_HOST: notify-push` on `nextcloud-php-fpm` and `REDIS_HOST`; Client Push needs Redis.
3. On the next start Nextcloud installs `notify_push` from the App Store and sends the clients to `<public URL>/push`, which `nginx` forwards to the push server.

`occ notify_push:self-test` in `nextcloud-php-fpm` checks the whole chain. The App Store updates the app, and the weekly rebuild of the image takes the matching release of the push server along.

### Talk backend

The standard stack includes the full Talk high-performance backend: `signaling` handles call signaling, `nats` carries its messages, `janus` forwards audio and video, and `coturn` relays media for participants behind firewalls. No additional Talk compose file is needed. The images `signaling`, `janus` and `coturn` each run one service as the non-root user of `mwaeckerlin/scratch`, without a shell.

Set `NEXTCLOUD_SIGNALING_SECRET` and `NEXTCLOUD_TURN_SECRET` to separate random values in the deployment settings. The services read them as Docker secrets. The signaling image generates its configuration, including session keys, and connects to Janus and NATS. The PHP start installs Talk, registers the public signaling URL and configures TURN with the same TURN secret. Registration uses the configuration type declared by the installed Talk version, including the JSON settings of earlier releases. Existing TURN servers remain available; the configured server is updated on subsequent starts.

For a public installation, set these values in the deployment's `.env`:

```dotenv
HOST=cloud.example.com
PROTOCOL=https
TURN_HOST=turn.example.com
TALK_PUBLIC_IP=203.0.113.10
TALK_BIND_ADDRESS=0.0.0.0
TURN_PORT=3478
JANUS_RTP_MIN_PORT=20000
JANUS_RTP_MAX_PORT=20100
TURN_MIN_PORT=49160
TURN_MAX_PORT=49200
```

Replace the example addresses with the actual public hostname and IP address. `TURN_HOST` must resolve directly to that IP, including when Nextcloud itself is behind a CDN. Publish an AAAA record only when the host and firewall also provide working IPv6. `TALK_PUBLIC_IP` is the numeric public address that Janus and TURN advertise; set it when Docker or a router places them behind NAT. Leave it empty only in a local test where clients can reach the addresses the containers advertise.

`TURN_PORT` is the public port. `TURN_LISTEN_PORT` is the internal unprivileged port, default `3478`. `TURN_PROTOCOLS` selects `udp`, `tcp` or `udp,tcp`, default `udp,tcp`. Increase the media ranges when concurrent calls need more relay ports and open the corresponding ranges on the firewall. `TURN_RELAY_THREADS` controls the number of relay worker threads, default `2`.

#### Firewall

Allow the following inbound traffic on the Docker host and, if present, the upstream router or cloud firewall:

| Source | Public destination | Protocol | Destination service |
| --- | --- | --- | --- |
| Browsers and Nextcloud clients | Nextcloud public IP, port 443 | TCP | HTTPS reverse proxy, including `/standalone-signaling/` WebSockets |
| Let's Encrypt validation servers | Nextcloud public IP, port 80 | TCP | Traefik HTTP-01 certificate validation in the example stack |
| Browsers and Nextcloud clients | TURN public IP, `TURN_PORT`, default 3478 | UDP and TCP | `coturn`, internal `TURN_LISTEN_PORT` |
| Media peers | Talk public IP, `JANUS_RTP_MIN_PORT` to `JANUS_RTP_MAX_PORT`, default 20000–20100 | UDP | `janus` |
| Media peers | TURN public IP, `TURN_MIN_PORT` to `TURN_MAX_PORT`, default 49160–49200 | UDP | `coturn` relay sockets |

On a NAT router, forward these ports to the Docker host. Keep the Janus and TURN relay port numbers unchanged across every forwarding step. An outbound firewall must allow Janus and TURN to send UDP media to the peer addresses and ports negotiated by ICE, and allow the corresponding return traffic. The HTTP reverse proxy handles HTTPS and WebSockets; TURN and RTP ports reach the containers directly.

When Janus and TURN share a private network, they must also reach each other's advertised media addresses. A router using the public IP for this traffic needs hairpin NAT or equivalent routing back to the Docker host. Verify a call forced through TURN from an external network; a direct connection does not exercise this route. The [upstream TURN guide](https://nextcloud-talk.readthedocs.io/en/latest/TURN/) describes this NAT case and external relay checks.

The standard stack keeps signaling's port 8080 and ports 4222, 8188 and 6379 private. Local-engine HaRP also keeps ports 8780 and 8782 private. The optional [remote-engine overlay](#remote-engine) publishes its explicitly bound FRP port and requires the additional TCP firewall rule documented there; HaRP's HTTP port 8780 stays private.

For networks that permit TURN only over TCP port 443, give TURN a separate public IP and set `TURN_PORT=443`, keeping `TURN_LISTEN_PORT=3478`. Set `HTTPS_BIND_ADDRESS` to the HTTPS IP in the example, and `TALK_BIND_ADDRESS` to the TURN IP. `TALK_BIND_ADDRESS` selects the address used for TURN and media port publication. A single IP cannot bind the HTTPS proxy and TURN to TCP 443 simultaneously. The included TURN service uses `turn:` over UDP or TCP; it does not provide `turns:` TLS.

#### Verification

Open Administration settings › Talk. The high-performance backend check must reach `https://cloud.example.com/standalone-signaling` and report its media gateway. Check the TURN server there, then join a call with clients on separate networks and verify audio and video in both directions. A signaling welcome response alone does not prove media forwarding. The suite requires non-silent decoded audio and decoded video frames through Janus and through direct and forced-relay Talk calls, as well as authenticated data relay through TURN.

The old command with `-f docker-compose.talk.yml` remains available for installations that supply their own `talk_signaling_config`. Its `[mcu]` section needs `type = janus` and `url = ws://janus:8188` to use the media gateway. New installations use the standard compose file and the generated configuration.

### AppAPI

AppAPI manages external Nextcloud apps, which run as separate containers instead of PHP code inside Nextcloud. Many AI integrations use this mechanism. The usual PHP apps work without a deploy daemon.

The HaRP profile below requires Nextcloud 32 or later and its corresponding AppAPI line, starting with AppAPI 32. [Nextcloud's HaRP documentation](https://github.com/nextcloud/HaRP#nextcloud-appapi-haproxy-reversed-proxy-harp) introduces HaRP with Nextcloud 32; the [AppAPI 32 manifest](https://github.com/nextcloud/app_api/blob/v32.0.0/appinfo/info.xml) declares Nextcloud 32 as its dependency. The `nc30` and `nc31` images retain their earlier AppAPI deployment mechanisms. Use this profile after upgrading to Nextcloud 32 or later.

The PHP image applies [patch-appapi.php](php-fpm/patch-appapi.php) to the shipped AppAPI before signing the release. It compares known PHP method tokens, accepting whitespace, comments and equivalent quoted constants. Command dispatch uses `/usr/bin/php` with literal arguments. Implementations that wait for child completion close stdin and read stdout and stderr together, retaining their exit-status and output logging. Earlier asynchronous implementations retain their string interface and return once the child starts; that return value does not report the child's eventual exit status. Releases without a shipped AppAPI skip this patch; an unrecognized method or caller stops the build for review.

The patch covers `/app/apps/app_api`. An App Store update can install a newer AppAPI in `/app/custom_apps`, which Nextcloud selects ahead of the shipped copy. That copy retains its vendor code and signature and receives no runtime patch. Its compatibility with the shell-free PHP image depends on its upstream process implementation. Run Test Deploy after an AppAPI update; rebuilding the image updates its shipped copy and leaves the installed App Store copy in place.

HaRP is optional and starts only with the `appapi` profile and a selected overlay. Use either the local-engine overlay or the remote-engine overlay below. The PHP and NGINX containers receive no socket access. ExApp bind mounts are disabled by default through `APPAPI_BIND_MOUNTS_DISABLED=true`; enabling them also grants access to host paths on the selected engine.

#### Local engine

`docker-compose.appapi.yml` gives HaRP access to the Docker socket, allowing it to create and manage containers on that host. A read-only bind mount of the socket still permits Docker API writes.

Set `NEXTCLOUD_HARP_SECRET` to a separate random value. Determine the socket's numeric group with `stat -c '%g' /var/run/docker.sock` and set `DOCKER_SOCKET_GID` to it. `DOCKER_SOCKET_PATH` selects another socket. Set `APPAPI_NEXTCLOUD_URL` to the public Nextcloud URL, including `WEBROOT` where applicable.

```sh
docker compose -f docker-compose.yml -f docker-compose.appapi.yml --profile appapi up -d
```

The same command works from `example/`. In Administration settings › AppAPI, register the daemon using these values:

| Field | Value |
| --- | --- |
| Template | HaRP Proxy (Docker) |
| Protocol and host | HTTP, `appapi-harp:8780` |
| FRP address | `appapi-harp:8782` |
| Docker engine port | `24000` |
| Nextcloud URL | The public URL set in `APPAPI_NEXTCLOUD_URL` |
| Network | `APPAPI_NETWORK`, default `nextcloud-appapi` |
| Shared key | The value supplied as `NEXTCLOUD_HARP_SECRET` |
| Default daemon | Enabled |

Use “Check connection”, register the daemon and run “Test Deploy”. Verify that the test app is initialized and enabled. HaRP and ExApps share the named network, while NGINX forwards `/exapps/` to HaRP. The persistent volume `harp-certs` contains the FRP certificates used by installed ExApps; keep it across container replacements.

The HaRP image derives from Nextcloud's rolling `:release` channel. Its official runtime requires HAProxy, FRP, Python and a supervising shell. This optional component retains that upstream runtime as an exception to the separate, shell-free service images. It runs as UID 65532 with a read-only root filesystem and a writable configuration directory in tmpfs.

#### Remote engine

`docker-compose.appapi.remote.yml` connects HaRP to NGINX and PHP-FPM without mounting a Docker socket on the Nextcloud host. A native FRP client on the engine host forwards its local Docker socket through mutual TLS to HaRP. That client needs access to the engine's socket, which permits managing every container of that engine. Use a dedicated engine where external apps need separation from other workloads. The [upstream remote-engine instructions](https://github.com/nextcloud/HaRP#remote-docker-engines-via-frp) describe this connection.

Set `NEXTCLOUD_HARP_SECRET` and `APPAPI_NEXTCLOUD_URL` as above. Set `APPAPI_FRP_BIND_ADDRESS` to the actual interface address that the remote engine can reach, and `APPAPI_FRP_PORT` to its public TCP port, default `8782`. The bind address defaults to `127.0.0.1`, so remote access requires an explicit change. Start the remote overlay from the repository or from `example/`:

```sh
docker compose -f docker-compose.yml -f docker-compose.appapi.remote.yml --profile appapi up -d
```

On the HaRP host, copy only the client certificate, its private key and the CA certificate from the persistent certificate volume:

```sh
mkdir -m 700 harp-frpc
docker compose -f docker-compose.yml -f docker-compose.appapi.remote.yml --profile appapi cp appapi-harp:/certs/frp/client.crt harp-frpc/client.crt
docker compose -f docker-compose.yml -f docker-compose.appapi.remote.yml --profile appapi cp appapi-harp:/certs/frp/client.key harp-frpc/client.key
docker compose -f docker-compose.yml -f docker-compose.appapi.remote.yml --profile appapi cp appapi-harp:/certs/frp/ca.crt harp-frpc/ca.crt
chmod 600 harp-frpc/client.key
```

On the remote engine host, create a private `harp-frpc` directory and transfer these three files over SSH or another authenticated encrypted channel. Install the upstream `frpc` client and create `harp-frpc/frpc.toml` with these values, replacing the hostname and shared key:

```toml
serverAddr = "harp.example.com"
serverPort = 8782
loginFailExit = false
transport.tls.certFile = "client.crt"
transport.tls.keyFile = "client.key"
transport.tls.trustedCaFile = "ca.crt"
transport.tls.serverName = "harp.nc"
metadatas.token = "replace-with-NEXTCLOUD_HARP_SECRET"

[[proxies]]
remotePort = 24001
name = "remote-docker-engine"
type = "tcp"
[proxies.plugin]
type = "unix_domain_socket"
unixPath = "/var/run/docker.sock"
```

Keep `transport.tls.serverName` equal to `harp.nc`, use the configured public FRP port as `serverPort`, and set `unixPath` to that engine's actual socket. Restrict the private key and configuration to the FRP client's operating-system user. Start it from `harp-frpc` with `frpc -c frpc.toml`. Each engine needs its own proxy name and `remotePort` in `24001`–`24099`; `APPAPI_DOCKER_ENGINE_PORTS` controls the ports HaRP accepts and defaults to `24001-24099`. These ports listen inside HaRP, and are never published as Docker API ports on either host.

Allow inbound TCP to the selected FRP port on the HaRP host only from the remote engine hosts and the hosts running their ExApps. On a NAT router, forward that TCP port to `APPAPI_FRP_BIND_ADDRESS` on the Docker host. Allow the corresponding outbound TCP connection from those hosts. Keep HaRP's HTTP port `8780` private; Nextcloud and the HTTP reverse proxy reach it through the `appapi` network. Keep TLS enabled; the overlay sets `HP_FRP_DISABLE_TLS=false`.

Register the daemon with the local-engine fields above, changing **Docker engine port** to `24001` and **FRP address** to the hostname and public port reachable from the remote ExApps, for example `harp.example.com:8782`. The daemon's HTTP host remains `appapi-harp:8780`. The selected Docker network belongs to the remote engine. Verify it there and create it if absent. Run “Check connection” and “Test Deploy”, verify that the test container is initialized on that engine, then remove the test app and verify that its container disappears. Retain `harp-certs` and the client certificates across upgrades.

If no external apps are needed, leave the profile off. AppAPI can also be disabled in the app management page; this removes its deploy-daemon notice and prevents external app installation.


## Docker Compose Setup

The services, networks and volumes of `docker-compose.yml` are drawn in [ARCHITECTURE.md](ARCHITECTURE.md), section 7.2; [Network Topology](#network-topology) below lists which service reaches which.

Copy `.env.sample` to `.env` for a new installation and run `chmod 600 .env` before entering credentials. Retain an existing `.env`, and set the database/admin passwords and both Talk secrets. Generate each value separately with `openssl rand -hex 32`. Public installations also set the hostnames and addresses described under [Talk backend](#talk-backend).

```sh
npm run build
docker compose up -d
```

The local HTTP endpoint is `http://localhost:8824`. [example/docker-compose.yml](example/docker-compose.yml) runs the published images behind Traefik with HTTPS. Its [.env.sample](example/.env.sample) lists the deployment settings. Both stacks include Redis, Client Push, signaling, NATS, Janus and TURN. HaRP is an explicit opt-in.

Security note: the browser should normally reach Collabora only through `nextcloud-nginx` on the same origin. Publishing an extra host port for the `collabora` service is useful for debugging, but unnecessary for normal operation and should be avoided in hardened deployments.

Webroot note: if Nextcloud is published below a subpath such as `/nextcloud`, set `WEBROOT=/nextcloud` on both `nextcloud-nginx` and `nextcloud-php-fpm`. The browser entrypoint then becomes, for example, `http://localhost:8824/nextcloud`.

Service roles:
- [mwaeckerlin/nextcloud:nginx]: HTTP endpoint; forwards PHP requests to [mwaeckerlin/nextcloud:php-fpm] via `PHP_FPM_HOST`/`PHP_FPM_PORT`; serves Nextcloud static assets directly; shipped `.php` files are empty stubs. It keeps the setup-check source map, omits other source maps and leaves out `core/skeleton`, the sample files `php-fpm` copies into the folder of a new user. The shared custom-apps volume contains the installed apps' original files.
- [mwaeckerlin/nextcloud:php-fpm]: runs Nextcloud/PHP-FPM; installs Nextcloud through the bootstrap CLI, with `autoconfig.php` as the first-request fallback; reads runtime config from `custom.config.php` at every request; applies office defaults via `office-bootstrap.php`. It keeps the setup-check source map and omits other source maps. JavaScript and CSS remain as empty files because PHP checks their existence and the browser gets them from `nginx`; see [Integrity check](#integrity-check).
- `collabora`: office backend reachable internally by NGINX and PHP-FPM; browser traffic should be proxied through NGINX.
- `notify-push`: the push server of [Client Push](#client-push); reaches the database, Redis and `nextcloud-nginx`.
- `redis`: file locking, shared cache and the messages of the push server; reachable only from `nextcloud-php-fpm` and `notify-push`.
- `signaling` and `nats`: signaling requests and messages for Talk.
- `janus`: forwards audio and video between Talk participants.
- `coturn`: relays media when a direct ICE connection is unavailable.
- `appapi-harp`, optional: deploys and proxies external apps.
- `nextcloud-db`: MariaDB database; reachable only from `nextcloud-php-fpm` and `notify-push`.
- `smtp-relay`: mail relay reachable only from `nextcloud-php-fpm`.
- `access-fix`: one-time chown on the shared volumes. FYI: `${ALLOW_USER}` is provided by `mwaeckerlin/allow-write-access` and resolves to the proper chown command for the runtime user.


## Network Topology

The services use separate networks. Docker Compose creates bridge networks on one host; their traffic is unencrypted unless the application protocol provides encryption. The configured `encrypted` option takes effect on an [overlay network in Docker Swarm](https://docs.docker.com/engine/network/drivers/overlay/#encrypt-traffic-on-an-overlay-network), where the deployment must also select the `overlay` driver. Each network below connects the services that communicate with each other:

- `nxinx-php`: only `nextcloud-nginx` ↔ `nextcloud-php-fpm`.
- `php-db`: `nextcloud-php-fpm` and `notify-push` ↔ `nextcloud-db`.
- `php-smtp`: only `nextcloud-php-fpm` ↔ `smtp-relay`.
- `nginx-collabora`: only `nextcloud-nginx` ↔ `collabora`.
- `php-collabora`: only `nextcloud-php-fpm` ↔ `collabora`.
- `php-redis`: `nextcloud-php-fpm` and `notify-push` ↔ `redis`.
- `nginx-push`: only `nextcloud-nginx` ↔ `notify-push`.
- `nginx-signaling`: `nextcloud-nginx` and `signaling`, including signaling callbacks to Nextcloud.
- `signaling-nats`: `signaling` and `nats`.
- `signaling-janus`: `signaling` and the Janus WebSocket API.
- `talk-media`: `janus` and `coturn`.
- `appapi`, with the optional overlay: NGINX, PHP-FPM and HaRP. Local ExApps join the same network; remote ExApps use their engine's network and reach HaRP through FRP.
- No direct DB access from NGINX nor from outside; no direct PHP access from outside.
- For hardened deployments, no direct browser-facing port is needed on `collabora`; only NGINX should be published.


## WebSocket Apps (Realtime Backends)

Some Nextcloud apps ship a realtime backend that needs WebSocket support (e.g. push notifications, collaborative editing, live dashboards). PHP-FPM cannot serve WebSockets, so the upgrade must happen at NGINX.

`mwaeckerlin/nextcloud:nginx` ships with a generic, same-origin WebSocket reverse proxy convention so that apps installed from the Nextcloud app store (or via `docker compose`) work **out of the box, without editing any NGINX configuration**:

1. **Service naming**: the app's WebSocket backend runs as a `docker-compose` service named **`<appid>-ws`** on internal port **`3001`**.
2. **Network**: the operator creates a network that the service shares with `nextcloud-nginx`; `docker-compose.yml` has none for it. Docker's embedded DNS at `127.0.0.11` resolves the name at request time.
3. **Public URL**: clients connect to **`ws(s)://<host>[<WEBROOT>]/ws/<appid>/<path>`**.

NGINX strips `/ws/<appid>` and proxies `<path>` (and the query string) through to `http://<appid>-ws:3001/<path>` with the standard `Upgrade`/`Connection` headers and a 10-hour idle timeout. Because the WebSocket is served from the same origin as Nextcloud itself, the default `Content-Security-Policy: connect-src 'self'` allows it automatically — no CSP overrides needed.

### Realtime backend example

A compose file of the operator beside `docker-compose.yml`, here `myapp.yml`, started with `docker compose -f docker-compose.yml -f myapp.yml up`. It creates the network `myapp-realtime`, which exists only in this file, and adds `nextcloud-nginx` to it:

```yaml
services:
  nextcloud-nginx:
    networks:
      - myapp-realtime
  myapp-ws:
    image: my-org/myapp-realtime:latest
    environment:
      PORT: 3001
    networks:
      - myapp-realtime

networks:
  myapp-realtime:
    driver_opts:
      encrypted: "1"
```

That's all the admin has to do. Frontend code uses:

```js
const wsUrl = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/myapp/`;
```

Backend service-to-service calls (e.g. publishing events from PHP-FPM to the WS broker) still use the internal hostname directly (`http://myapp-ws:3001/publish`), bypassing nginx.

### Third-party apps with fixed paths

Apps that hard-code a different path (e.g. Nextcloud's official `notify_push` uses `/push`, Talk's HPB uses `/standalone-signaling/`) can drop their own `.conf` snippet into `/etc/nginx/locations.d/` inside the `nextcloud-nginx` image (volume mount or derived image). The `$connection_upgrade` map is available globally, so snippets can simply use:

```nginx
location ^~ /push {
  proxy_pass http://notify-push:7867;
  proxy_http_version 1.1;
  proxy_set_header Upgrade $http_upgrade;
  proxy_set_header Connection $connection_upgrade;
  proxy_set_header Host $http_host;
  proxy_set_header X-Forwarded-Proto $scheme;
  proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
  proxy_read_timeout 36000s;
}
```


## Development

`npm run build` builds the HTTP, PHP-FPM, push, signaling, Janus, TURN and optional HaRP images. It updates the published-image examples first. `npm start` starts the standard stack and `npm stop` stops it. The optional AppAPI command is documented under [AppAPI](#appapi).

The project build uses Compose `build --pull` to check the upstream base images and records the executed command with the resulting source and image identities. Runtime preparation also uses `--pull` when building the browser and private VM from upstream bases. The media and observer images use the current locally built browser and HaRP images. Existing layers and unchanged recorded counterparts remain reusable.

The private AppAPI test VM builds its initramfs with the Ext4 and VirtIO modules from the matching netboot module tree. Its build checks the kernel boot-header version against that tree before invoking Alpine's `mkinitfs`. The outer VM container retains its non-root user, read-only filesystem and restricted permissions.

The publication workflow builds the images, `appapi-harp` of the profile `appapi` included, and pushes them under a tag of the run and architecture. Nine test jobs per architecture then test them, each one range of the runner (`test-jobs` in `.github/workflows/docker.yml`), so no job takes longer than about 15 minutes. Each job runs `npm run test:ci -- <range>` (`tests/ci-test-job.sh`): it records the pulled images with `npm run build -- --pulled`, so the tests run on exactly the images the deploy publishes, pulls every external image the runner inspects, prepares the test images and runs its range, to which the runner adds the prerequisites. Preparation, tests and cleanup use `.test-results/ci.json` to identify the same isolated runtime. Cleanup also runs after a failed step and preserves the original failure; a cleanup failure prevents publication. A failed preparation prevents testing with incomplete inputs. The images are published under their tags only after every test job of both architectures succeeded.

`npm run sync:examples` reads the version from `package.json` and the branch or tag from Git. It updates every Nextcloud component in the example compose files. `new` and `master` use `<component>-vX.Y.Z`; `new-XX`, `ncXX` and `ncXX-vX.Y.Z` use `<component>-ncXX-vX.Y.Z`. A detached checkout uses its proven CI reference, exact tag or unambiguous Nextcloud reference; a development branch derives its line from `SOURCE_FILE` in the PHP Dockerfile. The npm version lifecycle, build and deployment call the same updater, and `create-branches.sh` calls it after selecting each version branch. The version lifecycle stages only changed own examples so they enter the same version commit; `--no-git-tag-version` retains them as working-tree changes. `python3 scripts/sync-example-images.py --check` verifies the examples without writing them. Concurrent updater calls share a directory lock, and a detected input change aborts before replacing that input.

Prepare the current general test clients before the complete regression:

```sh
npm run build
docker pull curlimages/curl:latest
docker pull python:latest
npm run test:runtime:prepare -- --journal .test-results/full-backend.json
npm test -- --journal .test-results/full-backend.json
```

The [test register](TESTS.md) describes product builds, inventory listing, case ranges, dependency expansion, checkpoints and resume. Runtime preparation reuses unchanged images and tracks the current components while retaining earlier test results. Workflow fixtures remain inside the project or session scratchpad; the runner and direct branch reader reject protected settings and private key files before reading them, including symbolic links to them. The general HTTP and WebSocket probes use the latest Curl and Python images. The explicitly historical MySQL 8.4 fixture tests migration from its real `mysql_native_password` mechanism, with and without `--mysql-native-password=ON`, and retains that version as its test input.

The external-app tests run the real TestDeploy against an isolated Docker Engine. They follow the installed AppAPI client's modern HaRP or earlier BasicAuth interface and check the initialized app, callback and removal. A second deployment changes the callback address while retaining the same guest and observer and requires confirmation of the new address. The compatibility adapter belongs to the test fixture; the optional deployment profile above requires Nextcloud 32 or later.

The standard files target Docker Compose. A Swarm deployment needs its production configuration with external secrets and without Compose-only `build`, `extends`, `profiles` or environment-backed secret definitions. Preserve the four required secret names and the same service networks and volumes.

## Tags and Branches

Every tag is built from a branch of this repository:

| Tag | Branch | Content |
|-----|--------|---------|
| `<component>` | `new` | Current release; components: `nginx`, `php-fpm`, `notify-push`, `signaling`, `janus`, `coturn`, `appapi-harp` |
| `<component>-ncNN` | `new-NN` | The same components with Nextcloud major version `NN` |
| `latest` | `master` | legacy: single Apache image |
| `NN` | `NN` | legacy: single Apache image with Nextcloud major version `NN` |

Each of these tags is also published with the day of the build and with the version of `package.json`, which always carries a leading `v`. Branch `new-35` with version 1.1.27 publishes:

| Tag | Content |
| --- | --- |
| `nginx-nc35` | the last build of Nextcloud 35 |
| `nginx-nc35-20261026` | the build of that day |
| `nginx-nc35-v1.1.27` | version 1.1.27 of these images with Nextcloud 35 |
| `nginx-nc35-v1.1.27-20261026` | that version, built that day |

Branch `new` publishes the same without `ncNN`: `nginx`, `nginx-20261026`, `nginx-v1.1.27` and `nginx-v1.1.27-20261026`. Branch `master` publishes `latest`, `<date>`, `vX.Y.Z` and `vX.Y.Z-<date>`, using the version of its own `package.json`. A rebuild of the same version therefore stays addressable by its date. The names without `nc` that the branches carried before, `nginx-30` to `nginx-35`, `php-fpm-30` to `php-fpm-35` and `notify-push-30` to `notify-push-35`, are an alias of the same line: branch `new-35` publishes the image of `php-fpm-nc35` as `php-fpm-35` too, with the date and the version, so an installation that still pulls the old name gets every rebuild and every fix.

An installation upgrades one Nextcloud major version at a time, so a deployment pins `nginx-ncNN` and `php-fpm-ncNN`, or `nginx-ncNN-vX.Y.Z` for a fixed version, and steps through the major versions. The test of every version branch checks that its `php-fpm` image carries exactly Nextcloud `NN`.

The current-release image test reads the shipped major version from `/app/version.php` and requires `create-branches.sh` to generate at least that version and its two predecessors. The existing range remains available, so older installations retain their upgrade path.

The GitHub workflow `.github/workflows/docker.yml` builds, tests and publishes the images for amd64 and arm64, on every push to a live branch, and in the hourly check when a parent image or a download changed or the image is a week old. It calls the shared workflow of [mwaeckerlin/scratch](https://github.com/mwaeckerlin/scratch#publishing-on-docker-hub), which also describes the secret `DOCKERHUB_TOKEN` it needs. The same file stands on every live branch: `new`, `new-33` to `new-35`, `master` and `13` to `35`. A push to `new` also rebuilds the supported Nextcloud major versions, the current one and its two predecessors: once the images of `new` are published, the workflow runs `create-branches.sh` on the pushed commit, which creates `new-33` to `new-35` from it with their `SOURCE_FILE` and pushes them, and builds each of them, so `nginx-nc33-v1.1.59` to `nginx-nc35-v1.1.59` carry the same version as `nginx-v1.1.59`. Run by hand, `create-branches.sh` creates the version branches from `origin/new`. The lines 30 to 32 are no longer built; their last published images stay on Docker Hub, Nextcloud 30 on PHP 8.3 and 31 and 32 on PHP 8.4, under the names `-nc30` to `-nc32` and the old names `-30` to `-32`.

Every branch builds on the newest PHP that its Nextcloud release accepts. A release names that range in its file `lib/versioncheck.php`, as `PHP_VERSION_ID < <lowest>` and `PHP_VERSION_ID >= <first refused>`. `scripts/php-image.py` reads the file from the release archive that `ARG SOURCE_FILE` of `php-fpm/Dockerfile` names and prints `PHP_FPM_IMAGE=mwaeckerlin/php-fpm:<x.y>` for the newest tag below the first refused version that `docker manifest inspect` finds published; a Dockerfile that pins its own tag keeps it, and a release without an upper bound builds on `mwaeckerlin/php-fpm`. The caller `.github/workflows/docker.yml` passes `pre-build: python3 scripts/php-image.py >> "$GITHUB_ENV"` to the shared workflow, which runs it in the job `check` and in every job `build`, and `php-fpm/docker-compose.yml` takes the value as the build argument `PHP_FPM_IMAGE`, which defaults to the Dockerfile's `mwaeckerlin/php-fpm` (the latest PHP) when unset. `npm run build` derives the same value. So the build follows a Nextcloud release that accepts a newer PHP without an edit, as soon as `mwaeckerlin/php-fpm` publishes the tag `<x.y>` of that PHP.

### Legacy image

`latest` and the numbered tags are the former single image: Apache, PHP and Nextcloud in one container, built from `master` on `mwaeckerlin/ubuntu-base`. It is still built so that existing installations keep receiving updates.

Its Ubuntu release is pinned in `ARG VERSION` of the `master` `Dockerfile`: `jammy` for Nextcloud 30 and older, `noble` from 31. Nextcloud 13 to 23 refuse every PHP above 8.0, so their tags carry the patched PHP 8.1 of `jammy` and Nextcloud does not start in them; `24` is the first tag in which it starts. `mwaeckerlin/ubuntu-base:latest` is Ubuntu 26.04, and its `tar` failed on the former Docker Hub build servers (kernel 5.4, Docker 20.10) with `Cannot mkdir: Function not implemented` while unpacking Nextcloud. `noble` and `jammy` exist for amd64 and arm64, and so does every tag of the legacy image. Its `README.md` on `master` describes its variables, among them `MAX_REQUEST_WORKERS`, which bounds the Apache workers and with them the database connections.

## Issues with Collabora Office Integration

### Target state

A stable Nextcloud + Collabora integration requires two clearly separated URL perspectives:

- Browser perspective: users access Nextcloud through the public host (for example `localhost:8824`).
- Service perspective: containers talk to each other via Docker DNS (for example `nextcloud-nginx:8080`).

If these two perspectives are mixed, typical symptoms are endless editor reloads, repeated WebSocket reconnects, or seemingly "green" 200/101 responses without a usable editor.

### Proven configuration

For this Compose topology, the following mapping has proven reliable:

- `richdocuments.wopi_url`: `http://collabora:9980`
- `richdocuments.public_wopi_url`: browser-visible base URL, normally derived from `PROTOCOL://HOST[/WEBROOT]`
- `richdocuments.wopi_callback_url`: internal Nextcloud base URL, normally derived from `http://nextcloud-nginx:8080[/WEBROOT]`
- Collabora `aliasgroup1`: includes internal `http://nextcloud-nginx:8080` and optionally the local browser host.

Important: from inside the Collabora container, `localhost` means the container itself, not the Docker host and not the Nextcloud NGINX service.

### Remaining loops

Even with correct WOPI URLs, some absolute links in Richdocuments (for example preset/template settings) can still depend on the incoming request host. If `localhost:8824` appears in server-side responses, Collabora will try to fetch those URLs internally and produce errors such as:

- `Failed to fetch preset uri[http://localhost:8824/... ]`
- `ECONNREFUSED`
- `Failed to load all settings ...`

Result: kit processes are discarded and the editor stays in a Ready/Init cycle.

### Host resolution fix

A request-specific switch in `custom.config.php` is effective:

- for normal browser requests, keep normal public-host behavior,
- for `COOLWSD HTTP Agent` requests, switch internally to `nextcloud-nginx:8080` (http).

This keeps browser links correct while letting Collabora reliably reach internal settings/template URLs.

### Persistence and re-initialization (new volumes)

The integration remains reproducible with fresh volumes if the following points are in place:

1. The Dockerfile includes office defaults (`OFFICE_WOPI_URL`, `OFFICE_PUBLIC_WOPI_URL`, `OFFICE_CALLBACK_URL`) and the bootstrap entrypoint. Public and callback URLs are intentionally empty by default and auto-generated from `HOST`, `PROTOCOL` and `WEBROOT`.
2. `office-bootstrap.php` installs/enables `richdocuments` and sets required app values via `occ`. It disables ONLYOFFICE where an earlier installation enabled it: both apps claim the same file types, and Collabora is the office of this stack.
3. `custom.config.php` is always loaded: every start copies the version of the image into the `config` volume.
4. With an empty `config` volume, `autoconfig.php` is provided automatically and first-time setup runs headless.

This ensures behavior is not dependent on old volume state.

For local Docker Compose, the callback must stay internal even when the browser host is `localhost:8824`. Otherwise Collabora sends WOPI requests back to itself and answers with `Unauthorized WOPI host`.

### Common pitfalls

- Using `localhost` as internal callback/settings base.
- Setting only `wopi_url` without keeping `public_wopi_url` and `wopi_callback_url` consistent.
- Treating 502 errors during container restarts as permanent issues (short upstream outages are normal during restart).
- Looking only at browser console output; decisive evidence comes from time-correlated logs in NGINX, Collabora, and PHP-FPM.

### Minimal verification test

After start or recreate:

1. Open a document in the editor.
2. Check Collabora logs for absence of `localhost:...` preset-fetch failures and `ECONNREFUSED`.
3. Check NGINX logs to confirm `/cool/.../ws` upgrades run without repeated errors.

If these three points are stable, the integration is usually correct.


[mwaeckerlin/nextcloud:nginx]: https://github.com/mwaeckerlin/nextcloud-nginx "NGINX Service for Nextcloud"
[mwaeckerlin/nextcloud:php-fpm]: https://github.com/mwaeckerlin/nextcloud "PHP-FPM Service for Nextcloud"
[mwaeckerlin/nginx]: https://github.com/mwaeckerlin/nginx "NGINX Service Base Image"
[mwaeckerlin/php-fpm]: https://github.com/mwaeckerlin/php-fpm "PHP-FPM Service Base Image"
[nextcloud]: https://hub.docker.com/_/nextcloud "the official Nextcloud Docker image"
[mwaeckerlin/reverse-proxy]: https://github.com/mwaeckerlin/reverse-proxy "Reverse Proxy with Let's Encrypt"

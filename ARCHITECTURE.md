# nextcloud Architecture

- **Subject:** the images `mwaeckerlin/nextcloud:nginx`, `:php-fpm`, `:notify-push`, `:signaling`, `:janus`, `:coturn` and the optional `:appapi-harp`, their compose stack, and the branches and tags that publish one image set per major version of the [collaboration platform](#collaboration-platform)
- **Audience:** operators who run the stack, operators who move from the [legacy image](#legacy-image), developers who change the images
- **Basis:** `nginx/`, `php-fpm/`, `notify-push/`, `signaling/`, `janus/`, `coturn/`, `appapi-harp/`, the standard and optional compose files, `create-branches.sh`, `scripts/`, `tests/`, `.github/workflows/docker.yml`, [FEATURES.md](FEATURES.md), [README.md](README.md)
- **Date:** 2026-11-10

## 1. Introduction and Goals

The repository packages the [collaboration platform](#collaboration-platform) as [headless](#headless) images: `nginx` serves the files a browser requests and forwards PHP requests, `php-fpm` runs the platform, and `notify-push` runs the push server of the app `notify_push`. The standard stack includes the [signaling server](#signaling-server), [message bus](#message-bus), [media gateway](#media-gateway) and [TURN server](#turn-server) for calls. It also adds the [database](#database), the cache `mwaeckerlin/redis`, the mail relay `mwaeckerlin/smtp-relay` and the [office server](#office-server), each reachable only from the services that need it. The optional [deploy daemon](#deploy-daemon) manages [external apps](#external-apps).

### 1.1 Requirements Overview

The operator comes to run the platform with office documents, mail and push, set up without a browser step and upgraded one major version at a time. The path, from [FEATURES.md](FEATURES.md):

![User story](nextcloud-user-story.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-user-story
hide empty description
state "Secrets set" as secrets : .env or swarm secrets
state "Stack started" as up : docker compose up
state "Installed" as installed : unattended, admin from the secret\nor generated into the log
state "Platform in use" as use : browser at the public URL,\noffice documents, mail, push
state "Next major version" as next : tag php-fpm-ncNN+1\nand nginx-ncNN+1
state "Upgraded" as upgraded : upgrade and repair on start
[*] --> secrets
secrets --> up
up --> installed : first start
up --> upgraded : volume of an earlier version
installed --> use : php-fpm healthy, nginx starts
upgraded --> use
use --> next : operator changes the tags
next --> upgraded : start
use --> [*]
@enduml
```

</details>

| Feature | Requirement |
| --- | --- |
| F1 | Two [headless](#headless) images; `nginx` empties shipped PHP files and omits sample files; `php-fpm` empties JavaScript and CSS. Both retain the setup-check source map and omit the other maps. |
| F2 | The first start installs against the [database](#database) with passwords from secrets. |
| F3 | `richdocuments` is installed and configured against the [office server](#office-server); the app `onlyoffice` is disabled. |
| F4 | `/ws/<appid>/<path>` reaches `<appid>-ws:3001`. |
| F5 | Branch `new-NN` publishes each built image with `-ncNN`, including `nginx-ncNN`, `php-fpm-ncNN` and `notify-push-ncNN`; the platform carries major version `NN`. |
| F6 | amd64 and arm64, with date and version tags. |
| F7 | At most `MAX_REQUEST_WORKERS` PHP processes, 100 by default. |
| F8 | `php-fpm` reports healthy once installed, out of maintenance and without pending upgrade; `nginx` waits for it. |
| F9 | The variables of the [legacy image](#legacy-image) keep their names, defaults and effect. |
| F10 | Every start upgrades, repairs and completes the [database](#database); background jobs every 15 minutes and a daily file scan. |
| F11 | The build signs the reduced release again; the integrity check stays active. |
| F12 | Mail over `smtp-relay:25`, the administrator settings, or `MAIL_*` with the secret `nextcloud_smtp_password`. |
| F13 | The admin overview reports no error or warning the images can settle. |
| F14 | Push to the clients with `notify_push` behind `/push/`. |
| F15 | The standard stack provides signaling, server-side media forwarding and authenticated TURN relay; startup registers signaling and TURN. |
| F16 | An optional [deploy daemon](#deploy-daemon) installs [external apps](#external-apps), with explicit Docker access and persistent certificates. |
| F17 | Published-image examples follow the project version and retain `-ncNN` on a [version branch](#version-branch). |
| F18 | With `OIDC_DISCOVERY_URI` the start installs `user_oidc` and registers one OpenID Connect provider; the login page offers it beside, or instead of, the local login. |

### 1.2 Quality Goals

| Priority | Goal | Measure |
| --- | --- | --- |
| 1 | Security | The core, push and media images have no shell; the optional [deploy daemon](#deploy-daemon) retains its upstream runtime. Passwords arrive as secrets, each service joins the networks it needs, and the runtime user is unprivileged. |
| 2 | Unattended operation | Installation, upgrade, repair, office, push and Talk configured by the start, from environment variables and secrets. |
| 3 | Compatibility with the [legacy image](#legacy-image) | Its compose files, variables, paths and volumes keep working. |
| 4 | Clean admin overview | Every setup check the images can settle passes, and the start logs the rest. |
| 5 | Stepwise upgrade | One tag per major version, each rebuilt with every push. |

### 1.3 Stakeholders

| Role | Expectation |
| --- | --- |
| Operator | A compose file that starts the whole stack, and tags per major version. |
| Operator of the [legacy image](#legacy-image) | The same variables and volumes, an upgrade by changing the image. |
| User of the platform | Files, office documents, notifications and calls in the browser and in the clients. |
| Maintainer | One branch to change, from which every major version is built. |

## 2. Architecture Constraints

| Constraint | Source |
| --- | --- |
| `nginx` builds on `mwaeckerlin/nginx`, `php-fpm` on `mwaeckerlin/php-fpm`, and `notify-push`, `signaling`, `janus` and `coturn` on `mwaeckerlin/scratch`; the [build stages](#build-stage) use `mwaeckerlin/build` or `mwaeckerlin/very-base`. The optional `appapi-harp` retains its upstream runtime. | Dockerfiles |
| `mwaeckerlin/php-fpm` carries the current PHP of its distribution, 8.5; each major version builds on the newest PHP its release accepts. | README, `scripts/php-image.py` |
| The platform upgrades one major version at a time. | README, «Tags and Branches» |
| PHP-FPM starts its installation, upgrade and background work through PHP with `proc_open`. The signaling and media entry points validate settings and execute the service directly; the optional [deploy daemon](#deploy-daemon) uses its upstream supervisor. | `php-fpm/office-bootstrap.php`, `signaling/init.cpp`, `janus/init.cpp`, `coturn/init.cpp`, `appapi-harp/` |
| The standard stack injects passwords as secret files under `/run/secrets/`; image variables remain available as legacy overrides. | `docker-compose.yml`, README |
| Every release archive is verified against the signing key `nextcloud.asc` before it is unpacked. | Dockerfiles |

## 3. Context and Scope

### 3.1 Business Context

![Business context](nextcloud-context.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-context
skinparam componentStyle rectangle
actor "User" as user
rectangle "mwaeckerlin" {
  component "reverse proxy\nmwaeckerlin/reverse-proxy" as proxy
  component "stack of this repository" as stack
}
component "[[#office-server Office server]]" as office
component "[[#database Database]]" as db
component "[[#mail-server External mail server]]" as mail
component "[[#app-store App store]]" as store
user --> proxy : HTTPS
proxy --> stack : HTTP 8080
user --> stack : calls, direct UDP media and TURN
stack --> office : WOPI
stack --> db : SQL
stack --> mail : SMTP, optional
stack --> store : app installation
@enduml
```

</details>

| Partner | Exchange |
| --- | --- |
| User | Browser and clients reach `nginx` through a reverse proxy, which serves TLS, `Strict-Transport-Security` and the `.well-known` paths. |
| [Office server](#office-server) | Opens documents in the browser; fetches and saves them over [WOPI](#wopi) from `http://nextcloud-nginx:8080`; the browser reaches it through `nginx` under `/browser`, `/cool`, `/hosting`, `/lool`. |
| [Database](#database) | Holds every table of the platform; only `php-fpm` and `notify-push` reach it. |
| [External mail server](#mail-server) | Optional in place of `smtp-relay`, set in the administrator settings or with `MAIL_*`. |
| [App store](#app-store) | Delivers `richdocuments`, `notify_push` and `spreed`, which the start installs, and every app an administrator installs. |
| Call participants | Reach the [signaling server](#signaling-server) through `/standalone-signaling/`, the [media gateway](#media-gateway) over UDP and the [TURN server](#turn-server) over its published ports. |

### 3.2 Technical Context

| Interface | Detail |
| --- | --- |
| HTTP of `nginx` | Port 8080 in the container, published on `NEXTCLOUD_BIND_ADDRESS` and `${NEXTCLOUD_HTTP_PORT:-8824}`. |
| FastCGI | `nginx` to `${PHP_FPM_HOST}:${PHP_FPM_PORT}`, default `nextcloud-php-fpm:9000` |
| [Office server](#office-server) | `http://collabora:9980` (`OFFICE_WOPI_URL`), callback `http://nextcloud-nginx:8080[/WEBROOT]` |
| Push server | `http://${NOTIFY_PUSH_HOST}:7867`, default `notify-push`, behind `/push/` |
| [Signaling server](#signaling-server) | `http://${TALK_SIGNALING_HOST}:8080`, default `signaling`, behind `/standalone-signaling/` |
| [Media gateway](#media-gateway) | Private WebSocket API `ws://janus:8188`; public UDP range `JANUS_RTP_MIN_PORT` to `JANUS_RTP_MAX_PORT`, default 20000–20100. |
| [TURN server](#turn-server) | Public UDP and TCP `TURN_PORT`, default 3478, mapped to unprivileged `TURN_LISTEN_PORT`; UDP relay range `TURN_MIN_PORT` to `TURN_MAX_PORT`, default 49160–49200. |
| [Deploy daemon](#deploy-daemon) | Optional private HTTP API `appapi-harp:8780`, FRP tunnel port 8782 and `/exapps/` through `nginx`. |
| Realtime backends of apps | `<appid>-ws:3001` behind `/ws/<appid>/` |
| Cache | `REDIS_HOST`, `REDIS_PORT` 6379, password from `nextcloud_redis_password` or `REDIS_PASSWORD` |
| Mail | `smtp-relay:25` by default |
| Secrets | `nextcloud_db_password`, `nextcloud_admin_password`, `nextcloud_signaling_secret`, `nextcloud_turn_secret`; optional `nextcloud_smtp_password`, `nextcloud_redis_password`, `nextcloud_harp_secret` and operator-supplied `talk_signaling_config`. |
| Volumes | `/app/data`, `/app/config`, `/app/custom_apps`; `/var/www/nextcloud` is a link to `/app` |

## 4. Solution Strategy

| Decision | Reason | Feature |
| --- | --- | --- |
| Two images from the same release: `nginx` with shipped PHP files emptied, `php-fpm` with JavaScript and CSS emptied. | Each server holds the release files it reads; installed apps remain in the shared custom-apps volume. | F1 |
| `office-bootstrap.php` is the entry point of `php-fpm` and runs every step of the start with `occ` before it starts `php-fpm -F`. | The image has no shell, and installation, upgrade and app configuration need `occ`. | F2, F3, F10, F14, F15, F18 |
| `custom.config.php` in the `config` volume reads the environment at every request; a saved value stays where no variable is set. | Saved administrator settings apply at the next request; changed Docker environment values require recreating the container. | F9, F12, F13 |
| A separate stage signs core and the shipped apps with a CA of the build beside the CA of the release. | The images change files of the release, and the integrity check stays on. | F11 |
| Upstreams of `nginx` stand in variables, resolved per request through the DNS of the [container engine](#container-engine). | `nginx` starts before the other services and answers 502 until their names exist. | F4, F8, F14, F15 |
| One branch `new`, from which `create-branches.sh` writes the [version branches](#version-branch) `new-33` to `new-35`. | Every major version carries the same change. | F5, F6 |
| Signaling, [media gateway](#media-gateway), [TURN server](#turn-server) and [message bus](#message-bus) in the standard compose stack. | Group calls forward media through the server, and clients behind firewalls can use authenticated relay. | F15 |
| The [deploy daemon](#deploy-daemon) is enabled through an explicit profile and overlay. | Ordinary operation needs no Docker administration access for [external apps](#external-apps). | F16 |
| `scripts/sync-example-images.py` reads the project version and branch. | Version changes, builds, deployment and [version-branch](#version-branch) generation update the same image references. | F17 |
| The start passes the client secret to `occ user_oidc:provider` as `--clientsecret-file` and passes only the options that its `--help` lists. | No command line carries the secret, and one start script serves every Nextcloud major version. | F18 |

## 5. Building Block View

### 5.1 Stack

![Stack](nextcloud-stack.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-stack
skinparam componentStyle rectangle
rectangle "mwaeckerlin" {
  rectangle "mwaeckerlin/nextcloud" {
    component "nextcloud-nginx\n:nginx" as nginx
    component "nextcloud-php-fpm\n:php-fpm" as php
    component "notify-push\n:notify-push" as push
    component "Talk backend\n:signaling, :janus, :coturn" as talk
    component "[[#deploy-daemon Deploy daemon]]\n:appapi-harp, optional" as harp
  }
  component "redis\nmwaeckerlin/redis" as redis
  component "smtp-relay\nmwaeckerlin/smtp-relay" as smtp
  component "access-fix\nmwaeckerlin/allow-write-access" as fix
}
nginx --> php : FastCGI
nginx --> push : /push/
nginx --> talk : /standalone-signaling/
nginx --> harp : /exapps/, optional
php --> harp : deployment API, optional
php --> redis : locking, cache
push --> redis : messages
php --> smtp : SMTP
@enduml
```

</details>

| Service | Responsibility |
| --- | --- |
| `nextcloud-nginx` | Serves the static files of the release and of `custom_apps`, forwards `.php` to `php-fpm`, proxies the [office server](#office-server), the push server, the [signaling server](#signaling-server) and `/ws/<appid>/`; strips `WEBROOT`. |
| `nextcloud-php-fpm` | Runs the platform, the start of 6.1, the background jobs of 6.3 and the health check of 6.4. |
| `notify-push` | The push server of `notify_push`; reads the [database](#database) from `config.php` of the `config` volume, mounted read-only, Redis from `REDIS_URL`, and checks its clients against `NEXTCLOUD_URL`. |
| `redis` | File locking and the shared cache, and the messages of the push server. |
| `signaling`, `nats`, `janus`, `coturn` | The call signaling, message distribution, media forwarding and TURN relay of 5.5. |
| `appapi-harp` | The optional [deploy daemon](#deploy-daemon) of 5.6. |
| `smtp-relay` | Default mail server of the platform. |
| `access-fix` | Sets the owner of the volumes `data`, `config` and `apps` once at start. |

### 5.2 Image nginx

| Stage | Responsibility |
| --- | --- |
| `build` on `mwaeckerlin/build` | Downloads `${SOURCE_FILE}` (default `latest.tar.bz2`, `latest-NN.tar.bz2` on a [version branch](#version-branch)) and its signature from the [release server](#collaboration-platform), verifies it with `gpgv`, unpacks it, empties every `.php` file, deletes every `.map` file except `apps/settings/js/map-test.js.map`, and removes `core/skeleton`. |
| `production` on `mwaeckerlin/nginx` | `/app` from the build, the templates `conf.d/websocket.conf` and `server.d/default.conf`, and the defaults `PHP_FPM_HOST=nextcloud-php-fpm`, `NOTIFY_PUSH_HOST=notify-push`, `TALK_SIGNALING_HOST=signaling`, `WEBROOT=""`, `MAX_INPUT_TIME=3600`. |

### 5.3 Image php-fpm

| Stage or file | Responsibility |
| --- | --- |
| Stage `build` on `mwaeckerlin/build` | The same download and verification, every `.map` except `map-test.js.map` deleted, every `.js`, `.mjs` and `.css` emptied, `data` created for the runtime user, and `/var/www/nextcloud` linked to `/app`. |
| Stage `sign` on `mwaeckerlin/php-fpm` | As root, `sign-release.php` creates a CA and a certificate `core`, appends the CA to `resources/codesigning/root.crt` and signs core and every shipped app; the keys stay in that stage. |
| Stage `production` on `mwaeckerlin/php-fpm` | The signed `/app`, the link `/var/www/nextcloud`, the defaults of the variables, the scripts below, `zz-nextcloud.conf`, `ENTRYPOINT ["/usr/bin/php", "/usr/local/bin/office-bootstrap.php"]` and the `HEALTHCHECK`. |
| `office-bootstrap.php` | The start of 6.1. |
| `autoconfig.php`, `custom.config.php` | Copied into an empty `config` volume; `custom.config.php` is synchronised at every start. |
| `cron.php` | The background jobs of 6.3. |
| `log-follow.php` | Passes `/app/data/nextcloud.log` on to the container log and empties it at `LOG_MAX_SIZE`. |
| `health.php` | The health check of 6.4, a FastCGI request through `fastcgi.php` of the base image. |
| `db-auth.php` | The login method of the account of the platform in 6.1: warns while it is `mysql_native_password`, switches it with `MYSQL_ROOT_PASSWORD`, and ends the start where the [database](#database) refuses the method. |
| `row-format.php`, `setup-checks.php` | Rebuild tables in `ROW_FORMAT=COMPACT` online, run the setup checks with their repairs and log what remains. |
| `mimetype-migrations.php` | Runs the setup check «Mimetype migrations available» in 6.1 through its class, without HTTP, and tells the start whether it warns. |
| `talk-signaling.php`, `theming-appdata.php` | Register the [signaling server](#signaling-server) and [TURN server](#turn-server); create `appdata/theming/global`. |
| `zz-nextcloud.conf` | `pm.max_children = ${MAX_REQUEST_WORKERS}` for the pool `[www]`. |

### 5.4 Image notify-push

A [build stage](#build-stage) downloads the static binaries of the latest release of `notify_push` for x86_64 and aarch64 and keeps the one of `TARGETARCH`. The image is `mwaeckerlin/scratch` with `/usr/bin/notify_push`, `ENTRYPOINT ["/usr/bin/notify_push", "/app/config/config.php"]`, `PORT=7867`, `NEXTCLOUD_URL=http://nextcloud-nginx:8080` and `REDIS_URL=redis://redis`.

### 5.5 Talk Backend

![Talk backend](nextcloud-talk.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-talk
skinparam componentStyle rectangle
actor "Call participant" as caller
rectangle "mwaeckerlin" {
  component "nextcloud-nginx" as nginx
  component "[[#signaling-server Signaling server]]\n:signaling" as signaling
  component "[[#message-bus Message bus]]\nnats" as nats
  component "[[#media-gateway Media gateway]]\n:janus" as janus
  component "[[#turn-server TURN server]]\n:coturn" as turn
}
caller --> nginx : HTTPS and WebSocket
nginx --> signaling : nginx-signaling, HTTP 8080
signaling --> nats : signaling-nats, TCP 4222
signaling --> janus : signaling-janus, WebSocket 8188
janus -- turn : talk-media
caller --> janus : UDP 20000 to 20100
caller --> turn : UDP/TCP 3478, UDP 49160 to 49200
@enduml
```

</details>

The `signaling` image copies the executable of the [signaling server](#signaling-server) and its runtime libraries into `mwaeckerlin/scratch`. Its C++ entry point reads `nextcloud_signaling_secret`, generates session keys, allows the internal and public platform URLs, and configures `NATS_URL` and `JANUS_URL`. A readable `CONFIG` takes precedence and preserves the operator-supplied configuration of `docker-compose.talk.yml`.

The `janus` image collects the executable, the video-room plugin, the WebSocket transport and their libraries from the current distribution package. Its C++ entry point validates `JANUS_PUBLIC_IP` and the media range before executing the [media gateway](#media-gateway). The WebSocket API and its disabled administration endpoint stay inside the stack; media ports are published directly.

The `coturn` image collects the executable and libraries of the [TURN server](#turn-server) from the current distribution package. Its C++ entry point validates the realm, IP and ports, reads `nextcloud_turn_secret`, writes a private configuration in `/run/coturn` and executes the server. It uses timed shared-secret authentication, two relay worker threads by default, no TLS or DTLS listener, no TCP relay allocations and no loopback or multicast peers. UDP relay allocations remain available to clients connecting over either UDP or TCP. Its transient auxiliary database lives in `/run/coturn`; the shared secret remains the authentication source.

`TALK_PUBLIC_IP` supplies the numeric public address advertised by both media services behind NAT. `TALK_BIND_ADDRESS` selects their host bind address. Janus and TURN relay ranges retain their port numbers through Docker and router forwarding; the public `TURN_PORT` may map to a different unprivileged `TURN_LISTEN_PORT`. The [README](README.md#talk-backend) lists DNS, inbound and outbound firewall rules, the separate-IP arrangement for TURN on TCP 443 and verification from separate client networks.

### 5.6 External Apps

The optional `appapi-harp` image derives from the upstream [deploy daemon](#deploy-daemon). Its supervisor, Python and shell remain part of that runtime. It runs as UID 65532 with a read-only root filesystem; writable configuration and temporary files use tmpfs, and the named volume `harp-certs` preserves FRP certificates across replacements.

The `appapi` profile and `docker-compose.appapi.yml` give the daemon the Docker socket and connect `nginx` and `php-fpm` to its named network. The socket remains absent from the PHP and HTTP images. Socket access permits creating and managing containers even when its bind mount is read-only. The alternative `docker-compose.appapi.remote.yml` connects the same services without a local socket and publishes only an explicitly bound TLS FRP listener. A client on the remote [container engine](#container-engine) authenticates with its client certificate and shared key and forwards that engine's socket to a private port in the daemon. Host bind mounts for [external apps](#external-apps) are disabled by default. The operator registers the daemon with its shared secret under the platform's AppAPI settings and runs Test Deploy; the [README](README.md#appapi) names the connection fields.

![External apps](nextcloud-appapi.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-appapi
left to right direction
node "[[#container-engine Container engine]]" as engine {
  node "nextcloud-nginx" as nginx
  node "nextcloud-php-fpm" as php
  node "[[#deploy-daemon Deploy daemon]]\nappapi-harp, profile appapi" as harp
  node "[[#external-apps External app]]\nlocal engine" as app
  database "harp-certs" as certs
}
node "Remote [[#container-engine Container engine]]" as remote {
  component "FRP client" as frpc
  node "[[#external-apps External app]]\nremote engine" as remoteapp
}
nginx --> harp : appapi, /exapps/\nHTTP 8780
php --> harp : appapi, deployment\nAPI 8780
app --> harp : appapi, FRP tunnel\n8782
harp --> engine : Docker socket\nlocal overlay
frpc --> remote : local Docker socket
harp <-- frpc : remote overlay\nFRP TLS 8782
harp <-- remoteapp : FRP TLS 8782
harp --> certs : /certs
app --> nginx : appapi\nNextcloud API
nginx <-- remoteapp : public HTTPS\nNextcloud API
@enduml
```

</details>

## 6. Runtime View

### 6.1 Start of php-fpm

![Start of php-fpm](nextcloud-start.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-start
participant "office-bootstrap.php" as boot
participant "log-follow.php" as log
participant "db-auth.php" as auth
participant "occ" as occ
participant "mimetype-migrations.php" as mime
participant "talk-signaling.php" as talk
database "[[#database Database]]" as db
participant "cron.php" as cron
participant "php-fpm" as fpm
boot -> log : start
boot -> boot : autoconfig.php, custom_apps seed,\ncustom.config.php into the config volume
loop up to WAIT_SECONDS_FOR_MYSQL
  opt until the account of the platform reached the database
    boot -> auth : login method, MYSQL_ROOT_PASSWORD
    auth -> db : login; with MYSQL_ROOT_PASSWORD as root:\nALTER USER … caching_sha2_password
    alt login refused: mysql_native_password not loaded
      boot -> boot : exit 1
    end
  end
  boot -> occ : status
  occ -> db : connect
end
alt not installed
  boot -> occ : maintenance:install with the secrets
end
boot -> occ : maintenance:mode --off, upgrade, maintenance:repair
boot -> mime : setup check «Mimetype migrations available»
alt the check warns (exit code 3)
  boot -> occ : maintenance:repair --include-expensive
end
boot -> occ : db:add-missing-*, db:convert-*
boot -> occ : richdocuments, notify_push, spreed
boot -> occ : user_oidc, user_oidc:provider with --clientsecret-file
boot -> talk : signaling URL, TURN settings and secrets
talk -> db : save signaling and TURN configuration
boot -> cron : start
boot -> fpm : php-fpm -F -R -O with the -d limits
@enduml
```

</details>

Each step of `occ` is logged with `nextcloud-office-bootstrap:` when it begins, its output as it comes, and its exit code and duration when it ends. A repair that fails runs again with `--include-expensive`, and when that fails too, `upgrade` runs once more. While the setup check «Mimetype migrations available» warns, `maintenance:repair --include-expensive` runs as well; it switches on maintenance mode until it ends, so it runs here, before `php-fpm`, and none of the repairs of `setup-checks.php` beside `php-fpm` switches it on. An app in `custom_apps` that an update left nested in itself is removed and installed again. The [office](#office-server) step sets the timeout of the [app store](#app-store) to `APPSTORE_TIMEOUT` (default 600 seconds), installs and enables `richdocuments`, disables `onlyoffice` where it is enabled, and sets `wopi_url`, `wopi_callback_url`, `public_wopi_url` and `wopi_allowlist`, by default the private networks. With `NOTIFY_PUSH_HOST` the start installs `notify_push` and sets `<public URL>/push`; with `TALK_SIGNALING_HOST` it installs `spreed` and registers `<public URL>/standalone-signaling`; with `OIDC_DISCOVERY_URI` it installs `user_oidc`, registers or updates one provider from `OIDC_PROVIDER_ID`, `OIDC_CLIENT_ID`, the file `OIDC_CLIENT_SECRET_FILE`, `OIDC_UNIQUE_UID` and `OIDC_GROUPS`, sets `allow_multiple_user_backends` from `OIDC_ONLY`, and sets the lazy boolean `allow_insecure_http` from `OIDC_ALLOW_INSECURE_HTTP` where the installed `user_oidc` reads it. A configured `TURN_HOST` registers its public address, selected transport protocols and shared secret while retaining additional saved servers. `php-fpm` gets `upload_max_filesize` and `post_max_size` from `UPLOAD_MAX_FILESIZE`, `memory_limit` from `MEMORY_LIMIT`, `max_input_time` and `max_execution_time` from `MAX_INPUT_TIME`.

### 6.2 Request

![Request](nextcloud-request.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-request
participant "Browser" as browser
participant "nextcloud-nginx" as nginx
participant "nextcloud-php-fpm" as php
participant "[[#office-server Office server]]" as office
participant "[[#signaling-server Signaling server]]" as signaling
participant "[[#media-gateway Media gateway]]" as janus
participant "[[#turn-server TURN server]]" as turn
browser -> nginx : GET /<WEBROOT>/apps/files/js/…
nginx --> browser : file of /app or /app/custom_apps
browser -> nginx : GET /<WEBROOT>/index.php/apps/files
nginx -> php : FastCGI, SCRIPT_NAME with WEBROOT
php --> nginx : page
nginx --> browser : page
browser -> nginx : /cool/… WebSocket
nginx -> office : proxy, upgrade
opt Talk call
  browser -> nginx : /standalone-signaling/ WebSocket
  nginx -> signaling : proxy, upgrade
  signaling -> janus : private WebSocket API 8188
  browser <-> janus : encrypted UDP media
  opt TURN relay needed
    browser <-> turn : UDP or TCP TURN connection
    turn <-> janus : relayed UDP media
  end
end
@enduml
```

</details>

`nginx` answers 404 for `build`, `tests`, `config`, `lib`, `3rdparty`, `templates`, `data` and for paths starting with `.`, `autotest`, `occ`, `issue`, `indie`, `db_` or `console`. CalDAV and CardDAV discovery redirect to `/remote.php/dav/`. A request from the [office server](#office-server), recognised by the user agent `COOLWSD HTTP Agent`, gets `nextcloud-nginx:8080` over http as its host, so absolute URLs in the answer stay reachable from inside the stack.

### 6.3 Background Jobs

`cron.php` runs `/app/cron.php` at once, which switches the platform to cron mode, then once per start `occ db:add-missing-indices`, `row-format.php` and `setup-checks.php`. After that it runs `/app/cron.php` every 15 minutes and `occ files:scan --all` once a day.

The bootstrap reaps only background `proc_open` resources registered in `$bootstrapBackgroundProcesses`; a derived entry point may register its own resources before including the bootstrap. Synchronous commands retain their exit codes and complete output, and unregistered children remain under their caller's control.

### 6.4 Health Check

Every 10 seconds `health.php` sends a FastCGI request for `status.php` to the local `php-fpm` and reports healthy when the platform is installed, not in maintenance mode and needs no upgrade; otherwise it prints the reason. The start period is 60 minutes with a check every 5 seconds; after it, six failures in a row mark the container unhealthy, and a check without an answer within 5 seconds fails. `nextcloud-nginx` and `notify-push` start only once `nextcloud-php-fpm` is healthy.

## 7. Deployment View

### 7.1 Branches and Tags

![Branches and tags](nextcloud-branches.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-branches
node "[[#ci-service CI service]]" as ci {
  component "branch new" as new
  component "create-branches.sh" as create
  component "branches new-33 to new-35" as vb
  component "branches master, 13 to 35\nlegacy image" as legacy
}
node "[[#image-registry Image registry]]" as reg
new --> reg : nginx, php-fpm, notify-push,\nsignaling, janus, coturn, appapi-harp
new --> create : after a green deploy
create --> vb : SOURCE_FILE latest-NN.tar.bz2,\nforce push, build=true
vb --> reg : each service with -ncNN,\nalias -NN, date and version tags
legacy --> reg : latest, NN
@enduml
```

</details>

`.github/workflows/docker.yml` stands on every live branch and calls the shared workflow `mwaeckerlin/scratch/.github/workflows/docker-image.yml@master` on a push to `master`, `new`, `new-*`, `1[3-9]`, `2[0-9]` or `3[0-9]`, every hour at minute 17 and on a manual start with the input `build`. Its rules give branch `new-NN` (NN from 33 to 39) the suffix `-ncNN` and the alias `-NN`, the name before `nc`, `new` none, a legacy branch `NN` the suffix `-NN`, `master` none, and every published version the prefix `v`. With version 1.1.27 of `package.json`, branch `new-35` publishes `nginx-nc35`, `nginx-nc35-<YYYYMMDD>`, `nginx-nc35-v1.1.27` and `nginx-nc35-v1.1.27-<YYYYMMDD>`, the same image as `nginx-35` with the same date and version, and so on for `php-fpm`, `notify-push`, `signaling`, `janus`, `coturn` and `appapi-harp`; branch `new` publishes the same without `-nc35`. Builds include the `appapi` profile (`compose-profiles: appapi`) so the optional image is published as well, for both architectures. The images are tested in nine test jobs per architecture (`test-jobs`), each one range of the runner through `tests/ci-test-job.sh`, on the images the job build pushed, and are published only after every test job succeeded. `scripts/sync-example-images.py` updates the image references of the examples from the same project version and branch. After a green deploy of a push to `new` the job `versions` runs `create-branches.sh` with the pushed commit, which writes `new-33` to `new-35` with their `SOURCE_FILE` and the date in `rebuilt`, pushes them, and the workflow builds each of them with `build=true`. The [legacy image](#legacy-image) is web server, PHP and the platform in one container, built from `master` and the branches `13` to `35` on `mwaeckerlin/ubuntu-base`, `jammy` up to 30 and `noble` from 31, for amd64 and arm64.

### 7.2 Compose Stack

![Compose stack](nextcloud-deploy.svg)

<details>
<summary>PlantUML source</summary>

```plantuml
@startuml nextcloud-deploy
node "[[#container-engine Container engine]]" as engine {
  node "nextcloud-nginx" as nginx
  node "nextcloud-php-fpm" as php
  node "notify-push" as push
  node "redis" as redis
  node "smtp-relay" as smtp
  node "collabora" as office
  node "nextcloud-db" as db
  node "Talk backend\nsee 5.5" as talk
  database "volumes data, config, apps,\ndb, redis" as vols
}
nginx -- php : nxinx-php
nginx -- office : nginx-collabora
nginx -- push : nginx-push
nginx -- talk : nginx-signaling
php -- db : php-db
php -- redis : php-redis
php -- smtp : php-smtp
php -- office : php-collabora
php -- vols
@enduml
```

</details>

| Network | Members |
| --- | --- |
| `nxinx-php` | `nextcloud-nginx`, `nextcloud-php-fpm` |
| `php-db` | `nextcloud-php-fpm`, `notify-push`, `nextcloud-db` |
| `php-smtp` | `nextcloud-php-fpm`, `smtp-relay` |
| `nginx-collabora` | `nextcloud-nginx`, `collabora` |
| `php-collabora` | `nextcloud-php-fpm`, `collabora` |
| `php-redis` | `nextcloud-php-fpm`, `notify-push`, `redis` |
| `nginx-push` | `nextcloud-nginx`, `notify-push` |
| `nginx-signaling` | `nextcloud-nginx`, `signaling` |
| `signaling-nats` | `signaling`, `nats` |
| `signaling-janus` | `signaling`, `janus` |
| `talk-media` | `janus`, `coturn` |
| `appapi` | `appapi-harp`; either optional overlay also joins `nextcloud-nginx` and `nextcloud-php-fpm`. Local [external apps](#external-apps) share this network; remote apps use their engine's network and FRP. |

Every network carries `encrypted: 1`; this option encrypts traffic with the overlay driver in Swarm. The supplied Compose files use local bridge networks, whose traffic relies on the application protocol for encryption. `nextcloud-nginx` publishes HTTP, `janus` its UDP media range, and `coturn` its UDP/TCP listener and UDP relay range. The remote-engine overlay additionally publishes the TLS FRP listener on `APPAPI_FRP_BIND_ADDRESS` and `APPAPI_FRP_PORT`, default `127.0.0.1:8782`; the other service ports remain private. `nextcloud-php-fpm` mounts `data` on `/app/data`, `config` on `/app/config` and `apps` on `/app/custom_apps`; `nextcloud-nginx` mounts `apps` read-only, `notify-push` mounts `config` read-only. The optional [deploy daemon](#deploy-daemon) mounts `harp-certs` on `/certs`. `nextcloud-db` is `mariadb:latest` with `--innodb-log-file-size=256M` and the volume `db`; `collabora` is `collabora/code` with the capability `MKNOD`. The standard secrets come from `NEXTCLOUD_DB_PASSWORD`, `NEXTCLOUD_ADMIN_PASSWORD`, `NEXTCLOUD_SIGNALING_SECRET` and `NEXTCLOUD_TURN_SECRET` for compose, or as external secrets in a [container orchestrator](#container-orchestrator). The optional daemon uses `NEXTCLOUD_HARP_SECRET`.

## 8. Cross-cutting Concepts

### 8.1 Security

- **Headless:** the core, push, signaling and media images carry no `sh`, `bash`, `busybox` or `perl`; `php-fpm` declares `exec`, `shell_exec`, `system` and `passthru` off through its base image. The optional [deploy daemon](#deploy-daemon) retains its upstream supervisor, shell and Python.
- **Secrets:** standard Compose supplies password files under `/run/secrets/` without putting their values in the configured container environment; its file mounts differ from Linux Swarm's in-memory secret mounts. The bootstrap installer prefers nonempty credential variables to secret files, while `autoconfig.php` reads available secret files first; the legacy database link variable takes precedence in both. During CLI installation the credentials are passed to `occ` as process arguments. The [README](README.md#secrets) describes these existing paths.
- **Segmentation:** see 7.2; the [database](#database) is reachable only from `php-fpm` and `notify-push`.
- **Frontend:** `nginx` empties shipped PHP files and blocks the directories of 6.2. Installed apps retain their files in the shared custom-apps volume.
- **Trusted proxies:** by default the private networks; a client that reaches `nginx` directly through the routing mesh of a [container orchestrator](#container-orchestrator) or `docker-proxy` arrives with a private address and can claim any client address.
- **[WOPI](#wopi):** only the private networks may fetch documents by default (`OFFICE_WOPI_ALLOWLIST`).
- **Calls:** signaling and [media-gateway](#media-gateway) administration APIs remain private; [TURN](#turn-server) allocations require timed credentials derived from the shared secret, and loopback and multicast peers are rejected.
- **[External apps](#external-apps):** the explicitly enabled [deploy daemon](#deploy-daemon) receives either the local Docker socket or a TLS FRP connection from a remote [container engine](#container-engine). Its management access reaches that engine's containers; disabling host bind mounts for external apps limits that capability without making the socket read-only at the API level. The remote variant publishes no Docker API port and mounts no Docker socket into HaRP.

### 8.2 Configuration

The order of precedence is a variable `NC_<key>` that the platform reads itself, then a variable of the image (`MAIL_*`, `LOGLEVEL`, `TRUSTED_PROXIES`), then the value saved in `config.php`, then the default of `custom.config.php` (`smtp-relay:25`, `default_phone_region` `CH`, `maintenance_window_start` `1`, `loglevel` `2`). The variables of the [legacy image](#legacy-image) keep their names and defaults: `UPLOAD_MAX_FILESIZE`, `MEMORY_LIMIT`, `MAX_INPUT_TIME`, `MAX_REQUEST_WORKERS`, `WAIT_SECONDS_FOR_MYSQL`, `URL`, `HOST`, `PROTOCOL`, `WEBROOT`, `DEBUG`, `ADMIN_USER`, `ADMIN_PWD`, `MYSQL_*`, `MYSQL_ENV_MYSQL_*`.

### 8.3 Logging

The platform writes `/app/data/nextcloud.log` whatever an earlier installation saved, so the log stays readable in the administrator settings; `log-follow.php` passes every line to the container log and empties the file at `LOG_MAX_SIZE` (default `100M`). The start and the setup checks write lines with their own prefix, `nextcloud-office-bootstrap:` and `nextcloud-setup-check:`.

### 8.4 Integrity

The build appends its own CA to `resources/codesigning/root.crt` after the CA of the release and signs core and every shipped app with a certificate `core`. Apps from the [app store](#app-store) still verify against the CA of the release, and a changed file is reported.

### 8.5 Tests

`npm test` starts `tests/regression.py`. Its inventory includes `tests/branch-rules.py` (the tag rules of the workflow, applied as the shared workflow applies them), effective compose contracts, image contracts and the end-to-end stack with the [office server](#office-server), [database](#database) and call services. The end-to-end journey drives a browser through login, office and administration pages. The runner records individual outcomes and retains its selection and resume state; [TESTS.md](TESTS.md) names the cases and commands.

## 9. Architecture Decisions

| Decision | Alternatives | Reason |
| --- | --- | --- |
| Split into `nginx` and `php-fpm` | One image with web server and PHP | One server process per image; shipped PHP files are emptied in the frontend. |
| Start logic in PHP with `proc_open` | A shell script | The images have no shell. |
| `custom.config.php` read at every request | Values written once into `config.php` | Variables take effect without an installation step, and saved values stay. |
| Own CA beside the CA of the release | Integrity check switched off | The admin overview stays clean and a changed file is still found. |
| [Version branches](#version-branch) generated from `new` | Branches maintained by hand | Every major version carries the same change and the same version. |
| Only the current major version and its two predecessors are built, `new-33` to `new-35` | Every line from 30 on built on every push | The pipelines of `new-30` to `new-32` failed in many test jobs on 1.1.57, the HaRP profile requires Nextcloud 32 or later, and their runs held runners the supported lines need. Their last published images stay on Docker Hub. |
| `MAX_REQUEST_WORKERS` 100 | No limit on PHP processes | Every process holds one [database](#database) connection, and the default limit of the [database](#database) is 151. |

## 10. Quality Requirements

### 10.1 Quality Scenarios

| Scenario | Expected result | Test |
| --- | --- | --- |
| The stack starts on empty volumes. | `occ status` reports `installed: true`. | `tests/e2e/run-compose-e2e.sh`, F2 |
| A document uploaded over WebDAV is opened, edited and saved. | The text stands in `content.xml` of the saved document. | `tests/e2e/run-compose-e2e.sh`, F3 |
| Maintenance mode is switched on. | `health.php` reports unhealthy and names the mode. | `tests/e2e/run-compose-e2e.sh`, F8 |
| The [database](#database) starts 60 seconds after `php-fpm`, with the version one step back. | `php-fpm` becomes healthy, logs an upgrade and carries the version of the image. | `tests/e2e/run-compose-e2e.sh`, F10 |
| A file of an app is changed. | `occ integrity:check-app` fails with `INVALID_HASH`. | `tests/e2e/run-compose-e2e.sh`, F11 |
| The setup checks are fetched as admin. | No error and no warning except the named ones outside the images. | `tests/e2e/run-compose-e2e.sh`, F13 |
| The account of the platform uses `mysql_native_password` on a MySQL 8.4 without `--mysql-native-password=ON`. | Without `MYSQL_ROOT_PASSWORD` the start ends within 60 seconds with exit code 1, the cause and the remedy; with it the start switches the account and the platform works. | `tests/db_auth_runtime.py`, F19 |
| A shell is started in a core, push, signaling or media image. | The start fails; optional `appapi-harp` retains its documented upstream shell runtime. | `tests/image-contract.sh`, F1 |
| The rules of the workflow are applied to every branch. | `new-NN` publishes `-ncNN` and the alias `-NN` with `v`, `new-29`, `new-33-cve`, `12` and `33-cve` match no rule. | `tests/branch-rules.py`, F5, F6 |

[TESTS.md](TESTS.md) lists every test with its feature.

## 11. Risks and Technical Debt

| Risk | Consequence | State |
| --- | --- | --- |
| Trusted proxies by default are the private networks. | Behind a routing mesh or `docker-proxy` a client can claim another address and bypass the brute-force protection of the login. | The README names `TRUSTED_PROXIES` or a port in mode `host`. |
| An account of the [database](#database) on `mysql_native_password` | Version 9 of that [database](#database) server removes the method, and the platform can no longer log in. | `db-auth.php` warns at every start; with `MYSQL_ROOT_PASSWORD`, set for one deployment, the start switches the account of the platform and the root account of its login, and names every other root account with its `ALTER USER` for the administrator of the [database](#database). |
| The latest release of the [signaling server](#signaling-server) lacks the feature `changed-users`. | The admin overview reports it. | Excluded in the test of the setup checks. |
| The optional [deploy daemon](#deploy-daemon) is not enabled or registered. | The admin overview warns for `app_api`. | The README names the profile, registration and Test Deploy, or disabling `app_api` when [external apps](#external-apps) are unused. |
| The current [database](#database) release precedes the platform's declared support. | The admin overview can warn about its version. | The stack follows `mariadb:latest`; existing data needs the release's supported upgrade path. |
| Public media addresses or forwarded UDP ranges differ from their advertised values. | Signaling can succeed while audio and video fail. | The README specifies `TALK_PUBLIC_IP`, equal relay port numbers through NAT and verification from separate networks. |
| Legacy branches `13` to `35` publish `13`, `13-v…` | The tag names differ from `ncNN`. | Open decision in `TODO.md`. |
| The compose network between `nginx` and `php-fpm` is named `nxinx-php`. | The name differs from the pattern of the others. | Open: a rename changes the network of every running stack. |

## 12. Glossary

### 12.1 Terms

| Term | Definition |
| --- | --- |
| <a id="build-stage"></a>Build stage | A stage of a multi-stage `Dockerfile` that downloads or prepares and is not shipped. |
| <a id="headless"></a>Headless | Without a shell, busybox or scripting language for an attacker; in `php-fpm` PHP is the interpreter of the service itself. |
| <a id="legacy-image"></a>Legacy image | The former single image `mwaeckerlin/nextcloud:latest` and `:NN`, web server, PHP and the platform in one container. |
| <a id="version-branch"></a>Version branch | A branch `new-NN` that builds the images of major version `NN`, generated from `new` by `create-branches.sh`. |
| <a id="wopi"></a>WOPI | The protocol over which the [office server](#office-server) fetches and saves documents of the platform. |

### 12.2 Logical Designations

<table>
<tr><th>Logical designation</th><th>Description</th><th>Company in the UK</th><th>Company in Switzerland</th></tr>
<tr><td><a id="collaboration-platform"></a>Collaboration platform</td><td>The file, calendar and collaboration server the images package, its release server <code>download.nextcloud.com</code> and its signing key; Nextcloud</td><td colspan="2">Nextcloud GmbH</td></tr>
<tr><td><a id="app-store"></a>App store</td><td>Delivers the apps of the platform; Nextcloud App Store</td><td colspan="2">Nextcloud GmbH</td></tr>
<tr><td><a id="office-server"></a>Office server</td><td>Edits documents in the browser over WOPI; Collabora Online Development Edition, image <code>collabora/code</code></td><td colspan="2">Collabora Productivity Ltd</td></tr>
<tr><td><a id="database"></a>Database</td><td>Holds the tables of the platform; MariaDB in the stack, image <code>mariadb:latest</code>; MySQL where an installation runs on it</td><td colspan="2">MariaDB Foundation; Oracle Corporation for MySQL</td></tr>
<tr><td><a id="signaling-server"></a>Signaling server</td><td>The signaling module of Talk's high-performance backend; the image <code>mwaeckerlin/nextcloud:signaling</code> packages the executable of <code>strukturag/nextcloud-spreed-signaling</code></td><td colspan="2">struktur AG</td></tr>
<tr><td><a id="media-gateway"></a>Media gateway</td><td>Forwards call audio and video; Janus, image <code>mwaeckerlin/nextcloud:janus</code></td><td colspan="2">Meetecho</td></tr>
<tr><td><a id="turn-server"></a>TURN server</td><td>Relays media for clients behind firewalls; coturn, image <code>mwaeckerlin/nextcloud:coturn</code></td><td colspan="2">coturn project</td></tr>
<tr><td><a id="deploy-daemon"></a>Deploy daemon</td><td>Installs and proxies external apps through AppAPI; HaRP, image <code>mwaeckerlin/nextcloud:appapi-harp</code></td><td colspan="2">Nextcloud GmbH</td></tr>
<tr><td><a id="external-apps"></a>External apps</td><td>Nextcloud apps installed as separate containers through AppAPI, also called ExApps</td><td colspan="2">Provider of the installed app</td></tr>
<tr><td><a id="message-bus"></a>Message bus</td><td>Carries the messages of the signaling server; NATS, image <code>nats</code></td><td colspan="2">Cloud Native Computing Foundation</td></tr>
<tr><td><a id="mail-server"></a>External mail server</td><td>An SMTP server chosen by the operator in place of <code>smtp-relay</code>, such as an own Postfix, SendGrid or Gmail</td><td colspan="2">The operator's provider</td></tr>
<tr><td><a id="container-engine"></a>Container engine</td><td>Builds and runs the images, resolves the service names, runs the health check; Docker Engine with Docker Compose</td><td colspan="2">Docker, Inc.</td></tr>
<tr><td><a id="container-orchestrator"></a>Container orchestrator</td><td>Runs the stack over several hosts with external secrets and a routing mesh; Docker Swarm</td><td colspan="2">Docker, Inc.</td></tr>
<tr><td><a id="image-registry"></a>Image registry</td><td>Receives the published images; Docker Hub</td><td colspan="2">Docker, Inc.</td></tr>
<tr><td><a id="ci-service"></a>CI service</td><td>Runs the workflow of every live branch on native amd64 and arm64 runners; GitHub Actions</td><td colspan="2">GitHub, Inc.</td></tr>
</table>

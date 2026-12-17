# syntax=docker/dockerfile:1.6
# create-branches.sh names an older PHP branch for a Nextcloud that refuses the current one
ARG PHP_FPM_IMAGE="mwaeckerlin/php-fpm"
FROM mwaeckerlin/build AS build
ARG SOURCE_FILE="latest-35.tar.bz2"
ADD --chmod=644 https://download.nextcloud.com/server/releases/${SOURCE_FILE} /tmp/${SOURCE_FILE}
ADD --chmod=644 https://download.nextcloud.com/server/releases/${SOURCE_FILE}.asc /tmp/${SOURCE_FILE}.asc
ADD --chmod=644 nextcloud.asc /tmp/nextcloud.asc
RUN gpg --dearmor < /tmp/nextcloud.asc > /tmp/nextcloud.gpg
RUN gpgv --keyring /tmp/nextcloud.gpg /tmp/${SOURCE_FILE}.asc /tmp/${SOURCE_FILE}
RUN tar xf /tmp/${SOURCE_FILE} --strip-components=1
# browser files: nginx delivers its own copy, php-fpm only checks that they
# exist; sign-release.php signs the release again afterwards
# map-test.js.map stays: the setup check of the admin overview links to it
# with linkTo(), which builds the right address only for a file that exists
RUN find . -name '*.map' ! -path './apps/settings/js/map-test.js.map' -delete
RUN find . -type f \( -name '*.js' -o -name '*.mjs' -o -name '*.css' \) -exec sh -c ': > "$1"' _ {} \;
RUN mkdir -p data
USER root
RUN ${ALLOW_USER} data
# the paths of the legacy image: its config.php names /var/www/nextcloud/data,
# and its compose files mount the volumes below /var/www/nextcloud
RUN mkdir -p /legacy/var/www && ln -s /app /legacy/var/www/nextcloud

# signs core and the shipped apps with a CA of the build beside the Nextcloud
# CA; the image has no shell, so the steps run in exec form, as root of this
# stage only, which writes the release that the build stage owns
FROM ${PHP_FPM_IMAGE} AS sign
USER 0
COPY --from=build /app /app
COPY patch-appapi.php /usr/local/bin/patch-appapi.php
RUN ["/usr/bin/php", "/usr/local/bin/patch-appapi.php", "/app"]
COPY sign-release.php /usr/local/bin/sign-release.php
RUN ["/usr/bin/php", "/usr/local/bin/sign-release.php", "/app"]

FROM ${PHP_FPM_IMAGE} AS production
# the variables of the legacy image, with its names and defaults
ENV MEMORY_LIMIT "1000M"
ENV UPLOAD_MAX_FILESIZE "8G"
ENV MAX_INPUT_TIME "3600"
ENV MAX_REQUEST_WORKERS "100"
ENV WAIT_SECONDS_FOR_MYSQL "300"
# proxies whose X-Forwarded-For Nextcloud trusts; empty means the private
# networks 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16
ENV TRUSTED_PROXIES ""
# largest size of /app/data/nextcloud.log before log-follow.php empties it
ENV LOG_MAX_SIZE "100M"
# Redis for file locking and the shared cache; empty means none
ENV REDIS_HOST ""
ENV REDIS_PORT "6379"
ENV ADMIN_USER "admin"
ENV ADMIN_PWD ""
# HOST and URL are the same setting, HOST wins; empty both means localhost:8824
ENV HOST ""
ENV URL ""
ENV PROTOCOL "https"
ENV WEBROOT ""
ENV DEBUG "0"
ENV MYSQL_HOST "mysql"
ENV MYSQL_USER "nextcloud"
ENV MYSQL_DATABASE "nextcloud"
ENV MYSQL_PASSWORD ""
ENV OFFICE_WOPI_URL "http://collabora:9980"
ENV OFFICE_PUBLIC_WOPI_URL ""
ENV OFFICE_CALLBACK_URL ""
ENV OFFICE_WOPI_ALLOWLIST ""
COPY --from=sign /app /app
COPY --from=build /legacy/var/www /var/www
COPY autoconfig.php /app/config/autoconfig.php
COPY autoconfig.php /usr/local/share/nextcloud/autoconfig.php
COPY custom.config.php /app/config/custom.config.php
COPY custom.config.php /usr/local/share/nextcloud/custom.config.php
COPY --chmod=755 office-bootstrap.php /usr/local/bin/office-bootstrap.php
COPY --chmod=644 cron.php /usr/local/bin/cron.php
COPY --chmod=644 row-format.php /usr/local/bin/row-format.php
COPY --chmod=644 db-auth.php /usr/local/bin/db-auth.php
COPY --chmod=644 log-follow.php /usr/local/bin/log-follow.php
COPY --chmod=644 setup-checks.php /usr/local/bin/setup-checks.php
COPY --chmod=644 mimetype-migrations.php /usr/local/bin/mimetype-migrations.php
COPY --chmod=644 talk-signaling.php /usr/local/bin/talk-signaling.php
COPY --chmod=644 theming-appdata.php /usr/local/bin/theming-appdata.php
# replaces the ping check of mwaeckerlin/php-fpm and uses its FastCGI client
# /usr/local/bin/fastcgi.php
COPY --chmod=644 health.php /usr/local/bin/health.php
COPY --chmod=644 zz-nextcloud.conf /usr/local/etc/php-fpm.d/zz-nextcloud.conf
ENTRYPOINT ["/usr/bin/php", "/usr/local/bin/office-bootstrap.php"]
# Healthy once php-fpm answers status.php, Nextcloud is installed, not in
# maintenance mode and needs no database upgrade. The start period covers a
# long upgrade (about 40 minutes, times 1.5), so a swarm never replaces a task
# in the middle of it; during it the check runs every 5 seconds, so a quick
# start is healthy within seconds (start-interval needs dockerfile 1.6 and
# Docker 25). Afterwards six failed checks in a row, one every 10 seconds,
# mark the container unhealthy; a php-fpm that answers at all answers within
# the timeout of 5 seconds. A compose healthcheck block overrides any of these.
HEALTHCHECK --interval=10s --timeout=5s --start-period=60m --start-interval=5s --retries=6 \
    CMD ["/usr/bin/php", "/usr/local/bin/health.php"]

FROM production

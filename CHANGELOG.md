# Changelog

- 2026-12-17 **1.1.64**
    - The images work as in 1.1.63; the examples name the images of 1.1.64.

- 2026-12-17 **1.1.63**
    - Nextcloud no longer switches on maintenance mode while php-fpm serves. On a fresh installation of Nextcloud 34 and 35 the setup check «Mimetype migrations available» warns, and the setup checks that run beside php-fpm after every start ran `occ maintenance:repair --include-expensive` for it. That repair switches on maintenance mode until it ends, so some tens of seconds after the container was healthy `occ` answered «Nextcloud is in maintenance mode» and the login showed the maintenance page. The start now runs this check before php-fpm answers and, while it warns, the repair there; the setup checks beside php-fpm no longer run it.

- 2026-12-16 **1.1.62**
    - When a Talk call button takes no click, the failure of the media journey names whether the button is disabled, its title and label, the element in front of it, what Playwright measured on each attempt, and the first 2000 characters of the markup of its parent element. The worker also saves a full-page screenshot and the whole parent markup under `.test-results/media-fixture-*/artifacts/`; each capture waits at most 3 seconds. In the pipeline of 1.1.61, `talk.media.calls` on amd64 waited 120 seconds for the click on the visible call button of the first participant and reported only «Timeout 120000ms exceeded», because the failure kept the first line of Playwright's error and dropped its call log. The defect stays open in [BUGS.md](BUGS.md) until its cause is known and fixed.
    - A failed test job of the pipeline uploads the files under `.test-results/**/artifacts/`, such as the screenshot and the parent markup of a Talk call button, as the artifact `test-evidence-<architecture>-<job index>-<attempt>` of the run, kept 14 days, through the new input `test-evidence` of the shared workflow of `mwaeckerlin/scratch`; until now they stayed on the runner and were lost with it.

- 2026-12-16 **1.1.61**
    - The image switches the login method of its MySQL account itself. Set the root password of MySQL as `MYSQL_ROOT_PASSWORD` on `nextcloud-php-fpm` for one start: the start switches the account of Nextcloud, and the root account it logged in with, from `mysql_native_password` to `caching_sha2_password`, each with its unchanged password, before Nextcloud starts. The log names every switched account, says that `MYSQL_ROOT_PASSWORD` can be removed again, and, while MySQL 8.4 or later runs with `--mysql-native-password=ON`, when that option can be removed before MySQL 9. Other root accounts on the old method get the statement that switches them. MariaDB stays unchanged. The README section «Login method of the database account» gives the steps.
    - On MySQL 8.4 or later without `--mysql-native-password=ON`, a start whose account still uses `mysql_native_password` ends at once with exit code 1 and names the cause and the remedy. With `MYSQL_ROOT_PASSWORD` the start switches such an account only where the password in `config.php` is the password of the account. Until now it waited `WAIT_SECONDS_FOR_MYSQL`, 300 seconds by default, and then failed without naming the cause.
    - The warning about the old login method appears during the start, before Nextcloud starts, and names `MYSQL_ROOT_PASSWORD` beside the `ALTER USER`.
    - The pipeline runs the tests in nine test jobs per architecture; the new job runs the seven cases of the login method against MySQL 8.4 and MariaDB.

- 2026-12-15 **1.1.60**
    - The hourly check no longer builds `new-30` to `new-32`. It builds every branch a rule of `branch-tags` names, and the rule for `new-NN` still named 30 to 39, so after 1.1.59 the hourly check started the three old branches again and their failing runs held runners. The rule now names 33 to 39, and the branch test derives the built and the unbuilt lines from `create-branches.sh`, so the two cannot drift apart.

- 2026-12-15 **1.1.59**
    - A push to `new` builds only the current Nextcloud major version and its two predecessors, `new-33` to `new-35`. The lines 30 to 32 are no longer built; their last published images stay on Docker Hub. `create-branches.sh` starts at 33 and pins no PHP image anymore, so every generated line builds on the newest PHP its release accepts.

- 2026-12-15 **1.1.58**
    - The pipelines of the generated branches failed two tests that the branch `new` passes. On `new-34` (run 49489660077):
        - `example-tags.ExampleImageTags.test_real_example_matches_own_version` compared the examples with the tags of the branch `new`, while a generated branch carries its own, such as `-nc34-v1.1.57`. This had failed on every generated branch since 1.1.27. The test now takes the branch from the checkout.
        - The Talk case wrote its manual TURN server as an encrypted string. Talk 24 of Nextcloud 34 reads this setting without decryption, so it found no TURN server. The case now writes plain JSON there, as `talk-signaling.php` does; Talk 25 still gets its encrypted array.

- 2026-12-14 **1.1.57**
    - The pipeline of 1.1.56 failed in two test jobs per architecture, with no image defect. In the job up to `appapi.runtime.private-engine` the polling contract of the private engine failed with `KeyError: 'Networks'`: since 1.1.56 the poll starts the load of the deployment image, and the controlled Docker of the contract holds no network. The contract now counts only that an answering engine starts the load once and an engine that never answered starts none; the load has its own contract. In the e2e job, the case of the old row format restarted php-fpm and ended before php-fpm served again, so the next cases got `502` from nginx, which the full run had not shown. The case now waits until php-fpm is healthy, and for a result of the setup checks that this start writes, since the container log also holds those of earlier starts.
    - Each test job pulls its images and prepares its test images at the same time. In 1.1.56 these steps took 3 minutes one after the other, and the job of the two deployment tests took 16.2 minutes on arm64.

- 2026-12-14 **1.1.56**
    - `mwaeckerlin/nextcloud:appapi-harp` is published for amd64 and arm64 under all its tags, the version included. Until now the deploy script of each architecture pushed it under the plain tag `appapi-harp`, so the tag held only the architecture that pushed last, and no version tag existed. The workflow sets `compose-profiles: appapi` of the shared workflow (scratch 1.1.30), which builds, tests and joins it like the other images.
    - The published images are tested exactly as they are published: the tests run on the images the build pushed, and no longer on images built once more from the cache.
    - The pipeline publishes the images after eight test jobs per architecture that run in parallel, instead of after one test step of 47 minutes.

- 2026-12-14 **1.1.55**
    - New setting `OIDC_ALLOW_INSECURE_HTTP`: `1` lets the app `user_oidc` accept an OpenID Connect login over plain http, for a Nextcloud behind an ingress without TLS (`PROTOCOL: http`); `0` refuses it again, and unset keeps the saved setting. The start sets the app setting `allow_insecure_http` of `user_oidc` as a lazy boolean, the way `user_oidc` 8.13.0 reads it in `LoginController::isSecure()`, and logs a `warning:` line while it is on. A release of `user_oidc` without that setting gets nothing set, and the log names it. The README describes the trade-off. The suite `oidc` has a new case that runs Nextcloud on plain http: refused without the setting, login through Authentik to Files with it.
    - The pipeline of 1.1.54 passed all 456 tests on amd64 and arm64, and the runner still rejected the run: it compares the identities of the images it uses at the start and the end. Seven external images (`mariadb:latest`, `mysql:8.4`, `collabora/code`, `nats`, `axllent/mailpit`, `mwaeckerlin/redis`, `mwaeckerlin/smtp-relay`) were pulled only during the run, so the runner reported a changed runtime. The workflow now pulls them before the tests, as it already did for `curlimages/curl` and `python`. The runner names these images in one list, and the workflow contract checks that the workflow pulls exactly these images.

- 2026-12-14 **1.1.54**
    - `appapi.runtime.legacy-test-deploy` failed with `cURL error 8: Invalid status line` at the container creation because of the observer of the test. Right before the creation, AppAPI sends `HEAD /_ping` without an API version (`DockerActions::isPodman`). The observer forwarded only versioned paths, answered this request with 404 and wrote the JSON body of that answer although the request was `HEAD`. AppAPI sent the creation over the same kept-alive connection and read the remaining body as the status line of its answer. The observer now forwards `/_ping` to the engine and writes no body for any answer to `HEAD`. A new binding contract case sends both request pairs over one connection.
    - The VM of the AppAPI runtime test gets 2048MB of memory instead of 1280MB: QEMU needed 1.29GB during the pull of the deployment image, and the kernel stopped it at the limit. A failed guest check names the time, the load of the host, the Docker state of the VM and the observer, and log lines with their times.

- 2026-12-10 **1.1.53**
    - The pipeline of 1.1.52 passed 454 of 455 tests on both architectures and failed `appapi.runtime.legacy-test-deploy` again, now with the log of the observer in its error: the engine answered the container creation with 201, and AppAPI still reported `cURL error 8: Invalid status line` for it; the observer then failed writing the answer with a broken pipe, so AppAPI closed the connection after reading the head of the answer or bytes that precede it. A local keep-alive sequence with curl 8.18 (200, 201, 404 and chunked answers) could not reproduce it. The observer now answers every legacy request on a connection of its own (`Connection: close`), so no earlier answer can precede a status line, and it logs the request headers, the engine headers and the first bytes it sends to AppAPI.

- 2026-12-10 **1.1.52**
    - The pipeline of 1.1.51 passed 451 of 452 tests on both architectures. `appapi.runtime.legacy-test-deploy` got past the volume creation of the legacy daemon through the engine of the guest and failed at `POST /v1.44/containers/create` with `cURL error 8: Invalid status line` from `observer:8088`, two seconds after the request. The observer answered an engine response without a length, such as the 204 of a container removal, with `Transfer-Encoding: chunked` and a terminating chunk `0\r\n\r\n`; on the connection that AppAPI reuses, the next request (the container creation) received those bytes as its status line. A local keep-alive sequence with curl 8.18 and only 200 and 201 answers could not show it. The observer sends no length header and no body after a 204 or 304 answer, and `tests/appapi_binding_contract.py` checks it. The observer also answers a failure of the engine request with a complete `502` and its cause, and writes each forwarded request and its status into its log; a failed Test Deploy start carries the evidence of the guest (the logs of the VM and of the observer) in its error.

- 2026-12-10 **1.1.51**
    - The pipeline of 1.1.50 passed 451 of 452 tests on amd64 and arm64, among them `appapi.runtime.actual-test-deploy`, and failed `appapi.runtime.legacy-test-deploy`: the legacy daemon type of AppAPI sends `POST /v1.44/volumes/create`, which the observer forwarded to the engine route of HaRP, and HaRP answered `403 Request forbidden by administrative rules`, because `docker_engine_backend` of its `haproxy.cfg.template` allows only inspection, logs and image pulls and ends with `http-request deny`. The legacy daemon reaches the engine of the private guest as a Docker Socket Proxy does: `guest-init` lets `dockerd` listen on `tcp://0.0.0.0:2375` too, `vm-launch.py` forwards that port of the VM container, and `observer.py` forwards the authenticated request to `legacy-engine:2375`. The native test deploy keeps the HaRP route and the FRP tunnel. `dockerd` on port 2375 has no TLS and no credentials, so the port stays inside the fixture network: no `ports` entry publishes it on the host, only the observer, which checks the Basic credentials of the legacy daemon before it forwards, is published on `127.0.0.1`, and `tests/appapi_binding_contract.py` fails when a `ports` or `expose` entry of the VM service, an `EXPOSE` of its Dockerfile or a published port 2375 appears.

- 2026-12-10 **1.1.50**
    - The pipeline of 1.1.49 passed `appapi.runtime.actual-test-deploy` on arm64, the case that failed in 1.1.46 at the 60 seconds of HaRP, and the network step of `appapi.runtime.legacy-test-deploy`. The case then failed in `tests/appapi/vm-launch.py`: QEMU lists the forward of the selected ExApp port as `TCP[HOST_FORWARD] 37 * 23000 10.0.2.15 23000`, and the check expected the source address `0.0.0.0`. The check accepts `*` as well, and `tests/appapi_binding_contract.py` uses the QEMU output format of the pipeline.
    - A failed callback configuration of the private guest in `appapi.runtime.actual-test-deploy` now reports the guest-state receipt, the ends of the logs of the private VM and of the observer, and `MemAvailable` of the host; a failed media journey reports `MemAvailable` of the host.

- 2026-12-10 **1.1.49**
    - The pipeline of 1.1.48 passed both deployment cases of the native test deploy and failed `appapi.runtime.legacy-test-deploy` with `docker network connect --ip` answering `Address already in use` for the first free address of the subnet. The selected callback address of the legacy deployment now comes from the top of the subnet (`10.201.<n>.254` downwards) while Docker assigns from the bottom, and `tests/appapi_binding_contract.py` expects it.

- 2026-12-10 **1.1.48**
    - The pipeline of 1.1.47 passed `appapi.runtime.actual-test-deploy` on amd64, the case that failed in 1.1.46, and failed the next case, `appapi.runtime.legacy-test-deploy`: `docker network connect --ip` answered `user specified IP address is supported only when connecting to networks with user configured subnets`. The network `fixture` of the AppAPI runtime test now has a subnet `10.201.<n>.0/24`, derived from the owner of the run, and `tests/appapi_binding_contract.py` checks it.

- 2026-12-03 **1.1.47**
    - The engine of the private AppAPI VM uses the storage driver overlay2 (vfs only where the guest kernel has no overlayfs) and logs it as `APPAPI_GUEST_STORAGE`. The pipeline of 1.1.46 on arm64 ended the deployment test in a 504 of HaRP after 63 seconds, `Timeout communicating with Docker Engine for container creation`, although the pull had ended: HaRP waits a fixed 60 seconds for the creation of a container (`haproxy_agent.py` of `nextcloud/HaRP`, no setting), and the driver vfs copies the whole PyTorch image into the writable layer of every container. `tests/appapi_binding_contract.py` checks the driver selection of `tests/appapi/guest-init`, and `tests/appapi/build-initramfs.py` refuses guest modules without `overlay.ko*`, so the guest cannot fall back to vfs unnoticed.
    - The start of the ExApp of the deployment test is allowed 20 minutes in place of 10: the pipeline of 1.1.45 measured 8 minutes for the pull of its image on amd64 and 1.1 to 1.7 times the duration of every phase that runs in the emulated guest on arm64, and no run has measured the start of the ExApp. `TESTS.md` holds the measured durations and the limits: the 360 minutes of the job cover the worst case of about 112 minutes three times, and the wait of up to 40 minutes for the pull covers the estimated 14 minutes on arm64 more than 1.5 times.

- 2026-12-03 **1.1.46**
    - The pipeline of 1.1.45 passed every Talk case, the media cases and the TURN cases included, and the data disk of the private AppAPI VM: it showed 16337788 KiB and 9.1 GB used when the deployment test failed, never full. The test ended in a 504 of HaRP after 8 minutes, `Timeout during container creation for 'nc_app_test-deploy'`, while the guest still pulled the PyTorch image of the deployment test. The guest now starts that pull with its start (`APPAPI_GUEST_PULL=ready` or `failed` in its log), and the deployment test waits up to 40 minutes for the end of the pull before it asks for the container.

- 2026-12-03 **1.1.45**
    - The pipeline of 1.1.44 passed `talk.media.calls` (the wait now polls), and the measured causes of the other failures are fixed.
    - The end-to-end fixture reserves 301 relay ports for coturn in place of 41. Chrome asks the TURN server for a relay from every address of the host, which the log of the pipeline shows as 20 refusals with error 508 on one peer connection, and a call opens 4 peer connections: `talk.media.calls`, which now runs its 60 seconds, left the following cases `talk.turn.udp`, `talk.turn.tcp` and `talk.media.relay-calls` without a free port («create_relay_ioa_sockets: no available ports»).
    - The data disk of the engine of the private AppAPI VM is formatted by `vm-launch.py` with `mke2fs` (package `e2fsprogs` in the image of the VM), because the guest has no `mkfs.ext4`: the pipeline of 1.1.44 printed «mkfs.ext4: not found» and «mounting /dev/vdb on /var/lib/docker failed: Invalid argument», so the engine used the 2GiB root disk again.

- 2026-12-03 **1.1.44**
    - The Talk media worker waits for the media before it measures. `page.wait_for_function` with an async function ended after its first evaluation, because the promise the function returns is truthy, so `audible` measured a moment after the join. The events of the pipeline of 1.1.43 show it: no peer connection of the failing participants closed or failed, and the participant that was measured last had the audio of 0.3 seconds on its subscriber and no video (`talk.media.calls`), or nothing at all (`talk.media.relay-calls`). The worker now polls the statistics every 0.5 seconds until audio and video arrived or the deadline passes, and returns the measurement that showed it.
    - The engine of the private AppAPI VM keeps its layers on a disk of its own, a sparse file of 16GiB (`APPAPI_VM_DISK_GIB`) as the second virtio disk, which the guest formats once and mounts at `/var/lib/docker`. The pipeline of 1.1.43 showed that the growth of the root disk in place left the file system at 1992552 KiB, the 2GiB of before, and the pull of the PyTorch image of the deployment test still ended in «no space left on device». The readings of `APPAPI_GUEST_DISK` now belong to the disk of the engine, and the failure message names the first and the last of them.

- 2026-12-03 **1.1.43**
    - The private VM of the AppAPI test prints the size, used and free kilobytes of its root file system at its start and every 15 seconds, and the failure of the deployment test lists these lines with the result of the resize: the pipeline of 1.1.42 still ended with «no space left on device» while the guest extracted the PyTorch image, although its disk file was made 16GiB, and the log of the VM kept no word of the resize.
    - The Talk media journeys name the cause of a call that delivered media and then reported none (`talk.media.calls` of the pipeline of 1.1.41: participant 2 passed the wait for audio and video, and the measurement after it showed zeros, so its peer connections were gone or replaced; the test is unchanged). The page records every creation, state change (`connectionstatechange`, `iceconnectionstatechange`, `icegatheringstatechange`, `icecandidateerror`) and close of a peer connection with its time. The failure message names the connection and ICE state of every peer connection of the page, its selected candidate pair with type, protocol and address, the media it carries and these events, and it prints the measurement of every participant, not only the failing one.

- 2026-12-03 **1.1.42**
    - The end-to-end fixture reserves the 41 relay ports of the default range for coturn in place of 9. The log of the pipeline of 1.1.41 named the cause of the failed TURN cases: coturn answered the allocation with error 508, insufficient capacity, and logged «create_relay_ioa_sockets: no available ports», because the allocations of the media journeys held the 9 ports. The cases `talk.turn.udp`, `talk.turn.tcp` and `talk.media.relay-calls` depend on it.
    - The private VM of the AppAPI test grows its disk from 2GiB to 16GiB (`APPAPI_VM_DISK_GIB`) when it starts: the guest engine stores every layer in full (storage driver vfs) and ran out of space while it extracted `ghcr.io/nextcloud/test-deploy:release`, which holds PyTorch («no space left on device»); the missing image then ended in the 404 of HaRP and the HTTP 500 of the deployment test.

- 2026-12-03 **1.1.41**
    - The build argument `PHP_FPM_IMAGE` of `php-fpm/docker-compose.yml` is a mapping without a value in place of a list entry: the list form stopped the end-to-end fixture, which writes the rendered configuration again, with «build.args must be a mapping» (pipeline of 1.1.40, after the build had passed)

- 2026-12-03 **1.1.40**
    - The PHP image of php-fpm follows the Nextcloud release: `scripts/php-image.py` reads the PHP range from `lib/versioncheck.php` of the release and picks the newest published `mwaeckerlin/php-fpm:<x.y>` below the first refused PHP version, which is 8.5 for the current release, because `mwaeckerlin/php-fpm` now carries PHP 8.6 and the signing of the release stopped with «not compatible with PHP>=8.6» (the build of 1.1.39). It runs as `pre-build` of the shared workflow and in `npm run build`; the pins of `new-30` to `new-32` stay.

- 2026-12-03 **1.1.39**
    - A refused authenticated TURN allocation names the ERROR-CODE of the answer, and a failed TURN case adds the end of the log of the TURN service.
    - A media journey without a decoded or audible stream names the participant and the measurements that were not positive.
    - A failed deployment test of AppAPI adds the answer of the Docker engine of the private VM to a pull of the test image.
    - `npm run test:talk-appapi` runs the end-to-end cases from the AppAPI runtime to the deployment tests in one journal.

- 2026-12-01 **1.1.38**
    - The media browser runs in the new headless mode of the full Chromium, because Talk showed "No audio" with the headless shell; a call without a button for the video lists all visible buttons and the media devices of the page.
    - The Docker engine of the private test VM writes its log to the console of the VM. A failed AppAPI call of the deployment test reports the end of the logs of the VM and of HaRP, because the engine answered that it could not create the container of the deployment test.

- 2026-12-01 **1.1.37**
    - The Janus journey retries the join of the subscriber while Janus answers code 428, no such feed, because the room lists the feed only after the media connection of the publisher is up.
    - The Talk call journey accepts the current names of the video buttons and lists the buttons of the page when none switches the video off.
    - A failed AppAPI endpoint call of the deployment test reports the warnings and errors of `nextcloud.log`.

- 2026-12-01 **1.1.36**
    - The media browser presents itself as a regular Chrome, because Talk reports the headless browser as unsupported and covers the call button with that message; it also allows pages to reach the Janus address of the local network, and a failed Janus journey reports the console of the browser.
    - The first-run dialog of the office journey is addressed by its role as in the other journeys.
    - The requests to the AppAPI endpoints of the actual deployment test wait up to 5 minutes, 15 minutes for the deployment test itself, because the Docker engine runs in a software-emulated guest; a request that does not answer names its path and the log of Nextcloud.

- 2026-12-01 **1.1.35**
    - The setup check filter of the end-to-end run waives an error of an allowed class only when the allowed entry names a text the description contains, as for the HTTPS error of the plain http test access; an entry without a text still waives warnings only. Two contract cases cover both.
    - The media browser starts without shared memory use, the Janus connection failure reports its attempts, and a failed AppAPI endpoint call reports its answer.

- 2026-12-01 **1.1.34**
    - A failing removal of the temporary settings file of the end-to-end run turns a green run red; a contract test runs the real cleanup and finish functions of the script for this.
    - The administration pages check in the shared browser takes its allowed texts from the script: the HTTPS and HSTS warnings of the plain http access and the MariaDB version warning accepted for `mariadb:latest`. The setup context for the overview is captured in the section before them.
    - The Janus journey retries its WebSocket connection every 5 seconds; a covered call button names the error message of Talk in the failure.
    - The test VM creates the account of `dnsmasq`, because the package scripts do not run for the guest, and reports a `dnsmasq` that stopped at its start.
    - The cleanup of the image rollup accepts the records of the office selector tests.

- 2026-12-01 **1.1.33**
    - The end-to-end run keeps its stack between its sections again: the exit handler of 1.1.32 was installed in every section and removed the stack after the first one. A contract test fails when a section installs an exit trap.
    - The OpenID Connect test stack and all its services, volumes and networks carry the owner label of the checkout; its port forwarder runs as a non-root user.
    - The message of a failed image rollup cleanup names the owner of the record.

- 2026-12-01 **1.1.32**
    - The end-to-end stack of a checkout carries the label `nextcloud.e2e-owner` (8 hex digits of the hash of the checkout path) on every service, volume and network, beside the attribution of the queue. The stack is removed only after its containers, volumes and networks were listed, by project label and by name prefix, and every one of them carries exactly that owner; a missing, foreign or mixed owner or a failing listing keeps the stack and fails the run. A failing cleanup turns a green run red, and one command of a stack runs at a time under a lock.
    - The browser and media test images carry the hash of the checkout path in their tags, so another checkout cannot replace the image a run tests with.
    - The runner tests use the scratchpad of the running user instead of a fixed path.
    - The test VM starts `dockerd` again: its start line had lost the space before `--host` in 1.1.31.
    - The Janus journey retries the WebSocket connection until its deadline, because Janus opens the transport after its plugins; the media and OpenID Connect journeys close a first-run dialog that ignores Escape through its close route.
    - The OpenID Connect test stack serves both names on port 443 through a TCP forwarder in front of the reverse proxy, which delivers the Host header without a port, so Authentik issues addresses without a port.

- 2026-12-01 **1.1.31**
    - The first complete pipeline run of the regression exposed test defects, which this version corrects: the admin overview check accepts the warning about a MariaDB newer than the check supports for the unpinned image `mariadb:latest` only, and the browser check of the administration pages allows the HTTPS and HSTS warnings of the plain http test access; the runner contract no longer names a fixed scratchpad path or leaves a constant out of the extracted binder; the Redis locking check reads the last line of the `occ` output; the media and OpenID Connect journeys close the first-run dialog by its role; the cleanup of the OpenID Connect fixture needs no image list; the test VM starts with an explicit `PATH`; a failed Janus or Authentik start reports the end of the container logs.

- 2026-12-01 **1.1.30**
    - The AppAPI test VM image builds on an arm64 runner: the guest packages `dnsmasq` and `mkinitfs` are unpacked from the build stage of the host architecture instead of running `apk` inside the amd64 guest, which failed there with an exec format error.

- 2026-12-01 **1.1.29**
    - A push never cancels a run that a person started by hand

- 2026-12-01 **1.1.28**
    - A push cancels the running pipeline of an earlier commit of the same branch

- 2026-12-01 **1.1.27**
    - Nextcloud can offer a login with an OpenID Connect identity provider beside the normal login, or as the only login with the login form kept at `login?direct=1`; the provider, its client secret file, user ID mode and group provisioning are set by variables and apply at the next start.
    - Local setup instructions create the credentials file with private permissions and distinguish Compose secret files from Swarm secrets and the existing installation paths.
    - The standard deployment includes the complete Talk backend, with media forwarding and authenticated TURN relay; the operating instructions cover public addresses, NAT and firewall rules.
    - The HTTPS example includes Redis for file locking and Client Push, and its image versions follow the project version and Nextcloud branch automatically.
    - External apps can use an optional HaRP deployment with persistent certificates and explicit local Docker access or a remote engine through an authenticated TLS tunnel.
    - The PHP build patches shipped AppAPI command dispatch before signing: literal PHP CLI arguments preserve its asynchronous or synchronous behavior without requiring a shell; synchronous commands collect stdout and stderr together.
    - The bootstrap reaps registered background processes while preserving synchronous command exit codes and complete stdout and stderr. Derived PHP entrypoints can register their own background processes.
    - Administration browser checks detect the warning and error entries of Nextcloud 35 alongside earlier markup.
    - The Talk media image includes the libraries required by its WebSocket transport and VideoRoom plugin.
    - TURN registration supports the typed array settings of current Talk releases while retaining earlier JSON settings and manually configured servers.
    - Every deployment follows MariaDB latest, including the Nextcloud version branches.
    - Product, browser and private-VM builds explicitly refresh their upstream base images. Derived test images retain their current locally built bases, and unchanged counterparts remain reusable.
    - Runtime tests retain completed results across waits and image replacements, keep bounded startup deadlines and report a failed private VM immediately. Waiting for a machine slot preserves the result of its own admission check.
    - The private AppAPI VM builds its early Ext4 drivers from the module tree matching the actual netboot kernel and reports an initramfs recovery shell immediately. Missing-VM fallback builds retain the upstream refresh policy.
    - Office browser tests verify the recorded source, upstream refresh policy and actual prepared image together.
    - External-app runtime tests exercise modern HaRP and earlier BasicAuth clients through the same private Docker Engine, including the actual assigned app port, callback, container state and removal. Process tests observe asynchronous child completion while preserving synchronous exit and output checks.
    - Publication checks require the current Nextcloud major version and at least its two predecessors while retaining the existing older lines.
    - Publication prepares recorded product builds and the runtime test images before running the full regression on each architecture, and cleans up the same isolated runtime after success or failure.
    - General HTTP and WebSocket test clients use the latest Curl and Python images, prepared before runtime capture in local and publication tests. The historical MySQL 8.4 authentication-migration fixture retains its actual older mechanism.
    - Workflow test fixtures reject protected environment settings, secret directories and private key files before reading them, including symbolic links inside the project and session scratchpad.
    - The architecture of the images, their stack and their branches is documented in `ARCHITECTURE.md`, with diagrams
    - The README names the volumes, networks and version of `docker-compose.yml`, and its example stack is the same as that file, with Redis and the push server
    - The README names arm64 beside amd64 for the legacy image, which `master` builds for both since its version 1.0.7

- 2026-11-01 **1.1.26**
    - The names without `nc`, `nginx-30` to `nginx-35`, `php-fpm-30` to `php-fpm-35` and `notify-push-30` to `notify-push-35`, are published by `new-30` to `new-35` once more, as the same build as `nginx-nc30` and the others: `php-fpm-30` to `php-fpm-32` carried PHP 8.5.9 of September and now carry the patched PHP 8.3 and 8.4, and every name receives each rebuild.

- 2026-10-31 **1.1.25**
    - The test of Nextcloud 31 converts an office file to a preview itself, so the error richdocuments 31 writes into the log on every such preview appears on every run; the warning «Errors in the log» counts as known only while every error in the log is that one, and the test prints the entries it found.

- 2026-10-31 **1.1.24**
    - The test of the administration pages accepts the note «The version you are running is not maintained anymore», which the update server of Nextcloud gives Nextcloud 30 and 31; the images of 30 and 31 are published with it.

- 2026-10-31 **1.1.23**
    - The office test of Nextcloud 30 and 31 closes the first-run wizard right after the login with Escape, as its own close button is hidden; 1.1.22 looked for that button after Collabora had taken the keyboard focus, and the wizard stayed open.

- 2026-10-31 **1.1.22**
    - A new installation enables the shipped app `twofactor_totp`, as Nextcloud does from 33 on, so the admin overview of Nextcloud 30 to 32 no longer warns that no second factor provider is available; two-factor authentication stays optional.
    - The office test of Nextcloud 30 and 31 closes the first-run wizard, which covers the page at the first login, before it types into the document.

- 2026-10-31 **1.1.21**
    - Nextcloud 30 to 32 apply the WOPI addresses and the WOPI allowlist of Nextcloud Office at the start, so the admin overview no longer warns about a missing allowlist: the start confirmed the change with an option of `occ` that exists from Nextcloud 33 on, and Nextcloud 30 to 32 set nothing.
    - The test of Nextcloud 30 and 31 checks the integrity of every signed app one by one: `occ integrity:check-app --all` exists from Nextcloud 32 on and stopped the test of 1.1.20.

- 2026-10-31 **1.1.20**
    - Nextcloud 30 to 32 convert tables in an old row format at the start: the conversion read its list of tables with a call Nextcloud has from 33 on, stopped with an error, and the admin overview then warned about that error in the log.

- 2026-10-31 **1.1.19**
    - Nextcloud 30 and 31 convert tables in an old row format at the start as well; the conversion asked Nextcloud for a name of MariaDB that it knows from Nextcloud 32 on and stopped there.

- 2026-10-31 **1.1.18**
    - `nginx-nc30` to `nginx-nc32` and `php-fpm-nc30` to `php-fpm-nc32` are published: the test of 1.1.17 expected `fatal_error_backtraces` locked off in the pool, a setting PHP has from 8.5 on only, and stopped Nextcloud 30 to 32 before publication.

- 2026-10-31 **1.1.17**
    - Nextcloud 30, 31 and 32 are built, tested and published again, as `nginx-nc30`, `php-fpm-nc30` and `notify-push-nc30` to the same for 32: Nextcloud 30 on PHP 8.3, 31 and 32 on PHP 8.4, the releases of 21 October 2026 that fix CVE-2026-109618 and CVE-2026-109619. The tags `php-fpm-30` to `php-fpm-32` of September carried PHP 8.5.9, on which Nextcloud 30 to 32 never started; they stay published as they were.
    - The compose setup of Nextcloud 30 and 31 runs MariaDB 11.4, the newest they support.

- 2026-10-31 **1.1.16**
    - The workflow and the branch contract name the legacy branches `13` to `35` as built, as on `master`, where they now get the PHP fixes of Ubuntu; the images of this branch are unchanged.

- 2026-10-26 **1.1.15**
    - Every published version carries a leading `v`, and the images of a Nextcloud major version carry `nc` before it: branch `new-35` publishes `nginx-nc35`, `nginx-nc35-v1.1.15` and both with the date, branch `new` `nginx`, `nginx-v1.1.15` and both with the date, `master` `latest`, `v1.0.1` and both with the date. The tags `nginx-35`, `nginx-35-1.1.14` and their like stay published and are no longer rebuilt.
    - A push to `new` rebuilds `new-33` to `new-35` from the pushed commit, so every Nextcloud major version publishes the version just pushed; until now only the hourly check started them, with the code of their last regeneration.
    - The examples pin the version of the images without the Nextcloud major version: `mwaeckerlin/nextcloud:nginx-v1.1.15` and `php-fpm-v1.1.15`.

- 2026-10-24 **1.1.14**
    - The image `mwaeckerlin/nextcloud:notify-push` is published: `npm run deploy` left it out, so the workflow found it under no architecture tag and stopped before it published the image.

- 2026-10-24 **1.1.13**
    - The compose setup and the example run MariaDB 11.8, the newest version Nextcloud 33 to 35 support; the tag `mariadb` without a version now delivers MariaDB 13, about which the admin overview warns.

- 2026-10-24 **1.1.12**
    - The image test against MySQL 8.4 waits until the server answers over TCP; it went on while the temporary server of the MySQL start answered on its socket only, and failed on the arm64 runner.
    - The browser test of Collabora skips the onboarding tour that newer releases of Collabora show over the document.

- 2026-10-24 **1.1.11**
    - The images are rebuilt in an hourly check once a parent image or a download changed or the image is a week old, instead of once a week.
    - Tables still in `ROW_FORMAT=COMPACT` from an old installation are converted to `DYNAMIC` once per start, online, beside php-fpm; `occ db:add-missing-indices` runs there once more, because the run of the start left an index of an app missing.
    - Both images keep `apps/settings/js/map-test.js.map`: `nginx` serves it, and `php-fpm` needs it to build its address, so the source map check of the admin overview passes.
    - The start creates `appdata/theming/global` before the first background job: on a fresh installation the job `MigrateBackgroundImages` of Nextcloud failed on the missing folder, and the admin overview reported an error in the log.
    - The compose setup starts MariaDB with `--innodb-log-file-size=256M`, which the database checks of the admin overview ask for.
    - The image `php-fpm` builds on `mwaeckerlin/php-fpm` 1.2.11: OPcache keeps 32 MB for interned strings, `OPCACHE_INTERNED_STRINGS_BUFFER` and `OPCACHE_MEMORY_CONSUMPTION` set other sizes, and PHP loads the extension `redis`.
    - Every php-fpm container has a server ID; `SERVER_ID` now sets the key `serverid` Nextcloud reads, it set `server_id` before, which Nextcloud ignores.
    - The setup checks of the admin overview reach `nginx` from inside the container as `nextcloud-nginx:8080`.
    - The tests run every setup check of the admin overview and fail on its errors and warnings; the README lists what the administrator sets up outside the images.
    - On MySQL every start warns while the account of Nextcloud logs in with `mysql_native_password`, which MySQL 9 removes, and names the `ALTER USER` that switches it to `caching_sha2_password`.
    - Once per start the setup checks run beside php-fpm, repair what an `occ` command repairs and write what remains into the container log.
    - Nextcloud writes its log again to `/app/data/nextcloud.log`, readable under Administration settings › Logging; every line also reaches the container log, and the file is emptied at `LOG_MAX_SIZE` (default 100M) without leaving a rotated copy.
    - Nextcloud reads the client address from `X-Forwarded-For` of the proxies in `TRUSTED_PROXIES`, by default the private networks of Docker.
    - With `REDIS_HOST` Nextcloud locks files and shares its cache in Redis; the compose setup runs `mwaeckerlin/redis`.
    - New image `mwaeckerlin/nextcloud:notify-push`, the push server of Client Push; with `NOTIFY_PUSH_HOST` the start installs the app `notify_push`, and `nginx` forwards `/push/` to the push server.
    - `docker-compose.talk.yml` adds the Talk high-performance backend, a signaling server and NATS; with `TALK_SIGNALING_HOST` the start installs Talk and registers the server, and `nginx` forwards `/standalone-signaling/` to it.
    - `nginx` serves `.wasm`, `.tflite` and `.webp` files of apps directly.
    - PHP declares `exec`, `shell_exec`, `system` and `passthru` off, from `mwaeckerlin/php-fpm` 1.2.12, as fits an image without a shell; reported as available, they made Nextcloud log «exec(): Unable to fork» and Talk report an incompatible Apache configuration.
    - Collabora is the only office app: the start disables ONLYOFFICE where an earlier installation enabled it, because both claim the same file types.
    - Nextcloud Office allows WOPI requests only from the private networks of Docker, or from `OFFICE_WOPI_ALLOWLIST`; an empty variable removed the allowlist before, and Nextcloud Office warned that any host could fetch documents.
    - A browser test opens the administration pages Overview, Basic settings, Nextcloud Office, Talk and Logging and fails on every warning and error they show.

- 2026-10-23 **1.1.10**
    - The image `nginx` starts without `php-fpm` and Collabora and answers 502 until they are there; in a Docker Swarm it died at the start while their names were not yet in the DNS.
    - The image `php-fpm` waits for the database before it decides between installation and upgrade, so a database that starts together with it no longer skips the upgrade.
    - The start no longer hangs when an `occ` command writes much to stderr, and it shows every step with the output of `occ` as it comes and the time the step took.
    - The health check of the image `php-fpm` gives a start of up to 60 minutes, enough for a long upgrade, checks every 5 seconds during it, so a quick start is healthy within seconds, and marks the container unhealthy after six failed checks, one every 10 seconds with a timeout of 5 seconds, instead of the two hours and five minutes of the legacy image.
    - Nextcloud logs to the container log only, also where a `logfile` of the legacy image stands in `config.php`, and the image no longer carries the empty `data/nextcloud.log` its build left behind, which every new data volume took over; `LOGLEVEL` overrides a saved debug level.
    - The image `php-fpm` is tested for `session.upload_progress.enabled` and `fatal_error_backtraces` locked off (CVE-2026-109619).

- 2026-10-22 **1.1.9**
    - The image `php-fpm` builds on `mwaeckerlin/php-fpm` 1.2.10, which takes its PHP limits from variables; in this image `UPLOAD_MAX_FILESIZE`, `MAX_INPUT_TIME` and `MAX_REQUEST_WORKERS` keep setting `post_max_size`, `max_execution_time` and `pm.max_children`, as in the legacy image.

- 2026-10-22 **1.1.8**
    - The image `php-fpm` builds on `mwaeckerlin/php-fpm` 1.2.9: its health check uses the FastCGI client of the base image, and `occ` runs without the warning about the missing `pcntl`.

- 2026-10-22 **1.1.7**
    - The image `nginx` leaves out the source maps of the JavaScript bundles and the sample files of new users, which no browser requests: about 300M less.
    - The image `php-fpm` leaves out the source maps and keeps JavaScript and CSS as empty files. The build signs the release again with a CA of its own beside the Nextcloud CA, so the integrity check stays active and passes.
    - The mail server, the phone region, the maintenance window and the log level saved under Administration settings, or by the legacy image, take effect again; the image sets `smtp-relay:25` and its other defaults only where nothing is saved. An external mail server with login is also set by `MAIL_SMTPHOST`, `MAIL_SMTPPORT`, `MAIL_SMTPSECURE`, `MAIL_SMTPNAME` and the secret `nextcloud_smtp_password`, which take precedence.
    - The tests open a document in Collabora in a real browser, edit and save it.
    - The development `docker-compose.yml` takes its host port from `NEXTCLOUD_HTTP_PORT` (default `8824`), for nginx and Collabora alike.
    - The unused files `php-fpm/99-nextcloud.ini` and `php-fpm/fpm.conf` are gone; the variables set the PHP limits, and further PHP settings go into a mounted `.ini` file.

- 2026-10-21 **1.1.6**
    - The images `nginx` and `php-fpm` take the variables of the legacy image again, with the same names and defaults: `UPLOAD_MAX_FILESIZE` (8G), `MEMORY_LIMIT` (1000M), `MAX_INPUT_TIME` (3600, also the timeout of `nginx`), `MAX_REQUEST_WORKERS` (100), `WAIT_SECONDS_FOR_MYSQL` (300), `URL` beside `HOST`, and `MYSQL_ENV_MYSQL_*`. `HOST` is empty by default, so `URL` takes effect.
    - The image `php-fpm` reports its health to Docker without any configuration, as the legacy image does: healthy once it answers requests, Nextcloud is installed, not in maintenance mode and needs no database upgrade. `nginx` starts only once `php-fpm` is healthy.
    - At most 100 PHP processes run at the same time by default, up from 50.
    - Every start of the image `php-fpm` upgrades and repairs an installed Nextcloud, as the legacy image does, and background jobs run by cron every 15 minutes with a daily file scan.
    - `/var/www/nextcloud`, the directory of the legacy image, leads to `/app`, so a `config.php` and the `data` and `config` volumes of the legacy image keep their paths.
    - The unattended installation waits for the database: a refused connection no longer counts as a completed installation.

- 2026-10-21 **1.1.5**
    - The WebSocket example of the documentation names a neutral app `myapp`

- 2026-10-21 **1.1.4**
    - The PHP CLI that installs and upgrades Nextcloud comes from `mwaeckerlin/php-fpm` 1.2.6, which builds on the official PHP image; the image no longer copies the CLI of the Alpine PHP packages, which found no modules on the new base

- 2026-10-03 **1.1.3**
    - The images `nginx-30` to `nginx-32` and `php-fpm-30` to `php-fpm-32` are no longer rebuilt: Nextcloud 30 to 32 refuse PHP 8.5, the only PHP of the base image, so these tags never installed. Their published tags stay; the legacy tags `30` to `35` remain the upgrade path for Nextcloud 30 to 32.

- 2026-10-02 **1.1.2**
    - Every image is also published with the day of its build and with the version, so a rebuild stays addressable, e.g. `nginx-33-1.1.2-20261002`.
    - Images are built and published for amd64 and arm64, on every change and every Monday for the security fixes of the base images.
    - The test of a version branch checks that its image carries exactly that Nextcloud major version.
    - The documentation explains how the number of PHP processes and the connection limit of the database work together, and how to raise the limit without giving Nextcloud the root password of the database.

- 2026-09-23 **1.1.1**
    - Version branches are created up to Nextcloud 35.

- 2026-07-23 **1.1.0**
    - Office (Collabora) app installation is reliable on slow connections: the app-store fetch timeout is configurable (`APPSTORE_TIMEOUT`, default 600 s — the ~12 MB store index used to abort at the 120 s default), a previously failed fetch no longer blocks the retry, and install/enable failures now log their real error output.
    - The shipped images are pinned headless by a new image-contract test (`npm test` runs it before the end-to-end suite).
    - The end-to-end suite no longer dies silently on a start-up race: it waits for the office WOPI configuration to appear (app enabled does not yet mean configured) and dumps the bootstrap log when it never does.

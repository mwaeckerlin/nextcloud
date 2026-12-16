#!/usr/bin/env bash
# One test job of the pipeline: the job `test` of the shared workflow pulled the images the job build pushed under
# their compose names. This script records them, pulls the runtime images, prepares the test images and runs the
# range of the runner given as arguments, such as `--from oidc.contract.start-step --to oidc.second-login-reuses-user`;
# the runner adds the prerequisites of the range. The runtime cleanup runs after every outcome.
set -e
# the workflow sets the profile `appapi` for its own compose calls; the stacks of the tests choose their profiles
unset COMPOSE_PROFILES
cleanup() {
  result=$?
  trap - EXIT
  set +e
  npm run test:runtime:cleanup -- --journal .test-results/ci.json
  cleanup_result=$?
  if [ "$result" -ne 0 ]; then
    exit "$result"
  fi
  exit "$cleanup_result"
}
trap cleanup EXIT
npm run build -- --pulled
# every external image that `runtime_identity` of tests/regression.py inspects is pulled before the run: one
# pulled during the run counts as a changed runtime, and the runner rejects the whole run. The pulls and the
# preparation of the test images, which uses none of these images, run at the same time; the range starts after
# all of them ended, and the first of them that failed, in this order, gives the exit code.
pids=()
steps=()
start() {
  steps+=("$1")
  shift
  "$@" &
  pids+=("$!")
}
start curlimages/curl:latest docker pull curlimages/curl:latest
start python:latest docker pull python:latest
start mariadb:latest docker pull mariadb:latest
start mysql:8.4 docker pull mysql:8.4
start collabora/code docker pull collabora/code
start nats docker pull nats
start axllent/mailpit docker pull axllent/mailpit
start mwaeckerlin/redis docker pull mwaeckerlin/redis
start mwaeckerlin/smtp-relay docker pull mwaeckerlin/smtp-relay
start mwaeckerlin/allow-write-access docker pull mwaeckerlin/allow-write-access
# the guest of the AppAPI runtime test emulates x86_64 on every runner and receives this image from the host
start ghcr.io/nextcloud/test-deploy:release docker pull --platform linux/amd64 ghcr.io/nextcloud/test-deploy:release
start test:runtime:prepare npm run test:runtime:prepare -- --journal .test-results/ci.json
failed=0
for index in "${!pids[@]}"; do
  wait "${pids[$index]}" || {
    code=$?
    # the outputs of the parallel steps interleave, so the log names each failed step
    echo "ci-test-job: ${steps[$index]} failed with exit code $code" >&2
    [ "$failed" -ne 0 ] || failed=$code
  }
done
[ "$failed" -eq 0 ] || exit "$failed"
npm test -- --journal .test-results/ci.json "$@"

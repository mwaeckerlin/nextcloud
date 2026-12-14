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
# pulled during the run counts as a changed runtime, and the runner rejects the whole run
docker pull curlimages/curl:latest
docker pull python:latest
docker pull mariadb:latest
docker pull mysql:8.4
docker pull collabora/code
docker pull nats
docker pull axllent/mailpit
docker pull mwaeckerlin/redis
docker pull mwaeckerlin/smtp-relay
# the guest of the AppAPI runtime test emulates x86_64 on every runner and receives this image from the host
docker pull --platform linux/amd64 ghcr.io/nextcloud/test-deploy:release
npm run test:runtime:prepare -- --journal .test-results/ci.json
npm test -- --journal .test-results/ci.json "$@"

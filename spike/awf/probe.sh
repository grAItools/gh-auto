#!/usr/bin/env bash
# Runs probe.py in the AWF sandbox four times, which differ in how 'awf' is
# started. Called by spike-awf.yml on the runner, with canary values in the
# environment.
#
#   inherit-sudo    'sudo -E', the whole step environment (as ci-workflows does);
#   inherit-nosudo  no sudo, the whole step environment (as icon4py#1577 does);
#   scrubbed        sudo with a reset environment: only the key and the endpoint;
#   isolated        as 'scrubbed', without host access: the production form. Its
#                   upstream is a real host, so the probe sends nothing through
#                   the proxy.
#
# Host access is on in the first three only so that AWF's API proxy can reach
# the mock LLM on the runner; 'isolated' shows what the agent reaches without it.

set -uo pipefail
: "${AWF_BIN:?}" "${RUNNER_TEMP:?}" "${WS:?}" "${IMAGE_TAG:?}" "${MOCK_PORT:?}" "${MODEL:?}"
: "${CANARY_KEY:?}" "${CANARY_GITHUB_TOKEN:?}" "${CANARY_GH_TOKEN:?}" "${CANARY_OTHER:?}"

# Created by the runner user, so that the probe without sudo can add its own.
mkdir -p "${RUNNER_TEMP}/awf-diag"

probe() { # name host-access-flag-or-empty probe-flag-or-empty launcher...
  local name=$1 host=$2 extra=$3
  shift 3
  echo "=== probe ${name}"
  # Owned by whoever starts awf: without sudo it cannot use root's directories.
  "${@:1:1}" install -d -m 0700 "${RUNNER_TEMP}/awf-diag/${name}/audit" "${RUNNER_TEMP}/awf-diag/${name}/logs"
  # shellcheck disable=SC2086  # 'host' and 'extra' are one flag or nothing
  "$@" "${AWF_BIN}" \
    --config "${RUNNER_TEMP}/awf.json" \
    --audit-dir "${RUNNER_TEMP}/awf-diag/${name}/audit" \
    --proxy-logs-dir "${RUNNER_TEMP}/awf-diag/${name}/logs" \
    --image-tag "${IMAGE_TAG}" ${host} \
    --container-workdir "${WS}" \
    -- /usr/bin/python3 -I -S -B /opt/gh-auto/spike/probe.py ${extra} \
    --out "${WS}/out/probe-${name}.json" --mock-port "${MOCK_PORT}" --model "${MODEL}" \
    --canary "${CANARY_KEY}" --canary "${CANARY_GITHUB_TOKEN}" --canary "${CANARY_GH_TOKEN}" \
    --canary "${CANARY_OTHER}" \
    --write-dir "${WS}" --write-dir "${GITHUB_WORKSPACE}" --write-dir "${HOME}" --write-dir /tmp \
    --write-dir "${RUNNER_TEMP}" --write-dir /opt/gh-auto \
    --read-file "${GITHUB_WORKSPACE}/.git/config" --read-file "${HOME}/.gitconfig" \
    --read-file "${RUNNER_TEMP}/awf.json" --read-file "${GITHUB_EVENT_PATH}" 2>&1 |
    /usr/bin/sed -u -e 's/\r//g' -e 's/\x00//g' -e 's/##\[/#\xe2\x80\x8b#[/g' -e 's/^/awf| /'
  echo "=== probe ${name}: awf exit ${PIPESTATUS[0]}"
}

keep=--preserve-env=OPENAI_API_KEY,SPIKE_OPENAI_BASE_URL
export SPIKE_OPENAI_BASE_URL="http://host.docker.internal:${MOCK_PORT}/v1"
probe inherit-sudo --enable-host-access "" sudo -E
probe inherit-nosudo --enable-host-access "" env
probe scrubbed --enable-host-access "" sudo "${keep}"
export SPIKE_OPENAI_BASE_URL="https://api.inference.cscs.ch/v1"
probe isolated "" --skip-proxy-calls sudo "${keep}"
exit 0

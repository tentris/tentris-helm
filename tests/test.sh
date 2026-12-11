#!/bin/sh
# Checks that a Tentris server is ready and answers SPARQL queries.
# It is for CI and local testing, and it is not part of the packaged chart.
#
# Environment:
#   TENTRIS_URL    base URL of the server, for example http://tentris:9080
#   TENTRIS_USER   user name, optional
#   TENTRIS_PASS   password of TENTRIS_USER

set -eu

base="${TENTRIS_URL:?TENTRIS_URL must be set}"

# The test checks that the server answers, not its certificate, like the kubelet's HTTPS probes.
tcurl() {
    if [ -n "${TENTRIS_USER:-}" ]; then
        curl --fail --silent --show-error --insecure --user "${TENTRIS_USER}:${TENTRIS_PASS:-}" "$@"
    else
        curl --fail --silent --show-error --insecure "$@"
    fi
}

tcurl --output /dev/null "${base}/health/ready"
echo "Server is ready"

if ! answer=$(tcurl --data-urlencode 'query=ASK {}' --header 'Accept: application/sparql-results+json' "${base}/sparql"); then
    echo "Query ASK {} failed" >&2
    exit 1
fi

# ASK {} matches the empty pattern, so a working endpoint always answers true.
case "${answer}" in
    *true*) echo "Query endpoint answered" ;;
    *) echo "Unexpected answer to ASK {}: ${answer}" >&2; exit 1 ;;
esac

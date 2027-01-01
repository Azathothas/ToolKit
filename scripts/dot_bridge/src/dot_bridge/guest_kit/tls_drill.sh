#!/bin/sh
# Run inside the booted UML guest. It says for each client whether HTTPS works with the guest's certificates:
# compute-tls-ok, compute-tls-failed or compute-tls-missing. The guest's programs are its user's, so nothing here
# stops at the first fault.
set -u
case "${1:-inproc}" in
    qemu) test -d /sys/block/vda ;;
    inproc|smp|one) test -d /sys/block/ubda ;;
    *) exit 1 ;;
esac || exit 1
anchor=/usr/local/share/ca-certificates/compute-proxy.crt
bundle=/etc/ssl/certs/ca-certificates.crt
export SSL_CERT_FILE="$bundle" REQUESTS_CA_BUNDLE="$bundle" NODE_EXTRA_CA_CERTS="$bundle"
export CURL_CA_BUNDLE="$bundle" PIP_CERT="$bundle" UV_NATIVE_TLS=1
probe=$(mktemp -d) || exit 1
trap 'rm -rf -- "$probe"' EXIT
url=https://pypi.org/simple/pip/
printf '%s\n' 'idna==3.10 --hash=sha256:946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3' > "$probe/requirements.txt" # PinnedSha256
client() { # NAME PROGRAM COMMAND...
    name=$1 program=$2; shift 2
    if ! command -v "$program" >/dev/null 2>&1; then echo "compute-tls-missing $name"
    elif "$@" </dev/null; then echo "compute-tls-ok $name"
    else echo "compute-tls-failed $name"; fi
}
# shellcheck disable=SC2329  # client calls it by name
certificate() {
    if test "${2:-}" = strict; then
        anchor=/usr/local/share/compute-proxy.pem
        actual=$(openssl x509 -in "$anchor" -outform DER | sha256sum)
        if openssl verify -CAfile "$bundle" "$anchor" >/dev/null 2>&1; then
            # The guest is its user's: what he trusts is his choice.
            echo "warning: this strict guest trusts the certificate of the platform's proxy" >&2
        fi
        test "${actual%% *}" = "$1"
        return
    fi
    actual=$(openssl x509 -in "$anchor" -outform DER | sha256sum)
    test "${actual%% *}" = "$1" && openssl verify -CAfile "$bundle" "$anchor"
}
python=/usr/bin/python3
client certificate openssl certificate "$2" "${3:-}"
client curl curl curl --fail --silent --show-error --max-time 30 --output /dev/null "$url"
client python $python $python -c 'import urllib.request,sys; assert urllib.request.urlopen(sys.argv[1],timeout=30).status == 200' "$url"
client requests $python $python -c 'import requests,sys; requests.get(sys.argv[1],timeout=30).raise_for_status()' "$url"
client node node node -e 'fetch(process.argv[1], {signal: AbortSignal.timeout(30000)}).then(r => {if (!r.ok) process.exitCode=1}).catch(() => process.exitCode=1)' "$url"
client pip $python $python -m pip --disable-pip-version-check --no-cache-dir download --no-deps --index-url https://pypi.org/simple -d "$probe" --require-hashes --only-binary=:all: -r "$probe/requirements.txt"
client uv uv uv --no-cache pip install --target "$probe/site" --index-url https://pypi.org/simple --require-hashes --only-binary=:all: -r "$probe/requirements.txt"
client docker docker docker pull docker.io/library/hello-world@sha256:8c1bdbe92e92a6c632bd8ece95b3547a40c7607df1e44fd91f649a030a4abdd1 # PinnedSha256
exit 0

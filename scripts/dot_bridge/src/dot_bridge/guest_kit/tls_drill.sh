#!/bin/sh
# Run inside the booted UML guest. Only base client failures abort admission.
set -eu
case "${1:-inproc}" in
    qemu) test -d /sys/block/vda ;;
    inproc|smp|one) test -d /sys/block/ubda ;;
    *) exit 1 ;;
esac
anchor=/usr/local/share/ca-certificates/compute-proxy.crt
actual=$(openssl x509 -in "$anchor" -outform DER | sha256sum)
test "${actual%% *}" = "$2"
bundle=/etc/ssl/certs/ca-certificates.crt
openssl verify -CAfile "$bundle" "$anchor"
export SSL_CERT_FILE="$bundle" REQUESTS_CA_BUNDLE="$bundle" NODE_EXTRA_CA_CERTS="$bundle"
export CURL_CA_BUNDLE="$bundle" PIP_CERT="$bundle" UV_NATIVE_TLS=1
probe=$(mktemp -d)
trap 'rm -rf -- "$probe"' EXIT
url=https://pypi.org/simple/pip/
curl --fail --silent --show-error --output /dev/null "$url"
printf '%s\n' 'compute-tls-ok curl'
python3 -c 'import urllib.request,sys; assert urllib.request.urlopen(sys.argv[1],timeout=30).status == 200' "$url"
printf '%s\n' 'compute-tls-ok python'
python3 -c 'import requests,sys; requests.get(sys.argv[1],timeout=30).raise_for_status()' "$url"
printf '%s\n' 'compute-tls-ok requests'
if command -v node >/dev/null && node -e 'fetch(process.argv[1], {signal: AbortSignal.timeout(30000)}).then(r => {if (!r.ok) process.exitCode=1}).catch(() => process.exitCode=1)' "$url"; then
    printf '%s\n' 'compute-tls-ok node'
fi
printf '%s\n' 'idna==3.10 --hash=sha256:946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3' > "$probe/requirements.txt"
python3 -m pip --disable-pip-version-check --no-cache-dir download --no-deps --index-url https://pypi.org/simple -d "$probe" --require-hashes --only-binary=:all: -r "$probe/requirements.txt"
printf '%s\n' 'compute-tls-ok pip'
if command -v uv >/dev/null &&
    uv --no-cache pip install --target "$probe/site" --index-url https://pypi.org/simple --require-hashes --only-binary=:all: -r "$probe/requirements.txt"; then
    printf '%s\n' 'compute-tls-ok uv'
fi
docker pull docker.io/library/hello-world@sha256:8c1bdbe92e92a6c632bd8ece95b3547a40c7607df1e44fd91f649a030a4abdd1
printf '%s\n' 'compute-tls-ok docker'

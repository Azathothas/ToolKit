#!/bin/sh
# Run inside the booted UML guest as the normal SSH user. Fail on the first unsuccessful client.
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
node -e 'fetch(process.argv[1], {signal: AbortSignal.timeout(30000)}).then(r => {if (!r.ok) process.exitCode=1}).catch(() => process.exitCode=1)' "$url"
printf '%s\n' 'compute-tls-ok node'
python3 -m pip --disable-pip-version-check --no-cache-dir download --no-deps --index-url https://pypi.org/simple -d "$probe" idna==3.10
printf '%s\n' 'compute-tls-ok pip'
if command -v uv >/dev/null; then
    uv --no-cache pip install --target "$probe/site" --index-url https://pypi.org/simple idna==3.10
    printf '%s\n' 'compute-tls-ok uv'
fi
docker pull docker.io/library/hello-world:latest
printf '%s\n' 'compute-tls-ok docker'

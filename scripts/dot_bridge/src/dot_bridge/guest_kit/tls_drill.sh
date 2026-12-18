#!/bin/sh
# Run inside the booted UML guest as the normal SSH user. Fail on the first unsuccessful client.
set -eu
probe=$(mktemp -d)
trap 'rm -rf -- "$probe"' EXIT
url=https://pypi.org/simple/pip/
curl --fail --silent --show-error --output /dev/null "$url"
python3 -c 'import urllib.request,sys; assert urllib.request.urlopen(sys.argv[1],timeout=30).status == 200' "$url"
python3 -c 'import requests,sys; requests.get(sys.argv[1],timeout=30).raise_for_status()' "$url"
node -e 'fetch(process.argv[1], {signal: AbortSignal.timeout(30000)}).then(r => {if (!r.ok) process.exitCode=1}).catch(() => process.exitCode=1)' "$url"
python3 -m pip --disable-pip-version-check --no-cache-dir download --no-deps --index-url https://pypi.org/simple -d "$probe" idna==3.10
uv --no-cache pip install --target "$probe/site" --index-url https://pypi.org/simple idna==3.10
docker pull docker.io/library/hello-world:latest

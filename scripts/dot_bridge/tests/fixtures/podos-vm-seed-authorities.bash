# SPDX-License-Identifier: 0BSD
# shellcheck shell=bash disable=SC3000-SC4000
# The two functions of the guest image that take the certificates of the seed into the machine, word for word from
# github.com/PodUtils/podos vm/image/files/usr/lib/podos/vm-seed at 54e6f35. test_guest_outside.py runs them.

begun() {
	local at
	at=$(openssl x509 -in "$1" -noout -startdate) && at=$(date -d "${at#*=}" +%s) && [ "$at" -le "$EPOCHSECONDS" ]
}

# The certificates of ca/: each file is PEM with one or more CA certificates.
# What is no longer in the seed leaves the trust store.
authorities() {
	local to=/usr/local/share/ca-certificates t f c n
	t=$(mktemp -d) || return 1
	for f in "$1"/ca/*.crt; do
		[ -s "$f" ] || continue
		n=0
		awk -v d="$t/part." '/-----BEGIN CERTIFICATE-----/ { n++; on = 1 } on { print >(d n) } /-----END CERTIFICATE-----/ { on = 0 }' "$f"
		for c in "$t"/part.*; do
			[ -e "$c" ] || continue
			n=$((n + 1))
			if openssl x509 -in "$c" -noout -checkend 0 >/dev/null 2>&1 && begun "$c" && [[ $(openssl x509 -in "$c" -noout -ext basicConstraints 2>/dev/null) == *CA:TRUE* ]]; then
				openssl x509 -in "$c" -out "$t/podos-vm-seed-$(openssl x509 -in "$c" -noout -fingerprint -sha256 | tr -dc '0-9A-F' | tail -c 32).crt"
			else
				problem "ca/${f##*/}: certificate $n is no CA certificate that is valid now"
			fi
			rm -f "$c"
		done
		[ "$n" -gt 0 ] || problem "ca/${f##*/}: no certificate in PEM form"
	done
	if ! diff -q <(cd "$t" && cat podos-vm-seed-*.crt 2>/dev/null) <(cat "$to"/podos-vm-seed-*.crt 2>/dev/null) >/dev/null; then
		rm -f "$to"/podos-vm-seed-*.crt
		for c in "$t"/podos-vm-seed-*.crt; do [ ! -e "$c" ] || install -D -m 644 "$c" "$to/"; done
		update-ca-certificates >/dev/null 2>&1 || problem "ca: update-ca-certificates failed"
	fi
	rm -rf "${t:?}"
}

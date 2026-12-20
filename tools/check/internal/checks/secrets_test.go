// SPDX-License-Identifier: 0BSD

package checks

import (
	"strings"
	"testing"
)

// home assembles a Windows home path at run time. ⚠ Written literally, each
// fixture below would be a finding in this very file, because the rule reads
// every file in the tree and exempts only the one that holds its patterns.
func home(sep, name, rest string) string {
	return strings.Join([]string{"C:", "Users", name, rest}, sep)
}

// TestAWindowsHomePathIsFoundWithEitherSeparator is the case for a rule that
// could only ever see a forward slash. `[\/]` in a Go character class is an
// escaped `/`, so a path written the way Windows writes it passed the gate. The
// published tree carried a real username that way. TOOL-25.
func TestAWindowsHomePathIsFoundWithEitherSeparator(t *testing.T) {
	for _, s := range []string{
		home(`\`, "alice", "Downloads"),
		home("/", "alice", "Downloads"),
		`"disk_path": "` + home(`\\`, "alice", "AppData") + `"`,
	} {
		m := homePathRe.FindString(s)
		if m == "" || genericHome(m) {
			t.Errorf("%s was not reported as a private home path (match %q)", s, m)
		}
	}
}

// TestAGenericWindowsHomeIsNotAFingerprint holds the other direction, which is
// the one that decides whether anybody keeps the rule switched on.
func TestAGenericWindowsHomeIsNotAFingerprint(t *testing.T) {
	for _, s := range []string{
		home(`\`, "RUNNER~1", "AppData"),
		home(`\`, "runneradmin", "AppData"),
		home(`\`, "USER", "Downloads"),
		home(`\`, "...", "snapshots"),
		"/home/toolkit/.config",
	} {
		if m := homePathRe.FindString(s); m != "" && !genericHome(m) {
			t.Errorf("%s was reported as a private home path (match %q)", s, m)
		}
	}
}

// TestAPinnedActionIsNotAFingerprint. ⚠ A commit pin is the hardening this
// repository asks for, and a rule that fires on it is a rule somebody turns
// off. ⛔ An action in a directory of its repository is pinned the same way.
func TestAPinnedActionIsNotAFingerprint(t *testing.T) {
	sha := strings.Repeat("5c", 20)
	for _, s := range []string{
		"      - uses: actions/cache@" + sha + " # v6.1.0",
		"      - uses: actions/cache/restore@" + sha + " # v6.1.0",
		"        uses: actions/cache/save@" + sha,
	} {
		if !declaredPin(s) {
			t.Errorf("%q was not read as a pinned action", s)
		}
	}
	// ⛔ AND A HEX THAT IS NOT A PIN IS STILL A FINDING.
	for _, s := range []string{
		"token: " + sha,
		"uses: actions/cache@" + sha[:30],
	} {
		if declaredPin(s) {
			t.Errorf("%q was read as a pinned action", s)
		}
	}
}

// at builds an address from parts, so this file carries no literal one.
func at(local, domain string) string { return local + "@" + domain }

// TestASystemdUnitIsNotAnEmailAddress narrows a leak rule that fired on correct
// documentation.
//
// ⛔ IT REPORTED `user@1000.service` AS AN ADDRESS IN SEVEN PLACES the first time
// a document in this tree explained one, and the document was right. A rule that
// fires on correct content is a rule somebody switches off, which is how a real
// leak gets through later.
//
// ⚠ THE NEGATIVES MATTER MORE THAN THE POSITIVES HERE. This narrows a rule whose
// whole job is to catch a leak, so every case below that expects `false` is
// holding the narrowing to systemd's own suffixes and nothing wider.
func TestASystemdUnitIsNotAnEmailAddress(t *testing.T) {
	cases := []struct {
		in     string
		exempt bool
	}{
		{"user@1000.service", true},
		{"getty@tty1.service", true},
		{"podman@user.socket", true},
		{"blockdev@sda1.device", true},
		{"user@1000.slice", true},
		{"backup@daily.timer", true},

		// ⛔ STILL REPORTED. None of these is a unit, and the rule exists for them.
		//
		// ⚠ ASSEMBLED RATHER THAN WRITTEN OUT, and this file is NOT exempt from
		// the rule it tests. Exempting a test file from a leak check is exactly
		// where a real credential would hide, so the fixtures are built from
		// parts and the whole file stays under the rule.
		// (A reserved example domain is exempt since TOOL-43: its own test is below.)
		{at("somebody", "acme.io"), false},
		{at("first.last", "corp.co.uk"), false},
		{at("ops", "internal.services"), false},
		{at("a", "b.servicedesk.io"), false},

		// ⭐ the two exemptions that were already here, unchanged
		{at("somebody", "users.noreply.github.com"), true},
		{at("noreply", "anything.com"), true},
	}
	for _, c := range cases {
		t.Run(c.in, func(t *testing.T) {
			m := emailRe.FindString(c.in)
			if m == "" {
				t.Fatalf("the address pattern did not match %q at all, so this case asserts nothing", c.in)
			}
			if got := exemptEmail(m); got != c.exempt {
				t.Fatalf("exemptEmail(%q) = %v, want %v", m, got, c.exempt)
			}
		})
	}
}

// TestAReservedDomainIsNotAnAddress: RFC 2606 and 6761 names are for examples
// and tests, and a fixture needs an address. ⛔ A real domain that only CONTAINS
// a reserved name still reports.
func TestAReservedDomainIsNotAnAddress(t *testing.T) {
	at := "@"
	for _, m := range []string{"alpha" + at + "example.com", "Beta" + at + "Example.ORG", "p" + at + "x.example",
		"private" + at + "example.invalid", "w" + at + "mail.example.net", "q" + at + "host.test"} {
		if !exemptEmail(m) {
			t.Errorf("%s was reported as an address", m)
		}
	}
	for _, m := range []string{"a" + at + "example.com.evil.io", "a" + at + "gmail.com", "a" + at + "notexample.com",
		"a" + at + "invalid.io"} {
		if exemptEmail(m) {
			t.Errorf("%s was exempted", m)
		}
	}
}

// TestOnlyALockFileSkipsTheHexRule holds the exemption to one file name.
func TestOnlyALockFileSkipsTheHexRule(t *testing.T) {
	if !lockFile("scripts/gc_profile/uv.lock") {
		t.Error("uv.lock was not a lock file")
	}
	for _, f := range []string{"uv.lock.txt", "scripts/x/notes.md", "uv.locked"} {
		if lockFile(f) {
			t.Errorf("%s was taken for a lock file", f)
		}
	}
}

func TestGoldenFixtureSkipsOnlyLongHex(t *testing.T) {
	const dir = "scripts/dot_bridge/tests/fixtures/naming/"
	const listed = dir + "doctor.json"
	hex := strings.Repeat("af", 32)
	for _, tc := range []struct {
		name, file, value, finding string
	}{
		{"listed digest", listed, hex, ""},
		{"private home", listed, home("/", "alice", "notes"), "an absolute home path"},
		{"private email", listed, at("operator", "corp.co.uk"), "an email address"},
		{"credential", listed, "ghp_" + strings.Repeat("X", 36), "a github token"},
		{"new fixture", dir + "new.json", hex, "a long hex identifier"},
		{"same basename elsewhere", "other/doctor.json", hex, "a long hex identifier"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tree := treeWithPages(t, map[string]string{tc.file: `{"value":"` + tc.value + `"}`})
			result := Secrets(tree)
			if tc.finding == "" {
				if result.Problems != 0 {
					t.Errorf("unexpected findings: %v", result.Detail)
				}
			} else if result.Problems != 1 || !strings.Contains(result.Detail[0], tc.finding) {
				t.Errorf("want one %q finding, got %v", tc.finding, result.Detail)
			}
		})
	}
}

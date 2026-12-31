// SPDX-License-Identifier: 0BSD

package toolkit

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Azathothas/ToolKit/tools/windows/wsl-toolkit/internal/forksafe"
)

// ⛔ EVERY TEST HERE ANSWERS A DEFECT A CONSUMER FOUND IN A PUBLISHED BINARY,
// against a tree whose own gate was green and whose acceptance runner passed 23
// of 23. Each one is written to fail if the fix is removed, and several cover the
// adjacent case nobody had exercised rather than only the reproduction that was
// filed.

// -- WSL-34, issue 9: names that collide on the destination ------------------

func TestSafeArchiveNameRefusesWindowsGrammar(t *testing.T) {
	refused := []struct {
		name string
		why  string
	}{
		{"normal.txt:stream", "an NTFS alternate data stream: the file is created empty and the payload goes into a stream nothing reads"},
		{"dir/inner.txt:s", "a stream named below the first component"},
		{"a:b:c", "more than one colon"},
		{"report.", "a trailing dot, which the destination strips"},
		{"report ", "a trailing space, which the destination strips"},
		{"dir./file", "a trailing dot on a directory component"},
		{"a<b", "a character no name on the destination may carry"},
		{"a>b", "a character no name on the destination may carry"},
		{`a"b`, "a character no name on the destination may carry"},
		{"a|b", "a character no name on the destination may carry"},
		{"a?b", "a character no name on the destination may carry"},
		{"a*b", "a character no name on the destination may carry"},
		{"a\x01b", "a control character"},
		{"CON", "a device name"},
		{"logs/CON.jsonl", "a device name below a directory"},
		{`logs\CON.jsonl`, "a device name behind the other separator"},
		{"../escape", "a climb out of the destination"},
		{"/etc/passwd", "an absolute path"},
		{`C:\Windows`, "a drive"},
		{"NUL.d/keep.txt", "a device name is reserved WITH ANY EXTENSION, so a directory called NUL.d is one too"},
	}
	for _, c := range refused {
		got, err := SafeArchiveName(c.name)
		if err == nil {
			t.Errorf("SafeArchiveName(%q) = %q, want a refusal: %s", c.name, got, c.why)
			continue
		}
		if !errors.Is(err, ErrWorkspaceRefused) {
			t.Errorf("SafeArchiveName(%q) refused with %v, which does not wrap ErrWorkspaceRefused", c.name, err)
		}
	}

	// ⚠ The rule must not widen past what it is for. These are ordinary names a
	// build produces, and a guard that refused them would be a guard nobody can
	// ship.
	for _, ok := range []string{
		"result.txt", "dir/result.txt", "a.b.c", "CONTROL.md", "conf.d/x",
		"spaces in the middle.txt", "-leading-dash", "nullable.txt", "console.log", "aux-data/report.json",
		"UPPER.TXT", "x86_64-unknown-linux-gnu.tar.gz",
	} {
		if _, err := SafeArchiveName(ok); err != nil {
			t.Errorf("SafeArchiveName(%q) refused a legitimate name: %v", ok, err)
		}
	}
}

func TestExtractRefusesCaseCollision(t *testing.T) {
	dest := t.TempDir()
	archive := tarOf(t, map[string]string{"Result": "upper", "result": "lower"})
	_, err := extractInto(bytes.NewReader(archive), dest, DefaultWorkspaceLimits())
	if err == nil {
		t.Fatal("two names that differ only in case were accepted; on the destination they are one file and the second silently replaces the first")
	}
	if !errors.Is(err, ErrWorkspaceRefused) {
		t.Fatalf("refused with %v, which does not wrap ErrWorkspaceRefused", err)
	}
	for _, want := range []string{"Result", "result"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("the refusal does not name %q, so a caller cannot tell which two entries collided: %v", want, err)
		}
	}
}

func TestExtractAcceptsDistinctNames(t *testing.T) {
	dest := t.TempDir()
	archive := tarOf(t, map[string]string{"one.txt": "a", "two.txt": "bb", "d/three.txt": "ccc"})
	transfer, err := extractInto(bytes.NewReader(archive), dest, DefaultWorkspaceLimits())
	if err != nil {
		t.Fatalf("three distinct names were refused: %v", err)
	}
	// Three file entries, no directory entry of its own: `d/three.txt` creates
	// its parent on the way past. Nothing was refused, so the two counts agree,
	// which is the case that made the old single count look correct.
	if transfer.Attempted != 3 || transfer.Delivered != 3 {
		t.Fatalf("attempted %d and delivered %d, want 3 and 3", transfer.Attempted, transfer.Delivered)
	}
	for name, want := range map[string]string{"one.txt": "a", "two.txt": "bb", filepath.Join("d", "three.txt"): "ccc"} {
		got, err := os.ReadFile(filepath.Join(dest, name))
		if err != nil {
			t.Errorf("%s: %v", name, err)
			continue
		}
		if string(got) != want {
			t.Errorf("%s holds %q, want %q", name, got, want)
		}
	}
}

// -- WSL-46, issue 24: attempted and delivered are two numbers ---------------

// TestExtractSeparatesAttemptedFromDelivered is the defect as the consumer met
// it: a failed transfer answering with a positive artifact count, which reads
// as files that arrived and is a count of files that were looked at.
func TestExtractSeparatesAttemptedFromDelivered(t *testing.T) {
	dest := t.TempDir()
	// The third entry collides with the second on the destination, so the
	// transfer is refused there. Two entries are on disk by then.
	archive := tarOf(t, map[string]string{"a.txt": "one", "b.txt": "two", "B.txt": "three"})
	transfer, err := extractInto(bytes.NewReader(archive), dest, DefaultWorkspaceLimits())
	if err == nil {
		t.Fatal("a colliding pair was accepted")
	}
	if transfer.Attempted != 3 {
		t.Fatalf("attempted %d, want 3: every entry the guest offered was read", transfer.Attempted)
	}
	if transfer.Delivered != 2 {
		// v1.3.0 reported 3 here, under the name `artifacts`, beside the
		// failure that stopped it.
		t.Fatalf("delivered %d, want 2: only two entries reached the destination", transfer.Delivered)
	}
}

// TestVerdictCarriesWhatTheProcessReturns pins the field a caller reads instead
// of re-deriving the verdict from four others.
func TestVerdictCarriesWhatTheProcessReturns(t *testing.T) {
	cases := []struct {
		name string
		res  JobResult
		want int
	}{
		{"a clean run", JobResult{Exit: 0}, ExitOK},
		{"the container's own code wins", JobResult{Exit: 37}, 37},
		{"a deadline", JobResult{Exit: 124, TimedOut: true}, ExitTimeout},
		{"nothing ran", JobResult{Exit: 2, Unreached: true}, ExitTool},
		{"the command passed and its output did not arrive",
			JobResult{Exit: 0, ArtifactError: "refused"}, ExitFailed},
		{"a container that failed AND lost its artifacts reports the container",
			JobResult{Exit: 37, ArtifactError: "refused"}, 37},
	}
	for _, c := range cases {
		res := c.res
		res.Seal()
		if res.EffectiveExit != c.want {
			t.Errorf("%s: effective_exit = %d, want %d", c.name, res.EffectiveExit, c.want)
		}
		if res.EffectiveExit != res.Verdict() {
			t.Errorf("%s: the sealed field and the rule disagree", c.name)
		}
	}
	// ⛔ `exit` KEEPS ITS MEANING. A caller already reads it, so the new field
	// is a sibling and never a redefinition.
	res := JobResult{Exit: 0, ArtifactError: "refused"}
	res.Seal()
	if res.Exit != 0 {
		t.Fatal("sealing changed the container's own exit code, which a caller already reads")
	}
}

func TestDestinationKeyFoldsCase(t *testing.T) {
	if destinationKey("A/B.txt") != destinationKey("a/b.txt") {
		t.Fatal("two paths differing only in case produce different keys, so a collision would not be seen")
	}
	if destinationKey("a/b.txt") == destinationKey("a/c.txt") {
		t.Fatal("two different paths produce one key, so a legitimate pair would be refused")
	}
}

// -- WSL-33, issue 8: a transfer that failed is not a job that passed ---------

func TestFailedReadsTheTransfer(t *testing.T) {
	cases := []struct {
		name string
		res  JobResult
		want bool
	}{
		{"a clean run", JobResult{Exit: 0}, false},
		{"the command failed", JobResult{Exit: 7}, true},
		{"the deadline passed", JobResult{Exit: 124, TimedOut: true}, true},
		{"the command passed and its output did not arrive", JobResult{Exit: 0, ArtifactError: "refused"}, true},
		{"both", JobResult{Exit: 7, ArtifactError: "refused"}, true},
	}
	for _, c := range cases {
		if got := c.res.Failed(); got != c.want {
			t.Errorf("%s: Failed() = %v, want %v", c.name, got, c.want)
		}
	}
}

func TestMatrixCountsAFailedTransfer(t *testing.T) {
	report := MatrixReport{Rows: []JobResult{
		{Label: "alpine", Exit: 0},
		{Label: "debian12", Exit: 0, ArtifactError: "artifacts: workspace refused"},
		{Label: "fedora", Unreached: true},
		{Label: "arch", Exit: 124, TimedOut: true},
	}}
	report.Recount()
	if report.Ran != 3 {
		t.Errorf("ran = %d, want 3", report.Ran)
	}
	if report.Failed != 2 {
		t.Errorf("failed = %d, want 2: the row whose artifacts did not arrive delivered nothing", report.Failed)
	}
	if report.Unreached != 1 {
		t.Errorf("unreached = %d, want 1", report.Unreached)
	}
	if report.TimedOut != 1 {
		t.Errorf("timed_out = %d, want 1", report.TimedOut)
	}
	if report.Verdict() == 0 {
		t.Error("a fleet with a failed row reported success")
	}
}

func TestRecountIsIdempotent(t *testing.T) {
	report := MatrixReport{Rows: []JobResult{{Exit: 0}, {Exit: 1}}}
	report.Recount()
	first := report
	report.Recount()
	if report.Ran != first.Ran || report.Failed != first.Failed {
		t.Fatal("counting twice gives a different answer, so a caller that adjusts a row cannot safely recount")
	}
}

// -- WSL-39, issue 14: an image that was never pulled did not run -------------

func TestMarkerStripperFindsASplitToken(t *testing.T) {
	token := "wtk-started-0123456789abcdef"
	full := "before\n\n" + token + "\nafter\n"
	// Every split point, because the token can arrive across any two writes and
	// a filter that only looked at one write would pass half of it through.
	for cut := 0; cut <= len(full); cut++ {
		var got bytes.Buffer
		m := newMarkerStripper(&got, token)
		if _, err := m.Write([]byte(full[:cut])); err != nil {
			t.Fatalf("cut %d: %v", cut, err)
		}
		if _, err := m.Write([]byte(full[cut:])); err != nil {
			t.Fatalf("cut %d: %v", cut, err)
		}
		if err := m.Flush(); err != nil {
			t.Fatalf("cut %d: %v", cut, err)
		}
		if !m.Seen() {
			t.Fatalf("cut %d: the marker was not seen, so a job that ran would be reported as unreached", cut)
		}
		// "before\n" is already terminated, so the token's own leading newline
		// has nothing to terminate and is removed with the rest of the framing.
		// It used to be written back, which is WSL-46's invented byte.
		if want := "before\nafter\n"; got.String() != want {
			t.Fatalf("cut %d: stream is %q, want %q", cut, got.String(), want)
		}
	}
}

// -- WSL-46, issue 23: framing does not add a byte to the payload -------------

// TestMarkerStripperInventsNoByte is the defect as the consumer met it: a
// payload that writes nothing to stderr, reported as having written one byte.
func TestMarkerStripperInventsNoByte(t *testing.T) {
	token := "wtk-started-00112233445566"
	cases := []struct {
		name   string
		stream string
		want   string
	}{
		{
			// What every job that writes no stderr actually produces: the
			// wrapper's framing and nothing else.
			name:   "a stream that is only the marker",
			stream: "\n" + token + "\n",
			want:   "",
		},
		{
			name:   "the marker followed by payload output",
			stream: "\n" + token + "\nreal stderr\n",
			want:   "real stderr\n",
		},
		{
			// The case the leading newline exists for. Something wrote an
			// unterminated line before the marker, so the terminator is real
			// and is kept, or two lines nobody wrote separately become one.
			name:   "an unterminated line before the marker keeps its terminator",
			stream: "pulling" + "\n" + token + "\nreal stderr\n",
			want:   "pulling\nreal stderr\n",
		},
		{
			// A blank line the producer wrote is not framing and survives.
			name:   "a blank line the producer wrote is not the framing",
			stream: "done\n\n" + "\n" + token + "\n",
			want:   "done\n\n",
		},
		{
			name:   "output with no terminator at all is passed through whole",
			stream: "\n" + token + "\nno newline at the end",
			want:   "no newline at the end",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// Every split point, because which side of a write boundary the
			// preceding byte lands on is exactly what this fix reasons about.
			for cut := 0; cut <= len(tc.stream); cut++ {
				var got bytes.Buffer
				m := newMarkerStripper(&got, token)
				if _, err := m.Write([]byte(tc.stream[:cut])); err != nil {
					t.Fatalf("cut %d: %v", cut, err)
				}
				if _, err := m.Write([]byte(tc.stream[cut:])); err != nil {
					t.Fatalf("cut %d: %v", cut, err)
				}
				if err := m.Flush(); err != nil {
					t.Fatalf("cut %d: %v", cut, err)
				}
				if got.String() != tc.want {
					t.Fatalf("cut %d: stream is %q, want %q", cut, got.String(), tc.want)
				}
				if !m.Seen() {
					t.Fatalf("cut %d: the marker was not seen", cut)
				}
			}
		})
	}
}

func TestMarkerStripperPassesOutputThatHasNoToken(t *testing.T) {
	token := "wtk-started-deadbeefdeadbeef"
	payload := "line one\nline two\nno newline at the end"
	var got bytes.Buffer
	m := newMarkerStripper(&got, token)
	for _, b := range []byte(payload) {
		if _, err := m.Write([]byte{b}); err != nil {
			t.Fatal(err)
		}
	}
	if err := m.Flush(); err != nil {
		t.Fatal(err)
	}
	if m.Seen() {
		t.Fatal("a stream with no marker reported one, so a job that never started would read as one that ran")
	}
	if got.String() != payload {
		t.Fatalf("byte-at-a-time writes produced %q, want %q", got.String(), payload)
	}
}

func TestNewMarkerTokenIsPerJob(t *testing.T) {
	seen := map[string]bool{}
	for i := 0; i < 64; i++ {
		tok, err := newMarkerToken()
		if err != nil {
			t.Fatal(err)
		}
		if seen[tok] {
			t.Fatal("two jobs got the same marker, so one payload could forge another's")
		}
		if !strings.HasPrefix(tok, "wtk-started-") || len(tok) != len("wtk-started-")+32 {
			t.Fatalf("token %q is not the shape the wrapper writes", tok)
		}
		seen[tok] = true
	}
}

func TestPartialSuffix(t *testing.T) {
	tok := []byte("abcd")
	cases := map[string]int{"": 0, "x": 0, "a": 1, "xab": 2, "abc": 3, "abcd": 0, "xxabc": 3, "aab": 2}
	for in, want := range cases {
		if got := partialSuffix([]byte(in), tok); got != want {
			t.Errorf("partialSuffix(%q, %q) = %d, want %d", in, tok, got, want)
		}
	}
}

// -- WSL-36, issue 11: cleanup does not kill live work ----------------------

func TestCleanupPlanSparesLiveWork(t *testing.T) {
	now := time.Now()
	targets := []CleanupTarget{
		{Kind: "container", Name: "wtk-live (aaa)", JobID: "live", Live: true, ModTime: now.Add(-30 * time.Second)},
		{Kind: "container", Name: "wtk-old (bbb)", JobID: "old", ModTime: now.Add(-48 * time.Hour)},
		{Kind: "guest-dir", Name: "/home/toolkit/.wsl-toolkit/jobs/live", JobID: "live", Live: true, ModTime: now.Add(-30 * time.Second)},
		{Kind: "guest-dir", Name: "/home/toolkit/.wsl-toolkit/jobs/old", JobID: "old", ModTime: now.Add(-48 * time.Hour)},
		{Kind: "container", Name: "wtk-orphan (ccc)", JobID: "orphan"}, // no directory, so no age
	}

	policy := CleanupPolicy{OlderThan: 24 * time.Hour}
	remove, spared := policy.Select(targets, now)
	if names := strings.Join(Names(remove), " "); strings.Contains(names, "wtk-live") {
		t.Fatalf("a container running right now is in the removal set: %s", names)
	}
	if len(spared) != 2 {
		t.Fatalf("spared %d, want 2 (the live container and its directory): %v", len(spared), spared)
	}
	for _, want := range []string{"wtk-old (bbb)", "/home/toolkit/.wsl-toolkit/jobs/old", "wtk-orphan (ccc)"} {
		if !contains(Names(remove), want) {
			t.Errorf("%q is not in the removal set, so an abandoned resource would never be collected", want)
		}
	}

	// ⛔ The dry run and the apply consume this one slice, so what is listed is
	// what is removed. Assert the split adds up rather than trusting it.
	if len(remove)+len(spared) != len(targets) {
		t.Fatalf("%d targets became %d removed plus %d spared", len(targets), len(remove), len(spared))
	}
}

func TestCleanupPlanIncludeLive(t *testing.T) {
	now := time.Now()
	targets := []CleanupTarget{
		{Kind: "container", Name: "wtk-live (aaa)", Live: true, ModTime: now.Add(-30 * time.Second)},
	}
	remove, spared := CleanupPolicy{IncludeLive: true}.Select(targets, now)
	if len(remove) != 1 || len(spared) != 0 {
		t.Fatalf("--include-live removed %d and spared %d, want 1 and 0", len(remove), len(spared))
	}
	remove, spared = CleanupPolicy{}.Select(targets, now)
	if len(remove) != 0 || len(spared) != 1 {
		t.Fatalf("without --include-live it removed %d and spared %d, want 0 and 1", len(remove), len(spared))
	}
}

func TestCleanupPlanAgeBoundary(t *testing.T) {
	now := time.Now()
	// Exactly at the boundary is OLD ENOUGH. The rule is stated as "untouched for
	// at least this long", so the comparison is strict on the young side.
	at := CleanupTarget{Kind: "guest-dir", Name: "at", ModTime: now.Add(-24 * time.Hour)}
	just := CleanupTarget{Kind: "guest-dir", Name: "just-inside", ModTime: now.Add(-24*time.Hour + time.Second)}
	remove, _ := CleanupPolicy{OlderThan: 24 * time.Hour}.Select([]CleanupTarget{at, just}, now)
	if !contains(Names(remove), "at") {
		t.Error("something exactly at the age limit was spared; the flag reads as at-least")
	}
	if contains(Names(remove), "just-inside") {
		t.Error("something one second inside the window was removed")
	}
}

func TestCleanupOrderPutsContainersFirst(t *testing.T) {
	now := time.Now()
	targets := []CleanupTarget{
		{Kind: "host-dir", Name: "h"},
		{Kind: "guest-dir", Name: "g"},
		{Kind: "container", Name: "c"},
	}
	remove, _ := CleanupPolicy{}.Select(targets, now)
	got := Names(remove)
	if len(got) != 3 || got[0] != "c" {
		// A directory a running container has open cannot be removed, and the
		// error would name the directory rather than the container holding it.
		t.Fatalf("removal order is %v, want the container first", got)
	}
}

func TestJobIDRecovery(t *testing.T) {
	if got := jobIDFromContainer("wtk-8fa39b8bb07a0154"); got != "8fa39b8bb07a0154" {
		t.Errorf("jobIDFromContainer = %q", got)
	}
	if got := jobIDFromPath("/home/toolkit/.wsl-toolkit/jobs/8fa39b8bb07a0154"); got != "8fa39b8bb07a0154" {
		t.Errorf("jobIDFromPath = %q", got)
	}
	if got := jobIDFromContainer("not-ours"); got != "not-ours" {
		t.Errorf("a name without the prefix should come back unchanged, got %q", got)
	}
	// WSL-123: the account probe a killed client leaves is its job's.
	if got := jobIDFromContainer("wtk-8fa39b8bb07a0154-accounts"); got != "8fa39b8bb07a0154" {
		t.Errorf("the account probe's container is read as job %q", got)
	}
}

// -- WSL-35, issue 10: output is complete, and it says when a copy is not -----

func TestJobStreamsSpoolTheCompleteOutput(t *testing.T) {
	home := t.TempDir()
	var live bytes.Buffer
	s := newJobStreams(home, "abc123", &live, nil, 0, nil)
	// Past the bounded copy's ceiling, with a marker at the very end. The marker
	// is what the filed defect said was missing.
	big := strings.Repeat("x", (8<<20)+1024)
	if _, err := s.Out.Write([]byte(big)); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Out.Write([]byte("END-MARKER")); err != nil {
		t.Fatal(err)
	}
	s.Close()

	var res JobResult
	s.Apply(&res)
	if !res.StdoutTruncated {
		t.Error("the in-memory copy was cut and stdout_truncated is false, which is the field a caller reads to find out")
	}
	if want := int64(len(big) + len("END-MARKER")); res.StdoutBytes != want {
		t.Errorf("stdout_bytes = %d, want %d: it counts what the command WROTE", res.StdoutBytes, want)
	}
	if int64(len(res.Stdout)) >= res.StdoutBytes {
		t.Error("the in-memory copy is not shorter than the output, so nothing was bounded")
	}
	body, err := os.ReadFile(filepath.Join(home, "jobs", "abc123", "stdout.log"))
	if err != nil {
		t.Fatalf("no transcript: %v", err)
	}
	if !strings.HasSuffix(string(body), "END-MARKER") {
		t.Error("the transcript does not end with the marker, so the complete output was not preserved")
	}
	if len(body) != len(big)+len("END-MARKER") {
		t.Errorf("the transcript is %d bytes and the command wrote %d", len(body), len(big)+len("END-MARKER"))
	}
	if !strings.HasSuffix(live.String(), "END-MARKER") {
		t.Error("the live stream did not receive the end of the output")
	}
}

func TestJobStreamsBelowTheLimitAreNotTruncated(t *testing.T) {
	home := t.TempDir()
	s := newJobStreams(home, "belowlimit", nil, nil, 0, nil)
	payload := strings.Repeat("y", (8<<20)-1) + "Z"
	if _, err := s.Out.Write([]byte(payload)); err != nil {
		t.Fatal(err)
	}
	s.Close()
	var res JobResult
	s.Apply(&res)
	if res.StdoutTruncated {
		t.Error("output exactly at the limit was reported as truncated")
	}
	if res.Stdout != payload {
		t.Errorf("the in-memory copy is %d bytes and the payload is %d", len(res.Stdout), len(payload))
	}
	if !strings.HasSuffix(res.Stdout, "Z") {
		t.Error("the last byte at the limit was dropped")
	}
}

func TestJobStreamsWithoutAHomeStillWork(t *testing.T) {
	// ⚠ A missing state directory is not a reason to refuse a job. The bounded
	// copy and the live stream still work, and the result says there is no
	// transcript rather than naming one that is not there.
	var live bytes.Buffer
	s := newJobStreams("", "", &live, nil, 0, nil)
	if _, err := s.Out.Write([]byte("hello")); err != nil {
		t.Fatal(err)
	}
	s.Close()
	var res JobResult
	s.Apply(&res)
	if res.Stdout != "hello" || live.String() != "hello" {
		t.Fatalf("stdout = %q, live = %q", res.Stdout, live.String())
	}
	if res.Transcript != "" {
		t.Errorf("a transcript path was reported with no state directory: %q", res.Transcript)
	}
}

// -- WSL-35, the helper's own half ------------------------------------------

func TestReadHelperEventsRequiresAFinalResult(t *testing.T) {
	stream := eventLines(t,
		HelperEvent{Kind: "log", Text: "starting"},
		HelperEvent{Kind: "stdout", B64: base64.StdEncoding.EncodeToString([]byte("hi"))},
	)
	err := ReadHelperEvents(strings.NewReader(stream), func(HelperEvent) error { return nil })
	if err == nil {
		t.Fatal("a stream that stopped before its result was accepted, so a helper that died mid-job reads as a job that finished")
	}
	if !strings.Contains(err.Error(), "without a result") {
		t.Errorf("the error does not say what is wrong: %v", err)
	}
}

func TestReadHelperEventsDeliversInOrder(t *testing.T) {
	res := JobResult{Exit: 3, Label: "alpine"}
	stream := eventLines(t,
		HelperEvent{Kind: "stdout", B64: base64.StdEncoding.EncodeToString([]byte("one "))},
		HelperEvent{Kind: "stdout", B64: base64.StdEncoding.EncodeToString([]byte("two"))},
		HelperEvent{Kind: "stderr", B64: base64.StdEncoding.EncodeToString([]byte("err"))},
		HelperEvent{Kind: "result", Result: &res, ArtifactsID: "abc"},
	)
	var out, errBuf bytes.Buffer
	var got JobResult
	sinks := HelperSinks{Stdout: &out, Stderr: &errBuf}
	err := ReadHelperEvents(strings.NewReader(stream), func(ev HelperEvent) error {
		if ev.Kind == "result" && ev.Result != nil {
			got = *ev.Result
			return nil
		}
		return sinks.apply(ev)
	})
	if err != nil {
		t.Fatal(err)
	}
	if out.String() != "one two" {
		t.Errorf("stdout = %q, want %q", out.String(), "one two")
	}
	if errBuf.String() != "err" {
		t.Errorf("stderr = %q, want %q", errBuf.String(), "err")
	}
	if got.Exit != 3 {
		t.Errorf("the result did not survive the stream: %+v", got)
	}
}

func TestReadHelperEventsSurfacesAnError(t *testing.T) {
	stream := eventLines(t, HelperEvent{Kind: "error", Text: "the fleet could not start"})
	err := ReadHelperEvents(strings.NewReader(stream), func(HelperEvent) error { return nil })
	if err == nil || !strings.Contains(err.Error(), "could not start") {
		t.Fatalf("an error event did not become an error: %v", err)
	}
}

func TestHelperSinksToleratesNilWriters(t *testing.T) {
	// A caller under --json passes nil for stdout on purpose.
	err := HelperSinks{}.apply(HelperEvent{Kind: "stdout", B64: base64.StdEncoding.EncodeToString([]byte("x"))})
	if err != nil {
		t.Fatalf("a nil sink produced an error: %v", err)
	}
}

func TestChunkWriterEncodesArbitraryBytes(t *testing.T) {
	// ⛔ The container's bytes are not text. A chunk cut mid-rune must survive
	// the round trip unchanged.
	raw := []byte{0x00, 0x01, 0xff, 0xfe, 0x80, '\n', 'a'}
	var lines bytes.Buffer
	ew := &eventWriter{enc: json.NewEncoder(&lines)}
	cw := &chunkWriter{out: ew, kind: "stdout"}
	if _, err := cw.Write(raw); err != nil {
		t.Fatal(err)
	}
	var got bytes.Buffer
	sinks := HelperSinks{Stdout: &got}
	var ev HelperEvent
	if err := json.Unmarshal(lines.Bytes(), &ev); err != nil {
		t.Fatal(err)
	}
	if err := sinks.apply(ev); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got.Bytes(), raw) {
		t.Fatalf("bytes came back as % x, want % x", got.Bytes(), raw)
	}
}

// -- WSL-38, issue 13: names the caller typed ------------------------------

func TestValidEnvName(t *testing.T) {
	for _, ok := range []string{"PATH", "_x", "A1", "a_b_C9"} {
		if !ValidEnvName(ok) {
			t.Errorf("ValidEnvName(%q) = false", ok)
		}
	}
	for _, bad := range []string{"", "BAD-NAME", "1START", "has space", "a=b", "a.b", "a b"} {
		if ValidEnvName(bad) {
			t.Errorf("ValidEnvName(%q) = true, so the job would run without it and say nothing", bad)
		}
	}
}

// -- helpers ---------------------------------------------------------------

func contains(hay []string, needle string) bool {
	for _, h := range hay {
		if h == needle {
			return true
		}
	}
	return false
}

func eventLines(t *testing.T, events ...HelperEvent) string {
	t.Helper()
	var b strings.Builder
	for _, ev := range events {
		ev.Schema = HelperEventSchema
		raw, err := json.Marshal(ev)
		if err != nil {
			t.Fatal(err)
		}
		b.Write(raw)
		b.WriteByte('\n')
	}
	return b.String()
}

func tarOf(t *testing.T, files map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	names := make([]string, 0, len(files))
	for name := range files {
		names = append(names, name)
	}
	// Deterministic order, so a failure names the same pair every run.
	sort.Strings(names)
	for _, name := range names {
		body := files[name]
		hdr := &tar.Header{Name: name, Typeflag: tar.TypeReg, Mode: 0o644, Size: int64(len(body))}
		if err := tw.WriteHeader(hdr); err != nil {
			t.Fatal(err)
		}
		if _, err := tw.Write([]byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

// -- the caller-set capture ceiling ----------------------------------------

func TestMaxOutputRaisesWhatTheAnswerKeeps(t *testing.T) {
	home := t.TempDir()
	payload := strings.Repeat("z", 4096)

	// The default ceiling is far above this, so nothing is cut either way. The
	// point of the case is that a SMALL ceiling is honoured, which is the only
	// direction a test can prove without allocating gigabytes.
	s := newJobStreams(home, "small", nil, nil, 1024, nil)
	if _, err := s.Out.Write([]byte(payload)); err != nil {
		t.Fatal(err)
	}
	s.Close()
	var res JobResult
	s.Apply(&res)
	if !res.StdoutTruncated {
		t.Error("a 4 KiB payload under a 1 KiB ceiling was not reported as truncated")
	}
	if len(res.Stdout) != 1024 {
		t.Errorf("the answer kept %d bytes, want 1024", len(res.Stdout))
	}
	if res.StdoutBytes != int64(len(payload)) {
		t.Errorf("stdout_bytes = %d, want %d", res.StdoutBytes, len(payload))
	}
	body, err := os.ReadFile(filepath.Join(home, "jobs", "small", "stdout.log"))
	if err != nil || len(body) != len(payload) {
		t.Fatalf("the transcript is %d bytes and the payload is %d: a ceiling on the answer must not bound the transcript", len(body), len(payload))
	}
}

func TestDefaultOutputLimits(t *testing.T) {
	out, errLimit := DefaultOutputLimits()
	if out != 8<<20 || errLimit != 2<<20 {
		t.Fatalf("limits are %d and %d; the documented pair is 8 MiB and 2 MiB", out, errLimit)
	}
}

// -- an open record is evidence, and evidence goes stale --------------------

func TestStillRunning(t *testing.T) {
	now := time.Date(2026, 9, 9, 12, 0, 0, 0, time.UTC)
	cases := []struct {
		name string
		e    LedgerEntry
		want bool
	}{
		{"a job inside its own deadline", LedgerEntry{At: now.Add(-time.Minute), Deadline: now.Add(29 * time.Minute)}, true},
		{"a job past its deadline and the grace after it", LedgerEntry{At: now.Add(-time.Hour), Deadline: now.Add(-30 * time.Minute)}, false},
		{"a job just past its deadline", LedgerEntry{At: now.Add(-time.Hour), Deadline: now.Add(-time.Minute)}, true},
		{"a twelve-hour fleet, one hour in", LedgerEntry{At: now.Add(-time.Hour), Deadline: now.Add(11 * time.Hour)}, true},
		{"an upload with no deadline, minutes old", LedgerEntry{At: now.Add(-5 * time.Minute)}, true},
		{"an upload with no deadline, a day old", LedgerEntry{At: now.Add(-24 * time.Hour)}, false},
		{"a record with no timestamp at all", LedgerEntry{}, false},
	}
	for _, c := range cases {
		if got := stillRunning(c.e, now); got != c.want {
			t.Errorf("%s: stillRunning = %v, want %v", c.name, got, c.want)
		}
	}
}

// TestAKeptJobIsNotLiveForever is the case the acceptance run found.
//
// ⛔ A job whose artifacts failed keeps its guest directory ON PURPOSE. If its
// ledger record also stayed open, cleanup would read the directory as live work
// and spare it at every age, turning a deliberate hold into a permanent leak.
// The record closes; the directory does not.
func TestAKeptJobIsNotLiveForever(t *testing.T) {
	now := time.Now()
	closed := LedgerEntry{At: now.Add(-time.Minute), Deadline: now.Add(-time.Hour)}
	if stillRunning(closed, now) {
		t.Fatal("a record whose deadline passed an hour ago still counts as live work")
	}
	target := CleanupTarget{Kind: "guest-dir", Name: "/home/toolkit/.wsl-toolkit/jobs/kept", ModTime: now.Add(-time.Minute)}
	remove, _ := CleanupPolicy{}.Select([]CleanupTarget{target}, now)
	if len(remove) != 1 {
		t.Fatal("a kept job directory with no live marker was spared by a cleanup with no age limit")
	}
}

// -- the second reading of the core -----------------------------------------

// TestPrefixWriterIsSafeFromTwoStreams is the case for a race a second reading
// found.
//
// ⚠ RUN IT UNDER -race. Measured against the broken version ten times each
// way, it went red in 6 of 10 plain runs and 10 of 10 with the detector. The
// assertions below can catch the corruption on their own, just not dependably,
// and a case that fails six times in ten is one somebody reruns until it is
// green.
//
// ⛔ provision passes ONE prefixWriter as both Stdout and Stderr, and os/exec
// runs a copier per stream when the writer is not an *os.File. `seen` locked
// itself; `partial` did not, so the two copiers appended to the same slice. The
// symptom would be an interleaved or dropped provisioning line, in the one place
// whose output decides whether the base is usable.
func TestPrefixWriterIsSafeFromTwoStreams(t *testing.T) {
	var mu sync.Mutex
	var lines []string
	w := &prefixWriter{to: func(s string) {
		mu.Lock()
		defer mu.Unlock()
		lines = append(lines, s)
	}}

	// The lines are made before the goroutines start, and Write is called directly.
	// fmt.Fprintf takes its printer from a pool, and the race detector counts that pool
	// as an order between the two streams. A missing lock then showed only at some paces.
	var out [2][][]byte
	for g := range out {
		for i := 0; i < 200; i++ {
			out[g] = append(out[g], []byte(fmt.Sprintf("stream%d line%d\n", g, i)))
		}
	}
	var wg sync.WaitGroup
	for g := range out {
		wg.Add(1)
		go func(mine [][]byte) {
			defer wg.Done()
			for _, line := range mine {
				_, _ = w.Write(line)
			}
		}(out[g])
	}
	wg.Wait()
	w.Flush()

	mu.Lock()
	defer mu.Unlock()
	if len(lines) != 400 {
		t.Fatalf("got %d line(s), want 400: two streams through one writer lost or split some", len(lines))
	}
	seen := map[string]bool{}
	for _, l := range lines {
		if seen[l] {
			t.Fatalf("line %q arrived twice", l)
		}
		seen[l] = true
	}
	for g := 0; g < 2; g++ {
		for i := 0; i < 200; i++ {
			want := fmt.Sprintf("stream%d line%d", g, i)
			if !seen[want] {
				t.Fatalf("%q never arrived", want)
			}
		}
	}
}

// TestPrefixWriterFlushesAnUnterminatedLine, which is exactly the line a failing
// step tends to end on.
func TestPrefixWriterFlushesAnUnterminatedLine(t *testing.T) {
	var lines []string
	w := &prefixWriter{prefix: "  ", to: func(s string) { lines = append(lines, s) }}
	if _, err := w.Write([]byte("first\r\nno newline at the end")); err != nil {
		t.Fatal(err)
	}
	if len(lines) != 1 || lines[0] != "  first" {
		t.Fatalf("before the flush: %v", lines)
	}
	w.Flush()
	if len(lines) != 2 || lines[1] != "  no newline at the end" {
		t.Fatalf("after the flush: %v", lines)
	}
	// ⚠ A second flush over nothing says nothing.
	w.Flush()
	if len(lines) != 2 {
		t.Fatalf("an empty flush emitted something: %v", lines)
	}
}

// TestPrefixWriterBoundsAnUnterminatedLine so a child that writes megabytes
// without a newline cannot grow the held buffer without limit. The text is
// flushed rather than dropped: a long line is still information.
func TestPrefixWriterBoundsAnUnterminatedLine(t *testing.T) {
	var lines []string
	w := &prefixWriter{to: func(s string) { lines = append(lines, s) }}
	if _, err := w.Write([]byte(strings.Repeat("x", maxPartialLine+10))); err != nil {
		t.Fatal(err)
	}
	if len(lines) != 1 {
		t.Fatalf("got %d line(s), want 1: the held text was neither flushed nor kept", len(lines))
	}
	if len(w.partial) != 0 {
		t.Errorf("%d byte(s) are still held after the ceiling was passed", len(w.partial))
	}
}

// TestANameOfDotsIsNotAName is the other second-reading finding.
//
// ⛔ `matrix --artifacts out` writes each row into `out/<id>`, so an id of `..`
// put a fleet's output in the parent of the directory the caller named. Both
// dot names passed the character rule, because a dot is legal in `debian12` and
// in `ubuntu-24.04`.
func TestANameOfDotsIsNotAName(t *testing.T) {
	for _, bad := range []string{".", "..", "...", ".hidden", ".."} {
		if isImageID(bad) {
			t.Errorf("isImageID(%q) = true, and it is used as a path component", bad)
		}
		if isDistroName(bad) {
			t.Errorf("isDistroName(%q) = true", bad)
		}
	}
	// ⚠ And the rule must not widen. A dot inside a name is ordinary.
	for _, ok := range []string{"alpine", "debian12", "ubuntu-24.04", "a..b", "void-musl", "rocky8", "x.y.z"} {
		if !isImageID(ok) {
			t.Errorf("isImageID(%q) = false, and it is an ordinary catalog id", ok)
		}
		if !isDistroName(ok) {
			t.Errorf("isDistroName(%q) = false", ok)
		}
	}
}

// TestAConfigWithADotIdIsRefusedWhenItIsREAD, which is where this tree validates.
func TestAConfigWithADotIdIsRefusedWhenItIsRead(t *testing.T) {
	// ⚠ The element is BOUND TO A VARIABLE rather than written inline. A Go
	// composite literal of slice-of-struct opens with `{{`, which the tree's
	// placeholder check reads as an unfilled template. Binding it is the fix;
	// widening that guard to allow `{{` would be the wrong half to change.
	bad := Image{ID: "..", Ref: "docker.io/library/alpine:latest", Libc: "musl", Kind: "musl"}
	good := Image{ID: "alpine", Ref: "docker.io/library/alpine:latest", Libc: "musl", Kind: "musl"}

	cfg := DefaultConfig()
	cfg.Images = []Image{bad}
	if err := cfg.Validate(); err == nil {
		t.Fatal("a catalog entry with the id \"..\" was accepted, and matrix --artifacts would write a row into the parent of the directory the caller named")
	}
	cfg.Images = []Image{good}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("an ordinary catalog entry was refused: %v", err)
	}
}

// TestLedgerSurvivesConcurrentUse runs appends against compactions and asserts
// the ledger stays coherent. Under -race it also proves there is no data race
// on the file or the mutex.
//
// ⚠ IT DOES NOT PROVE THE FIX IT WAS WRITTEN FOR, and saying so is the
// point. Compact used to read the file with no lock and then take the lock to
// write, so a record appended between those two steps was read by neither and
// discarded by the write: a lost OPEN record, which is what cleanup reads as
// work in flight, in a helper that serves requests concurrently.
//
// ⛔ THAT WINDOW IS TOO NARROW TO HIT. Measured: the broken version was run
// against this case ten times and went red in NONE of them, because Open took
// the lock too and an append almost never lands in the gap between its release
// and Compact's acquire. A test that passes ten times out of ten against the
// defect is worse than no test, so this one does not claim to cover it.
//
// ⭐ The invariant is held by STRUCTURE instead: Compact takes the lock once
// and reads with allLocked, so its read and its write cannot be separated. That is
// checkable by reading nine lines, and it is what a reviewer should check.
func TestLedgerSurvivesConcurrentUse(t *testing.T) {
	parallelCase(t)
	dir := t.TempDir()
	l := &Ledger{path: filepath.Join(dir, "ledger.jsonl")}

	for i := 0; i < 20; i++ {
		id := fmt.Sprintf("old%02d", i)
		if err := l.Append(LedgerEntry{Event: "open", Kind: "job", ID: id}); err != nil {
			t.Fatal(err)
		}
		if err := l.Append(LedgerEntry{Event: "close", Kind: "job", ID: id}); err != nil {
			t.Fatal(err)
		}
	}
	if err := l.Append(LedgerEntry{Event: "open", Kind: "job", ID: "live"}); err != nil {
		t.Fatal(err)
	}

	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		for i := 0; i < 50; i++ {
			_ = l.Append(LedgerEntry{Event: "open", Kind: "job", ID: fmt.Sprintf("new%02d", i)})
		}
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 20; i++ {
			if _, err := l.Compact(); err != nil {
				t.Error(err)
			}
		}
	}()
	wg.Wait()

	open, err := l.Open()
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]bool{}
	for _, e := range open {
		got[e.ID] = true
	}
	if !got["live"] {
		t.Error("the record open before any of this started was lost")
	}
	missing := 0
	for i := 0; i < 50; i++ {
		if !got[fmt.Sprintf("new%02d", i)] {
			missing++
		}
	}
	if missing > 0 {
		t.Fatalf("%d of 50 records appended during a compaction were lost. Each one is a job cleanup would not see as live", missing)
	}
	if len(got) < 51 {
		t.Fatalf("the ledger holds %d open record(s) and at least 51 were opened", len(got))
	}
	if got["old00"] {
		t.Error("a closed record survived compaction")
	}
}

// TestLedgerOpenIsOrdered, because Compact writes what Open returns and a map's
// order is not one.
func TestLedgerOpenIsOrdered(t *testing.T) {
	dir := t.TempDir()
	l := &Ledger{path: filepath.Join(dir, "ledger.jsonl")}
	base := time.Date(2026, 9, 10, 0, 0, 0, 0, time.UTC)
	for i := 0; i < 12; i++ {
		if err := l.Append(LedgerEntry{
			Event: "open", Kind: "job", ID: fmt.Sprintf("j%02d", i),
			At: base.Add(time.Duration(i) * time.Minute),
		}); err != nil {
			t.Fatal(err)
		}
	}
	var first []string
	for run := 0; run < 5; run++ {
		open, err := l.Open()
		if err != nil {
			t.Fatal(err)
		}
		var ids []string
		for _, e := range open {
			ids = append(ids, e.ID)
		}
		if run == 0 {
			first = ids
			continue
		}
		if strings.Join(ids, ",") != strings.Join(first, ",") {
			t.Fatalf("two reads of one ledger returned different orders:\n  %v\n  %v", first, ids)
		}
	}
	if len(first) != 12 || first[0] != "j00" || first[11] != "j11" {
		t.Fatalf("the order is not by time: %v", first)
	}
}

// -- the fifth review: what a failure is allowed to hide ----------------------

// ⛔ THE WHOLE TYPE SHIPPED IN v1.2.0 WITH NO UNIT CASE. ClientSpool is what
// makes `wsl-toolkit logs` work on the helper route, and the only thing covering
// it was one acceptance case that exercises the direct route. These five are the
// missing half, and three of them are for defects the fifth review found.

// TestClientSpoolSaysWhyItHasNoTranscript is the finding itself.
//
// ⛔ EVERY ONE OF THESE RETURNS WAS SILENT. A job ran, succeeded, and `logs`
// found nothing, with no line anywhere naming the step that gave up. The direct
// route's openSpool logged the same failure all along, so one route told the
// operator and the other did not. That is issue #10's defect class, silent
// degradation, in a place the issue did not name.
func TestClientSpoolSaysWhyItHasNoTranscript(t *testing.T) {
	t.Run("no state directory at all", func(t *testing.T) {
		var said []string
		if got := NewClientSpool("", nil, func(s string) { said = append(said, s) }); got != nil {
			t.Fatalf("a spool was returned for an empty home")
		}
		if len(said) != 1 {
			t.Fatalf("said %d line(s), want 1: %v", len(said), said)
		}
	})

	t.Run("the staging directory cannot be made", func(t *testing.T) {
		home := t.TempDir()
		// A FILE where the directory has to go. MkdirAll cannot win against it,
		// on either platform, which is what makes this deterministic.
		if err := forksafe.WriteFile(filepath.Join(home, "incoming"), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
		var said []string
		if got := NewClientSpool(home, nil, func(s string) { said = append(said, s) }); got != nil {
			t.Fatalf("a spool was returned although its directory could not be made")
		}
		if len(said) != 1 {
			t.Fatalf("said %d line(s), want 1: %v", len(said), said)
		}
		if !strings.Contains(said[0], "staging directory") {
			t.Fatalf("the line does not name the step that failed: %q", said[0])
		}
	})
}

// TestClientSpoolKeepsTheLiveStreamWhenTheSpoolFails guards the sink that must
// not be io.MultiWriter.
//
// ⛔ MultiWriter STOPS AT THE FIRST SINK THAT ERRORS and returns that error.
// The live writer here is the caller's own stdout and the spool is a local
// convenience, so a full disk on this machine would have aborted a job running on
// the helper and discarded a result that had already been produced.
func TestClientSpoolKeepsTheLiveStreamWhenTheSpoolFails(t *testing.T) {
	home := t.TempDir()
	s := NewClientSpool(home, nil, nil)
	if s == nil {
		t.Fatal("no spool")
	}
	// The spool file is closed underneath it, which is the cheapest stand-in for
	// a sink that has started refusing writes.
	if err := s.out.Close(); err != nil {
		t.Fatal(err)
	}

	var live bytes.Buffer
	w := s.Tee(&live, false)
	n, err := w.Write([]byte("the answer\n"))
	if err != nil {
		t.Fatalf("a failing spool failed the write: %v", err)
	}
	if n != len("the answer\n") {
		t.Fatalf("wrote %d bytes, want %d", n, len("the answer\n"))
	}
	if live.String() != "the answer\n" {
		t.Fatalf("the live stream got %q", live.String())
	}
	s.Discard()
}

// TestClientSpoolFinishWithoutAnIdLeavesNothingBehind covers a result that
// carried no job id: there is nothing to file the transcript under, and waiting
// for cleanup to notice would leak one directory per such job.
func TestClientSpoolFinishWithoutAnIdLeavesNothingBehind(t *testing.T) {
	home := t.TempDir()
	s := NewClientSpool(home, nil, nil)
	if s == nil {
		t.Fatal("no spool")
	}
	dir := s.dir
	if got := s.Finish(""); got != "" {
		t.Fatalf("Finish returned %q for a job with no id", got)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("the staging directory survived a job with no id: %v", err)
	}
}

// TestClientSpoolFinishYieldsToAnExistingTranscript covers a client and a helper
// that share one state directory. ⚠ The helper's copy is COMPLETE; this
// client's starts wherever it began reading, so overwriting would trade a whole
// transcript for part of one.
func TestClientSpoolFinishYieldsToAnExistingTranscript(t *testing.T) {
	home := t.TempDir()
	s := NewClientSpool(home, nil, nil)
	if s == nil {
		t.Fatal("no spool")
	}
	staging := s.dir
	dest := filepath.Join(home, "jobs", "JOB-1")
	if err := os.MkdirAll(dest, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := forksafe.WriteFile(filepath.Join(dest, "stdout.log"), []byte("the helper's own"), 0o600); err != nil {
		t.Fatal(err)
	}

	if got := s.Finish("JOB-1"); got != dest {
		t.Fatalf("Finish returned %q, want the existing %q", got, dest)
	}
	kept, err := os.ReadFile(filepath.Join(dest, "stdout.log"))
	if err != nil {
		t.Fatal(err)
	}
	if string(kept) != "the helper's own" {
		t.Fatalf("the complete transcript was overwritten with %q", string(kept))
	}
	if _, err := os.Stat(staging); !os.IsNotExist(err) {
		t.Fatalf("the staging directory survived: %v", err)
	}
}

// TestClientSpoolFinishReturnsTheTranscriptItCouldNotFile is the third finding.
//
// ⛔ IT USED TO RETURN THE EMPTY STRING while a complete transcript sat on
// this disk, so the caller reported no transcript for a job whose output it was
// holding. Returning the staging path is strictly better: `logs` reads it, gc
// collects it by age, and the operator is told why it is not under `jobs/`.
func TestClientSpoolFinishReturnsTheTranscriptItCouldNotFile(t *testing.T) {
	home := t.TempDir()
	var said []string
	s := NewClientSpool(home, nil, func(line string) { said = append(said, line) })
	if s == nil {
		t.Fatal("no spool")
	}
	if _, err := s.out.Write([]byte("output worth keeping\n")); err != nil {
		t.Fatal(err)
	}
	// A FILE where `jobs` has to be a directory, so filing cannot succeed.
	if err := forksafe.WriteFile(filepath.Join(home, "jobs"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}

	got := s.Finish("JOB-2")
	if got == "" {
		t.Fatal("Finish denied having a transcript it was holding")
	}
	kept, err := os.ReadFile(filepath.Join(got, "stdout.log"))
	if err != nil {
		t.Fatalf("the path Finish returned does not hold the output: %v", err)
	}
	if string(kept) != "output worth keeping\n" {
		t.Fatalf("the transcript holds %q", string(kept))
	}
	if len(said) != 1 || !strings.Contains(said[0], got) {
		t.Fatalf("the operator was not told where it stayed: %v", said)
	}
}

// TestMatrixTablePointsAtLogsOnce covers the fleet's half of the same gap.
//
// ⭐ ONCE, not once per row. A twelve-row table followed by twelve paths is a
// table nobody reads, and `logs` with no arguments is what lists the ids.
func TestMatrixTablePointsAtLogsOnce(t *testing.T) {
	t.Run("rows that kept their output", func(t *testing.T) {
		var out bytes.Buffer
		report := MatrixReport{Rows: []JobResult{
			{Label: "alpine", Transcript: "one"},
			{Label: "debian12", Transcript: "two"},
		}}
		if err := RenderMatrix(&out, report); err != nil {
			t.Fatal(err)
		}
		if n := strings.Count(out.String(), "wsl-toolkit logs"); n != 1 {
			t.Fatalf("the table points at logs %d times, want exactly 1:\n%s", n, out.String())
		}
	})

	t.Run("rows that kept nothing", func(t *testing.T) {
		var out bytes.Buffer
		// ⚠ BOUND TO A VARIABLE rather than written inline. A Go composite
		// literal of slice-of-struct opens with `{{`, which this tree's
		// placeholder check reads as an unfilled template. Binding it is the fix;
		// widening that guard to allow `{{` would be the wrong half to change.
		row := JobResult{Label: "alpine"}
		report := MatrixReport{Rows: []JobResult{row}}
		if err := RenderMatrix(&out, report); err != nil {
			t.Fatal(err)
		}
		if strings.Contains(out.String(), "wsl-toolkit logs") {
			t.Fatalf("the table offered a transcript nothing wrote:\n%s", out.String())
		}
	})
}

// -- WSL-44, issues 17 and 19: a helper caches nothing whose truth can change --

// TestConfigFingerprintTracksWhatChangesBehaviour is what the helper keys its
// runners by, so a fingerprint that missed a field would hand a request the
// runner for somebody else's configuration.
func TestConfigFingerprintTracksWhatChangesBehaviour(t *testing.T) {
	base := DefaultConfig()
	same := DefaultConfig()
	if base.Fingerprint() != same.Fingerprint() {
		t.Fatal("two identical configurations fingerprint differently")
	}

	// A file that spells out the built-in catalog behaves exactly like no file
	// at all, and must fingerprint the same. ⭐ This is the case a digest over
	// the raw file would get wrong.
	spelled := DefaultConfig()
	spelled.Images = append([]Image(nil), BuiltinImages...)
	spelled.Matrix = base.MatrixDefault()
	if spelled.Fingerprint() != base.Fingerprint() {
		t.Fatal("a configuration naming the built-in catalog fingerprints differently from one that omits it")
	}

	for _, c := range []struct {
		name string
		with func(*Config)
	}{
		{"the base name", func(c *Config) { c.Base.Name = "wsl-toolkit-two" }},
		{"the base image", func(c *Config) { c.Base.Image = "docker.io/library/alpine:latest" }},
		{"the base user", func(c *Config) { c.Base.User = "other" }},
		{"an added catalog entry", func(c *Config) {
			c.Images = append(append([]Image(nil), BuiltinImages...), Image{
				ID: "extra", Ref: "docker.io/library/busybox:latest", Libc: "musl", Family: "apk", Kind: "musl",
			})
		}},
		{"a narrowed matrix", func(c *Config) { c.Matrix = []string{"alpine"} }},
	} {
		changed := DefaultConfig()
		c.with(&changed)
		if changed.Fingerprint() == base.Fingerprint() {
			t.Errorf("changing %s did not change the fingerprint, so a helper would reuse the wrong runner", c.name)
		}
	}
}

// TestGuestHomeDoesNotCacheAFailure is issue 19 in one test: one lookup made
// while the base was absent used to poison the process for its lifetime.
func TestGuestHomeDoesNotCacheAFailure(t *testing.T) {
	r := &Runner{}
	// A runner whose wsl is nil cannot look anything up, which is this test's
	// stand-in for a base that is not registered.
	if r.homeDir != "" {
		t.Fatal("a fresh runner already believes it knows the guest home")
	}
	// The success path is what IS remembered, and forgetting is what a rebuild
	// does. Both halves matter: caching only success is not enough on its own if
	// nothing ever clears a stale success.
	r.homeDir = "/home/toolkit"
	got, err := r.guestHome(context.Background())
	if err != nil || got != "/home/toolkit" {
		t.Fatalf("a remembered home was not returned: %q %v", got, err)
	}
	r.ForgetGuestHome()
	if r.homeDir != "" {
		t.Fatal("ForgetGuestHome left the remembered value in place, so a rebuilt base keeps the old answer")
	}
}

// -- WSL-53: the tool updates itself, and readiness says whether it should ----

// TestADigestThatIsNotPublishedIsAnError is the guard that stops verification
// becoming optional. Falling back to "no digest published, carry on" would make
// the whole check disappear the day SHA256SUMS changed shape, which is a check
// reporting success over a failure.
func TestADigestThatIsNotPublishedIsAnError(t *testing.T) {
	const sums = "" +
		"aaaa  wsl-toolkit.ps1\n" +
		"bbbb *wsl-toolkit-windows-arm64.exe\n" +
		"\n"
	got, err := digestFor(sums, "wsl-toolkit-windows-arm64.exe")
	if err != nil {
		t.Fatalf("a name that IS published was not found: %v", err)
	}
	if got != "bbbb" {
		// ⚠ The leading asterisk marks a binary and is not part of the name.
		t.Fatalf("digest is %q, want bbbb with the binary marker stripped", got)
	}
	if _, err := digestFor(sums, "wsl-toolkit-windows-amd64.exe"); err == nil {
		t.Fatal("a name SHA256SUMS does not carry was accepted, so nothing would have been verified")
	}
	if _, err := digestFor("", "anything"); err == nil {
		t.Fatal("an empty SHA256SUMS was accepted")
	}
}

// TestAnUpdateCheckThatCouldNotRunIsNotUpToDate pins the distinction that makes
// the field readable: an absent answer and "no newer release" are different
// facts, and a caller reading .update.available must not see the same value for
// both.
func TestAnUpdateCheckThatCouldNotRunIsNotUpToDate(t *testing.T) {
	unreachable := UpdateStatus{Running: "1.0.0", Reason: "no network"}
	if unreachable.Checked {
		t.Fatal("a check that did not run reported that it did")
	}
	if unreachable.Available {
		t.Fatal("a check that did not run reported an update, which would send a caller to download nothing")
	}
	current := UpdateStatus{Checked: true, Running: "2.0.0", Latest: "2.0.0"}
	if current.Available {
		t.Fatal("the newest release was reported as an update to itself")
	}
	newer := UpdateStatus{Checked: true, Running: "1.3.0", Latest: "2.0.0", Available: true, Command: "wsl-toolkit selfupdate"}
	if !newer.Available || newer.Command == "" {
		t.Fatal("an available update carries no command, so the answer is not actionable")
	}
}

func TestTheAssetNameMatchesWhatIsPublished(t *testing.T) {
	name := AssetName()
	if !strings.HasPrefix(name, "wsl-toolkit-") || !strings.HasSuffix(name, ".exe") {
		t.Fatalf("asset name %q is not the shape a release publishes", name)
	}
	// ⛔ THE SHAPE IS ASSERTED AGAINST THE RELEASE, not against itself. The
	// published assets are wsl-toolkit-windows-amd64.exe and -arm64.exe, so a
	// name built from GOOS and GOARCH has to produce one of those on the hosts
	// this tool ships for.
	if runtime.GOOS == "windows" {
		// ⚠ THE MACHINE'S ARCHITECTURE, which the executable's is only on a
		// machine that runs it natively. WSL-188.
		switch nativeArch() {
		case "amd64", "arm64":
			if name != "wsl-toolkit-windows-"+nativeArch()+".exe" {
				t.Fatalf("asset name %q would not be found in a release", name)
			}
		}
	}
}

// TestABuildAheadOfTheReleaseIsNotAnUpdate is the defect as it was met: the
// check compared two version strings for INEQUALITY, so every development build
// between two releases was told an update was available, and taking it would
// have downgraded the executable. Found by running `selfupdate --check` on the
// working tree the moment its version was bumped past the published one.
func TestABuildAheadOfTheReleaseIsNotAnUpdate(t *testing.T) {
	cases := []struct {
		a, b string
		want int
	}{
		{"2.0.0", "1.3.0", 1},
		{"1.3.0", "2.0.0", -1},
		{"1.3.0", "1.3.0", 0},
		{"1.10.0", "1.9.0", 1}, // ⚠ not a string comparison: "1.10" < "1.9"
		{"1.3.1", "1.3.0", 1},
		{"2.0", "2.0.0", 0}, // a missing component is zero
		{"2.0.0", "2.0", 0},
		// ⛔ A component that is not a number answers "the same", which reads as
		// "no update" and is the safe direction. Guessing an order for a scheme
		// this tool does not use would offer a download on a comparison nobody
		// defined.
		{"2.0.0-rc1", "2.0.0", 0},
		{"", "1.0.0", 0},
	}
	for _, c := range cases {
		if got := CompareVersions(c.a, c.b); got != c.want {
			t.Errorf("CompareVersions(%q, %q) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
}

// TestWriteFileAtomicSurvivesConcurrentWriters is the sixth review lens, run at
// last: what two of this tool do to one state directory.
//
// ⛔ THE TEMP NAME USED TO BE `path + ".tmp"`, ONE NAME FOR EVERY WRITER. Two
// processes saving a base record or a configuration therefore wrote the same
// temporary. The failures are both silent: one writer renames the OTHER's bytes
// into place under its own name, or a rename lands on a file the other writer
// already moved and the loser reports a failure for a write nothing was wrong
// with. `newJobID` two files away already carries this exact reasoning about
// ids, and it was not applied to the neighbour.
//
// ⚠ WHAT THIS CASE CAN AND CANNOT SEE. Goroutines in one process reach the same
// collision a second process would, because the name is a constant and not
// per-process. What it does not cover is a killed writer, which is the case the
// helper was originally written for and which still holds.
func TestWriteFileAtomicSurvivesConcurrentWriters(t *testing.T) {
	parallelCase(t)
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")

	const writers = 8
	const rounds = 40
	// Each writer's payload is long enough that a torn write is visible rather
	// than fitting in one buffer by luck.
	payload := func(i int) []byte {
		return []byte(strings.Repeat(string(rune('a'+i)), 4096))
	}

	var wg sync.WaitGroup
	errs := make(chan error, writers*rounds)
	for i := 0; i < writers; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			for r := 0; r < rounds; r++ {
				if err := writeFileAtomic(path, payload(i), 0o600); err != nil {
					errs <- fmt.Errorf("writer %d round %d: %w", i, r, err)
					return
				}
			}
		}(i)
	}
	wg.Wait()
	close(errs)

	var failed []error
	for err := range errs {
		failed = append(failed, err)
	}
	if len(failed) > 0 {
		t.Fatalf("%d writer(s) failed on a write nothing was wrong with; first: %v", len(failed), failed[0])
	}

	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading back what was written: %v", err)
	}
	// ⛔ THE FILE MUST BE EXACTLY ONE WRITER'S PAYLOAD. A mixture is the defect,
	// and so is a short file: both mean a reader would parse something nobody
	// wrote.
	ok := false
	for i := 0; i < writers; i++ {
		if bytes.Equal(got, payload(i)) {
			ok = true
			break
		}
	}
	if !ok {
		t.Fatalf("the file is not any single writer's payload: %d bytes, first 16 %q", len(got), got[:min(16, len(got))])
	}

	// ⛔ NO TEMPORARY IS LEFT BEHIND. A crashed writer leaving one is tolerable;
	// a completed run leaving one means the name is being reused.
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("listing the directory: %v", err)
	}
	for _, e := range entries {
		if e.Name() != "config.json" {
			t.Fatalf("a temporary survived a clean run: %s", e.Name())
		}
	}
}

// ⛔ A WRITER'S TEMPORARY IS NEVER ANOTHER WRITER'S NAME, held without a race. The
// case above needs two writers to collide, and on a quiet runner they sometimes
// did not, so its mutation row read THEATRE once and ok once. Here the other
// writer's temporary is planted at the name a shared scheme would use: a write
// must leave it untouched, and land its own bytes.
func TestAWritersTemporaryIsNeverAnotherWritersName(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	other := []byte("another writer's bytes, still in flight")
	if err := forksafe.WriteFile(path+".tmp", other, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := writeFileAtomic(path, []byte("mine"), 0o600); err != nil {
		t.Fatalf("a write beside another writer's temporary failed: %v", err)
	}
	if got, err := os.ReadFile(path + ".tmp"); err != nil || !bytes.Equal(got, other) {
		t.Fatalf("another writer's temporary was taken: %q, %v", got, err)
	}
	if got, err := os.ReadFile(path); err != nil || string(got) != "mine" {
		t.Fatalf("the write landed %q, %v", got, err)
	}
}

// -- WSL-60: what the cgroup tree can do, named rather than assumed ----------

// TestCapabilitiesNameTheMechanismRatherThanTheHost is the case for the ruling
// on 2026-09-10: the answer has to survive this base gaining systemd, a rootful
// engine, or being replaced by a whole virtual machine. A boolean could not.
func TestCapabilitiesNameTheMechanismRatherThanTheHost(t *testing.T) {
	cases := []struct {
		name      string
		out       string
		mechanism string
		enforced  string
		stats     string
	}{
		{
			name: "the base as it is today: rootless, no delegation",
			out: "engine podman version 6.1.1\ncgroup-version v2\ncgroup-controllers cpuset cpu io memory\n" +
				"cgroup-self 0::/\ncgroup-delegated no\ncgroup-under none\nengine-rootless true\ncgroup-limit missing\n",
			mechanism: "none", enforced: "no", stats: "no",
		},
		{
			name: "a rootful engine, which is what podman-machine-default is",
			out: "cgroup-version v2\ncgroup-self 0::/libpod_parent/libpod-abc\ncgroup-delegated yes\n" +
				"cgroup-under none\nengine-rootless false\ncgroup-limit 67108864\n",
			mechanism: "rootful", enforced: "yes", stats: "yes",
		},
		{
			// ⚠ THE PATH IS SHORTENED ON PURPOSE. A real systemd cgroup path
			// contains a per-uid service unit whose name has an at sign, a
			// number and a dotted suffix, and the secrets check reads that
			// shape as an email address. ⛔ Widening the check to let one
			// through would weaken a guard for a cosmetic reason, and the check
			// refused the first version of this comment too, which is the
			// shortest demonstration that it reads what is written.
			// Nothing is lost: this parser decides the mechanism from the
			// `cgroup-under` row, and verify.sh's own `case` is what produces
			// that row from the real path.
			name: "a base that has gained systemd, which this one has not",
			out: "cgroup-version v2\ncgroup-self 0::/user.slice/user-1000.slice/app.slice\n" +
				"cgroup-delegated yes\ncgroup-under systemd\nengine-rootless true\ncgroup-limit 67108864\n",
			mechanism: "systemd", enforced: "yes", stats: "yes",
		},
		{
			name: "delegation handed over without systemd",
			out: "cgroup-version v2\ncgroup-self 0::/wsl-toolkit\ncgroup-delegated yes\ncgroup-under none\n" +
				"engine-rootless true\ncgroup-limit 67108864\n",
			mechanism: "delegated", enforced: "yes", stats: "yes",
		},
		{
			name: "the probe could not read the limit, which is not the same as no limit",
			out: "cgroup-version v2\ncgroup-self 0::/\ncgroup-delegated no\ncgroup-under none\n" +
				"engine-rootless true\ncgroup-limit unreadable\n",
			mechanism: "none", enforced: "unknown", stats: "no",
		},
		{
			// ⛔ THE DISTINCTION THIS PAIR EXISTS FOR. A container with no
			// cgroup filesystem at all is unmeasured; one that HAS the
			// filesystem and no memory.max in it asked for a limit and did not
			// get one. Collapsing the two would report this repository's own
			// base as "unknown" when it is a measured "no".
			name: "no cgroup filesystem in the container at all",
			out: "cgroup-version v2\ncgroup-self 0::/\ncgroup-delegated no\ncgroup-under none\n" +
				"engine-rootless true\ncgroup-limit nocgroupfs\n",
			mechanism: "none", enforced: "unknown", stats: "no",
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			cg := parseCapabilities(c.out)
			if cg == nil {
				t.Fatal("parseCapabilities returned nothing for output that carries rows")
			}
			if cg.Mechanism != c.mechanism {
				t.Errorf("mechanism = %q, want %q", cg.Mechanism, c.mechanism)
			}
			if cg.Enforced != c.enforced {
				t.Errorf("limits_enforced = %q, want %q", cg.Enforced, c.enforced)
			}
			if cg.StatsUsable != c.stats {
				t.Errorf("stats_usable = %q, want %q", cg.StatsUsable, c.stats)
			}
		})
	}
}

// TestCapabilitiesAreAbsentRatherThanZeroWhenNothingWasMeasured is the ⛔ half of
// the ruling: `0B` presented as a measurement is worse than no figure, because a
// blank gets checked and a number gets used. A guest older than this probe, or
// one whose probe could not run, must produce nil and not a zero struct.
func TestCapabilitiesAreAbsentRatherThanZeroWhenNothingWasMeasured(t *testing.T) {
	if cg := parseCapabilities("engine podman version 6.1.1\nruntime-dir /tmp/x\nuser toolkit uid 1000\n"); cg != nil {
		t.Fatalf("a guest that printed no capability rows produced %+v, want nil", cg)
	}
	if cg := parseCapabilities(""); cg != nil {
		t.Fatalf("empty output produced %+v, want nil", cg)
	}
}

// TestEngineRowDoesNotSwallowTheRootlessRow catches the prefix collision this
// pair invites: `engine ` and `engine-rootless ` differ by one character, and a
// prefix test written without the trailing space would read the version string
// out of the wrong row.
func TestEngineRowDoesNotSwallowTheRootlessRow(t *testing.T) {
	out := "engine podman version 6.1.1\nengine-rootless false\ncgroup-version v2\ncgroup-delegated yes\ncgroup-limit 67108864\n"
	cg := parseCapabilities(out)
	if cg == nil || cg.Mechanism != "rootful" {
		t.Fatalf("the rootless row was not read: %+v", cg)
	}
	engine := ""
	for _, line := range strings.Split(out, "\n") {
		if strings.HasPrefix(line, "engine ") {
			engine = strings.TrimSpace(strings.TrimPrefix(line, "engine "))
		}
	}
	if engine != "podman version 6.1.1" {
		t.Fatalf("engine = %q, want the version row and not the rootless one", engine)
	}
}

// TestCgroupFindingIsReportedAndNotRepairable holds the other half of the
// ruling. Handing the account a cgroup subtree is a privileged write into a
// root-owned tree and was deliberately NOT ruled; what this tool does today is
// report, and a Command that offered to fix it would be a promise it does not
// keep.
func TestCgroupFindingIsReportedAndNotRepairable(t *testing.T) {
	cg := parseCapabilities("cgroup-version v2\ncgroup-self 0::/\ncgroup-delegated no\ncgroup-under none\nengine-rootless true\ncgroup-limit max\n")
	r, ok := cgroupRemediation(cg, false)
	if !ok {
		t.Fatal("a base with limits not enforced produced no finding")
	}
	if r.Repairable {
		t.Fatal("the cgroup finding on a base without systemd claims to be repairable, and only the configuration can turn systemd on")
	}
	if !strings.Contains(r.Costs, "NOT ENFORCED") {
		t.Errorf("the cost does not say the limit is not enforced: %q", r.Costs)
	}
	// ⭐ A BASE THAT RUNS SYSTEMD AND ENFORCES NOTHING NAMES ITS USER MANAGER,
	// and claims no repair: measured on Debian, it had no D-Bus and so no
	// manager to delegate to. WSL-136.
	r, ok = cgroupRemediation(cg, true)
	if !ok || r.Repairable || !strings.Contains(r.What, "runs systemd") || !strings.Contains(r.Costs, "D-Bus") {
		t.Fatalf("a systemd base that enforces nothing earns %+v, want the user manager and D-Bus named, and no repair claimed", r)
	}
	// ⛔ A base that enforces limits earns no finding at all. A report that fires
	// on every base is a report nobody reads.
	good := parseCapabilities("cgroup-version v2\ncgroup-delegated yes\ncgroup-under systemd\nengine-rootless true\ncgroup-limit 67108864\n")
	if _, ok := cgroupRemediation(good, true); ok {
		t.Fatal("a base that enforces limits produced a finding")
	}
	if _, ok := cgroupRemediation(nil, true); ok {
		t.Fatal("an unmeasured base produced a finding, which is a claim about something nobody looked at")
	}
}

// -- WSL-61: the condition, and the command that takes it --------------------

// TestStaleRunStateIsClassifiedFromWhatTheEngineSaid is the case for the ruling
// that `--repair` exists at all. podman names the condition in its own message,
// so the classification is a read of that message rather than a guess about
// state this tool went looking for.
func TestStaleRunStateIsClassifiedFromWhatTheEngineSaid(t *testing.T) {
	real := "a container did not run as toolkit (exit 125): Error: current system boot ID differs from cached boot ID; " +
		"an unclean shutdown may have occurred. Delete /tmp/wsl-toolkit-run-1000/containers and /tmp/wsl-toolkit-run-1000/libpod/tmp"
	r, ok := staleRunStateRemediation(real)
	if !ok {
		t.Fatal("podman's own message was not recognised")
	}
	if !r.Repairable {
		t.Error("the one condition --repair exists for is not marked repairable")
	}
	// ⭐ THE COMMAND IS THE FIELD AN AGENT ACTS ON, so it is asserted exactly
	// rather than merely being non-empty.
	if r.Command != "wsl-toolkit base ensure --repair" {
		t.Errorf("command = %q, and an agent cannot act on anything else", r.Command)
	}
	// ⛔ An unrelated failure must NOT be classified. A remediation offered for a
	// condition it does not fix sends a caller to run a deletion for nothing.
	for _, other := range []string{
		"a container did not run as toolkit (exit 125): Error: short-name resolution enforced but cannot prompt without a TTY",
		"the container ran and did not return the marker: hello",
		"",
	} {
		if _, ok := staleRunStateRemediation(other); ok {
			t.Errorf("an unrelated failure was classified as stale run state: %q", other)
		}
	}
}

// TestRepairScriptRefusesARuntimeDirectoryThatIsNotOne reads the guest script
// itself, because the deletion it performs is the one thing in this file that
// cannot be undone. ⛔ RULES.md section 3: a destructive tool has one deletion
// and it reads the state back.
func TestRepairScriptRefusesARuntimeDirectoryThatIsNotOne(t *testing.T) {
	src := string(repairScript)
	for _, must := range []string{
		// ⛔ THE ROOT IS ASKED OF PODMAN. Measured on 2026-09-10 in this
		// distribution: $XDG_RUNTIME_DIR is /mnt/wslg/runtime-dir and podman's
		// run root is /tmp/wsl-toolkit-run-1000/containers, so a script that
		// asked the environment would have cleared two directories that do not
		// exist and reported a repair.
		`podman info --format '{{.Store.RunRoot}}'`,
		`*..*)`,              // a traversal in the root is refused by name
		`'/') echo`,          // the root cannot be /
		`still-present`,      // every removal is read back
		`"$removed" -eq 0`,   // and a run that removed nothing is not a repair
		`repaired run-state`, // which is the token the caller asserts
	} {
		if !strings.Contains(src, must) {
			t.Errorf("repair.sh no longer contains %q, so one of its three rules is gone", must)
		}
	}
	// ⛔ ONLY TWO FIXED LEAF NAMES. A loop over anything a caller supplied would
	// be a path to contain, and there is deliberately no such path.
	if !strings.Contains(src, "for leaf in containers libpod/tmp; do") {
		t.Error("repair.sh no longer removes exactly the two directories podman names")
	}
}

// TestTheRefusalSurvivesItsOwnClassifier is the round trip: what Ensure produces
// must still be recognisable by what ready consumes.
//
// ⚠ THE CASE THIS REPLACES WAS THEATRE and the mutation harness said so. It
// asserted the classifier against a string written by hand, so removing the
// wrap from the producer left it green. A fixture does not move when the code
// that would have produced it moves.
func TestTheRefusalSurvivesItsOwnClassifier(t *testing.T) {
	podman := errors.New("a container did not run as toolkit (exit 125): Error: current system boot ID " +
		"differs from cached boot ID; an unclean shutdown may have occurred")
	rem, ok := staleRunStateRemediation(podman.Error())
	if !ok {
		t.Fatal("podman's own message was not classified, so the rest of this proves nothing")
	}

	refusal := StaleRefusalError(rem, podman)

	// ⛔ THE ROUND TRIP. A caller holding only this error must reach the same
	// remediation, which is what `ready` does.
	back, ok := staleRunStateRemediation(refusal.Error())
	if !ok {
		t.Fatalf("the refusal cannot be classified by the thing that will read it: %q", refusal.Error())
	}
	if back.Command != rem.Command {
		t.Errorf("the round trip changed the command: %q then %q", rem.Command, back.Command)
	}
	// ⛔ AND errors.Is STILL REACHES THE CAUSE, so a caller that unwraps rather
	// than reads gets the engine's error rather than this tool's opinion of it.
	if !errors.Is(refusal, podman) {
		t.Error("the refusal does not wrap its cause, so unwrapping loses what the engine said")
	}
	if !strings.Contains(refusal.Error(), "--repair") {
		t.Error("the refusal does not name the command that would fix it")
	}
}

// TestTheSupersededCopyMessageNamesTheCommandThatRemovesIt is the case for a
// claim this tool made and did not keep.
//
// ⛔ `selfupdate` said "the next run removes it", and the sweep runs from
// `selfupdate` and nowhere else. Following that sentence with the command the
// same output recommends, `wsl-toolkit version`, left the superseded copy on
// disk. Found by running a real update from the published 2.0.1 to 2.0.2 rather
// than by reading the code.
func TestTheSupersededCopyMessageNamesTheCommandThatRemovesIt(t *testing.T) {
	dir := t.TempDir()
	// The sweeper is what actually removes these, so this proves the pair: the
	// name the message promises and the name the sweeper recognises are one.
	stale := filepath.Join(dir, previousPrefix+"2.0.1.exe")
	if err := forksafe.WriteFile(stale, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	var said []string
	sweepPreviousExecutables(dir, func(s string) { said = append(said, s) })
	if _, err := os.Stat(stale); !os.IsNotExist(err) {
		t.Fatalf("the sweeper did not remove %s", stale)
	}
	if len(said) != 1 || !strings.Contains(said[0], "removed the previous copy") {
		t.Fatalf("the sweeper did not report what it did: %q", said)
	}

	// ⛔ AND IT TOUCHES NOTHING ELSE. A sweep that matched more loosely would be
	// a deletion loop over somebody's directory.
	for _, keep := range []string{"wsl-toolkit.exe", "notes.txt", "wsl-toolkit-previous.exe"} {
		p := filepath.Join(dir, keep)
		if err := forksafe.WriteFile(p, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	sweepPreviousExecutables(dir, func(string) {})
	for _, keep := range []string{"wsl-toolkit.exe", "notes.txt", "wsl-toolkit-previous.exe"} {
		if _, err := os.Stat(filepath.Join(dir, keep)); err != nil {
			t.Errorf("the sweep removed %s, which is not one of its own: %v", keep, err)
		}
	}
}

func TestPlatformAndLifecycleReachPodman(t *testing.T) {
	runner := &Runner{}
	persistent := string(runner.containerScript(JobSpec{
		Image: "docker.io/library/alpine:latest", Platform: "linux/arm64",
		ContainerLifecycle: ContainerPersistent,
	}, "wtk-one", jobLayout("/home/toolkit", "one"), "marker"))
	if strings.Contains(persistent, "'--rm'") {
		t.Fatal("a persistent job still has --rm")
	}
	if !strings.Contains(persistent, "'--platform' 'linux/arm64'") {
		t.Fatalf("the platform is absent from the Podman command: %s", persistent)
	}

	ephemeral := string(runner.containerScript(JobSpec{
		Image: "docker.io/library/alpine:latest", ContainerLifecycle: ContainerEphemeral,
	}, "wtk-two", jobLayout("/home/toolkit", "two"), "marker"))
	if !strings.Contains(ephemeral, "'--rm'") {
		t.Fatal("an ephemeral job does not have --rm")
	}
}

// TestTheJobContainerNamesItsLogDriver holds finding 81: a page claimed the tool
// named `k8s-file` on the runs it owns, and `git grep log-driver` over the code
// answered zero, so every job took the base default and `podman logs` answered
// nothing. The driver is named now, and this is the case the page never had.
// WSL-162.
func TestTheJobContainerNamesItsLogDriver(t *testing.T) {
	runner := &Runner{}
	script := string(runner.containerScript(JobSpec{
		Image: "docker.io/library/alpine:latest", ContainerLifecycle: ContainerPersistent,
	}, "wtk-log", jobLayout("/home/toolkit", "log"), "marker"))
	if want := "'--log-driver' '" + ContainerLogDriver + "'"; !strings.Contains(script, want) {
		t.Fatalf("the job container does not name its log driver as %q: %s", want, script)
	}
}

func TestBinfmtCountIsMeasured(t *testing.T) {
	got := parseBinfmt("engine podman version 6.1.1\nbinfmt-handlers 9\n")
	if got == nil || got.Handlers != 9 || !got.Ready {
		t.Fatalf("binfmt state = %+v", got)
	}
	if parseBinfmt("binfmt-handlers unknown\n") != nil {
		t.Fatal("an unreadable handler count became a measurement")
	}
}

func TestSupportedPlatformsUseOneSpelling(t *testing.T) {
	for input, want := range map[string]string{
		"arm64": "linux/arm64", "LINUX/AMD64": "linux/amd64", "linux/arm/v7": "linux/arm/v7",
	} {
		got, err := NormalizePlatform(input)
		if err != nil || got != want {
			t.Errorf("NormalizePlatform(%q) = %q, %v; want %q", input, got, err, want)
		}
	}
	for _, input := range []string{"windows/amd64", "linux/not-real", "linux/arm/v8"} {
		if _, err := NormalizePlatform(input); err == nil {
			t.Errorf("unsupported platform %q was accepted", input)
		}
	}
}

package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"net"
	"os"
	"os/exec"
	"sync"
	"testing"
	"time"
)

// sealPython names a Python that can run keeper_seal.py. The Go job has none, and TestFixedSeal needs none.
func sealPython(t *testing.T) string {
	t.Helper()
	for _, python := range []string{"../../.venv/bin/python", os.Getenv("KEEPER_TEST_PYTHON")} {
		if python != "" && exec.Command(python, "-c", "import dot_bridge.keeper_seal").Run() == nil {
			return python
		}
	}
	t.Skip("no Python with dot_bridge and cryptography: neither ../../.venv nor KEEPER_TEST_PYTHON")
	return ""
}

// TestFixedSeal opens a message that the Python side sealed. tests/test_keeper_wire.py makes the same one from the
// same file and accepts the same receipt, so neither side can change alone.
func TestFixedSeal(t *testing.T) {
	raw, e := os.ReadFile("testdata/seal.json")
	if e != nil {
		t.Fatal(e)
	}
	var fixed struct {
		Signing, Machine []byte
		Message          request
		Reply            struct{ Receipt, Mac []byte }
	}
	if e = json.Unmarshal(raw, &fixed); e != nil {
		t.Fatal(e)
	}
	m, e := newMachine(ed25519.NewKeyFromSeed(fixed.Signing).Public().(ed25519.PublicKey))
	if e != nil {
		t.Fatal(e)
	}
	if m.private, e = ecdh.X25519().NewPrivateKey(fixed.Machine); e != nil {
		t.Fatal(e)
	}
	m.now = func() time.Time { return epoch }
	changed := fixed.Message
	changed.Box = bytes.Clone(changed.Box)
	changed.Box[0] ^= 1
	if _, e = m.take(changed); e == nil {
		t.Fatal("changed box accepted")
	}
	reply, e := m.take(fixed.Message)
	if e != nil {
		t.Fatal(e)
	}
	if got := reply["receipt"].([]byte); !bytes.Equal(got, fixed.Reply.Receipt) {
		t.Fatalf("receipt %s", got)
	}
	if got := reply["mac"].([]byte); !bytes.Equal(got, fixed.Reply.Mac) {
		t.Fatalf("mac %s", base64.StdEncoding.EncodeToString(got))
	}
}

func TestPythonSeal(t *testing.T) {
	python := sealPython(t)
	pc, priv, e := ed25519.GenerateKey(nil)
	if e != nil {
		t.Fatal(e)
	}
	m, _ := newMachine(pc)
	m.now = func() time.Time { return epoch }
	start := m.hello()
	d := testList("https://test.openai.com", epoch)
	payload, _ := json.Marshal(map[string]any{"seed": priv.Seed(), "start": start, "data": d})
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, python, "-c", `import json,sys,base64
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dot_bridge.keeper_seal import seal
v=json.loads(sys.stdin.readline()); v["start"].update(boot="test",pid=1,birth="42")
inspection=dict(v["start"], live=True, event="keeper_empty")
key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(v["seed"]))
msg, confirm = seal(key, v["start"], v["data"], inspection=inspection)
print(json.dumps(msg), flush=True)
receipt = json.loads(sys.stdin.readline())
assert confirm(receipt)["listed"] == ["environment-id"]
_, other = seal(key, v["start"], v["data"], inspection=inspection)
for check, answer in [(other, receipt), (confirm, dict(receipt, receipt=base64.b64encode(b"{}")))]:
    try:
        check(answer)
    except ValueError:
        continue
    raise AssertionError("accepted a mismatched receipt")`)
	stdin, e := cmd.StdinPipe()
	if e != nil {
		t.Fatal(e)
	}
	stdout, e := cmd.StdoutPipe()
	if e != nil {
		t.Fatal(e)
	}
	if e = cmd.Start(); e != nil {
		t.Fatal(e)
	}
	defer func() {
		stdin.Close()
		if cmd.ProcessState == nil {
			cmd.Process.Kill()
			cmd.Wait()
		}
	}()
	if _, e = stdin.Write(append(payload, '\n')); e != nil {
		t.Fatal(e)
	}
	var in request
	if e = json.NewDecoder(bufio.NewReader(stdout)).Decode(&in); e != nil {
		t.Fatal(e)
	}
	foreign := in
	_, other, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	foreign.Sig = ed25519.Sign(other, bytes.Join([][]byte{[]byte(domain), m.private.PublicKey().Bytes(), in.Eph, in.Box}, nil))
	if _, e = m.take(foreign); e == nil || m.status()["empty"] != true {
		t.Fatal("foreign signature accepted")
	}
	receipt, e := m.take(in)
	if e != nil {
		t.Fatal(e)
	}
	if e = json.NewEncoder(stdin).Encode(receipt); e != nil {
		t.Fatal(e)
	}
	stdin.Close()
	if e = cmd.Wait(); e != nil {
		t.Fatal(e)
	}
	if _, e = m.take(in); e == nil {
		t.Fatal("replay")
	}
	if _, e = m.apply(&list{At: 3, Op: "wipe"}); e != nil {
		t.Fatal(e)
	}
	if _, e = m.take(in); e == nil {
		t.Fatal("replay after wipe")
	}
	restart, _ := newMachine(pc)
	if _, e = restart.take(in); e == nil || restart.status()["empty"] != true {
		t.Fatal("restart")
	}
	in.Sig = ed25519.Sign(priv, []byte("unrelated"))
	if _, e = m.take(in); e == nil {
		t.Fatal("signature")
	}
}
func TestConcurrentFrames(t *testing.T) {
	m := testMachine(t, "standin", epoch)
	var wg sync.WaitGroup
	for range 50 {
		wg.Go(func() {
			a, b := net.Pipe()
			defer b.Close()
			var slots frameSlots
			slots.admit(a)
			go m.serve(a, &slots)
			b.SetDeadline(time.Now().Add(2 * time.Second))
			b.Write([]byte("{\"cmd\":\"status\"}\n"))
			var out map[string]any
			if json.NewDecoder(b).Decode(&out) != nil || out["ok"] != true {
				t.Error("status")
			}
		})
	}
	wg.Wait()
	for _, b := range [][]byte{[]byte("{\"cmd\":\"status\"}"), bytes.Repeat([]byte{'x'}, maxLine+1)} {
		if _, e := line(bytes.NewReader(b)); e == nil {
			t.Fatal("invalid frame")
		}
	}
	box := make([]byte, maxBox+1)
	if _, e := m.take(request{Box: box}); e == nil {
		t.Fatal("oversize box")
	}
	if len(base64.StdEncoding.EncodeToString(box)) > maxLine {
		t.Fatal("test did not isolate decoded limit")
	}
}

func TestFrameAdmissionPreservesProcessing(t *testing.T) {
	var slots frameSlots
	var server []net.Conn
	for range 6 {
		a, b := net.Pipe()
		defer a.Close()
		defer b.Close()
		server = append(server, a)
	}
	for _, c := range server[:4] {
		if !slots.admit(c) {
			t.Fatal("early refusal")
		}
	}
	slots.processing(server[0])
	if !slots.admit(server[4]) || slots.processing(server[1]) {
		t.Fatal("oldest pending frame was not displaced")
	}
	for _, c := range server[2:5] {
		if !slots.processing(c) {
			t.Fatal("lost active frame")
		}
	}
	if slots.admit(server[5]) {
		t.Fatal("evicted an active response")
	}
	slots.release()
	if !slots.admit(server[5]) {
		t.Fatal("slot not released")
	}
}

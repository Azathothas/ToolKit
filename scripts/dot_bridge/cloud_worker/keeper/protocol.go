package main

import (
	"bufio"
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/ed25519"
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"slices"
	"sync"
	"time"
)

const domain = "dot-bridge keeper v1"
const maxBox = 1 << 20
const maxLine = maxBox*4/3 + 1024

type request struct {
	Cmd           string
	Eph, Box, Sig []byte
}

func newMachine(pc []byte) (*machine, error) {
	if len(pc) != ed25519.PublicKeySize {
		return nil, refused
	}
	private, e := ecdh.X25519().GenerateKey(rand.Reader)
	if e != nil {
		return nil, e
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(roots) {
		return nil, errors.New("missing public roots")
	}
	return &machine{pc: pc, private: private, client: client(pool), now: time.Now, validate: trusted, wake: make(chan struct{}, 1), rows: map[string]result{}, ended: map[string]string{}, sent: map[string]time.Time{}}, nil
}
func (m *machine) take(in request) (map[string]any, error) {
	public := m.private.PublicKey().Bytes()
	if len(in.Box) > maxBox || len(in.Eph) != 32 || !ed25519.Verify(m.pc, bytes.Join([][]byte{[]byte(domain), public, in.Eph, in.Box}, nil), in.Sig) {
		return nil, refused
	}
	eph, e := ecdh.X25519().NewPublicKey(in.Eph)
	if e != nil {
		return nil, refused
	}
	shared, e := m.private.ECDH(eph)
	if e != nil {
		return nil, refused
	}
	defer clear(shared)
	key, e := hkdf.Key(sha256.New, shared, append(bytes.Clone(in.Eph), public...), domain, 32)
	if e != nil {
		return nil, refused
	}
	defer clear(key)
	block, e := aes.NewCipher(key)
	if e != nil {
		return nil, refused
	}
	gcm, e := cipher.NewGCM(block)
	if e != nil {
		return nil, refused
	}
	plain, e := gcm.Open(nil, make([]byte, gcm.NonceSize()), in.Box, nil)
	if e != nil {
		return nil, refused
	}
	defer clear(plain)
	var d list
	defer d.wipe()
	dec := json.NewDecoder(bytes.NewReader(plain))
	dec.DisallowUnknownFields()
	if dec.Decode(&d) != nil || len(bytes.TrimSpace(plain[dec.InputOffset():])) != 0 {
		return nil, refused
	}
	ack, err := m.apply(&d)
	if err != nil {
		return nil, err
	}
	ack["ok"] = true
	data, err := json.Marshal(ack)
	if err != nil {
		return nil, err
	}
	receiptKey, err := hkdf.Key(sha256.New, shared, append(bytes.Clone(in.Eph), public...), domain+" receipt", 32)
	if err != nil {
		return nil, err
	}
	defer clear(receiptKey)
	mac := hmac.New(sha256.New, receiptKey)
	mac.Write(data)
	return map[string]any{"receipt": data, "mac": mac.Sum(nil)}, nil
}
func (m *machine) hello() map[string]any {
	public := m.private.PublicKey().Bytes()
	return map[string]any{"ok": true, "start": hashID(string(public)), "public": public, "status": m.status()}
}
func line(r io.Reader) ([]byte, error) {
	b, e := bufio.NewReader(io.LimitReader(r, maxLine+1)).ReadBytes('\n')
	if e != nil || len(b) > maxLine {
		return nil, refused
	}
	return b, nil
}

// Complete frames retain their slot until the response is written. When all
// slots are occupied, a new reader can replace the oldest incomplete frame.
type frameSlots struct {
	mu      sync.Mutex
	pending []net.Conn
	active  int
}

func (s *frameSlots) admit(c net.Conn) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.pending)+s.active == 4 {
		if len(s.pending) == 0 {
			return false
		}
		s.pending[0].Close()
		s.pending = slices.Delete(s.pending, 0, 1)
	}
	s.pending = append(s.pending, c)
	return true
}
func (s *frameSlots) processing(c net.Conn) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	i := slices.Index(s.pending, c)
	if i < 0 {
		return false
	}
	s.pending = slices.Delete(s.pending, i, i+1)
	s.active++
	return true
}
func (s *frameSlots) release() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.active--
}
func (m *machine) serve(c net.Conn, slots *frameSlots) {
	defer c.Close()
	c.SetDeadline(time.Now().Add(18 * time.Second))
	out := map[string]any{"ok": false, "error": "refused"}
	var in request
	b, e := line(c)
	if !slots.processing(c) {
		return
	}
	defer slots.release()
	if e == nil && json.Unmarshal(b, &in) == nil {
		switch in.Cmd {
		case "status":
			out = m.hello()
		case "take":
			if ack, e := m.take(in); e == nil {
				out = ack
			}
		}
	}
	json.NewEncoder(c).Encode(out)
}
func (m *machine) listen() error {
	l, e := net.Listen("tcp4", "192.168.127.2:7070")
	if e != nil {
		return e
	}
	defer l.Close()
	json.NewEncoder(os.Stdout).Encode(m.hello())
	go m.run()
	var slots frameSlots
	for {
		c, e := l.Accept()
		if e != nil {
			return e
		}
		if slots.admit(c) {
			go m.serve(c, &slots)
		} else {
			c.Close()
		}
	}
}
func ask() error {
	b, e := line(os.Stdin)
	if e != nil {
		return e
	}
	c, e := net.DialTimeout("tcp4", "127.0.0.1:7070", time.Second)
	if e != nil {
		return errors.New("network: keeper unavailable. Check its container.")
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(18 * time.Second))
	if _, e = c.Write(b); e != nil {
		return e
	}
	// A list acknowledgement can echo ids but is bounded by the signed payload.
	answer, e := line(c)
	if e != nil {
		return e
	}
	_, e = os.Stdout.Write(answer)
	return e
}
func main() {
	var e error
	switch {
	case os.Getpid() == 1:
		e = initMachine()
	case len(os.Args) == 2 && os.Args[1] == "ask":
		e = ask()
	case len(os.Args) == 3 && os.Args[1] == "image":
		e = image(os.Args[2])
	default:
		e = errors.New("usage: keeper ask | image OUT")
	}
	if e != nil {
		fmt.Fprintln(os.Stderr, e)
		os.Exit(1)
	}
}

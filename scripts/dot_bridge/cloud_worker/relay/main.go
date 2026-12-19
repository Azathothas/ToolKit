// SPDX-License-Identifier: 0BSD
package main

import (
	"bufio"
	"crypto/sha1"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const version = "dbrelay 1.1.0"

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: dbrelay ws-serve|version ...")
		os.Exit(2)
	}
	switch os.Args[1] {
	case "version":
		fmt.Println(version)
	case "stream":
		dial := dialLease
		if len(os.Args) == 7 && os.Args[6] == "-uml" {
			dial = dialGuest
		} else if len(os.Args) != 6 {
			log.Fatal("stream requires one lease and its certified port, pid and birth")
		}
		port, perr := strconv.Atoi(os.Args[3])
		if perr != nil {
			log.Fatal("invalid certified port")
		}
		pid, perr2 := strconv.Atoi(os.Args[4])
		if perr2 != nil {
			log.Fatal("invalid certified pid")
		}
		conn, err := dial(os.Args[2], certifiedDaemon{port, pid, os.Args[5]})
		if err != nil {
			log.Fatal("lease listener unavailable")
		}
		defer conn.Close()
		go func() {
			_, _ = io.Copy(conn, os.Stdin)
			_ = conn.(*net.TCPConn).CloseWrite()
		}()
		if _, err = io.Copy(os.Stdout, conn); err != nil {
			log.Fatal("lease stream interrupted")
		}
	case "ws-dial":
		wsDial(os.Args[2:])
	case "ws-serve":
		wsServe(os.Args[2:])
	default:
		fmt.Fprintln(os.Stderr, "unknown mode")
		os.Exit(2)
	}
}

// ---------------------------------------------------------------- WebSocket server

const wsGUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

var leaseName = regexp.MustCompile(`^env-[a-f0-9]{32}$`)

// Read the guest-generated binding on every connection. Neither transport accepts a dial address.
// The recorded port must equal the port the PC certified, and every listening socket on it must be an
// open descriptor of the recorded sshd process, bound to loopback only.
// The PC certified this daemon: its port, PID and start time. A receipt naming another process is refused.
type certifiedDaemon struct {
	port, pid int
	birth     string
}

func dialLease(lease string, certified certifiedDaemon) (net.Conn, error) {
	if !leaseName.MatchString(lease) || certified.port < 1024 || certified.port > 65535 || certified.pid < 1 ||
		certified.birth == "" {
		return nil, errors.New("invalid lease")
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return nil, err
	}
	raw, err := os.ReadFile(filepath.Join(home, ".local/state/dot-bridge-cloud-worker/leases", lease, "listener.json"))
	if err != nil {
		return nil, err
	}
	var record struct {
		Lease     string
		Port, Pid int
		Birth     string
	}
	if json.Unmarshal(raw, &record) != nil || record.Lease != lease || record.Port < 1024 || record.Port > 65535 || record.Pid < 1 {
		return nil, errors.New("invalid listener receipt")
	}
	proc := filepath.Join("/proc", strconv.Itoa(record.Pid))
	name, err := os.ReadFile(filepath.Join(proc, "comm"))
	if err != nil || strings.TrimSpace(string(name)) != "sshd" {
		return nil, errors.New("listener disappeared")
	}
	birth, err := os.ReadFile(filepath.Join(proc, "stat"))
	if err != nil {
		return nil, err
	}
	_, fields, ok := strings.Cut(string(birth), ") ")
	values := strings.Fields(fields)
	if !ok || len(values) < 20 || values[19] != record.Birth {
		return nil, errors.New("listener changed")
	}
	if record.Port != certified.port || record.Pid != certified.pid || record.Birth != certified.birth {
		return nil, errors.New("listener differs from the certified daemon")
	}
	if err := ownsListener(proc, record.Port); err != nil {
		return nil, err
	}
	return net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", record.Port), 5*time.Second)
}

// ownsListener requires complete IPv4 and IPv6 listening tables and that each listening socket on port is
// loopback-bound and held by an open descriptor of the process at proc.
func ownsListener(proc string, port int) error {
	return ownsListenerAt("/proc/net", filepath.Join(proc, "fd"), port)
}

func ownsListenerAt(netDir, fdDir string, port int) error {
	held := map[string]bool{}
	fds, err := os.ReadDir(fdDir)
	if err != nil {
		return errors.New("listener descriptors unreadable")
	}
	for _, fd := range fds {
		if target, err := os.Readlink(filepath.Join(fdDir, fd.Name())); err == nil &&
			strings.HasPrefix(target, "socket:[") && strings.HasSuffix(target, "]") {
			held[target[8:len(target)-1]] = true
		}
	}
	listening := 0
	for _, table := range []string{"tcp", "tcp6"} {
		raw, err := os.ReadFile(filepath.Join(netDir, table))
		if err != nil {
			return errors.New("incomplete socket tables")
		}
		for _, line := range strings.Split(string(raw), "\n")[1:] {
			f := strings.Fields(line)
			if len(f) < 10 || f[3] != "0A" {
				continue
			}
			addr, hexport, found := strings.Cut(f[1], ":")
			p, perr := strconv.ParseUint(hexport, 16, 32)
			if !found || perr != nil || int(p) != port {
				continue
			}
			if !held[f[9]] {
				return errors.New("listening socket not owned by the lease daemon")
			}
			if !loopbackHex(addr) {
				return errors.New("lease daemon listens beyond loopback")
			}
			listening++
		}
	}
	if listening == 0 {
		return errors.New("lease daemon is not listening")
	}
	return nil
}

func loopbackHex(addr string) bool {
	b, err := hex.DecodeString(addr)
	if err != nil {
		return false
	}
	// /proc/net stores each 32-bit word in host order (little-endian on amd64).
	for i := 0; i+4 <= len(b); i += 4 {
		b[i], b[i+1], b[i+2], b[i+3] = b[i+3], b[i+2], b[i+1], b[i]
	}
	ip := net.IP(b)
	return len(b) == 4 && ip.To4() != nil && ip.IsLoopback() || len(b) == 16 && ip.IsLoopback()
}

func wsServe(args []string) {
	fs := flag.NewFlagSet("ws-serve", flag.ExitOnError)
	listen := fs.String("listen", "0.0.0.0:8080", "listen address")
	lease := fs.String("lease", "", "lease handle (required)")
	certified := fs.Int("port", 0, "lease daemon port certified by the PC (required)")
	certifiedPid := fs.Int("pid", 0, "lease daemon PID certified by the PC (required)")
	certifiedBirth := fs.String("birth", "", "lease daemon start time certified by the PC (required)")
	origin := fs.String("origin", "", "exact owner portal origin")
	uml := fs.Bool("uml", false, "use the certified UML guest router on loopback port 2022")
	hostPort := fs.Int("host-port", 0, "optional certified container sshd port")
	hostPID := fs.Int("host-pid", 0, "certified container sshd pid")
	hostBirth := fs.String("host-birth", "", "certified container sshd start time")
	fs.Parse(args)
	if !leaseName.MatchString(*lease) || *certified < 1024 || *certified > 65535 || *certifiedPid < 1 ||
		*certifiedBirth == "" || fs.NArg() != 0 {
		log.Fatal("ws-serve requires a lease handle and its certified port, pid and birth")
	}
	verifier := os.Getenv("DBRELAY_TOKEN_SHA256")
	rawToken := os.Getenv("DBRELAY_LEASE_TOKEN")
	if verifier != "" && rawToken != "" {
		log.Fatal("conflicting lease token configuration")
	}
	token, err := hex.DecodeString(strings.TrimSpace(rawToken))
	if verifier != "" {
		token, err = hex.DecodeString(verifier)
	}
	os.Unsetenv("DBRELAY_LEASE_TOKEN")
	if err != nil || len(token) != 32 || !regexp.MustCompile(`^https://[a-z0-9-]+\.chatgpt\.site$`).MatchString(*origin) {
		log.Fatal("ws-serve requires the lease token and exact portal origin")
	}
	dial := dialLease
	if *uml {
		dial = dialGuest
	}
	slots := make(chan struct{}, 4)
	http.HandleFunc("/ws", func(w http.ResponseWriter, r *http.Request) {
		provided, err := hex.DecodeString(r.Header.Get("X-Dot-Lease-Token"))
		if verifier != "" && len(provided) == 32 {
			digest := sha256.Sum256(provided)
			provided = digest[:]
		} else if verifier != "" {
			err = errors.New("invalid lease credential")
		}
		if err != nil || subtle.ConstantTimeCompare(provided, token) != 1 || r.Header.Get("Origin") != *origin {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		if r.Method != http.MethodGet || r.Header.Get("Sec-WebSocket-Version") != "13" {
			http.Error(w, "invalid upgrade", http.StatusBadRequest)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			http.Error(w, "busy", http.StatusTooManyRequests)
			return
		}
		if !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			http.Error(w, "websocket only", http.StatusBadRequest)
			return
		}
		key := r.Header.Get("Sec-WebSocket-Key")
		nonce, err := base64.StdEncoding.DecodeString(key)
		if err != nil || len(nonce) != 16 {
			http.Error(w, "key", http.StatusBadRequest)
			return
		}
		h := sha1.Sum([]byte(key + wsGUID))
		hj, ok := w.(http.Hijacker)
		if !ok {
			http.Error(w, "hijack", http.StatusInternalServerError)
			return
		}
		target := certifiedDaemon{*certified, *certifiedPid, *certifiedBirth}
		connect := dial
		switch r.Header.Get("X-Dot-Plane") {
		case "":
		case "host":
			if !*uml || *hostPort == 0 {
				http.Error(w, "host unavailable", http.StatusForbidden)
				return
			}
			connect, target = dialLease, certifiedDaemon{*hostPort, *hostPID, *hostBirth}
		default:
			http.Error(w, "invalid plane", http.StatusBadRequest)
			return
		}
		up, err := connect(*lease, target)
		if err != nil {
			http.Error(w, "target", http.StatusBadGateway)
			return
		}
		conn, brw, err := hj.Hijack()
		if err != nil {
			up.Close()
			return
		}
		brw.WriteString("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " +
			base64.StdEncoding.EncodeToString(h[:]) + "\r\n\r\n")
		brw.Flush()
		bridgeWS(conn, brw.Reader, up)
	})
	log.Printf("%s ws-serve listening", version)
	server := &http.Server{Addr: *listen, ReadHeaderTimeout: 5 * time.Second, MaxHeaderBytes: 16384}
	log.Fatal(server.ListenAndServe())
}

func bridgeWS(c net.Conn, r *bufio.Reader, up net.Conn) {
	defer c.Close()
	defer up.Close()
	var wmu sync.Mutex
	done := make(chan struct{}, 2)
	// TCP -> WS (server frames are unmasked)
	go func() {
		buf := make([]byte, 256*1024)
		for {
			n, err := up.Read(buf)
			if n > 0 {
				wmu.Lock()
				werr := writeFrame(c, 0x2, buf[:n])
				wmu.Unlock()
				if werr != nil {
					break
				}
			}
			if err != nil {
				break
			}
		}
		wmu.Lock()
		writeFrame(c, 0x8, nil)
		wmu.Unlock()
		done <- struct{}{}
	}()
	// WS -> TCP
	go func() {
		for {
			op, payload, err := readFrame(r)
			if err != nil {
				break
			}
			switch op {
			case 0x0, 0x1, 0x2:
				if _, err := up.Write(payload); err != nil {
					done <- struct{}{}
					return
				}
			case 0x8:
				done <- struct{}{}
				return
			case 0x9:
				wmu.Lock()
				writeFrame(c, 0xA, payload)
				wmu.Unlock()
			}
		}
		done <- struct{}{}
	}()
	<-done
}

func writeFrame(w io.Writer, op byte, p []byte) error {
	hdr := make([]byte, 0, 10)
	hdr = append(hdr, 0x80|op)
	n := len(p)
	switch {
	case n < 126:
		hdr = append(hdr, byte(n))
	case n < 65536:
		hdr = append(hdr, 126, byte(n>>8), byte(n))
	default:
		hdr = append(hdr, 127)
		var b [8]byte
		binary.BigEndian.PutUint64(b[:], uint64(n))
		hdr = append(hdr, b[:]...)
	}
	if _, err := w.Write(hdr); err != nil {
		return err
	}
	_, err := w.Write(p)
	return err
}

func readFrame(r *bufio.Reader) (byte, []byte, error) {
	return readPeerFrame(r, true)
}

func readPeerFrame(r *bufio.Reader, expectMasked bool) (byte, []byte, error) {
	var h [2]byte
	if _, err := io.ReadFull(r, h[:]); err != nil {
		return 0, nil, err
	}
	op := h[0] & 0x0F
	masked := h[1]&0x80 != 0
	n := uint64(h[1] & 0x7F)
	switch n {
	case 126:
		var b [2]byte
		if _, err := io.ReadFull(r, b[:]); err != nil {
			return 0, nil, err
		}
		n = uint64(binary.BigEndian.Uint16(b[:]))
	case 127:
		var b [8]byte
		if _, err := io.ReadFull(r, b[:]); err != nil {
			return 0, nil, err
		}
		n = binary.BigEndian.Uint64(b[:])
	}
	if masked != expectMasked || n > 4<<20 {
		return 0, nil, errors.New("frame too large")
	}
	var mask [4]byte
	if masked {
		if _, err := io.ReadFull(r, mask[:]); err != nil {
			return 0, nil, err
		}
	}
	p := make([]byte, n)
	if _, err := io.ReadFull(r, p); err != nil {
		return 0, nil, err
	}
	if masked {
		for i := range p {
			p[i] ^= mask[i&3]
		}
	}
	return op, p, nil
}

// dialGuest accepts only the live, certified process from this lease's private mount namespace.
// The client separately checks the disk-derived host key on every SSH connection.
func dialGuest(lease string, certified certifiedDaemon) (net.Conn, error) {
	if !leaseName.MatchString(lease) || certified.port != 2022 || certified.pid < 1 || certified.birth == "" {
		return nil, errors.New("invalid guest endpoint")
	}
	root := filepath.Join("/workspace", lease)
	proc := filepath.Join("/proc", strconv.Itoa(certified.pid))
	if !sameGuestFile(root, filepath.Join(proc, "root/workspace/lease")) {
		return nil, errors.New("guest lease mount changed")
	}
	exe := filepath.Join(proc, "exe")
	if !sameGuestFile(exe, filepath.Join(root, "vm/bin/passt")) && !sameGuestFile(exe, filepath.Join(root, "in/podnet")) {
		return nil, errors.New("guest router changed")
	}
	raw, err := os.ReadFile(filepath.Join(proc, "stat"))
	if err != nil {
		return nil, err
	}
	end := strings.LastIndex(string(raw), ") ")
	if end < 0 {
		return nil, errors.New("guest process unreadable")
	}
	fields := strings.Fields(string(raw)[end+2:])
	if len(fields) < 20 || fields[19] != certified.birth {
		return nil, errors.New("guest process changed")
	}
	if err := ownsListener(proc, certified.port); err != nil {
		return nil, err
	}
	return net.DialTimeout("tcp4", "127.0.0.1:2022", 5*time.Second)
}

func sameGuestFile(a, b string) bool {
	left, err := os.Stat(a)
	if err != nil {
		return false
	}
	right, err := os.Stat(b)
	return err == nil && os.SameFile(left, right)
}

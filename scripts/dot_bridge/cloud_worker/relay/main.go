// SPDX-License-Identifier: 0BSD
package main

import (
	"bufio"
	"crypto/sha1"
	"crypto/subtle"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"regexp"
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
	case "ws-serve":
		wsServe(os.Args[2:])
	default:
		fmt.Fprintln(os.Stderr, "unknown mode")
		os.Exit(2)
	}
}

// ---------------------------------------------------------------- WebSocket server

const wsGUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

func wsServe(args []string) {
	fs := flag.NewFlagSet("ws-serve", flag.ExitOnError)
	listen := fs.String("listen", "0.0.0.0:8080", "listen address")
	port := fs.Uint("ssh-port", 0, "lease SSH daemon loopback port (required)")
	origin := fs.String("origin", "", "exact owner portal origin")
	fs.Parse(args)
	if *port < 1024 || *port > 65535 || fs.NArg() != 0 {
		log.Fatal("ws-serve requires an unprivileged lease SSH port")
	}
	target := fmt.Sprintf("127.0.0.1:%d", *port)
	token, err := hex.DecodeString(strings.TrimSpace(os.Getenv("DBRELAY_LEASE_TOKEN")))
	os.Unsetenv("DBRELAY_LEASE_TOKEN")
	if err != nil || len(token) != 32 || !regexp.MustCompile(`^https://[a-z0-9-]+\.chatgpt\.site$`).MatchString(*origin) {
		log.Fatal("ws-serve requires the lease token and exact portal origin")
	}
	slots := make(chan struct{}, 4)
	http.HandleFunc("/ws", func(w http.ResponseWriter, r *http.Request) {
		provided, err := hex.DecodeString(r.Header.Get("X-Dot-Lease-Token"))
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
		up, err := net.Dial("tcp", target)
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
	log.Printf("%s ws-serve %s -> %s", version, *listen, target)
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
	if !masked || n > 4<<20 {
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

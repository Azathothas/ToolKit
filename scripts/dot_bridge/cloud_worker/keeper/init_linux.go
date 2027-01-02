package main

import (
	"encoding/base64"
	"encoding/binary"
	"os"
	"strings"
	"syscall"
	"unsafe"
)

func initMachine() error {
	if e := syscall.Mount("proc", "/proc", "proc", syscall.MS_NOSUID|syscall.MS_NODEV|syscall.MS_NOEXEC, ""); e != nil {
		return e
	}
	if _, _, e := syscall.Syscall(syscall.SYS_PRCTL, syscall.PR_SET_DUMPABLE, 0, 0); e != 0 {
		return e
	}
	cmd, e := os.ReadFile("/proc/cmdline")
	if e != nil {
		return e
	}
	var pc []byte
	var authority string
	for _, s := range strings.Fields(string(cmd)) {
		if a, ok := strings.CutPrefix(s, "keeper.authority="); ok {
			authority = a
		}
		if key, ok := strings.CutPrefix(s, "keeper.pc="); ok {
			pc, e = base64.StdEncoding.DecodeString(key)
			if e != nil {
				return refused
			}
		}
	}
	if authority == "" {
		return refused
	}
	m, e := newMachine(pc)
	if e != nil {
		return e
	}
	m.authority = authority
	fd, e := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM, 0)
	if e != nil {
		return e
	}
	defer syscall.Close(fd)
	ioctl := func(code uintptr, arg []byte) error {
		_, _, e := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), code, uintptr(unsafe.Pointer(&arg[0])))
		if e != 0 {
			return e
		}
		return nil
	}
	dev := "vec0"
	if _, e := os.Stat("/proc/sys/net/ipv4/conf/vec0"); e != nil {
		dev = "eth0"
	}
	flags := func(name string) []byte { b := make([]byte, 40); copy(b, name); b[16] = syscall.IFF_UP; return b }
	addr := func(ip []byte) []byte {
		b := make([]byte, 40)
		copy(b, dev)
		b[16] = syscall.AF_INET
		copy(b[20:], ip)
		return b
	}
	route := make([]byte, 120)
	for _, at := range []int{8, 24, 40} {
		binary.LittleEndian.PutUint16(route[at:], syscall.AF_INET)
	}
	copy(route[28:], []byte{192, 168, 127, 1})
	route[56] = 3
	for _, op := range []struct {
		code uintptr
		arg  []byte
	}{{syscall.SIOCSIFFLAGS, flags("lo")}, {syscall.SIOCSIFADDR, addr([]byte{192, 168, 127, 2})}, {syscall.SIOCSIFNETMASK, addr([]byte{255, 255, 255, 0})}, {syscall.SIOCSIFFLAGS, flags(dev)}, {syscall.SIOCADDRT, route}} {
		if e := ioctl(op.code, op.arg); e != nil {
			return e
		}
	}
	return m.listen()
}

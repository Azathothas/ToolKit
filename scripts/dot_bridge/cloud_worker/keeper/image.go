package main

import (
	"bytes"
	"compress/gzip"
	"errors"
	"fmt"
	"os"
)

func image(path string) error {
	self, e := os.ReadFile("/proc/self/exe")
	if e != nil {
		return e
	}
	var b bytes.Buffer
	ino := 0
	add := func(name string, mode, major, minor int, body []byte) {
		ino++
		fmt.Fprintf(&b, "070701%08X%08X%08X%08X%08X%08X%08X%08X%08X%08X%08X%08X%08X", ino, mode, 0, 0, 1, 0, len(body), 0, 0, major, minor, len(name)+1, 0)
		b.WriteString(name + "\x00")
		b.Write(make([]byte, (-b.Len())&3))
		b.Write(body)
		b.Write(make([]byte, (-b.Len())&3))
	}
	add("dev", 0040755, 0, 0, nil)
	add("proc", 0040555, 0, 0, nil)
	add("etc", 0040755, 0, 0, nil)
	add("dev/console", 0020600, 5, 1, nil)
	add("dev/null", 0020666, 1, 3, nil)
	add("etc/resolv.conf", 0100444, 0, 0, []byte("nameserver 192.168.127.1\n"))
	add("init", 0100500, 0, 0, self)
	add("TRAILER!!!", 0, 0, 0, nil)
	f, e := os.Create(path)
	if e != nil {
		return e
	}
	z := gzip.NewWriter(f)
	_, e = z.Write(b.Bytes())
	return errors.Join(e, z.Close(), f.Close())
}

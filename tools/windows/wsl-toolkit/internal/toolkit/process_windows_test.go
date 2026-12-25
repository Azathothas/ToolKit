package toolkit

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"syscall"
	"testing"
	"time"

	"github.com/Azathothas/ToolKit/tools/windows/wsl-toolkit/internal/forksafe"
)

// Run only copies of this test binary. Even an escaped helper expires.
func TestTreeHelper(t *testing.T) {
	dir := os.Getenv("WTK_TREE_FIXTURE")
	if dir == "" {
		return
	}
	mode := os.Getenv("WTK_TREE_MODE")
	if mode == "chain" || mode == "pipes" {
		// chain: this process, one that exits, and the leaf. pipes: the
		// leaf holds this process's output and this process exits.
		next := map[string]string{"chain": "orphan", "pipes": "leaf"}[mode]
		child := exec.Command(os.Args[0], "-test.run=^TestTreeHelper$")
		child.Env = append(os.Environ(), "WTK_TREE_MODE="+next)
		if mode == "pipes" {
			child.Stdout, child.Stderr = os.Stdout, os.Stderr
		}
		if err := child.Start(); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Second)
		return
	}
	if mode == "shim" || mode == "orphan" || mode == "exit" {
		child := exec.Command(os.Args[0], "-test.run=^TestTreeHelper$")
		child.Env = append(os.Environ(), "WTK_TREE_MODE=leaf")
		if err := child.Start(); err != nil {
			t.Fatal(err)
		}
		if mode == "exit" {
			// Exit normally once the test has a handle to the grandchild.
			var signal [1]byte
			if _, err := os.Stdin.Read(signal[:]); err != nil {
				t.Fatal(err)
			}
			return
		}
		if mode == "orphan" {
			// Long enough to be seen by a caller that records descendants.
			time.Sleep(400 * time.Millisecond)
			return
		}
	} else {
		id, err := processIdentity(os.Getpid())
		if err != nil {
			t.Fatal(err)
		}
		data := fmt.Sprintf("%d %d %d", id.PID, id.Start, os.Getppid())
		if err := forksafe.WriteFile(filepath.Join(dir, "ready"), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	time.Sleep(30 * time.Second)
}

func treeCommand(t *testing.T, ctx context.Context, mode string) (*exec.Cmd, string) {
	t.Helper()
	dir := t.TempDir()
	c := newCommand(ctx, os.Args[0], "-test.run=^TestTreeHelper$")
	c.Env = append(c.Env, "WTK_TREE_FIXTURE="+dir, "WTK_TREE_MODE="+mode)
	return c, filepath.Join(dir, "ready")
}

func fixtureHandle(t *testing.T, file string) (syscall.Handle, uint32, uint32) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		data, err := os.ReadFile(file)
		var pid, parent uint32
		var born int64
		if err != nil {
			continue
		}
		if n, _ := fmt.Sscan(string(data), &pid, &born, &parent); n != 3 {
			continue
		}
		h, err := syscall.OpenProcess(syscall.SYNCHRONIZE|processQueryLimitedInformation|syscall.PROCESS_TERMINATE, false, pid)
		if err != nil {
			t.Fatal(err)
		}
		if start, err := processStart(h); err != nil || start != born {
			_ = syscall.CloseHandle(h)
			t.Fatal("fixture identity changed")
		}
		t.Cleanup(func() {
			if liveProcess(h) {
				_ = syscall.TerminateProcess(h, 1)
			}
			_ = syscall.CloseHandle(h)
		})
		return h, pid, parent
	}
	t.Fatal("fixture did not start")
	return 0, 0, 0
}

func TestCancelWindowsTree(t *testing.T) {
	for _, tc := range []struct {
		mode     string
		fallback bool
	}{{"leaf", false}, {"shim", false}, {"shim", true}} {
		t.Run(fmt.Sprintf("%s/fallback=%v", tc.mode, tc.fallback), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			c, file := treeCommand(t, ctx, tc.mode)
			done := make(chan error, 1)
			var assigned bool
			go func() {
				done <- runWithJob(c, func(h syscall.Handle) syscall.Handle {
					if tc.fallback {
						return 0
					}
					j := ownJob(h)
					assigned = j != 0
					return j
				})
			}()
			h, _, _ := fixtureHandle(t, file)
			cancel()
			if err := <-done; err == nil {
				t.Fatal("command survived cancellation")
			}
			if !tc.fallback && !assigned {
				t.Fatal("job assignment failed")
			}
			if r, err := syscall.WaitForSingleObject(h, 3000); err != nil || r != 0 {
				t.Fatalf("fixture survived: %d %v", r, err)
			}
		})
	}
}

func TestJobCloseReapsChildOfExitedShim(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	c, file := treeCommand(t, ctx, "exit")
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	defer w.Close()
	c.Stdin = r
	done := make(chan error, 1)
	go func() { done <- runProcess(c) }()
	leaf, _, _ := fixtureHandle(t, file)
	if _, err := w.Write([]byte{1}); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if result, err := syscall.WaitForSingleObject(leaf, 3000); err != nil || result != 0 {
		t.Fatalf("child survived job close: %d %v", result, err)
	}
}

func noJob(syscall.Handle) syscall.Handle { return 0 }

// The launcher exits by itself and leaves a leaf, directly or below a process
// that has exited too, or with the output pipe still open.
func TestExitedLauncherLeavesNoDescendant(t *testing.T) {
	for _, mode := range []string{"orphan", "chain", "pipes"} {
		for name, assign := range map[string]func(syscall.Handle) syscall.Handle{"job": ownJob, "refused": noJob} {
			t.Run(mode+"/"+name, func(t *testing.T) {
				ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
				defer cancel()
				c, file := treeCommand(t, ctx, mode)
				out := &boundedBuffer{max: 1 << 16}
				if mode == "pipes" {
					c.Stdout, c.Stderr = out, out
				}
				done := make(chan error, 1)
				go func() { done <- runWithJob(c, assign) }()
				leaf, _, _ := fixtureHandle(t, file)
				if err := <-done; err != nil && !errors.Is(err, exec.ErrWaitDelay) {
					t.Fatal(err)
				}
				if r, err := syscall.WaitForSingleObject(leaf, 3000); err != nil || r != 0 {
					t.Fatalf("the leaf outlived its command: %d %v", r, err)
				}
			})
		}
	}
}

func TestDeadAndReusedParent(t *testing.T) {
	// Leave a real orphan, retaining a handle to its exited parent.
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	shim := os.Args[0]
	dir := t.TempDir()
	c := exec.CommandContext(ctx, shim, "-test.run=^TestTreeHelper$")
	c.Env = append(os.Environ(), "WTK_TREE_FIXTURE="+dir, "WTK_TREE_MODE=orphan")
	if err := c.Start(); err != nil {
		t.Fatal(err)
	}
	dead := uint32(c.Process.Pid)
	h, err := openWatchable(dead)
	if err != nil {
		t.Fatal(err)
	}
	defer syscall.CloseHandle(h)
	if err := c.Wait(); err != nil {
		t.Fatal(err)
	}
	victim, id, parent := fixtureHandle(t, filepath.Join(dir, "ready"))
	if parent != dead || !slices.Contains(processChildren()[dead], id) {
		t.Fatal("the Windows snapshot did not link the orphan to its exited parent")
	}
	// Pass only the verified fixture edge into the simulated collision.
	edges := map[uint32][]uint32{dead: {id}}
	if err := stopTree(h, dead, edges); !errors.Is(err, os.ErrProcessDone) {
		t.Fatalf("dead root: %v", err)
	}
	if !liveProcess(victim) {
		t.Fatal("dead root claimed the orphan")
	}

	// Model PID reuse by giving a newer disposable root the dead PID in
	// the selection function. The actual victim's parent field matches.
	newRoot, file := treeCommand(t, ctx, "leaf")
	newRoot.SysProcAttr = nil
	if err := newRoot.Start(); err != nil {
		t.Fatal(err)
	}
	defer newRoot.Wait()
	replacement, _, _ := fixtureHandle(t, file)
	born, _ := processStart(victim)
	later, _ := processStart(replacement)
	if later <= born || !childOf(victim, dead, 0) {
		t.Fatal("invalid fixture")
	}
	t.Logf("dead PID %d, victim %d created %d, simulated replacement created %d, PID-only selection %v", dead, id, born, later, edges[dead])
	if err := stopTree(replacement, dead, edges); err != nil {
		t.Fatal(err)
	}
	if !liveProcess(victim) {
		t.Fatal("unrelated orphan was killed")
	}
	t.Log("victim survived both verified walks")
}

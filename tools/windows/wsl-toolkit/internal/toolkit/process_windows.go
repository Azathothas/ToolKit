package toolkit

import (
	"os"
	"os/exec"
	"syscall"
	"time"
	"unsafe"
)

var (
	createJob     = kernel32.NewProc("CreateJobObjectW")
	setJobInfo    = kernel32.NewProc("SetInformationJobObject")
	assignJob     = kernel32.NewProc("AssignProcessToJobObject")
	terminateJob  = kernel32.NewProc("TerminateJobObject")
	ntdll         = syscall.NewLazyDLL("ntdll.dll")
	resumeProcess = ntdll.NewProc("NtResumeProcess")
	queryProcess  = ntdll.NewProc("NtQueryInformationProcess")
)

func configureProcess(c *exec.Cmd) {
	// Assign the job before even the fastest shim can spawn or exit.
	c.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x4} // CREATE_SUSPENDED
}

// ownJob returns zero if, for example, an enclosing job denies nesting.
func ownJob(root syscall.Handle) syscall.Handle {
	h, _, _ := createJob.Call(0, 0)
	if h == 0 {
		return 0
	}
	// JOBOBJECT_EXTENDED_LIMIT_INFORMATION. Neither breakaway flag is set.
	var limits struct {
		perProcess, perJob           int64
		flags                        uint32
		minWorkingSet, maxWorkingSet uintptr
		active                       uint32
		affinity                     uintptr
		priority, scheduling         uint32
		ioCounters                   [6]uint64
		memory                       [4]uintptr
	}
	limits.flags = 0x2000 // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
	if ok, _, _ := setJobInfo.Call(h, 9, uintptr(unsafe.Pointer(&limits)), unsafe.Sizeof(limits)); ok != 0 {
		if ok, _, _ := assignJob.Call(h, uintptr(root)); ok != 0 {
			return syscall.Handle(h)
		}
	}
	_ = syscall.CloseHandle(syscall.Handle(h))
	return 0
}

func runProcess(c *exec.Cmd) error {
	return runWithJob(c, ownJob)
}

func runWithJob(c *exec.Cmd, assign func(syscall.Handle) syscall.Handle) error {
	var root, job syscall.Handle
	// CommandContext can invoke Cancel as soon as Start launches its watcher.
	// Publish both handles together and keep them open until Wait joins it.
	ready := make(chan struct{})
	c.Cancel = func() error {
		<-ready
		if job != 0 {
			if ok, _, _ := terminateJob.Call(uintptr(job), 1); ok != 0 {
				return nil
			}
		}
		if root == 0 {
			return c.Process.Kill()
		}
		return stopTree(root, uint32(c.Process.Pid), processChildren())
	}
	if err := c.Start(); err != nil {
		return err
	}
	// The original os.Process handle pins this PID until Wait, even if
	// another actor terminates the suspended child during setup.
	const setQuota = 0x100
	const suspendResume = 0x800
	const access = syscall.SYNCHRONIZE | processQueryLimitedInformation | syscall.PROCESS_TERMINATE | suspendResume
	root, err := syscall.OpenProcess(access|setQuota, false, uint32(c.Process.Pid))
	if err != nil {
		// A restricted token may grant enough rights to resume and cancel
		// the process but deny the quota right needed for assignment.
		root, err = syscall.OpenProcess(access, false, uint32(c.Process.Pid))
	}
	if err == nil {
		defer syscall.CloseHandle(root)
		job = assign(root)
		if job != 0 {
			defer syscall.CloseHandle(job)
		} else {
			defer recordTree(root, uint32(c.Process.Pid))()
		}
		// os/exec closes the initial thread handle. Resume via the process
		// handle so there is no thread-ID lookup or thread-reuse race.
		if status, _, _ := resumeProcess.Call(uintptr(root)); status != 0 {
			err = syscall.Errno(status)
		}
	}
	close(ready)
	if err != nil {
		_ = c.Process.Kill()
		_ = c.Wait()
		return err
	}
	return c.Wait()
}

func processChildren() map[uint32][]uint32 {
	snap, err := syscall.CreateToolhelp32Snapshot(syscall.TH32CS_SNAPPROCESS, 0)
	if err != nil {
		return nil
	}
	defer syscall.CloseHandle(snap)
	children := make(map[uint32][]uint32)
	var e syscall.ProcessEntry32
	e.Size = uint32(unsafe.Sizeof(e))
	for err = syscall.Process32First(snap, &e); err == nil; err = syscall.Process32Next(snap, &e) {
		children[e.ParentProcessID] = append(children[e.ParentProcessID], e.ProcessID)
	}
	return children
}

type heldProcess struct {
	handle  syscall.Handle
	started int64
}

// ownedTree is a root this package started and everything that descends from
// it. Windows does not reuse a PID while a handle to its process is open, so a
// younger process whose parent is a member stays attributable to it after the
// member has exited. The caller keeps the root's handle.
type ownedTree struct {
	root uint32
	held map[uint32]heldProcess
}

// grow records the descendants that run now.
func (t *ownedTree) grow() {
	// The snapshot shows every child these will ever have.
	var ended, queue []uint32
	for pid, p := range t.held {
		if !liveProcess(p.handle) {
			ended = append(ended, pid)
		}
		queue = append(queue, pid)
	}
	children := processChildren()
	if children == nil {
		return
	}
	for ; len(queue) > 0; queue = queue[1:] {
		parent := queue[0]
		for _, id := range children[parent] {
			if _, known := t.held[id]; known {
				continue
			}
			h, err := syscall.OpenProcess(syscall.SYNCHRONIZE|processQueryLimitedInformation|syscall.PROCESS_TERMINATE, false, id)
			if err != nil {
				continue
			}
			started, err := processStart(h)
			if err != nil || !childOf(h, parent, t.held[parent].started) {
				_ = syscall.CloseHandle(h)
				continue
			}
			t.held[id] = heldProcess{h, started}
			queue = append(queue, id)
		}
	}
	for _, pid := range ended {
		if pid != t.root {
			_ = syscall.CloseHandle(t.held[pid].handle)
			delete(t.held, pid)
		}
	}
}

// stop ends every member. A member can start another one before its turn
// comes, so it looks again, a bounded number of times.
func (t *ownedTree) stop() {
	for range 5 {
		t.grow()
		var live []syscall.Handle
		for _, p := range t.held {
			if liveProcess(p.handle) {
				live = append(live, p.handle)
				_ = syscall.TerminateProcess(p.handle, 1)
			}
		}
		if len(live) == 0 {
			break
		}
		for _, h := range live {
			_, _ = syscall.WaitForSingleObject(h, 1000)
		}
	}
	for pid, p := range t.held {
		if pid != t.root {
			_ = syscall.CloseHandle(p.handle)
		}
	}
}

// recordTree stands in for a job that Windows refused. It records the
// descendants while the processes between them and the root still run. The
// function it returns ends the ones that are left.
func recordTree(root syscall.Handle, pid uint32) func() {
	started, err := processStart(root)
	if err != nil {
		return func() {}
	}
	t := &ownedTree{pid, map[uint32]heldProcess{pid: {root, started}}}
	quit, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		tick := time.NewTicker(100 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-quit:
				return
			case <-tick.C:
				t.grow()
			}
		}
	}()
	return func() {
		close(quit)
		<-done
		t.stop()
	}
}

func liveProcess(h syscall.Handle) bool {
	r, err := syscall.WaitForSingleObject(h, 0)
	return err == nil && r == waitTimeout
}

// The snapshot supplies candidates only. Recheck the parent on the same
// handle used for creation time and termination, in case the child PID
// itself was reused after the snapshot.
func childOf(child syscall.Handle, parent uint32, started int64) bool {
	born, err := processStart(child)
	if err != nil || born <= started {
		return false
	}
	var basic struct {
		reserved    [4]uintptr
		pid, parent uintptr
	}
	status, _, _ := queryProcess.Call(uintptr(child), 0, uintptr(unsafe.Pointer(&basic)), unsafe.Sizeof(basic), 0)
	return status == 0 && basic.parent == uintptr(parent)
}

func stopTree(root syscall.Handle, pid uint32, children map[uint32][]uint32) error {
	if !liveProcess(root) {
		return os.ErrProcessDone
	}
	started, err := processStart(root)
	if err == nil {
		for _, id := range children[pid] {
			h, err := syscall.OpenProcess(syscall.SYNCHRONIZE|processQueryLimitedInformation|syscall.PROCESS_TERMINATE, false, id)
			if err != nil {
				continue
			}
			if childOf(h, pid, started) && liveProcess(root) {
				_ = stopTree(h, id, children)
			}
			_ = syscall.CloseHandle(h)
		}
	}
	return syscall.TerminateProcess(root, 1)
}

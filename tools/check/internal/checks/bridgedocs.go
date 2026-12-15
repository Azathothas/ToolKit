// SPDX-License-Identifier: 0BSD

package checks

import (
	"os/exec"
	"strings"
)

// BridgeDocs runs the same offline oracle as pytest. Never sync or rewrite from a gate.
func BridgeDocs(t *Tree) Result {
	r := Result{Extra: map[string]any{}}
	cmd := exec.Command("uv", "run", "--project", "scripts/dot_bridge", "--frozen", "--offline", "--no-sync", "python", "-I", "-B", "-m", "dot_bridge.docs", "--check")
	cmd.Dir = t.Root
	out, err := combined(cmd)
	summary := strings.TrimSpace(string(out))
	if err != nil || !strings.HasPrefix(summary, "Bridge coverage 100%") {
		if len(summary) > 4096 {
			summary = summary[:4096]
		}
		r.bad("bridge-docs: %v %s. Check pwsh and run uv sync --locked --project scripts/dot_bridge", err, summary)
	} else {
		r.Extra["coverage"] = summary
	}
	return r
}

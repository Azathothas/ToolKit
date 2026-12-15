// SPDX-License-Identifier: 0BSD

package checks

import "testing"

func TestBridgeDocsNeedsUv(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	if result := BridgeDocs(&Tree{Root: t.TempDir()}); result.Problems != 1 {
		t.Fatal("missing extractor passed")
	}
}

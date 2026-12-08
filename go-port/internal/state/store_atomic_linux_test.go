//go:build linux

package state

import (
	"bytes"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestInterruptedStateWritesKeepOriginalFiles(t *testing.T) {
	if os.Getenv("AIOS_STATE_WRITE_PROBE") == "1" {
		signal.Ignore(syscall.SIGXFSZ)
		if err := syscall.Setrlimit(syscall.RLIMIT_FSIZE, &syscall.Rlimit{Cur: 256, Max: 256}); err != nil {
			os.Exit(2)
		}
		store, err := New(os.Getenv("AIOS_STATE_WRITE_PROBE_DIR"))
		if err != nil {
			os.Exit(3)
		}
		_ = store.SaveNode(&NodeState{NodeID: "replacement", Hostname: strings.Repeat("x", 2000), InitializedAt: 2, Profile: "cpu-only", Version: "1.7.0", Mode: "local"})
		_ = store.SaveStacks([]StackEntry{{Name: "replacement", File: strings.Repeat("x", 2000), AppliedAt: 2, Status: "running"}})
		os.Exit(0)
	}

	dir := t.TempDir()
	store, err := New(dir)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SaveNode(&NodeState{NodeID: "original", Hostname: "kept", InitializedAt: 1, Profile: "cpu-only", Version: "1.7.0", Mode: "local"}); err != nil {
		t.Fatalf("SaveNode original: %v", err)
	}
	if err := store.SaveStacks([]StackEntry{{Name: "original", File: "stack.yaml", AppliedAt: 1, Status: "running"}}); err != nil {
		t.Fatalf("SaveStacks original: %v", err)
	}
	statePath := filepath.Join(dir, "state.json")
	stacksPath := filepath.Join(dir, "stacks.json")
	beforeState, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatal(err)
	}
	beforeStacks, err := os.ReadFile(stacksPath)
	if err != nil {
		t.Fatal(err)
	}

	cmd := exec.Command(os.Args[0], "-test.run=^TestInterruptedStateWritesKeepOriginalFiles$")
	cmd.Env = append(os.Environ(), "AIOS_STATE_WRITE_PROBE=1", "AIOS_STATE_WRITE_PROBE_DIR="+dir)
	output, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("interrupted-write helper failed: %v\n%s", err, output)
	}

	afterState, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatal(err)
	}
	afterStacks, err := os.ReadFile(stacksPath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(afterState, beforeState) {
		t.Fatalf("state.json changed after interrupted write\nbefore: %q\nafter:  %q", beforeState, afterState)
	}
	if !bytes.Equal(afterStacks, beforeStacks) {
		t.Fatalf("stacks.json changed after interrupted write\nbefore: %q\nafter:  %q", beforeStacks, afterStacks)
	}

	node, err := store.LoadNode()
	if err != nil {
		t.Fatal(err)
	}
	if node.NodeID != "original" {
		t.Fatalf("LoadNode did not preserve the original node: %+v", node)
	}
	stacks, err := store.LoadStacks()
	if err != nil {
		t.Fatal(err)
	}
	if len(stacks) != 1 || stacks[0].Name != "original" {
		t.Fatalf("LoadStacks did not preserve the original entry: %+v", stacks)
	}

	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		if entry.Name() != "state.json" && entry.Name() != "stacks.json" {
			t.Fatalf("temporary write debris left behind: %s", entry.Name())
		}
	}
}

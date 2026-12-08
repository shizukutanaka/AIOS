package state

import (
	"os"
	"path/filepath"
	"testing"
)

func TestDefaultDir(t *testing.T) {
	dir := DefaultDir()
	if dir == "" {
		t.Fatal("DefaultDir returned empty")
	}
}

func TestNewStore(t *testing.T) {
	tmp := t.TempDir()
	s, err := New(tmp)
	if err != nil {
		t.Fatalf("New failed: %v", err)
	}
	if s.Dir != tmp {
		t.Fatalf("Dir mismatch: got %s, want %s", s.Dir, tmp)
	}
}

func TestIsInitialized(t *testing.T) {
	tmp := t.TempDir()
	s, _ := New(tmp)

	if s.IsInitialized() {
		t.Fatal("Should not be initialized")
	}

	// Create state.json
	os.WriteFile(filepath.Join(tmp, "state.json"), []byte(`{}`), 0644)
	if !s.IsInitialized() {
		t.Fatal("Should be initialized after state.json created")
	}
}

func TestSaveAndLoadNode(t *testing.T) {
	tmp := t.TempDir()
	s, _ := New(tmp)

	ns := &NodeState{
		NodeID:      "test-123",
		Hostname:    "myhost",
		Profile:     "cpu-only",
		Version:     "1.5.0",
		GPUCount:    0,
		RAMTotalMB:  16384,
	}

	if err := s.SaveNode(ns); err != nil {
		t.Fatalf("SaveNode failed: %v", err)
	}

	loaded, err := s.LoadNode()
	if err != nil {
		t.Fatalf("LoadNode failed: %v", err)
	}

	if loaded.NodeID != "test-123" {
		t.Fatalf("NodeID mismatch: got %s", loaded.NodeID)
	}
	if loaded.Hostname != "myhost" {
		t.Fatalf("Hostname mismatch: got %s", loaded.Hostname)
	}
	if loaded.InitializedAt == 0 {
		t.Fatal("InitializedAt should be set")
	}
}

func TestSaveAndLoadStacks(t *testing.T) {
	tmp := t.TempDir()
	s, _ := New(tmp)

	stacks := []StackEntry{
		{Name: "test-stack", File: "test.json", Status: "running"},
	}

	if err := s.SaveStacks(stacks); err != nil {
		t.Fatalf("SaveStacks failed: %v", err)
	}

	loaded, err := s.LoadStacks()
	if err != nil {
		t.Fatalf("LoadStacks failed: %v", err)
	}

	if len(loaded) != 1 {
		t.Fatalf("Expected 1 stack, got %d", len(loaded))
	}
	if loaded[0].Name != "test-stack" {
		t.Fatalf("Name mismatch: got %s", loaded[0].Name)
	}
}

func TestLoadStacksEmpty(t *testing.T) {
	tmp := t.TempDir()
	s, _ := New(tmp)

	stacks, err := s.LoadStacks()
	if err != nil {
		t.Fatalf("LoadStacks on empty dir failed: %v", err)
	}
	if stacks != nil {
		t.Fatalf("Expected nil, got %v", stacks)
	}
}

func TestLoadNodeIgnoresWrongTypedFields(t *testing.T) {
	tmp := t.TempDir()
	s, _ := New(tmp)

	content := `{"node_id":"node-1","hostname":"probehost","initialized_at":1,"profile":"cpu-only","version":"1.7.0","mode":"local","gpu_count":"1","vram_total_mb":null,"ram_total_mb":16384}`
	if err := os.WriteFile(filepath.Join(tmp, "state.json"), []byte(content), 0644); err != nil {
		t.Fatalf("write state.json: %v", err)
	}

	loaded, err := s.LoadNode()
	if err != nil {
		t.Fatalf("LoadNode failed: %v", err)
	}
	if loaded.NodeID != "node-1" || loaded.Hostname != "probehost" {
		t.Fatalf("valid string fields were not preserved: %+v", loaded)
	}
	if loaded.GPUCount != 0 || loaded.VRAMTotalMB != 0 {
		t.Fatalf("wrong-typed numeric fields were not ignored: %+v", loaded)
	}
	if loaded.RAMTotalMB != 16384 || loaded.InitializedAt != 1 {
		t.Fatalf("valid numeric fields were not preserved: %+v", loaded)
	}
}

func TestLoadNodeNonObjectRootDegradesToDefault(t *testing.T) {
	for _, content := range []string{`[1,2,3]`, `42`, `"corrupt"`, `null`, `{broken`} {
		t.Run(content, func(t *testing.T) {
			tmp := t.TempDir()
			s, _ := New(tmp)
			if err := os.WriteFile(filepath.Join(tmp, "state.json"), []byte(content), 0644); err != nil {
				t.Fatalf("write state.json: %v", err)
			}
			loaded, err := s.LoadNode()
			if err != nil {
				t.Fatalf("LoadNode failed: %v", err)
			}
			if *loaded != (NodeState{}) {
				t.Fatalf("expected default node, got %+v", loaded)
			}
		})
	}
}

func TestLoadStacksSkipsMalformedEntries(t *testing.T) {
	tmp := t.TempDir()
	s, _ := New(tmp)

	content := `[
		{"name":"good","file":"stack.yaml","applied_at":1,"status":"running","services":[{"name":"svc-a"}]},
		{"name":"bad-time","file":"stack.yaml","applied_at":"now","status":"running","services":[]},
		{"name":"bad-services","file":"stack.yaml","applied_at":1,"status":"running","services":["svc-b"]},
		"not-an-object",
		{"name":"missing-file"}
	]`
	if err := os.WriteFile(filepath.Join(tmp, "stacks.json"), []byte(content), 0644); err != nil {
		t.Fatalf("write stacks.json: %v", err)
	}

	loaded, err := s.LoadStacks()
	if err != nil {
		t.Fatalf("LoadStacks failed: %v", err)
	}
	if len(loaded) != 1 {
		t.Fatalf("expected only the valid entry, got %+v", loaded)
	}
	if loaded[0].Name != "good" || loaded[0].File != "stack.yaml" {
		t.Fatalf("valid entry mismatch: %+v", loaded[0])
	}
	if len(loaded[0].Services) != 1 || loaded[0].Services[0]["name"] != "svc-a" {
		t.Fatalf("services mismatch: %+v", loaded[0].Services)
	}
}

func TestLoadStacksMalformedRootDegradesToEmpty(t *testing.T) {
	for _, content := range []string{`{"name":"not-a-list"}`, `42`, `{broken`} {
		t.Run(content, func(t *testing.T) {
			tmp := t.TempDir()
			s, _ := New(tmp)
			if err := os.WriteFile(filepath.Join(tmp, "stacks.json"), []byte(content), 0644); err != nil {
				t.Fatalf("write stacks.json: %v", err)
			}
			loaded, err := s.LoadStacks()
			if err != nil {
				t.Fatalf("LoadStacks failed: %v", err)
			}
			if len(loaded) != 0 {
				t.Fatalf("expected no stacks, got %+v", loaded)
			}
		})
	}
}

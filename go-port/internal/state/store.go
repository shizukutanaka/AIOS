// Package state manages node state, stacks, and model registry.
// State directory: ~/.aios/ (or $AIOS_STATE_DIR)
//   state.json   — node metadata
//   stacks.json  — applied stacks
//   config.json  — persistent config
//   models.db    — SQLite model registry
package state

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// NodeState represents the local node's configuration and hardware profile.
type NodeState struct {
	NodeID        string  `json:"node_id"`
	Hostname      string  `json:"hostname"`
	InitializedAt float64 `json:"initialized_at"`
	Profile       string  `json:"profile"`
	Version       string  `json:"version"`
	Mode          string  `json:"mode"` // local | cluster
	GPUCount      int     `json:"gpu_count"`
	VRAMTotalMB   int     `json:"vram_total_mb"`
	RAMTotalMB    int     `json:"ram_total_mb"`
}

// StackEntry represents an applied stack.
type StackEntry struct {
	Name      string                   `json:"name"`
	File      string                   `json:"file"`
	AppliedAt float64                  `json:"applied_at"`
	Status    string                   `json:"status"`
	Services  []map[string]interface{} `json:"services"`
}

// Store manages persistent state on disk.
type Store struct {
	Dir string
}

// DefaultDir returns the default state directory.
func DefaultDir() string {
	if d := os.Getenv("AIOS_STATE_DIR"); d != "" {
		return d
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".aios")
}

// New creates a state store, ensuring the directory exists.
func New(dir string) (*Store, error) {
	if dir == "" {
		dir = DefaultDir()
	}
	if err := os.MkdirAll(dir, 0755); err != nil {
		return nil, err
	}
	return &Store{Dir: dir}, nil
}

// IsInitialized returns true if state.json exists.
func (s *Store) IsInitialized() bool {
	_, err := os.Stat(filepath.Join(s.Dir, "state.json"))
	return err == nil
}

func writeFileAtomic(path string, data []byte, perm os.FileMode) error {
	if info, err := os.Stat(path); err == nil {
		perm = info.Mode().Perm()
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	committed := false
	defer func() {
		if !committed {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmpName, perm); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	committed = true
	return nil
}

// SaveNode writes node state to state.json.
func (s *Store) SaveNode(ns *NodeState) error {
	if ns.InitializedAt == 0 {
		ns.InitializedAt = float64(time.Now().Unix())
	}
	data, err := json.MarshalIndent(ns, "", "  ")
	if err != nil {
		return err
	}
	return writeFileAtomic(filepath.Join(s.Dir, "state.json"), data, 0644)
}

// decodeJSONDocument decodes one JSON value while preserving numeric literals.
func decodeJSONDocument(data []byte) (interface{}, error) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	var value interface{}
	if err := dec.Decode(&value); err != nil {
		return nil, err
	}
	var extra interface{}
	if err := dec.Decode(&extra); err != io.EOF {
		if err == nil {
			return nil, errors.New("json: multiple top-level values")
		}
		return nil, err
	}
	return value, nil
}

func jsonNumberFloat(value interface{}) (float64, bool) {
	n, ok := value.(json.Number)
	if !ok {
		return 0, false
	}
	f, err := n.Float64()
	return f, err == nil
}

func jsonNumberInt(value interface{}) (int, bool) {
	n, ok := value.(json.Number)
	if !ok || strings.ContainsAny(n.String(), ".eE") {
		return 0, false
	}
	i, err := strconv.Atoi(n.String())
	return i, err == nil
}

// LoadNode reads node state from state.json.
func (s *Store) LoadNode() (*NodeState, error) {
	data, err := os.ReadFile(filepath.Join(s.Dir, "state.json"))
	if err != nil {
		return &NodeState{}, nil // Return empty if not found
	}
	raw, err := decodeJSONDocument(data)
	if err != nil {
		return &NodeState{}, nil
	}
	obj, ok := raw.(map[string]interface{})
	if !ok {
		return &NodeState{}, nil
	}
	ns := &NodeState{}
	for key, dest := range map[string]*string{
		"node_id":  &ns.NodeID,
		"hostname": &ns.Hostname,
		"profile":  &ns.Profile,
		"version":  &ns.Version,
		"mode":     &ns.Mode,
	} {
		if value, ok := obj[key].(string); ok {
			*dest = value
		}
	}
	if value, ok := jsonNumberFloat(obj["initialized_at"]); ok {
		ns.InitializedAt = value
	}
	for key, dest := range map[string]*int{
		"gpu_count":     &ns.GPUCount,
		"vram_total_mb": &ns.VRAMTotalMB,
		"ram_total_mb":  &ns.RAMTotalMB,
	} {
		if value, ok := jsonNumberInt(obj[key]); ok {
			*dest = value
		}
	}
	return ns, nil
}

// SaveStacks writes the stack list to stacks.json.
func (s *Store) SaveStacks(stacks []StackEntry) error {
	normalized := make([]StackEntry, len(stacks))
	copy(normalized, stacks)
	for i := range normalized {
		if normalized[i].Services == nil {
			normalized[i].Services = []map[string]interface{}{}
		}
	}
	data, err := json.MarshalIndent(normalized, "", "  ")
	if err != nil {
		return err
	}
	return writeFileAtomic(filepath.Join(s.Dir, "stacks.json"), data, 0644)
}

// LoadStacks reads the stack list from stacks.json.
func (s *Store) LoadStacks() ([]StackEntry, error) {
	data, err := os.ReadFile(filepath.Join(s.Dir, "stacks.json"))
	if err != nil {
		return nil, nil
	}
	raw, err := decodeJSONDocument(data)
	if err != nil {
		return []StackEntry{}, nil
	}
	list, ok := raw.([]interface{})
	if !ok {
		return []StackEntry{}, nil
	}
	stacks := make([]StackEntry, 0, len(list))
	for _, item := range list {
		obj, ok := item.(map[string]interface{})
		if !ok {
			continue
		}
		name, nameOK := obj["name"].(string)
		file, fileOK := obj["file"].(string)
		if !nameOK || !fileOK {
			continue
		}
		entry := StackEntry{
			Name:     name,
			File:     file,
			Status:   "pending",
			Services: []map[string]interface{}{},
		}
		if rawAppliedAt, present := obj["applied_at"]; present {
			appliedAt, ok := jsonNumberFloat(rawAppliedAt)
			if !ok {
				continue
			}
			entry.AppliedAt = appliedAt
		}
		if rawStatus, present := obj["status"]; present {
			status, ok := rawStatus.(string)
			if !ok {
				continue
			}
			entry.Status = status
		}
		if rawServices, present := obj["services"]; present {
			items, ok := rawServices.([]interface{})
			if !ok {
				continue
			}
			services := make([]map[string]interface{}, 0, len(items))
			valid := true
			for _, item := range items {
				service, ok := item.(map[string]interface{})
				if !ok {
					valid = false
					break
				}
				services = append(services, service)
			}
			if !valid {
				continue
			}
			entry.Services = services
		}
		stacks = append(stacks, entry)
	}
	return stacks, nil
}

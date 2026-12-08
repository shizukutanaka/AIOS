package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"testing"
)

func captureStdout(t *testing.T, fn func() error) (string, error) {
	t.Helper()
	old := os.Stdout
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout = w
	defer func() { os.Stdout = old }()

	fnErr := fn()
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	if _, err := io.Copy(&buf, r); err != nil {
		t.Fatal(err)
	}
	if err := r.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.String(), fnErr
}

func TestConfigShowReadsPersistentConfigLikePython(t *testing.T) {
	dir := t.TempDir()
	content := `{
		"unknown_top_level": true,
		"engines": {"vllm": "http://gpu-box:8000", "ollama": 123},
		"daemon": {"port": "8080", "host": "0.0.0.0"},
		"fallback": {"api_key": "secret", "provider": "openai"},
		"trust_policy": "enforce"
	}`
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(content), 0644); err != nil {
		t.Fatal(err)
	}

	oldStateDir, oldJSONFlag := stateDir, jsonFlag
	stateDir, jsonFlag = dir, true
	defer func() { stateDir, jsonFlag = oldStateDir, oldJSONFlag }()

	output, err := captureStdout(t, func() error {
		cmd := cmdConfig()
		cmd.SetArgs([]string{"show"})
		return cmd.Execute()
	})
	if err != nil {
		t.Fatalf("config show: %v", err)
	}
	var got map[string]interface{}
	if err := json.Unmarshal([]byte(output), &got); err != nil {
		t.Fatalf("config show did not emit JSON: %v\n%s", err, output)
	}
	if got["trust_policy"] != "enforce" {
		t.Errorf("trust_policy = %v", got["trust_policy"])
	}
	engines := got["engines"].(map[string]interface{})
	if engines["vllm"] != "http://gpu-box:8000" {
		t.Errorf("engines.vllm = %v", engines["vllm"])
	}
	if engines["ollama"] != "http://localhost:11434" {
		t.Errorf("wrong-typed engines.ollama did not fall back: %v", engines["ollama"])
	}
	daemon := got["daemon"].(map[string]interface{})
	if daemon["host"] != "0.0.0.0" || daemon["port"] != float64(7700) {
		t.Errorf("daemon coercion mismatch: %+v", daemon)
	}
	fallback := got["fallback"].(map[string]interface{})
	if fallback["api_key"] != "***REDACTED***" {
		t.Errorf("fallback.api_key was not redacted: %v", fallback["api_key"])
	}
	if _, ok := got["node_id"]; ok {
		t.Error("config show still emits node state rather than persistent config")
	}
	if _, ok := got["unknown_top_level"]; ok {
		t.Error("unknown config key leaked into output")
	}
}

package state

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func writeConfig(t *testing.T, dir, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(content), 0644); err != nil {
		t.Fatalf("write config: %v", err)
	}
}

func loadConfig(t *testing.T, s *Store) *Config {
	t.Helper()
	cfg, err := s.LoadConfig()
	if err != nil {
		t.Fatalf("LoadConfig: %v", err)
	}
	return cfg
}

func TestLoadConfigMissingUsesDefaults(t *testing.T) {
	s, err := New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	cfg := loadConfig(t, s)
	if cfg.Engines.VLLM != "http://localhost:8000" || cfg.TrustPolicy != "warn" || cfg.Daemon.Port != 7700 {
		t.Fatalf("defaults not loaded: %+v", cfg)
	}
}

func TestLoadConfigValidValuesAndUnknownKeys(t *testing.T) {
	dir := t.TempDir()
	writeConfig(t, dir, `{
		"unknown_top_level": {"future": true},
		"engines": {"vllm": "http://gpu-box:8000", "future_engine": "http://x"},
		"slo": {"ttft_p95_ms": 250.5, "queue_depth_max": 50},
		"daemon": {"host": "0.0.0.0", "port": 9999, "future": true},
		"fallback": {"enabled": true, "provider": "openai", "max_tokens": 2000},
		"trust_policy": "enforce",
		"route_knn_k": 7
	}`)
	s, _ := New(dir)
	cfg := loadConfig(t, s)
	if cfg.Engines.VLLM != "http://gpu-box:8000" {
		t.Errorf("vllm = %q", cfg.Engines.VLLM)
	}
	if cfg.SLO.TTFTP95MS != 250.5 || cfg.SLO.QueueDepthMax != 50 {
		t.Errorf("slo = %+v", cfg.SLO)
	}
	if cfg.Daemon.Host != "0.0.0.0" || cfg.Daemon.Port != 9999 {
		t.Errorf("daemon = %+v", cfg.Daemon)
	}
	if !cfg.Fallback.Enabled || cfg.Fallback.Provider != "openai" || cfg.Fallback.MaxTokens != 2000 {
		t.Errorf("fallback = %+v", cfg.Fallback)
	}
	if cfg.TrustPolicy != "enforce" || cfg.RouteKNNK != 7 {
		t.Errorf("top-level values not loaded: %+v", cfg)
	}
	if cfg.Engines.Ollama != "http://localhost:11434" || cfg.SLO.ITLP95MS != 50.0 {
		t.Errorf("unspecified siblings did not keep defaults: %+v", cfg)
	}
}

func TestLoadConfigWrongTypedFieldsFallBackIndependently(t *testing.T) {
	dir := t.TempDir()
	writeConfig(t, dir, `{
		"engines": {"vllm": "http://good:8000", "ollama": 123},
		"slo": {"ttft_p95_ms": "500", "itl_p95_ms": 25},
		"daemon": {"port": "8080", "host": "0.0.0.0"},
		"fallback": {"enabled": "yes", "max_tokens": 2000, "timeout_s": true},
		"trust_policy": 7,
		"guard_redact_output": true,
		"route_knn_margin": "5",
		"route_knn_k": true,
		"route_knn_min_agreement": 1,
		"quadlet_rootless": "true"
	}`)
	s, _ := New(dir)
	cfg := loadConfig(t, s)
	defaults := DefaultConfig()
	if cfg.Engines.VLLM != "http://good:8000" || cfg.Engines.Ollama != defaults.Engines.Ollama {
		t.Errorf("engines = %+v", cfg.Engines)
	}
	if cfg.SLO.TTFTP95MS != defaults.SLO.TTFTP95MS || cfg.SLO.ITLP95MS != 25.0 {
		t.Errorf("slo = %+v", cfg.SLO)
	}
	if cfg.Daemon.Port != defaults.Daemon.Port || cfg.Daemon.Host != "0.0.0.0" {
		t.Errorf("daemon = %+v", cfg.Daemon)
	}
	if cfg.Fallback.Enabled != defaults.Fallback.Enabled || cfg.Fallback.MaxTokens != 2000 || cfg.Fallback.TimeoutS != defaults.Fallback.TimeoutS {
		t.Errorf("fallback = %+v", cfg.Fallback)
	}
	if cfg.TrustPolicy != defaults.TrustPolicy || !cfg.GuardRedactOutput {
		t.Errorf("top-level scalar coercion failed: %+v", cfg)
	}
	if cfg.RouteKNNMargin != defaults.RouteKNNMargin || cfg.RouteKNNK != defaults.RouteKNNK || cfg.RouteKNNMinAgreement != 1.0 || cfg.QuadletRootless != defaults.QuadletRootless {
		t.Errorf("top-level numeric/bool coercion failed: %+v", cfg)
	}
}

func TestLoadConfigNonObjectSectionsDegradeOnlyThoseSections(t *testing.T) {
	dir := t.TempDir()
	writeConfig(t, dir, `{
		"engines": [],
		"slo": "bad",
		"daemon": {"port": 9999},
		"trust_policy": "enforce"
	}`)
	s, _ := New(dir)
	cfg := loadConfig(t, s)
	defaults := DefaultConfig()
	if cfg.Engines != defaults.Engines {
		t.Errorf("engines section did not degrade to defaults: %+v", cfg.Engines)
	}
	if cfg.SLO != defaults.SLO {
		t.Errorf("slo section did not degrade to defaults: %+v", cfg.SLO)
	}
	if cfg.Daemon.Port != 9999 || cfg.TrustPolicy != "enforce" {
		t.Errorf("valid sections/fields were not preserved: %+v", cfg)
	}
}

func TestLoadConfigMalformedAndNonObjectRootsDegradeToDefaults(t *testing.T) {
	for _, content := range []string{`{not json`, `[1,2,3]`, `42`, `"corrupt"`, `null`} {
		t.Run(content, func(t *testing.T) {
			dir := t.TempDir()
			writeConfig(t, dir, content)
			s, _ := New(dir)
			cfg := loadConfig(t, s)
			if *cfg != *DefaultConfig() {
				t.Errorf("root %s did not degrade to defaults: %+v", content, cfg)
			}
		})
	}
}

func TestLoadConfigNonFiniteFloatDegradesWithoutDroppingSiblings(t *testing.T) {
	dir := t.TempDir()
	writeConfig(t, dir, `{"slo": {"ttft_p95_ms": NaN, "kv_cache_max": Infinity, "psi_memory_some_max": -Infinity}, "trust_policy": "enforce"}`)
	s, _ := New(dir)
	cfg := loadConfig(t, s)
	defaults := DefaultConfig()
	if cfg.SLO.TTFTP95MS != defaults.SLO.TTFTP95MS || cfg.SLO.KVCacheMax != defaults.SLO.KVCacheMax || cfg.SLO.PSIMemorySomeMax != defaults.SLO.PSIMemorySomeMax {
		t.Errorf("non-finite floats did not fall back: %+v", cfg.SLO)
	}
	if cfg.TrustPolicy != "enforce" {
		t.Errorf("valid sibling was dropped: %+v", cfg)
	}
}

func TestLoadConfigConstantsInsideStringsAreNotRewritten(t *testing.T) {
	dir := t.TempDir()
	writeConfig(t, dir, `{"engines": {"vllm": "http://host/NaN/Infinity/-Infinity"}, "trust_policy": "enforce"}`)
	s, _ := New(dir)
	cfg := loadConfig(t, s)
	if cfg.Engines.VLLM != "http://host/NaN/Infinity/-Infinity" {
		t.Errorf("string literal was rewritten: %q", cfg.Engines.VLLM)
	}
}

func TestConfigJSONShapeIncludesPythonKeys(t *testing.T) {
	cfg := DefaultConfig()
	data, err := json.Marshal(cfg)
	if err != nil {
		t.Fatal(err)
	}
	var shape map[string]interface{}
	if err := json.Unmarshal(data, &shape); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{
		"engines", "slo", "daemon", "fallback", "trust_policy", "guard_policy",
		"guard_redact_output", "rag_screen_policy", "fair_share_policy",
		"fair_share_yield_ratio", "fair_share_window_seconds", "fair_share_queue_enabled",
		"fair_share_queue_max_depth", "fair_share_queue_timeout_seconds", "fair_share_max_concurrent",
		"partial_kv_reuse_enabled", "guard_model_check_endpoint", "guard_model_check_model",
		"cache_similarity_floor", "route_knn_enabled", "route_knn_margin", "route_knn_k",
		"route_knn_min_agreement", "rerank_endpoint", "rerank_model", "quadlet_rootless",
		"default_recipe", "model_cache_dir", "log_level",
	} {
		if _, ok := shape[key]; !ok {
			t.Errorf("missing top-level JSON key %q", key)
		}
	}
}

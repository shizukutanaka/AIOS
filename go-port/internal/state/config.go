package state

import (
	"bytes"
	"os"
	"path/filepath"
)

// EngineEndpoints mirrors the engines section of the Python Config schema.
type EngineEndpoints struct {
	VLLM        string `json:"vllm"`
	Ollama      string `json:"ollama"`
	SGLang      string `json:"sglang"`
	LMDeploy    string `json:"lmdeploy"`
	TensorRTLLM string `json:"tensorrt_llm"`
	LMStudio    string `json:"lm_studio"`
}

// SLOConfig mirrors the slo section of the Python Config schema.
type SLOConfig struct {
	TTFTP95MS        float64 `json:"ttft_p95_ms"`
	ITLP95MS         float64 `json:"itl_p95_ms"`
	TokensPerSecMin  float64 `json:"tokens_per_sec_min"`
	ErrorRateMax     float64 `json:"error_rate_max"`
	QueueDepthMax    int     `json:"queue_depth_max"`
	KVCacheMax       float64 `json:"kv_cache_max"`
	PSIMemorySomeMax float64 `json:"psi_memory_some_max"`
}

// DaemonConfig mirrors the daemon section of the Python Config schema.
type DaemonConfig struct {
	Host string `json:"host"`
	Port int    `json:"port"`
}

// FallbackSettings mirrors the fallback section of the Python Config schema.
type FallbackSettings struct {
	Enabled   bool   `json:"enabled"`
	Provider  string `json:"provider"`
	APIKey    string `json:"api_key"`
	Model     string `json:"model"`
	MaxTokens int    `json:"max_tokens"`
	TimeoutS  int    `json:"timeout_s"`
}

// Config is the persistent configuration stored in config.json.
// Its field order and JSON names match Python's dataclass schema so
// `config show --json` has the same shape in both implementations.
type Config struct {
	Engines  EngineEndpoints  `json:"engines"`
	SLO      SLOConfig        `json:"slo"`
	Daemon   DaemonConfig     `json:"daemon"`
	Fallback FallbackSettings `json:"fallback"`

	TrustPolicy                  string  `json:"trust_policy"`
	GuardPolicy                  string  `json:"guard_policy"`
	GuardRedactOutput            bool    `json:"guard_redact_output"`
	RAGScreenPolicy              string  `json:"rag_screen_policy"`
	FairSharePolicy              string  `json:"fair_share_policy"`
	FairShareYieldRatio          float64 `json:"fair_share_yield_ratio"`
	FairShareWindowSeconds       float64 `json:"fair_share_window_seconds"`
	FairShareQueueEnabled        bool    `json:"fair_share_queue_enabled"`
	FairShareQueueMaxDepth       int     `json:"fair_share_queue_max_depth"`
	FairShareQueueTimeoutSeconds float64 `json:"fair_share_queue_timeout_seconds"`
	FairShareMaxConcurrent       int     `json:"fair_share_max_concurrent"`
	PartialKVReuseEnabled        bool    `json:"partial_kv_reuse_enabled"`
	GuardModelCheckEndpoint      string  `json:"guard_model_check_endpoint"`
	GuardModelCheckModel         string  `json:"guard_model_check_model"`
	CacheSimilarityFloor         float64 `json:"cache_similarity_floor"`
	RouteKNNEnabled              bool    `json:"route_knn_enabled"`
	RouteKNNMargin               int     `json:"route_knn_margin"`
	RouteKNNK                    int     `json:"route_knn_k"`
	RouteKNNMinAgreement         float64 `json:"route_knn_min_agreement"`
	RerankEndpoint               string  `json:"rerank_endpoint"`
	RerankModel                  string  `json:"rerank_model"`
	QuadletRootless              bool    `json:"quadlet_rootless"`
	DefaultRecipe                string  `json:"default_recipe"`
	ModelCacheDir                string  `json:"model_cache_dir"`
	LogLevel                     string  `json:"log_level"`
}

// DefaultConfig returns the Python core.config.Config defaults.
func DefaultConfig() *Config {
	return &Config{
		Engines: EngineEndpoints{
			VLLM:   "http://localhost:8000",
			Ollama: "http://localhost:11434",
			SGLang: "http://localhost:30000",
		},
		SLO: SLOConfig{
			TTFTP95MS:        500.0,
			ITLP95MS:         50.0,
			TokensPerSecMin:  10.0,
			ErrorRateMax:     0.05,
			QueueDepthMax:    100,
			KVCacheMax:       0.9,
			PSIMemorySomeMax: 25.0,
		},
		Daemon: DaemonConfig{Host: "127.0.0.1", Port: 7700},
		Fallback: FallbackSettings{
			Enabled:   false,
			MaxTokens: 1000,
			TimeoutS:  30,
		},
		TrustPolicy:                  "warn",
		GuardPolicy:                  "off",
		RAGScreenPolicy:              "off",
		FairSharePolicy:              "off",
		FairShareYieldRatio:          2.0,
		FairShareWindowSeconds:       3600.0,
		FairShareQueueMaxDepth:       32,
		FairShareQueueTimeoutSeconds: 10.0,
		FairShareMaxConcurrent:       8,
		GuardModelCheckModel:         "llama-guard3",
		CacheSimilarityFloor:         0.92,
		RouteKNNMargin:               5,
		RouteKNNK:                    5,
		RouteKNNMinAgreement:         0.8,
		QuadletRootless:              true,
		DefaultRecipe:                "local-chat",
		LogLevel:                     "info",
	}
}

// replacePythonJSONConstants rewrites the non-standard bare constants Python's
// json module accepts (NaN/Infinity/-Infinity) to null when they occur outside
// strings. This keeps sibling values loadable just as they are in Python;
// type coercion then drops only the non-finite field.
func replacePythonJSONConstants(data []byte) []byte {
	var out bytes.Buffer
	out.Grow(len(data))
	inString := false
	escaped := false
	for i := 0; i < len(data); {
		c := data[i]
		if inString {
			out.WriteByte(c)
			if escaped {
				escaped = false
			} else if c == '\\' {
				escaped = true
			} else if c == '"' {
				inString = false
			}
			i++
			continue
		}
		if c == '"' {
			inString = true
			out.WriteByte(c)
			i++
			continue
		}
		if bytes.HasPrefix(data[i:], []byte("NaN")) && jsonTokenBoundary(data, i+3) {
			out.WriteString("null")
			i += 3
			continue
		}
		if bytes.HasPrefix(data[i:], []byte("Infinity")) && jsonTokenBoundary(data, i+8) {
			out.WriteString("null")
			i += 8
			continue
		}
		if bytes.HasPrefix(data[i:], []byte("-Infinity")) && jsonTokenBoundary(data, i+9) {
			out.WriteString("null")
			i += 9
			continue
		}
		out.WriteByte(c)
		i++
	}
	return out.Bytes()
}

func jsonTokenBoundary(data []byte, pos int) bool {
	if pos >= len(data) {
		return true
	}
	switch data[pos] {
	case ' ', '\t', '\r', '\n', ',', ']', '}':
		return true
	}
	return false
}

func jsonString(value interface{}) (string, bool) {
	v, ok := value.(string)
	return v, ok
}

func jsonBool(value interface{}) (bool, bool) {
	v, ok := value.(bool)
	return v, ok
}

func setJSONString(obj map[string]interface{}, key string, dest *string) {
	if value, ok := jsonString(obj[key]); ok {
		*dest = value
	}
}

func setJSONBool(obj map[string]interface{}, key string, dest *bool) {
	if value, ok := jsonBool(obj[key]); ok {
		*dest = value
	}
}

func setJSONInt(obj map[string]interface{}, key string, dest *int) {
	if value, ok := jsonNumberInt(obj[key]); ok {
		*dest = value
	}
}

func setJSONFloat(obj map[string]interface{}, key string, dest *float64) {
	if value, ok := jsonNumberFloat(obj[key]); ok {
		*dest = value
	}
}

func configSection(obj map[string]interface{}, key string) (map[string]interface{}, bool) {
	section, ok := obj[key].(map[string]interface{})
	return section, ok
}

// LoadConfig reads persistent configuration from config.json. It follows the
// Python loader's degradation contract: malformed JSON or a non-object root
// becomes defaults, unknown keys are ignored, a non-object section becomes
// defaults for that section only, and each wrong-typed known value falls back
// independently instead of making the whole file fail.
func (s *Store) LoadConfig() (*Config, error) {
	cfg := DefaultConfig()
	data, err := os.ReadFile(filepath.Join(s.Dir, "config.json"))
	if err != nil {
		return cfg, nil
	}
	raw, err := decodeJSONDocument(replacePythonJSONConstants(data))
	if err != nil {
		return DefaultConfig(), nil
	}
	obj, ok := raw.(map[string]interface{})
	if !ok {
		return DefaultConfig(), nil
	}

	if section, ok := configSection(obj, "engines"); ok {
		setJSONString(section, "vllm", &cfg.Engines.VLLM)
		setJSONString(section, "ollama", &cfg.Engines.Ollama)
		setJSONString(section, "sglang", &cfg.Engines.SGLang)
		setJSONString(section, "lmdeploy", &cfg.Engines.LMDeploy)
		setJSONString(section, "tensorrt_llm", &cfg.Engines.TensorRTLLM)
		setJSONString(section, "lm_studio", &cfg.Engines.LMStudio)
	}
	if section, ok := configSection(obj, "slo"); ok {
		setJSONFloat(section, "ttft_p95_ms", &cfg.SLO.TTFTP95MS)
		setJSONFloat(section, "itl_p95_ms", &cfg.SLO.ITLP95MS)
		setJSONFloat(section, "tokens_per_sec_min", &cfg.SLO.TokensPerSecMin)
		setJSONFloat(section, "error_rate_max", &cfg.SLO.ErrorRateMax)
		setJSONInt(section, "queue_depth_max", &cfg.SLO.QueueDepthMax)
		setJSONFloat(section, "kv_cache_max", &cfg.SLO.KVCacheMax)
		setJSONFloat(section, "psi_memory_some_max", &cfg.SLO.PSIMemorySomeMax)
	}
	if section, ok := configSection(obj, "daemon"); ok {
		setJSONString(section, "host", &cfg.Daemon.Host)
		setJSONInt(section, "port", &cfg.Daemon.Port)
	}
	if section, ok := configSection(obj, "fallback"); ok {
		setJSONBool(section, "enabled", &cfg.Fallback.Enabled)
		setJSONString(section, "provider", &cfg.Fallback.Provider)
		setJSONString(section, "api_key", &cfg.Fallback.APIKey)
		setJSONString(section, "model", &cfg.Fallback.Model)
		setJSONInt(section, "max_tokens", &cfg.Fallback.MaxTokens)
		setJSONInt(section, "timeout_s", &cfg.Fallback.TimeoutS)
	}

	setJSONString(obj, "trust_policy", &cfg.TrustPolicy)
	setJSONString(obj, "guard_policy", &cfg.GuardPolicy)
	setJSONBool(obj, "guard_redact_output", &cfg.GuardRedactOutput)
	setJSONString(obj, "rag_screen_policy", &cfg.RAGScreenPolicy)
	setJSONString(obj, "fair_share_policy", &cfg.FairSharePolicy)
	setJSONFloat(obj, "fair_share_yield_ratio", &cfg.FairShareYieldRatio)
	setJSONFloat(obj, "fair_share_window_seconds", &cfg.FairShareWindowSeconds)
	setJSONBool(obj, "fair_share_queue_enabled", &cfg.FairShareQueueEnabled)
	setJSONInt(obj, "fair_share_queue_max_depth", &cfg.FairShareQueueMaxDepth)
	setJSONFloat(obj, "fair_share_queue_timeout_seconds", &cfg.FairShareQueueTimeoutSeconds)
	setJSONInt(obj, "fair_share_max_concurrent", &cfg.FairShareMaxConcurrent)
	setJSONBool(obj, "partial_kv_reuse_enabled", &cfg.PartialKVReuseEnabled)
	setJSONString(obj, "guard_model_check_endpoint", &cfg.GuardModelCheckEndpoint)
	setJSONString(obj, "guard_model_check_model", &cfg.GuardModelCheckModel)
	setJSONFloat(obj, "cache_similarity_floor", &cfg.CacheSimilarityFloor)
	setJSONBool(obj, "route_knn_enabled", &cfg.RouteKNNEnabled)
	setJSONInt(obj, "route_knn_margin", &cfg.RouteKNNMargin)
	setJSONInt(obj, "route_knn_k", &cfg.RouteKNNK)
	setJSONFloat(obj, "route_knn_min_agreement", &cfg.RouteKNNMinAgreement)
	setJSONString(obj, "rerank_endpoint", &cfg.RerankEndpoint)
	setJSONString(obj, "rerank_model", &cfg.RerankModel)
	setJSONBool(obj, "quadlet_rootless", &cfg.QuadletRootless)
	setJSONString(obj, "default_recipe", &cfg.DefaultRecipe)
	setJSONString(obj, "model_cache_dir", &cfg.ModelCacheDir)
	setJSONString(obj, "log_level", &cfg.LogLevel)

	return cfg, nil
}

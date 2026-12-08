package main

import (
	"encoding/json"
	"testing"
)

func TestDeployPlanJSONMatchesPythonShape(t *testing.T) {
	oldJSONFlag := jsonFlag
	jsonFlag = true
	defer func() { jsonFlag = oldJSONFlag }()

	output, err := captureStdout(t, func() error {
		cmd := cmdDeploy()
		cmd.SetArgs([]string{"plan", "llama3:8b"})
		return cmd.Execute()
	})
	if err != nil {
		t.Fatalf("deploy plan: %v", err)
	}

	var got map[string]interface{}
	if err := json.Unmarshal([]byte(output), &got); err != nil {
		t.Fatalf("deploy plan did not emit JSON: %v\n%s", err, output)
	}
	wantKeys := []string{
		"model_params_b", "model_vram_gb", "total_vram_gb", "gpus_needed",
		"gpu_type", "estimated_tps", "meets_sla", "disagg_recommended",
	}
	for _, key := range wantKeys {
		if _, ok := got[key]; !ok {
			t.Errorf("deploy plan JSON missing Python key %q: %+v", key, got)
		}
	}
	if _, ok := got["delegate"]; ok {
		t.Errorf("deploy plan still emits a delegation stub: %+v", got)
	}
	if got["model_params_b"] != 8.0 || got["model_vram_gb"] != 12.0 ||
		got["total_vram_gb"] != 14.4 || got["gpus_needed"] != 1.0 ||
		got["gpu_type"] != "H100" || got["estimated_tps"] != 200.0 ||
		got["meets_sla"] != true || got["disagg_recommended"] != false {
		t.Errorf("deploy plan estimate mismatch: %+v", got)
	}
}

func TestDeployPlanHonorsPythonFlags(t *testing.T) {
	oldJSONFlag := jsonFlag
	jsonFlag = true
	defer func() { jsonFlag = oldJSONFlag }()

	output, err := captureStdout(t, func() error {
		cmd := cmdDeploy()
		cmd.SetArgs([]string{
			"plan", "m-8b", "--hardware", "RTX4090", "--quant", "fp16",
			"--tps", "20", "--max-gpus", "2", "--ttft", "150",
		})
		return cmd.Execute()
	})
	if err != nil {
		t.Fatalf("deploy plan with flags: %v", err)
	}
	var got map[string]interface{}
	if err := json.Unmarshal([]byte(output), &got); err != nil {
		t.Fatalf("deploy plan with flags did not emit JSON: %v\n%s", err, output)
	}
	if got["model_vram_gb"] != 16.0 || got["total_vram_gb"] != 19.2 ||
		got["gpu_type"] != "RTX4090" || got["estimated_tps"] != 80.0 ||
		got["meets_sla"] != true || got["disagg_recommended"] != true {
		t.Errorf("flagged deploy plan estimate mismatch: %+v", got)
	}
}

func TestDeployPlanRejectsNonPositiveMaxGPUs(t *testing.T) {
	est, err := estimateDeployResources("m-8b", "auto", "auto", 500, 100, 0)
	if err == nil {
		t.Fatalf("max_gpus=0 must be rejected, got %+v", est)
	}
}

func TestDeployPlanHumanOutputMatchesPython(t *testing.T) {
	oldJSONFlag := jsonFlag
	jsonFlag = false
	defer func() { jsonFlag = oldJSONFlag }()

	output, err := captureStdout(t, func() error {
		cmd := cmdDeploy()
		cmd.SetArgs([]string{"plan", "llama3:8b"})
		return cmd.Execute()
	})
	if err != nil {
		t.Fatalf("deploy plan: %v", err)
	}
	want := "✓ Deployment Plan: llama3:8b\n" +
		"\n" +
		"  Parameters     8B\n" +
		"  Model VRAM     12.0 GB\n" +
		"  Total VRAM     14.4 GB (model + KV cache)\n" +
		"  GPUs needed    1x H100\n" +
		"  Estimated TPS  200 tokens/sec\n" +
		"  Meets SLA      ✓\n" +
		"  P/D disagg     not needed\n"
	if output != want {
		t.Errorf("human output mismatch:\n got %q\nwant %q", output, want)
	}
}

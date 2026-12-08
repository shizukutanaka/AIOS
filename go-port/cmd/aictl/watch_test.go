package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/spf13/cobra"
)

func subcommandNames(cmd *cobra.Command) map[string]bool {
	names := map[string]bool{}
	for _, c := range cmd.Commands() {
		names[c.Name()] = true
	}
	return names
}

func TestSecuritySubcommands(t *testing.T) {
	names := subcommandNames(cmdSecurity())
	for _, want := range []string{"secrets", "gha", "sbom", "chain"} {
		if !names[want] {
			t.Errorf("security subcommand %q missing", want)
		}
	}
	chain := cmdSecurityChain()
	sub := subcommandNames(chain)
	for _, want := range []string{"verify", "append", "list"} {
		if !sub[want] {
			t.Errorf("chain subcommand %q missing", want)
		}
	}
}

func TestReportSubcommands(t *testing.T) {
	names := subcommandNames(cmdReport())
	for _, want := range []string{"plan", "sessions"} {
		if !names[want] {
			t.Errorf("report subcommand %q missing", want)
		}
	}
}

// TestSecuritySecretsFindsPlantedSecret exercises the secretscan wiring
// end to end: a file containing a GitHub token must be reported.
func TestSecuritySecretsFindsPlantedSecret(t *testing.T) {
	dir := t.TempDir()
	// Split across literals so push-protection scanners don't flag the fixture.
	leak := "token = \"ghp_" + "0123456789abcdefghijklmnopqrstuvwxyz\"\n"
	if err := os.WriteFile(filepath.Join(dir, "config.txt"), []byte(leak), 0o644); err != nil {
		t.Fatal(err)
	}
	cmd := cmdSecuritySecrets()
	cmd.SetArgs([]string{dir})
	if err := cmd.Execute(); err == nil {
		t.Fatal("expected an error when a secret is found")
	}
	clean := cmdSecuritySecrets()
	clean.SetArgs([]string{t.TempDir()})
	if err := clean.Execute(); err != nil {
		t.Fatalf("empty dir should scan clean: %v", err)
	}
}

// TestChainAppendAndVerify exercises the audit wiring end to end.
func TestChainAppendAndVerify(t *testing.T) {
	dir := t.TempDir()
	chain := cmdSecurityChain()
	var appendCmd, verifyCmd *cobra.Command
	for _, c := range chain.Commands() {
		switch c.Name() {
		case "append":
			appendCmd = c
		case "verify":
			verifyCmd = c
		}
	}
	appendCmd.SetArgs([]string{dir, "test.event", "target-1"})
	if err := appendCmd.Execute(); err != nil {
		t.Fatalf("append: %v", err)
	}
	verifyCmd.SetArgs([]string{dir})
	if err := verifyCmd.Execute(); err != nil {
		t.Fatalf("verify after append: %v", err)
	}
}

func TestCollectTextFilesSkipsNonRegularFiles(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "regular.txt"), []byte("plain text"), 0o644); err != nil {
		t.Fatal(err)
	}
	fifo := filepath.Join(dir, "input.fifo")
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}

	type scanResult struct {
		count int
		err   error
	}
	collect := func(path string) (scanResult, bool) {
		ch := make(chan scanResult, 1)
		go func() {
			items, err := collectTextFiles(path)
			ch <- scanResult{count: len(items), err: err}
		}()
		select {
		case result := <-ch:
			return result, true
		case <-time.After(time.Second):
			return scanResult{}, false
		}
	}

	result, finished := collect(dir)
	if !finished {
		t.Fatal("directory scan did not finish with a FIFO present")
	}
	if result.err != nil {
		t.Fatalf("directory scan: %v", result.err)
	}
	if result.count != 1 {
		t.Fatalf("expected only the regular file to be collected, got %d item(s)", result.count)
	}

	result, finished = collect(fifo)
	if !finished {
		t.Fatal("explicit FIFO scan did not finish")
	}
	if result.err == nil {
		t.Fatal("explicit FIFO scan must report unsupported input")
	}
	if result.count != 0 {
		t.Fatalf("FIFO must not be collected as text, got %d item(s)", result.count)
	}
}

func TestCollectTextFilesDetailedReportsSkippedInputs(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "regular.txt"), []byte("plain text"), 0o644); err != nil {
		t.Fatal(err)
	}
	large := filepath.Join(dir, "large.txt")
	if err := os.WriteFile(large, make([]byte, (1<<20)+1), 0o644); err != nil {
		t.Fatal(err)
	}
	dangling := filepath.Join(dir, "dangling")
	if err := os.Symlink(filepath.Join(dir, "missing"), dangling); err != nil {
		t.Fatal(err)
	}
	procMem := filepath.Join(dir, "proc-mem")
	if err := os.Symlink("/proc/self/mem", procMem); err != nil {
		t.Fatal(err)
	}

	collection, err := collectTextFilesDetailed(dir)
	if err != nil {
		t.Fatalf("directory scan: %v", err)
	}
	if len(collection.Items) != 1 {
		t.Fatalf("expected only the regular file to be collected, got %d item(s)", len(collection.Items))
	}
	reasons := map[string]string{}
	for _, skipped := range collection.Skipped {
		reasons[skipped.Source] = skipped.Reason
	}
	if reason := reasons[large]; !strings.Contains(reason, "oversized") {
		t.Errorf("large file skip reason = %q, want oversized", reason)
	}
	if reason := reasons[dangling]; !strings.Contains(reason, "unreadable") {
		t.Errorf("unreadable file skip reason = %q, want unreadable", reason)
	}
	if reason := reasons[procMem]; !strings.Contains(reason, "unreadable") {
		t.Errorf("read-error file skip reason = %q, want unreadable", reason)
	}
}

func TestSecuritySecretsContinuesPastUnreadableInputs(t *testing.T) {
	dir := t.TempDir()
	regular := filepath.Join(dir, "regular.txt")
	if err := os.WriteFile(regular, []byte("plain text"), 0o644); err != nil {
		t.Fatal(err)
	}
	unreadable := filepath.Join(dir, "proc-mem")
	if err := os.Symlink("/proc/self/mem", unreadable); err != nil {
		t.Fatal(err)
	}

	oldJSONFlag := jsonFlag
	jsonFlag = true
	defer func() { jsonFlag = oldJSONFlag }()
	output, err := captureStdout(t, func() error {
		cmd := cmdSecuritySecrets()
		cmd.SetArgs([]string{unreadable, regular})
		return cmd.Execute()
	})
	if err == nil || !strings.Contains(err.Error(), "scan incomplete") {
		t.Fatalf("unreadable input should make the scan incomplete, got %v", err)
	}
	var got struct {
		ScannedFiles int `json:"scanned_files"`
		SkippedCount int `json:"skipped_count"`
	}
	if err := json.Unmarshal([]byte(output), &got); err != nil {
		t.Fatalf("security secrets did not emit JSON before the error: %v\n%s", err, output)
	}
	if got.ScannedFiles != 1 || got.SkippedCount != 1 {
		t.Fatalf("scan did not continue past the unreadable input: %+v", got)
	}
}

func TestSecuritySecretsJSONReportsSkippedOversizedFile(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "regular.txt"), []byte("plain text"), 0o644); err != nil {
		t.Fatal(err)
	}
	large := filepath.Join(dir, "large.txt")
	if err := os.WriteFile(large, make([]byte, (1<<20)+1), 0o644); err != nil {
		t.Fatal(err)
	}

	oldJSONFlag := jsonFlag
	jsonFlag = true
	defer func() { jsonFlag = oldJSONFlag }()
	output, err := captureStdout(t, func() error {
		cmd := cmdSecuritySecrets()
		cmd.SetArgs([]string{dir})
		return cmd.Execute()
	})
	if err != nil {
		t.Fatalf("scan with only an oversized skip should succeed: %v", err)
	}
	var got struct {
		ScannedFiles int `json:"scanned_files"`
		SkippedCount int `json:"skipped_count"`
		Skipped      []struct {
			Source string `json:"source"`
			Reason string `json:"reason"`
		} `json:"skipped"`
	}
	if err := json.Unmarshal([]byte(output), &got); err != nil {
		t.Fatalf("security secrets did not emit JSON: %v\n%s", err, output)
	}
	if got.ScannedFiles != 1 || got.SkippedCount != 1 || len(got.Skipped) != 1 {
		t.Fatalf("scan accounting mismatch: %+v", got)
	}
	if got.Skipped[0].Source != large || !strings.Contains(got.Skipped[0].Reason, "oversized") {
		t.Errorf("oversized file was not reported in JSON: %+v", got.Skipped[0])
	}
}

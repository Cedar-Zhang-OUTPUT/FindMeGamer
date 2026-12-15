package fmg

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestStorageRetentionAndIsolation(t *testing.T) {
	base := t.TempDir()
	dir := filepath.Join(base, "steam-1")
	now := time.Now()
	put := func(name, content string, days int) {
		t.Helper()
		p := filepath.Join(dir, name)
		if err := os.MkdirAll(filepath.Dir(p), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
		stamp := now.Add(-time.Duration(days) * 24 * time.Hour)
		if err := os.Chtimes(p, stamp, stamp); err != nil {
			t.Fatal(err)
		}
	}
	put("creator-index.json", `{"app_id":"1","schema_version":1,"accounts":{}}`, 30)
	for _, r := range []string{"runs/done", "outreach/done"} {
		put(r+"/progress.json", `{"phase":"completed"}`, 10)
	}
	put("runs/live/progress.json", `{"phase":"running"}`, 20)
	put("runs/bad/progress.json", "{", 20)
	keep := []string{"runs/done/tmp/fresh", "runs/done/raw/fresh", "runs/live/raw/job", "runs/bad/tmp/data", "runs/missing/tmp/job", "runs/done/evidence/raw.json", "outreach/done/receipts/receipt", "runs/done/matches/profile", "runs/done/progress-copy.json", "../other/runs/done/tmp/not-fmg"}
	for i, k := range keep {
		age := 20
		if i < 2 {
			age = 2 + i*4
		}
		put(k, "save", age)
	}
	put("runs/done/tmp/old", "abc", 4)
	put("outreach/done/raw/pages/old", "defg", 8)
	if err := os.Symlink(filepath.Join(dir, "runs/done/evidence"), filepath.Join(dir, "runs/done/tmp/link")); err != nil {
		t.Fatal(err)
	}
	var out, diag bytes.Buffer
	for _, args := range [][]string{{"storage", "status"}, {"storage", "cleanup", "--dry-run"}} {
		out.Reset()
		if Run(append(args, "--root", base), nil, &out, &diag) != 0 || !bytes.Contains(out.Bytes(), []byte(`"eligible":{"files":2,"bytes":7}`)) {
			t.Fatal(out.String(), diag.String())
		}
	}
	if Run([]string{"storage", "cleanup", "--root", base}, nil, &out, &diag) == 0 {
		t.Fatal("no confirmation")
	}
	report, err := scanStorage(dir, "confirm", now)
	if err != nil || report.Removed.Files != 2 || report.Removed.Bytes != 7 {
		t.Fatal(report, err)
	}
	for _, k := range keep {
		if _, err := os.Stat(filepath.Join(dir, k)); err != nil {
			t.Fatal(k, err)
		}
	}
	report, err = scanStorage(base, "auto", now)
	if err != nil || report.Eligible.Files != 0 {
		t.Fatal(report, err)
	}
}

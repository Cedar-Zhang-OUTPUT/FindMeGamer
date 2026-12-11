package fmg

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func archiveFor(t *testing.T, name string) []byte {
	t.Helper()
	var b bytes.Buffer
	z := gzip.NewWriter(&b)
	a := tar.NewWriter(z)
	data := []byte("new binary")
	a.WriteHeader(&tar.Header{Name: name, Mode: 0755, Size: int64(len(data)), Typeflag: tar.TypeReg})
	a.Write(data)
	a.Close()
	z.Close()
	return b.Bytes()
}

func TestLatestCLITagIgnoresDesktopDraftAndSuffix(t *testing.T) {
	tag, err := latestCLITag([]byte(`[{"tag_name":"v99.0.0"},{"tag_name":"fmg-v0.9.0"},{"tag_name":"fmg-v0.10.0","prerelease":true},{"tag_name":"fmg-v9.0.0","draft":true},{"tag_name":"fmg-v10.0.0-dev"}]`))
	if err != nil || tag != "fmg-v0.10.0" {
		t.Fatalf("%s %v", tag, err)
	}
}

func TestVerifiedInstallerReceivesPathsAndPreservesAuth(t *testing.T) {
	dir := t.TempDir()
	script := []byte("import sys,json\nprint(json.dumps(sys.argv[1:]))\n")
	sum := fmt.Sprintf("%x", sha256.Sum256(script))
	var out, errs bytes.Buffer
	if err := runSkillInstaller(context.Background(), script, "bad", "fmg-v0.2.0", dir, dir, &out, &errs); err == nil {
		t.Fatal("accepted bad checksum")
	}
	if out.Len() != 0 {
		t.Fatal("executed unverified script")
	}
	if err := runSkillInstaller(context.Background(), script, sum, "fmg-v0.2.0", dir, dir, &out, &errs); err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(out.Bytes(), []byte(`"--skills"`)) || !bytes.Contains(out.Bytes(), []byte(`"--skill-dir"`)) {
		t.Fatal(out.String())
	}
}
func TestVerifiedInstallPreservesOldOnBadHashOrArchive(t *testing.T) {
	path := filepath.Join(t.TempDir(), "fmg")
	os.WriteFile(path, []byte("old"), 0755)
	data := archiveFor(t, "fmg")
	if installArchive(path, data, "wrong") == nil {
		t.Fatal("accepted bad hash")
	}
	old, _ := os.ReadFile(path)
	if string(old) != "old" {
		t.Fatal("overwrote old")
	}
	bad := archiveFor(t, "../fmg")
	sum := fmt.Sprintf("%x", sha256.Sum256(bad))
	if installArchive(path, bad, sum) == nil {
		t.Fatal("accepted traversal")
	}
	sum = fmt.Sprintf("%x", sha256.Sum256(data))
	if err := installArchive(path, data, sum); err != nil {
		t.Fatal(err)
	}
	installed, _ := os.ReadFile(path)
	if string(installed) != "new binary" {
		t.Fatal("wrong binary")
	}
}

type releaseTransport func(*http.Request) (*http.Response, error)

func (f releaseTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestReleaseDownloadRetriesTransientAndReportsStatus(t *testing.T) {
	for _, status := range []int{503, 404, 403, 429} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			calls := 0
			client := &http.Client{Transport: releaseTransport(func(r *http.Request) (*http.Response, error) {
				calls++
				code := status
				if calls > 1 {
					code = 200
				}
				h := http.Header{}
				if status == 403 {
					h.Set("X-RateLimit-Remaining", "0")
				}
				return &http.Response{StatusCode: code, Header: h, Body: io.NopCloser(strings.NewReader("ok"))}, nil
			})}
			b, err := downloadRelease(context.Background(), client, "https://example.com/asset")
			if status == 503 {
				if err != nil || string(b) != "ok" || calls != 2 {
					t.Fatalf("%s %v %d", b, err, calls)
				}
			} else if err == nil || !strings.Contains(err.Error(), fmt.Sprint(status)) || calls != 1 {
				t.Fatalf("%v calls=%d", err, calls)
			}
		})
	}
}

func TestStageReleaseVerifiesBeforeOfflineInstaller(t *testing.T) {
	data := []byte("archive")
	sums := []byte(fmt.Sprintf("%x  fmg-skills.tar.gz\n", sha256.Sum256(data)))
	get := func(string) ([]byte, error) { return data, nil }
	dir, err := stageRelease(get, sums, []string{"fmg-skills.tar.gz"}, map[string]string{"fmg-skills.tar.gz": "https://example.com/asset"})
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	got, _ := os.ReadFile(filepath.Join(dir, "fmg-skills.tar.gz"))
	if !bytes.Equal(got, data) {
		t.Fatal("missing verified archive")
	}
	if _, err = stageRelease(get, sums, []string{"missing.tar.gz"}, nil); err == nil {
		t.Fatal("accepted missing checksum")
	}
	if _, err = stageRelease(func(string) ([]byte, error) { return []byte("corrupt"), nil }, sums, []string{"fmg-skills.tar.gz"}, nil); err == nil {
		t.Fatal("accepted corrupt archive")
	}
	var out, errs bytes.Buffer
	script := []byte("import sys,json\nprint(json.dumps(sys.argv[1:]))\n")
	err = runSkillInstaller(context.Background(), script, fmt.Sprintf("%x", sha256.Sum256(script)), "fmg-v0.8.18", t.TempDir(), t.TempDir(), &out, &errs, dir)
	if err != nil || !strings.Contains(out.String(), "--release-dir") {
		t.Fatalf("%v %s", err, out.String())
	}
}

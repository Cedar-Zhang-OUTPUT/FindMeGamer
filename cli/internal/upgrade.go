package fmg

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"time"
)

func latestCLITag(raw []byte) (string, error) {
	var releases []struct {
		Tag   string `json:"tag_name"`
		Draft bool   `json:"draft"`
	}
	if json.Unmarshal(raw, &releases) != nil {
		return "", errors.New("invalid releases")
	}
	pattern := regexp.MustCompile(`^fmg-v([0-9]+)\.([0-9]+)\.([0-9]+)$`)
	best := [3]int{-1, -1, -1}
	tag := ""
	for _, release := range releases {
		m := pattern.FindStringSubmatch(release.Tag)
		if release.Draft || m == nil {
			continue
		}
		var version [3]int
		valid := true
		for i := 0; i < 3; i++ {
			n, err := strconv.Atoi(m[i+1])
			if err != nil {
				valid = false
			}
			version[i] = n
		}
		if !valid {
			continue
		}
		for i := 0; i < 3; i++ {
			if version[i] > best[i] {
				best = version
				tag = release.Tag
				break
			}
			if version[i] < best[i] {
				break
			}
		}
	}
	if tag == "" {
		return "", errors.New("no published CLI release")
	}
	return tag, nil
}

func runSkillInstaller(ctx context.Context, script []byte, expected, tag, binDir, skillDir string, stdout, stderr io.Writer, releaseDirs ...string) error {
	if fmt.Sprintf("%x", sha256.Sum256(script)) != expected {
		return errors.New("installer checksum mismatch")
	}
	temp, err := os.MkdirTemp("", "fmg-upgrade-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(temp)
	path := filepath.Join(temp, "install.py")
	if err := os.WriteFile(path, script, 0600); err != nil {
		return err
	}
	args := []string{path, "--tag", tag, "--skills", "--bin-dir", binDir}
	if skillDir != "" {
		args = append(args, "--skill-dir", skillDir)
	}
	if len(releaseDirs) > 0 {
		args = append(args, "--release-dir", releaseDirs[0])
	}
	if _, err := exec.LookPath("python3"); err != nil {
		return errors.New("Skill upgrade requires Python 3.10+ on PATH; CLI and Skills were not changed")
	}
	check := exec.CommandContext(ctx, "python3", "-c", "import sys;sys.exit(0 if sys.version_info >= (3,10) else 1)")
	if err := check.Run(); err != nil {
		return errors.New("Skill upgrade requires a working Python 3.10+; CLI and Skills were not changed")
	}
	cmd := exec.CommandContext(ctx, "python3", args...)
	cmd.Stdout = stdout
	cmd.Stderr = stderr
	if err := cmd.Run(); err != nil {
		return errors.New("CLI/Skill upgrade failed; inspect installer output, then verify installed version")
	}
	return nil
}

func installArchive(path string, data []byte, expected string) error {
	if fmt.Sprintf("%x", sha256.Sum256(data)) != expected {
		return errors.New("release checksum mismatch; previous binary retained")
	}
	z, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return err
	}
	defer z.Close()
	r := tar.NewReader(z)
	var binary []byte
	for {
		h, e := r.Next()
		if e == io.EOF {
			break
		}
		if e != nil {
			return e
		}
		if h.Name != "fmg" || h.Typeflag != tar.TypeReg || h.Size > 32*1024*1024 || binary != nil {
			return errors.New("unexpected release archive entry")
		}
		binary, e = io.ReadAll(io.LimitReader(r, 32*1024*1024+1))
		if e != nil || len(binary) > 32*1024*1024 {
			return errors.New("invalid release binary")
		}
	}
	if len(binary) == 0 {
		return errors.New("release contains no binary")
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".fmg-upgrade-")
	if err != nil {
		return err
	}
	name := f.Name()
	defer os.Remove(name)
	if _, err = f.Write(binary); err == nil {
		err = f.Chmod(0755)
	}
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(name, path)
}

func runUpgrade(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("upgrade", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	tag := flags.String("tag", "", "explicit fmg-v release tag")
	latest := flags.Bool("latest", false, "newest published fmg CLI release")
	skills := flags.Bool("skills", false, "update matching Skills (Python 3 required)")
	skillDir := flags.String("skill-dir", "", "Skill installation directory")
	if flags.Parse(args) != nil || flags.NArg() != 0 || (*latest && *tag != "") || (!*latest && !regexp.MustCompile(`^fmg-v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?$`).MatchString(*tag)) || (*skillDir != "" && !*skills) {
		return writeError(stderr, errors.New("upgrade requires --latest or --tag fmg-vX.Y.Z; use --skills to update Skills too"))
	}
	if (runtime.GOOS != "darwin" && runtime.GOOS != "linux") || (runtime.GOARCH != "arm64" && runtime.GOARCH != "amd64") {
		return writeError(stderr, errors.New("unsupported platform"))
	}
	client := &http.Client{Timeout: 60 * time.Second, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if req.URL.Scheme != "https" || len(via) > 5 {
			return errors.New("unsafe download redirect")
		}
		return nil
	}}
	get := func(url string) ([]byte, error) {
		return downloadRelease(ctx, client, url)
	}

	if *latest {
		raw, err := get("https://api.github.com/repos/Cedar-Zhang-OUTPUT/FindMeGamer/releases?per_page=100")
		if err != nil {
			return writeError(stderr, err)
		}
		selected, err := latestCLITag(raw)
		if err != nil {
			return writeError(stderr, err)
		}
		*tag = selected
	}
	raw, err := get("https://api.github.com/repos/Cedar-Zhang-OUTPUT/FindMeGamer/releases/tags/" + *tag)
	if err != nil {
		return writeError(stderr, err)
	}
	var release struct {
		Tag    string `json:"tag_name"`
		Assets []struct {
			Name string `json:"name"`
			URL  string `json:"browser_download_url"`
		} `json:"assets"`
	}
	if json.Unmarshal(raw, &release) != nil || release.Tag != *tag {
		return writeError(stderr, errors.New("invalid release metadata"))
	}
	name := "fmg_" + runtime.GOOS + "_" + runtime.GOARCH + ".tar.gz"
	urls := map[string]string{}
	for _, asset := range release.Assets {
		if strings.HasPrefix(asset.URL, "https://github.com/Cedar-Zhang-OUTPUT/FindMeGamer/releases/download/"+*tag+"/") {
			urls[asset.Name] = asset.URL
		}
	}
	sums, err := get(urls["SHA256SUMS"])
	if err != nil {
		return writeError(stderr, err)
	}
	if *skills {
		expected := ""
		for _, line := range strings.Split(string(sums), "\n") {
			p := strings.Fields(line)
			if len(p) == 2 && p[1] == "install.py" {
				expected = p[0]
			}
		}
		script, err := get(urls["install.py"])
		if err != nil {
			return writeError(stderr, err)
		}
		path, err := os.Executable()
		if err != nil {
			return writeError(stderr, err)
		}
		path, err = filepath.EvalSymlinks(path)
		if err != nil {
			return writeError(stderr, err)
		}
		bundle, err := stageRelease(get, sums, []string{name, "fmg-skills.tar.gz"}, urls)
		if err != nil {
			return writeError(stderr, err)
		}
		defer os.RemoveAll(bundle)
		if err := runSkillInstaller(ctx, script, expected, *tag, filepath.Dir(path), *skillDir, stdout, stderr, bundle); err != nil {
			return writeError(stderr, err)
		}
		return 0
	}
	expected := ""
	for _, line := range strings.Split(string(sums), "\n") {
		p := strings.Fields(line)
		if len(p) == 2 && p[1] == name {
			expected = p[0]
		}
	}
	data, err := get(urls[name])
	if err != nil {
		return writeError(stderr, err)
	}
	path, err := os.Executable()
	if err != nil {
		return writeError(stderr, err)
	}
	path, err = filepath.EvalSymlinks(path)
	if err != nil {
		return writeError(stderr, err)
	}
	if err = installArchive(path, data, expected); err != nil {
		return writeError(stderr, err)
	}
	emit(stdout, map[string]string{"installed_tag": *tag, "path": path, "skills": "unchanged; use installer --skills for a matching Skill update"})
	return 0
}

// All network reads stay in the CLI. Python only installs verified local assets,
// avoiding a second TLS/proxy configuration and duplicate GitHub API requests.
func stageRelease(get func(string) ([]byte, error), sums []byte, names []string, urls map[string]string) (string, error) {
	dir, err := os.MkdirTemp("", "fmg-release-")
	if err != nil {
		return "", err
	}
	ok := false
	defer func() {
		if !ok {
			os.RemoveAll(dir)
		}
	}()
	if err = os.WriteFile(filepath.Join(dir, "SHA256SUMS"), sums, 0600); err != nil {
		return "", err
	}
	for _, name := range names {
		expected := ""
		for _, line := range strings.Split(string(sums), "\n") {
			fields := strings.Fields(line)
			if len(fields) == 2 && fields[1] == name {
				expected = fields[0]
			}
		}
		if !regexp.MustCompile(`^[a-fA-F0-9]{64}$`).MatchString(expected) {
			return "", fmt.Errorf("missing or invalid checksum for %s; installation unchanged", name)
		}
		data, err := get(urls[name])
		if err != nil {
			return "", err
		}
		if !strings.EqualFold(fmt.Sprintf("%x", sha256.Sum256(data)), expected) {
			return "", fmt.Errorf("checksum mismatch for %s; installation unchanged", name)
		}
		if err = os.WriteFile(filepath.Join(dir, name), data, 0600); err != nil {
			return "", err
		}
	}
	ok = true
	return dir, nil
}

func downloadRelease(ctx context.Context, client *http.Client, url string) ([]byte, error) {
	if !strings.HasPrefix(url, "https://") {
		return nil, errors.New("missing release asset or non-HTTPS release URL")
	}
	var last error
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			timer := time.NewTimer(time.Duration(attempt) * time.Second)
			select {
			case <-ctx.Done():
				timer.Stop()
				return nil, ctx.Err()
			case <-timer.C:
			}
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
		if err != nil {
			return nil, err
		}
		req.Header.Set("User-Agent", "fmg-cli")
		res, err := client.Do(req)
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			last = errors.New("release connection failed (network, proxy or TLS); installation unchanged")
			continue
		}
		status := res.StatusCode
		if status != 200 {
			res.Body.Close()
			last = fmt.Errorf("release download HTTP %d; installation unchanged", status)
			if status == 429 || (status == 403 && res.Header.Get("X-RateLimit-Remaining") == "0") {
				return nil, fmt.Errorf("GitHub API rate limit (HTTP %d); wait for quota reset or use an explicit --tag to skip release discovery", status)
			}
			if status == 408 || status == 502 || status == 503 || status == 504 {
				continue
			}
			return nil, last
		}
		data, readErr := io.ReadAll(io.LimitReader(res.Body, 32*1024*1024+1))
		res.Body.Close()
		if len(data) > 32*1024*1024 {
			return nil, errors.New("release download exceeds size limit; installation unchanged")
		}
		if readErr != nil {
			last = errors.New("release download interrupted; installation unchanged")
			continue
		}
		return data, nil
	}
	return nil, last
}

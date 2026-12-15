package fmg

import (
	"encoding/json"
	"errors"
	"flag"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type diskCount struct {
	Files int64 `json:"files"`
	Bytes int64 `json:"bytes"`
}

func (c *diskCount) add(info fs.FileInfo) { c.Files++; c.Bytes += info.Size() }

type storageReport struct {
	Root      string    `json:"root"`
	Mode      string    `json:"mode"`
	Total     diskCount `json:"total"`
	Temporary diskCount `json:"temporary"`
	Raw       diskCount `json:"raw"`
	Eligible  diskCount `json:"eligible"`
	Removed   diskCount `json:"removed"`
	Sample    []string  `json:"eligible_sample,omitempty"`
	Errors    int       `json:"errors"`
}

func storageRoot() string {
	if root := os.Getenv("FMG_STORAGE_ROOT"); root != "" {
		return root
	}
	if _, err := os.Lstat("creator-index.json"); err == nil {
		return "."
	}
	return "fmg-research"
}

// Only regular files in explicitly disposable locations of completed runs qualify.
// Unclassified legacy evidence, approvals, receipts and resume records never expire.
func completed(root *os.Root, run string) bool {
	path := filepath.Join(run, "progress.json")
	info, err := root.Lstat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 4<<20 {
		return false
	}
	raw, err := root.ReadFile(path)
	var p struct {
		Phase string `json:"phase"`
	}
	return err == nil && json.Unmarshal(raw, &p) == nil && (p.Phase == "completed" || p.Phase == "complete")
}

func scanStorage(path, mode string, now time.Time) (storageReport, error) {
	report := storageReport{Root: path, Mode: mode}
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() {
		return report, errors.New("use --root with an FMG workspace or fmg-research directory")
	}
	root, err := os.OpenRoot(path)
	if err != nil {
		return report, err
	}
	defer root.Close()
	valid := func(dir string) bool {
		marker := filepath.Join(dir, "creator-index.json")
		st, e := root.Lstat(marker)
		if e != nil || !st.Mode().IsRegular() {
			return false
		}
		file, e := root.Open(marker)
		if e != nil {
			return false
		}
		defer file.Close()
		var index struct {
			Version int    `json:"schema_version"`
			App     string `json:"app_id"`
		}
		return json.NewDecoder(file).Decode(&index) == nil && index.Version == 1 && index.App != ""
	}
	single := valid(".")
	workspaces := 0
	states := map[string]bool{}
	err = fs.WalkDir(root.FS(), ".", func(name string, d fs.DirEntry, e error) error {
		if e != nil {
			report.Errors++
			return nil
		}
		if name == "." || d.Type()&fs.ModeSymlink != 0 {
			return nil
		}
		parts := strings.Split(name, "/")
		if !single && len(parts) == 1 {
			if !d.IsDir() {
				return nil
			}
			if !valid(name) {
				return fs.SkipDir
			}
			workspaces++
		}
		if d.IsDir() {
			return nil
		}
		st, e := d.Info()
		if e != nil {
			report.Errors++
			return nil
		}
		if !st.Mode().IsRegular() {
			return nil
		}
		report.Total.add(st)
		offset := 0
		if !single {
			offset = 1
		}
		if len(parts) < offset+4 {
			return nil
		}
		rel := parts[offset:]
		if rel[0] != "runs" && rel[0] != "outreach" {
			return nil
		}
		days := 0
		switch rel[2] {
		case "tmp":
			days = 3
			report.Temporary.add(st)
		case "raw":
			days = 7
			report.Raw.add(st)
		default:
			return nil
		}
		if now.Sub(st.ModTime()) < time.Duration(days)*24*time.Hour {
			return nil
		}
		run := strings.Join(parts[:offset+2], "/")
		done, ok := states[run]
		if !ok {
			done = completed(root, run)
			states[run] = done
		}
		if !done {
			return nil
		}
		report.Eligible.add(st)
		if len(report.Sample) < 20 && mode != "auto" {
			report.Sample = append(report.Sample, name)
		}
		if mode == "confirm" || mode == "auto" {
			if !completed(root, run) {
				report.Errors++
				return nil
			}
			current, e := root.Lstat(name)
			if e != nil || !os.SameFile(st, current) || !current.ModTime().Equal(st.ModTime()) || current.Size() != st.Size() || root.Remove(name) != nil {
				report.Errors++
				return nil
			}
			report.Removed.add(st)
		}
		return nil
	})
	if err == nil && !single && workspaces == 0 {
		err = errors.New("no FMG creator-index.json workspace found under --root")
	}
	return report, err
}

func runStorage(args []string, out, diag io.Writer) int {
	invalid := errors.New("use storage status or storage cleanup (--dry-run | --confirm) [--root DIR]")
	if len(args) == 0 {
		return writeError(diag, invalid)
	}
	f := flag.NewFlagSet("storage", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	root := f.String("root", storageRoot(), "workspace")
	dry := f.Bool("dry-run", false, "preview")
	confirm := f.Bool("confirm", false, "clean")
	if f.Parse(args[1:]) != nil || f.NArg() != 0 {
		return writeError(diag, invalid)
	}
	mode := "status"
	switch args[0] {
	case "status":
		if *dry || *confirm {
			return writeError(diag, invalid)
		}
	case "cleanup":
		if *dry == *confirm {
			return writeError(diag, invalid)
		}
		mode = "dry-run"
		if *confirm {
			mode = "confirm"
		}
	default:
		return writeError(diag, invalid)
	}
	report, err := scanStorage(*root, mode, time.Now())
	if err != nil {
		return writeError(diag, err)
	}
	if err = emit(out, report); err != nil {
		return writeError(diag, err)
	}
	if report.Errors != 0 {
		return writeError(diag, errors.New("storage scan incomplete; check permissions and changed files"))
	}
	return 0
}

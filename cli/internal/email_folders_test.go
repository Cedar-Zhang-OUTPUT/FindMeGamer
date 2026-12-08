package fmg

import (
	"bytes"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestFolderCommands(t *testing.T) {
	ids := filepath.Join(t.TempDir(), "ids.json")
	os.WriteFile(ids, []byte(`["abc:7:4","abc:7:7"]`), 0600)
	for _, tc := range []struct {
		args                []string
		method, path, state string
		exit                int
	}{
		{[]string{"list", "--mailbox", "liminal"}, "GET", "/v1/email/folders", "", 0},
		{[]string{"read", "--mailbox", "second", "--folder", "INBOX/已验证", "--id", "abc:7:4"}, "GET", "/v1/email/folder-messages", "", 0},
		{[]string{"create", "--mailbox", "liminal", "--folder", "INBOX/已验证"}, "POST", "/v1/email/folder-operations", "preview", 0},
		{[]string{"rename", "--mailbox", "liminal", "--folder", "Old", "--target", "New"}, "POST", "/v1/email/folder-operations", "preview", 0},
		{[]string{"delete", "--mailbox", "liminal", "--folder", "Empty"}, "POST", "/v1/email/folder-operations", "preview", 0},
		{[]string{"move", "--mailbox", "liminal", "--folder", "INBOX", "--target", "Target", "--input", ids}, "POST", "/v1/email/folder-operations", "preview", 0},
		{[]string{"execute", "--id", "operation", "--confirm"}, "POST", "/v1/email/folder-operations/operation/execute", "unknown", 7},
		{[]string{"receipt", "--id", "operation"}, "GET", "/v1/email/folder-operations/operation", "failed", 6},
	} {
		t.Run(strings.Join(tc.args, " "), func(t *testing.T) {
			calls := 0
			setup(t, func(w http.ResponseWriter, r *http.Request) {
				calls++
				if r.Method != tc.method || r.URL.Path != tc.path {
					t.Errorf("wrong request %s %s", r.Method, r.URL)
				}
				if tc.args[0] == "move" {
					var b map[string]any
					json.NewDecoder(r.Body).Decode(&b)
					if len(b["message_ids"].([]any)) != 2 {
						t.Fatal(b)
					}
				}
				if tc.args[0] == "read" && r.URL.Query().Get("folder") != "INBOX/已验证" {
					t.Fatal(r.URL)
				}
				json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"state": tc.state}, "meta": map[string]any{}})
			})
			var out, diag bytes.Buffer
			code := Run(append([]string{"email", "folder"}, tc.args...), strings.NewReader(""), &out, &diag)
			if code != tc.exit || calls != 1 {
				t.Fatalf("code %d calls %d %s", code, calls, &diag)
			}
		})
	}
}

func TestFolderInvalidNoRequest(t *testing.T) {
	for _, args := range [][]string{
		{}, {"execute", "--id", "op"}, {"delete", "--mailbox", "liminal", "--folder", "x", "--confirm"},
		{"list", "--mailbox", "liminal", "--target", "x"}, {"rename", "--mailbox", "liminal", "--folder", "x"},
		{"move", "--mailbox", "liminal", "--folder", "x", "--target", "y", "--input", "/nonexistent"},
		{"read", "--mailbox", "liminal", "--folder", "x", "--id", "i", "--cursor", "c"},
	} {
		calls := 0
		setup(t, func(w http.ResponseWriter, r *http.Request) { calls++ })
		var out, diag bytes.Buffer
		if Run(append([]string{"email", "folder"}, args...), strings.NewReader(""), &out, &diag) == 0 || calls != 0 {
			t.Fatalf("invalid input sent %v", args)
		}
	}
}

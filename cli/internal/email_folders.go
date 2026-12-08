package fmg

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
)

func runMailboxFolders(ctx context.Context, client *Client, args []string, out, diag io.Writer) int {
	if len(args) == 0 {
		return writeError(diag, errors.New("folder requires list, read, create, rename, delete, move, execute or receipt"))
	}
	action := args[0]
	f := flag.NewFlagSet("folder", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	mailbox := f.String("mailbox", "", "mailbox ID")
	folder := f.String("folder", "", "Unicode folder path from folder list")
	target := f.String("target", "", "target folder path")
	input := f.String("input", "", "JSON array of message IDs, max 100")
	id := f.String("id", "", "message ID for read; operation ID for execute/receipt")
	cursor := f.String("cursor", "", "read cursor")
	limit := f.Int("limit", 20, "read window, 1–50")
	confirm := f.Bool("confirm", false, "execute frozen operation")
	if f.Parse(args[1:]) != nil || f.NArg() != 0 {
		return writeError(diag, errors.New("invalid folder arguments"))
	}
	allowed := map[string]map[string]bool{
		"list": {"mailbox": true}, "read": {"mailbox": true, "folder": true, "id": true, "cursor": true, "limit": true},
		"create": {"mailbox": true, "folder": true}, "delete": {"mailbox": true, "folder": true},
		"rename": {"mailbox": true, "folder": true, "target": true}, "move": {"mailbox": true, "folder": true, "target": true, "input": true},
		"execute": {"id": true, "confirm": true}, "receipt": {"id": true},
	}
	opts, ok := allowed[action]
	bad := !ok
	f.Visit(func(v *flag.Flag) {
		if !opts[v.Name] {
			bad = true
		}
	})
	if bad {
		return writeError(diag, errors.New("unsupported action or flags for folder operation"))
	}
	path := ""
	method := http.MethodGet
	var body any
	if action == "execute" || action == "receipt" {
		if strings.TrimSpace(*id) == "" || (action == "execute" && !*confirm) {
			return writeError(diag, errors.New("operation --id required; execute also requires --confirm"))
		}
		path = "/v1/email/folder-operations/" + url.PathEscape(*id)
		if action == "execute" {
			path += "/execute"
			method = http.MethodPost
			body = map[string]any{"confirm": true}
		}
	} else {
		if strings.TrimSpace(*mailbox) == "" || (action != "list" && strings.TrimSpace(*folder) == "") {
			return writeError(diag, errors.New("--mailbox and (except list) --folder required"))
		}
		q := url.Values{"mailbox_id": {*mailbox}}
		if action == "list" {
			path = "/v1/email/folders?" + q.Encode()
		} else if action == "read" {
			if *limit < 1 || *limit > 50 || (*id != "" && *cursor != "") {
				return writeError(diag, errors.New("use limit 1–50 and cursor or id, not both"))
			}
			q.Set("folder", *folder)
			q.Set("limit", strconv.Itoa(*limit))
			if *id != "" {
				q.Set("message_id", *id)
			}
			if *cursor != "" {
				q.Set("cursor", *cursor)
			}
			path = "/v1/email/folder-messages?" + q.Encode()
		} else {
			b := map[string]any{"mailbox_id": *mailbox, "action": action, "folder": *folder}
			if action == "rename" || action == "move" {
				if strings.TrimSpace(*target) == "" {
					return writeError(diag, errors.New("--target required"))
				}
				b["target"] = *target
			}
			if action == "move" {
				file, err := os.Open(*input)
				if err != nil {
					return writeError(diag, errors.New("--input must be a JSON file of listed message IDs"))
				}
				raw, err := io.ReadAll(io.LimitReader(file, 16385))
				file.Close()
				var ids []string
				if err != nil || len(raw) > 16384 || json.Unmarshal(raw, &ids) != nil || len(ids) < 1 || len(ids) > 100 {
					return writeError(diag, errors.New("input must contain 1–100 message IDs"))
				}
				seen := map[string]bool{}
				for _, v := range ids {
					if len(v) < 1 || len(v) > 80 || seen[v] {
						return writeError(diag, errors.New("invalid or duplicate message ID"))
					}
					seen[v] = true
				}
				b["message_ids"] = ids
			}
			path = "/v1/email/folder-operations"
			method = http.MethodPost
			body = b
		}
	}
	response, err := client.request(ctx, method, path, body)
	if err != nil {
		return writeError(diag, err)
	}
	code := emitEmail(out, diag, response)
	if code != 0 {
		return code
	}
	var state struct {
		State string `json:"state"`
	}
	json.Unmarshal(response.Data, &state)
	if state.State == "unknown" || state.State == "executing" {
		return 7
	}
	if state.State == "failed" {
		return 6
	}
	return 0
}

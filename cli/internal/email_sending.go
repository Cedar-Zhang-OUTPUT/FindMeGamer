package fmg

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
)

// A new draft must explicitly bind all three identities. Flags may fill JSON
// fields, but must never silently replace a saved choice.
type draftSelection struct {
	mailbox, template, version *string
}

func draftSelectionFlags(flags *flag.FlagSet) draftSelection {
	return draftSelection{
		flags.String("mailbox", "", "explicit sending mailbox ID"),
		flags.String("template", "", "explicit template ID"),
		flags.String("template-version", "", "reviewed template version"),
	}
}

func (s draftSelection) merge(flags *flag.FlagSet, body map[string]any) error {
	return s.mergeMode(flags, body, false)
}

func (s draftSelection) mergeMode(flags *flag.FlagSet, body map[string]any, custom bool) error {
	provided := map[string]bool{}
	flags.Visit(func(f *flag.Flag) { provided[f.Name] = true })
	for _, field := range []struct {
		flag, json string
		value      *string
	}{
		{"mailbox", "mailbox_id", s.mailbox},
		{"template", "template_id", s.template},
		{"template-version", "template_version", s.version},
	} {
		if custom && field.json != "mailbox_id" {
			if _, exists := body[field.json]; exists || provided[field.flag] {
				return errors.New("custom subject/text cannot be combined with template selection")
			}
			continue
		}
		value, exists := body[field.json]
		if exists {
			text, ok := value.(string)
			if !ok || strings.TrimSpace(text) == "" {
				return fmt.Errorf("%s must be a nonempty string", field.json)
			}
		}
		if provided[field.flag] {
			if strings.TrimSpace(*field.value) == "" {
				return fmt.Errorf("--%s must be nonempty", field.flag)
			}
			if exists && value != *field.value {
				return fmt.Errorf("--%s conflicts with JSON %s", field.flag, field.json)
			}
			body[field.json] = *field.value
		} else if !exists {
			return fmt.Errorf("explicit %s is required in JSON or --%s", field.json, field.flag)
		}
	}
	return nil
}

func runEmailSending(ctx context.Context, client *Client, args []string, out, diagnostics io.Writer) int {
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	switch args[0] {
	case "preview":
		input := flags.String("input", "", "JSON file containing recipient and template variables or custom subject/text")
		id := flags.String("id", "", "read an existing immutable preview")
		attach := inlineFlags(flags)
		selection := draftSelectionFlags(flags)
		if flags.Parse(args[1:]) != nil || flags.NArg() != 0 || (*input == "") == (*id == "") {
			return writeError(diagnostics, errors.New("preview requires exactly one of --input FILE or --id ID"))
		}
		method, path := http.MethodGet, "/v1/email/previews/"+url.PathEscape(*id)
		var body map[string]any
		if *input != "" {
			file, err := os.Open(*input)
			if err != nil {
				return writeError(diagnostics, errors.New("cannot open preview input"))
			}
			raw, err := io.ReadAll(io.LimitReader(file, 1024*1024+1))
			file.Close()
			if err != nil || len(raw) > 1024*1024 {
				return writeError(diagnostics, errors.New("preview input is unreadable or larger than 1 MiB"))
			}
			decoder := json.NewDecoder(bytes.NewReader(raw))
			decoder.UseNumber()
			var trailing any
			if decoder.Decode(&body) != nil || body == nil || decoder.Decode(&trailing) != io.EOF {
				return writeError(diagnostics, errors.New("preview input must be one JSON object"))
			}
			_, hasSubject := body["subject"]
			_, hasText := body["text"]
			custom := hasSubject || hasText
			if custom {
				for _, field := range []string{"subject", "text"} {
					value, ok := body[field].(string)
					if !ok || strings.TrimSpace(value) == "" {
						return writeError(diagnostics, fmt.Errorf("custom mail requires nonempty %s", field))
					}
				}
			}
			if err := selection.mergeMode(flags, body, custom); err != nil {
				return writeError(diagnostics, err)
			}
			if err := attach(body); err != nil {
				return writeError(diagnostics, err)
			}
			method, path = http.MethodPost, "/v1/email/previews"
		} else {
			override := false
			flags.Visit(func(f *flag.Flag) {
				if f.Name != "id" {
					override = true
				}
			})
			if override {
				return writeError(diagnostics, errors.New("existing preview identity is immutable; selection flags require --input"))
			}
		}
		response, err := client.request(ctx, method, path, body)
		if err != nil {
			return writeError(diagnostics, err)
		}
		return emitEmail(out, diagnostics, response)
	case "send":
		id := flags.String("preview-id", "", "confirmed immutable preview")
		key := flags.String("idempotency-key", "", "stable key for this send")
		confirm := flags.Bool("confirm", false, "confirm the already reviewed recipient and content")
		if flags.Parse(args[1:]) != nil || flags.NArg() != 0 || *id == "" || strings.TrimSpace(*key) == "" || !*confirm {
			return writeError(diagnostics, errors.New("send requires --preview-id ID --confirm --idempotency-key KEY"))
		}
		response, err := client.requestWithKey(ctx, http.MethodPost, "/v1/email/sends", map[string]any{"preview_id": *id, "confirm": true}, *key)
		if err != nil {
			return writeError(diagnostics, err)
		}
		return emitReceipt(out, diagnostics, response)
	case "receipt":
		key := flags.String("idempotency-key", "", "lookup a send by its original stable key")
		if flags.Parse(args[1:]) != nil || (*key == "" && flags.NArg() != 1) || (*key != "" && flags.NArg() != 0) {
			return writeError(diagnostics, errors.New("receipt requires SEND_ID or --idempotency-key KEY"))
		}
		path := "/v1/email/receipts?" + url.Values{"idempotency_key": {*key}}.Encode()
		if *key == "" {
			if flags.Arg(0) == "" || strings.ContainsAny(flags.Arg(0), "/?#") {
				return writeError(diagnostics, errors.New("receipt requires one send ID"))
			}
			path = "/v1/email/sends/" + url.PathEscape(flags.Arg(0))
		} else if strings.TrimSpace(*key) == "" {
			return writeError(diagnostics, errors.New("idempotency key must not be blank"))
		}
		response, err := client.request(ctx, http.MethodGet, path, nil)
		if err != nil {
			return writeError(diagnostics, err)
		}
		return emitReceipt(out, diagnostics, response)
	}
	return 2
}

func emitReceipt(out, diagnostics io.Writer, response Response) int {
	if code := emitEmail(out, diagnostics, response); code != 0 {
		return code
	}
	var receipt struct {
		State string `json:"state"`
	}
	if json.Unmarshal(response.Data, &receipt) != nil {
		return writeError(diagnostics, &APIError{Code: "invalid_response", Message: "Invalid send receipt.", Exit: 5})
	}
	switch receipt.State {
	case "sent", "sending", "queued":
		return 0
	case "failed":
		return writeError(diagnostics, &APIError{Code: "send_failed", Message: "SMTP explicitly failed; inspect the receipt. No automatic retry was performed.", Exit: 6})
	case "unknown":
		return writeError(diagnostics, &APIError{Code: "send_unknown", Message: "Delivery may already have occurred. Do not resend automatically.", Exit: 7})
	default:
		return writeError(diagnostics, &APIError{Code: "invalid_response", Message: "Unknown send receipt state.", Exit: 5})
	}
}

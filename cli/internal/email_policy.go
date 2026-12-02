package fmg

import (
	"context"
	"errors"
	"flag"
	"io"
	"net/http"
	"net/url"
	"strings"
)

// Delivery policy is read-only; this command cannot release holds or exclusions.
func runDeliveryPolicy(ctx context.Context, client *Client, args []string, out, diagnostics io.Writer) int {
	flags := flag.NewFlagSet("delivery-policy", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	recipient := flags.String("recipient", "", "optionally check one recipient's suppression status")
	if flags.Parse(args) != nil || flags.NArg() != 0 {
		return writeError(diagnostics, errors.New("delivery-policy accepts only [--recipient EMAIL]"))
	}
	path := "/v1/email/delivery-policy"
	supplied := false
	flags.Visit(func(f *flag.Flag) {
		if f.Name == "recipient" {
			supplied = true
		}
	})
	if supplied {
		if strings.TrimSpace(*recipient) == "" {
			return writeError(diagnostics, errors.New("--recipient must not be empty"))
		}
		path += "?" + url.Values{"recipient": {*recipient}}.Encode()
	}
	response, err := client.request(ctx, http.MethodGet, path, nil)
	if err != nil {
		return writeError(diagnostics, err)
	}
	return emitEmail(out, diagnostics, response)
}

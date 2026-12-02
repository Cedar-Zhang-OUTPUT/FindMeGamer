package fmg

import (
	"bytes"
	"net/http"
	"strings"
	"testing"
)

func TestDeliveryPolicyReadOnly(t *testing.T) {
	calls := 0
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Method != "GET" || r.URL.Path != "/v1/email/delivery-policy" {
			t.Fatal(r.Method, r.URL)
		}
		if calls == 2 && r.URL.Query().Get("recipient") != "creator+press@example.com" {
			t.Fatal(r.URL)
		}
		w.Write([]byte(`{"data":{"limit":500},"meta":{}}`))
	})
	for _, args := range [][]string{{"email", "delivery-policy"}, {"email", "delivery-policy", "--recipient", "creator+press@example.com"}} {
		var out, diag bytes.Buffer
		if code := Run(args, strings.NewReader(""), &out, &diag); code != 0 {
			t.Fatal(code, diag.String())
		}
	}
	for _, args := range [][]string{{"email", "delivery-policy", "--resume"}, {"email", "delivery-policy", "--recipient", ""}, {"email", "delivery-policy", "extra"}} {
		var out, diag bytes.Buffer
		if code := Run(args, strings.NewReader(""), &out, &diag); code != 2 {
			t.Fatal(code, diag.String())
		}
	}
	if calls != 2 {
		t.Fatal(calls)
	}
}

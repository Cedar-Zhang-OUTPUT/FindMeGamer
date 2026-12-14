package fmg

import (
	"encoding/base64"
	"flag"
	"os"
	"path/filepath"
	"testing"
)

func TestInlineImageFile(t *testing.T) {
	const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
	raw, _ := base64.StdEncoding.DecodeString(png)
	path := filepath.Join(t.TempDir(), "demo.png")
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	flags := flag.NewFlagSet("preview", flag.ContinueOnError)
	attach := inlineFlags(flags)
	if err := flags.Parse([]string{"--inline-image", "demo=" + path}); err != nil {
		t.Fatal(err)
	}
	if attach(map[string]any{"text": "missing"}) == nil {
		t.Fatal("unused image")
	}
	body := map[string]any{"text": "Hello [[image:demo]]"}
	if err := attach(body); err != nil {
		t.Fatal(err)
	}
	if body["inline_images"].(map[string]string)["demo"] != png {
		t.Fatal("image changed")
	}
}

package fmg

import (
	"bytes"
	"encoding/base64"
	"errors"
	"flag"
	"image"
	_ "image/jpeg"
	_ "image/png"
	"io"
	"os"
	"regexp"
	"strings"
)

func inlineFlags(flags *flag.FlagSet) func(map[string]any) error {
	paths := map[string]string{}
	flags.Func("inline-image", "NAME=FILE for [[image:NAME]]", func(value string) error {
		name, path, ok := strings.Cut(value, "=")
		if !ok || path == "" || paths[name] != "" || len(paths) >= 5 || !regexp.MustCompile("^[A-Za-z0-9_-]{1,48}$").MatchString(name) {
			return errors.New("invalid inline image")
		}
		paths[name] = path
		return nil
	})
	return func(body map[string]any) error {
		if _, exists := body["inline_images"]; exists {
			return errors.New("supply images via --inline-image NAME=FILE")
		}
		if len(paths) == 0 {
			return nil
		}
		text, _ := body["text"].(string)
		images := map[string]string{}
		remaining := int64(3 << 20)
		for name, path := range paths {
			if !strings.Contains(text, "[[image:"+name+"]]") {
				return errors.New("missing [[image:" + name + "]] in custom text")
			}
			info, err := os.Stat(path)
			if err != nil || !info.Mode().IsRegular() || info.Size() > remaining {
				return errors.New("use regular image files totaling at most 3 MiB")
			}
			f, err := os.Open(path)
			if err != nil {
				return errors.New("cannot open inline image")
			}
			data, err := io.ReadAll(io.LimitReader(f, remaining+1))
			f.Close()
			remaining -= int64(len(data))
			if err != nil || remaining < 0 {
				return errors.New("unreadable or oversized inline image")
			}
			cfg, kind, err := image.DecodeConfig(bytes.NewReader(data))
			if err != nil || (kind != "jpeg" && kind != "png") || cfg.Height <= 0 || cfg.Width <= 0 || cfg.Width > 24000000/cfg.Height {
				return errors.New("use PNG/JPEG up to 24 megapixels")
			}
			if _, _, err = image.Decode(bytes.NewReader(data)); err != nil {
				return errors.New("corrupt inline image")
			}
			images[name] = base64.StdEncoding.EncodeToString(data)
		}
		body["inline_images"] = images
		return nil
	}
}

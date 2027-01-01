package vmpal

import (
	"context"
	"errors"
	"strings"
	"unicode/utf8"
)

// UpdateEnv changes the environment for future processes in a Linux image.
// Unsetting an override exposes any value inherited from the image.
func (s *Sandbox) UpdateEnv(ctx context.Context, env map[string]string, unset []string) error {
	if s == nil || s.client == nil || !s.client.keyed || s.toolbox == "" {
		return errors.New("updating the environment requires a Linux image and a Settings or Fleet client key")
	}
	if len(env) == 0 && len(unset) == 0 {
		return errors.New("set or unset at least one environment variable")
	}
	validName := func(name string) bool {
		return variableName.MatchString(name) && !strings.HasPrefix(name, "VMPAL_")
	}
	total := 0
	for name, value := range env {
		if !validName(name) || !utf8.ValidString(value) || strings.ContainsRune(value, 0) {
			return errors.New("invalid environment variable or reserved VMPAL_ name")
		}
		size := len(name) + len(value) + 1
		if size > 128<<10 {
			return errors.New("environment variable exceeds 128 KiB")
		}
		total += size
		if total > 1<<20 {
			return errors.New("environment update exceeds 1 MiB")
		}
	}
	for _, name := range unset {
		if !validName(name) {
			return errors.New("invalid environment variable or reserved VMPAL_ name")
		}
		if _, found := env[name]; found {
			return errors.New("cannot set and unset the same environment variable")
		}
	}
	if env == nil {
		env = map[string]string{}
	}
	if unset == nil {
		unset = []string{}
	}
	body := map[string]any{"env": env, "unset": unset}
	return s.client.call(ctx, "POST", s.toolbox+"/env", nil, body, nil, false)
}

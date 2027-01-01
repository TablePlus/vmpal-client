package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestUpdateEnv(t *testing.T) {
	var calls atomic.Int32
	env := map[string]string{"MODE": "test", "_EMPTY": "", "MULTI": "first\nsecond"}
	unset := []string{"OLD"}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/toolbox/local/env" || r.Header.Get("Authorization") != "Bearer local-key" {
			t.Error("unexpected update target", r.URL)
		}
		var body struct {
			Env   map[string]string
			Unset []string
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		n := calls.Add(1)
		if body.Env == nil || body.Unset == nil || (n != 2 && !reflect.DeepEqual(body.Env, env)) || (n == 2 && len(body.Env) != 0) ||
			(n != 3 && !reflect.DeepEqual(body.Unset, unset)) || (n == 3 && len(body.Unset) != 0) {
			t.Errorf("unexpected update %d: %v", n, body)
		}
		w.WriteHeader(204)
	}))
	defer srv.Close()
	box := (&Client{URL: srv.URL, Key: "local-key", keyed: true}).sandbox("local", false)
	t.Setenv("VMPAL_V1_API_URL", "http://127.0.0.1:1")
	t.Setenv("VMPAL_API_KEY", "other-key")
	if err := box.UpdateEnv(t.Context(), env, unset); err != nil {
		t.Fatal(err)
	}
	if err := box.UpdateEnv(t.Context(), nil, unset); err != nil {
		t.Fatal(err)
	}
	if err := box.UpdateEnv(t.Context(), env, nil); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := box.UpdateEnv(ctx, env, nil); !errors.Is(err, context.Canceled) {
		t.Error(err)
	}
	if calls.Load() != 3 {
		t.Errorf("expected 3 calls, got %d", calls.Load())
	}
}

func TestUpdateEnvValidation(t *testing.T) {
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected request", r.URL) })
	check := func(env map[string]string, unset ...string) {
		t.Helper()
		if err := box.UpdateEnv(t.Context(), env, unset); err == nil {
			t.Error("expected invalid environment change")
		}
	}
	check(nil)
	check(map[string]string{"MODE": "test"}, "MODE")
	for _, key := range []string{"", "x-y", "VMPAL_API_KEY", "x\n", "1"} {
		check(map[string]string{key: "x"})
		check(nil, key)
	}
	for _, value := range []string{"\x00", "\xff", strings.Repeat("é", 64<<10)} {
		check(map[string]string{"X": value})
	}
	large := map[string]string{}
	for _, k := range "ABCDEFGHI" {
		large[string(k)] = strings.Repeat("x", 120<<10)
	}
	check(large)
	for _, b := range []*Sandbox{(&Client{}).sandbox("native", false), box.client.sandbox("vm_clone", true)} {
		if err := b.UpdateEnv(t.Context(), nil, []string{"MODE"}); err == nil {
			t.Error("expected keyed Linux restriction")
		}
	}
}

func TestUpdateEnvRefusal(t *testing.T) {
	var calls atomic.Int32
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path != "/env" {
			t.Error(r.URL)
		}
		http.Error(w, `{"message":"offline","code":"SERVICE_UNAVAILABLE"}`, 503)
	})
	if err := box.UpdateEnv(t.Context(), map[string]string{"MODE": "test"}, nil); !hasStatus(err, 503) || calls.Load() != 1 {
		t.Errorf("update returned %v after %d calls", err, calls.Load())
	}
}

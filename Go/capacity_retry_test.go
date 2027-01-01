package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const capacityMessage = `{"code":"LIMIT_EXCEEDED","message":"busy","trace_id":"trace-42","retryable":true}`

func TestTypedRefusals(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		want   error
	}{
		{400, "{}", ErrBadRequest}, {401, "{}", ErrAuthentication}, {403, "{}", ErrForbidden},
		{404, "<html>missing</html>", ErrNotFound}, {409, "{}", ErrConflict}, {504, "{}", ErrRequestTimeout},
		{503, capacityMessage, ErrServiceUnavailable},
		{429, `{"code":"LIMIT_EXCEEDED","message":"disk quota"}`, ErrRateLimit},
		{429, `{"code":"LIMIT_EXCEEDED","retryable":"true"}`, ErrRateLimit},
		{429, `{"code":"SANDBOX_CAPACITY_EXHAUSTED","retryable":false}`, ErrRateLimit},
		{429, `{"code":"LIMIT_EXCEEDED","message":"All sandbox slots are in use. Try again shortly."}`, ErrCapacity},
		{429, `{"code":"SANDBOX_CAPACITY_EXHAUSTED"}`, ErrCapacity},
		{429, capacityMessage + "broken", ErrRateLimit},
		{429, capacityMessage, ErrCapacity},
	} {
		res := &http.Response{StatusCode: tc.status, Body: io.NopCloser(strings.NewReader(tc.body)), Header: http.Header{}}
		res.Header.Set("Retry-After", time.Now().UTC().Add(time.Minute).Format(http.TimeFormat))
		err := refusal(res)
		var typed *SandboxError
		if !errors.Is(err, tc.want) || !errors.As(err, &typed) || typed.Status != tc.status ||
			typed.Retryable != (tc.want == ErrCapacity) || !typed.HasRetryAfter || typed.RetryAfter < 55*time.Second {
			t.Errorf("wrong refusal for %+v: %+v", tc, typed)
		}
		if tc.status == 429 && !errors.Is(err, ErrRateLimit) {
			t.Fatal("expected rate limit")
		}
	}
}

func TestCapacityRetryStableBody(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		for _, clone := range []bool{false, true} {
			t.Run(fmt.Sprintf("prefix=%s/clone=%v", prefix, clone), func(t *testing.T) {
				requests := make(chan string, 4)
				var attempts atomic.Int32
				path := prefix + "/sandboxes"
				if clone {
					path += "/from-vm"
				}
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != "POST" || r.URL.Path != path || r.Header.Get("Authorization") != "Bearer test" {
						t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
					}
					data, _ := io.ReadAll(r.Body)
					requests <- string(data)
					if attempts.Add(1) == 1 {
						w.Header().Set("Retry-After", "0")
						w.WriteHeader(429)
						fmt.Fprint(w, capacityMessage)
					} else if clone {
						fmt.Fprint(w, `{"id":"vm_x","state":"ready","class":"vm"}`)
					} else {
						fmt.Fprint(w, `{"id":"x","status":"running"}`)
					}
				}))
				defer server.Close()
				c := &Client{URL: server.URL + prefix, Key: "test"}
				var err error
				key := ""
				if prefix != "" {
					if clone {
						key = "C49B59D6-632E-4C63-979C-98793A752D12"
					} else {
						key = strings.Repeat("!~", 256)
					}
				}
				if clone {
					_, err = c.CreateFromVM(t.Context(), "Dev", &CloneOptions{CapacityRetry: time.Second, IdempotencyKey: key})
				} else {
					_, err = c.Create(t.Context(), "alpine", &CreateOptions{CapacityRetry: time.Second, IdempotencyKey: key})
				}
				if err != nil || attempts.Load() != 2 {
					t.Fatal("expected one capacity retry", err)
				}
				body := <-requests
				var fields map[string]any
				if body != <-requests || json.Unmarshal([]byte(body), &fields) != nil || fields["idempotency_key"] == nil || strings.Contains(body, "Retry") {
					t.Error("create retries must preserve payload and key, omitting retry controls")
				}
				got, _ := fields["idempotency_key"].(string)
				if got == "" || key != "" && got != key || clone && !fleetUUID.MatchString(got) {
					t.Error("wrong caller-supplied or generated key")
				}
			})
		}
	}
}

func TestCreateIdempotencyValidation(t *testing.T) {
	const key = "c49b59d6-632e-4c63-979c-98793a752d12"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Key string `json:"idempotency_key"`
		}
		if r.URL.Path != "/v1/sandboxes/from-vm" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Key != key {
			t.Error("only the valid native clone may reach the server", r.URL)
		}
		fmt.Fprint(w, `{"id":"vm_x","state":"ready"}`)
	}))
	defer server.Close()
	c := &Client{URL: server.URL, Key: "test"}
	for _, s := range []string{" ", " bad", "a b", "bad\n", "\x00", "\x7f", "日", strings.Repeat("x", 513)} {
		if _, err := c.Create(t.Context(), "image", &CreateOptions{IdempotencyKey: s}); err == nil || !strings.Contains(err.Error(), "IdempotencyKey") {
			t.Error("invalid image key", err)
		}
	}
	native := &Client{URL: server.URL + "/v1", Key: "test"}
	if _, err := native.Create(t.Context(), "image", &CreateOptions{IdempotencyKey: key}); err == nil || !strings.Contains(err.Error(), "Settings or Fleet") {
		t.Error("expected unsupported native image key", err)
	}
	for _, client := range []*Client{c, native} {
		for _, s := range []string{"abc", strings.ReplaceAll(key, "-", ""), key + " ", "z" + key[1:]} {
			if _, err := client.CreateFromVM(t.Context(), "Dev", &CloneOptions{IdempotencyKey: s}); err == nil || !strings.Contains(err.Error(), "UUID") {
				t.Error("invalid clone key", err)
			}
		}
	}
	if _, err := native.CreateFromVM(t.Context(), "Dev", &CloneOptions{IdempotencyKey: key}); err != nil {
		t.Fatal(err)
	}
}

func TestCapacityRetryBounded(t *testing.T) {
	var total atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		total.Add(1)
		var req struct{ Image string }
		json.NewDecoder(r.Body).Decode(&req)
		w.Header().Set("Retry-After", "3")
		if req.Image == "quota" {
			w.Header().Set("Retry-After", "0")
			w.WriteHeader(429)
			fmt.Fprint(w, `{"code":"LIMIT_EXCEEDED","message":"permanent limit"}`)
			return
		}
		w.WriteHeader(429)
		fmt.Fprint(w, capacityMessage)
	}))
	defer server.Close()
	c := &Client{URL: server.URL, Key: "test"}
	for _, budget := range []time.Duration{0, time.Second} {
		_, err := c.Create(t.Context(), "alpine", &CreateOptions{CapacityRetry: budget})
		var e *SandboxError
		if !errors.Is(err, ErrCapacity) || !errors.As(err, &e) || e.Code != "LIMIT_EXCEEDED" || e.TraceID != "trace-42" ||
			e.RetryAfter != 3*time.Second || e.Message != "busy" {
			t.Fatal(err)
		}
	}
	if _, err := c.Create(t.Context(), "quota", &CreateOptions{CapacityRetry: time.Second}); !errors.Is(err, ErrRateLimit) || errors.Is(err, ErrCapacity) {
		t.Fatal("quota misclassified", err)
	}
	if _, err := c.Create(t.Context(), "alpine", &CreateOptions{CapacityRetry: 10 * time.Second, Timeout: time.Second}); !errors.Is(err, ErrCapacity) {
		t.Fatal("retry exceeds startup timeout", err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	timer := time.AfterFunc(100*time.Millisecond, cancel)
	defer timer.Stop()
	if _, err := c.Create(ctx, "alpine", &CreateOptions{CapacityRetry: 10 * time.Second}); !errors.Is(err, context.Canceled) {
		t.Fatal("not cancelled", err)
	}
	if _, err := c.Create(t.Context(), "alpine", &CreateOptions{CapacityRetry: -1}); err == nil {
		t.Fatal("negative retry window")
	}
	native := &Client{URL: server.URL + "/v1", Key: "test"}
	if _, err := native.CreateFromVM(t.Context(), "Dev", &CloneOptions{CapacityRetry: time.Second}); err == nil {
		t.Fatal("native retry enabled")
	}
	if total.Load() != 5 {
		t.Errorf("got %d POSTs, expected 5", total.Load())
	}
}

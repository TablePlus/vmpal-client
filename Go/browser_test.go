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

const browserBox = "cafef00df00d"
const browserSession = "aaaa1111-bbbb-4ccc-8ddd-eeeeeeeeeeee"

func TestBrowserLinksAndHandoff(t *testing.T) {
	var polls, cancelled atomic.Int32
	var sent atomic.Bool
	const prefix = "/v1/sandbox"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer secret-key" || r.Method != "POST" || r.URL.RawQuery != "" {
			t.Error("wrong request or authorization")
		}
		body, _ := io.ReadAll(r.Body)
		path := strings.TrimPrefix(r.URL.Path, prefix+"/sandboxes/")
		ops := []string{"live:view", "live:control", "live:handoff"}
		switch path {
		case browserBox + "/terminal-token":
			if string(body) != `{"ttl_seconds":600}` {
				t.Error("wrong TTL")
			}
			ops = []string{"terminal:pty"}
		case mcpClone + "/handoff":
			if string(body) != `{"ttl_seconds":90}` {
				t.Error("wrong TTL")
			}
		case mcpClone + "/handoff/" + browserSession + "/status":
			if !sent.Load() {
				t.Error("polled before onLink")
			}
			if polls.Add(1) == 1 {
				io.WriteString(w, `{"state":"controlling"}`)
			} else {
				io.WriteString(w, `{"state":"returned"}`)
			}
			return
		case mcpClone + "/handoff/" + browserSession + "/cancel":
			cancelled.Add(1)
			io.WriteString(w, `{"state":"cancelled"}`)
			return
		default:
			t.Error("unexpected browser route")
			w.WriteHeader(400)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"token_type": "Bearer", "access_token": "vmpal_sb_test-private", "expires_at": time.Now().Add(30 * time.Second), "session_id": browserSession, "operations": ops, "ports": []int{}, "url": "https://untrusted.invalid"})
	}))
	defer srv.Close()
	client := &Client{URL: srv.URL + prefix, Key: "secret-key", keyed: true}
	box := client.sandbox(browserBox, false)
	desktop := client.sandbox(mcpClone, true)
	check := func(link *LiveView, path string) {
		t.Helper()
		if link == nil || link.URL != client.URL+path+"/vmpal_sb_test-private" {
			t.Fatal("invalid browser link")
		}
		data, _ := json.Marshal(link)
		text := fmt.Sprintf("%v %#v %s", link, *link, data)
		if strings.Contains(text, "test-private") || strings.Contains(text, "secret-key") {
			t.Error("credentials exposed")
		}
	}
	link, err := box.WebTerminal(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	check(link, "/terminal#"+browserBox)
	if _, err := desktop.WebTerminal(t.Context(), nil); err == nil {
		t.Fatal("issued Linux terminal on clone")
	}
	if _, err := box.WebTerminal(t.Context(), &WebTerminalOptions{TTL: time.Millisecond}); err == nil {
		t.Fatal("bad TTL")
	}
	opts := &HandoffOptions{Timeout: 90 * time.Second, OnLink: func(link *LiveView) error {
		check(link, "/live#"+mcpClone)
		sent.Store(true)
		return nil
	}}
	if err := desktop.RequestHandoff(t.Context(), opts); err != nil {
		t.Fatal(err)
	}
	if polls.Load() != 2 || cancelled.Load() != 0 {
		t.Fatal("handoff did not wait for return")
	}
	ctx, stop := context.WithCancel(t.Context())
	opts.OnLink = func(*LiveView) error { stop(); return nil }
	if err := desktop.RequestHandoff(ctx, opts); !errors.Is(err, context.Canceled) {
		t.Fatal("cancellation lost")
	}
	failed := errors.New("link delivery failed")
	opts.OnLink = func(*LiveView) error { return failed }
	if err := desktop.RequestHandoff(t.Context(), opts); !errors.Is(err, failed) {
		t.Fatal("callback failure lost")
	}
	if cancelled.Load() != 2 || polls.Load() != 2 {
		t.Fatal("handoff not revoked on interruption")
	}
}

func TestBrowserLinkRejectsUnsafeGrant(t *testing.T) {
	var cleaned atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/"+browserSession+"/cancel") {
			cleaned.Store(true)
			w.WriteHeader(204)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"token_type": "Bearer", "access_token": "vmpal_sb_test-private", "expires_at": time.Now().Add(30 * time.Second), "session_id": browserSession, "operations": []string{"toolbox:exec"}, "ports": []int{}})
	}))
	defer srv.Close()
	c := &Client{URL: srv.URL, Key: "secret-key", keyed: true}
	b := c.sandbox(browserBox, false)
	if _, err := b.WebTerminal(t.Context(), nil); err == nil || strings.Contains(err.Error(), "test-private") {
		t.Error("accepted elevated grant")
	}
	if err := b.RequestHandoff(t.Context(), &HandoffOptions{OnLink: func(*LiveView) error { t.Error("shared elevated grant"); return nil }}); err == nil {
		t.Fatal("accepted wrong grant")
	}
	if !cleaned.Load() {
		t.Fatal("invalid grant left the desktop reserved")
	}
	c.URL = "http://example.invalid"
	if _, err := b.WebTerminal(t.Context(), nil); err == nil || !strings.Contains(err.Error(), "HTTPS") {
		t.Error("accepted HTTP")
	}
}

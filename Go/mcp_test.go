package vmpal

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestMCPEndpoint(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		for _, tt := range []struct {
			opts *MCPEndpointOptions
			body string
		}{
			{nil, `{"ttl_seconds":3600,"operations":["toolbox:exec","toolbox:fs"],"ports":[]}`},
			{&MCPEndpointOptions{TTL: time.Minute, Operations: []string{"toolbox:fs"}}, `{"ttl_seconds":60,"operations":["toolbox:fs"],"ports":[]}`},
		} {
			expires := time.Now().Add(55 * time.Second).UTC().Truncate(time.Second)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer client-secret" || r.Method != "POST" || r.URL.Path != prefix+"/sandboxes/b/access-token" {
					t.Error("wrong client key or token route")
				}
				body, _ := io.ReadAll(r.Body)
				if string(body) != tt.body {
					t.Errorf("wrong token request: %s", body)
				}
				var grant map[string]any
				json.Unmarshal([]byte(tt.body), &grant)
				grant["access_token"], grant["token_type"], grant["expires_at"] = "vmpal_sb_never-log", "Bearer", expires
				grant["url"] = "https://untrusted.invalid"
				json.NewEncoder(w).Encode(grant)
			}))
			t.Cleanup(server.Close)
			c := &Client{URL: server.URL + prefix, Key: "client-secret", keyed: true}
			endpoint, err := c.sandbox("b", false).MCPEndpoint(t.Context(), tt.opts)
			if err != nil {
				t.Fatal(err)
			}
			if endpoint.URL != c.URL+"/toolbox/b/mcp" || endpoint.Headers.Get("Authorization") != "Bearer vmpal_sb_never-log" ||
				!endpoint.ExpiresAt.Equal(expires) || endpoint.RecommendedTimeout != 660*time.Second {
				t.Error("unexpected MCP connection details")
			}
			encoded, err := json.Marshal(endpoint)
			log := fmt.Sprintf("%v %+v %#v %s", endpoint, *endpoint, endpoint, encoded)
			if err != nil || strings.Contains(log, "never-log") || strings.Contains(log, "client-secret") {
				t.Error("credential exposed")
			}
		}
	}
}

func TestMCPEndpointRejectsUnsafeGrants(t *testing.T) {
	for _, bad := range []map[string]any{
		{"ports": nil}, {"ports": []int{80}}, {"operations": []string{"toolbox"}}, {"operations": []string{"toolbox:exec"}},
		{"operations": []string{"toolbox:fs", "toolbox:exec"}}, {"token_type": "Basic"},
		{"access_token": "vmpal_sk_secret"}, {"access_token": "vmpal_sb_secret\r\nOther: bad"},
		{"expires_at": time.Now().Add(-time.Second)}, {"expires_at": time.Now().Add(time.Hour)},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			grant := map[string]any{"access_token": "vmpal_sb_secret", "token_type": "Bearer", "expires_at": time.Now().Add(20 * time.Second),
				"ports": []int{}, "operations": []string{"toolbox:fs"}}
			for name, value := range bad {
				grant[name] = value
			}
			json.NewEncoder(w).Encode(grant)
		}))
		t.Cleanup(server.Close)
		c := &Client{URL: server.URL, Key: "client", keyed: true}
		_, err := c.sandbox("b", false).MCPEndpoint(t.Context(), &MCPEndpointOptions{TTL: time.Minute, Operations: []string{"toolbox:fs"}})
		if err == nil || strings.Contains(err.Error(), "secret") {
			t.Error("accepted unsafe grant or returned credential")
		}
	}
}

func TestMCPEndpointRejectsBadOptionsBeforeIO(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("unexpected request")
	}))
	defer server.Close()
	c := &Client{URL: server.URL, Key: "client", keyed: true}
	for _, opts := range []MCPEndpointOptions{
		{TTL: -time.Second}, {TTL: 1500 * time.Millisecond}, {TTL: time.Hour + time.Second},
		{Operations: []string{}}, {Operations: []string{"toolbox"}}, {Operations: []string{"toolbox:fs", "toolbox:fs"}},
	} {
		if _, err := c.sandbox("b", false).MCPEndpoint(t.Context(), &opts); err == nil {
			t.Error("accepted invalid options")
		}
	}
	for _, box := range []*Sandbox{c.sandbox("vm_b", true), (&Client{}).sandbox("b", false)} {
		if _, err := box.MCPEndpoint(t.Context(), nil); err == nil {
			t.Error("expected a keyed Linux sandbox")
		}
	}
}

const mcpClone = "vm_7cd02f1d-731b-42c1-96aa-f3dd5cfde718"

func TestDesktopMCPAndLiveView(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		expected := []string{
			`{"operations":["desktop:view","desktop:input"],"ttl_seconds":3600}`,
			`{"operations":["desktop:view"],"ttl_seconds":60}`,
			`{"operations":["live:view"],"ttl_seconds":600}`,
			`{"operations":["live:view","live:control"],"ttl_seconds":90}`,
		}
		expiry := time.Now().Add(30 * time.Second).UTC().Truncate(time.Second)
		index := 0
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			base := prefix + "/sandboxes/" + mcpClone
			if r.Header.Get("Authorization") != "Bearer client-secret" || r.Method != "POST" || r.URL.RawQuery != "" {
				t.Error("unexpected request")
			}
			defer func() { index++ }()
			if index == len(expected) && r.URL.Path == base+"/signing-key/rotate" {
				w.WriteHeader(204)
				return
			}
			b, _ := io.ReadAll(r.Body)
			if index >= len(expected) || r.URL.Path != base+"/desktop-token" || string(b) != expected[index] {
				t.Error("unexpected credential endpoint or payload")
				http.Error(w, "bad request", 400)
				return
			}
			var grant map[string]any
			json.Unmarshal(b, &grant)
			grant["access_token"], grant["token_type"], grant["ports"], grant["expires_at"] = "vmpal_sb_never-log", "Bearer", []int{}, expiry
			grant["url"] = "https://untrusted.invalid"
			json.NewEncoder(w).Encode(grant)
		}))
		t.Cleanup(server.Close)
		c := &Client{URL: server.URL + prefix, Key: "client-secret", keyed: true}
		s := c.sandbox(mcpClone, true)
		for _, opts := range []*MCPEndpointOptions{nil, {TTL: time.Minute, Operations: []string{"desktop:view"}}} {
			ep, err := s.MCPEndpoint(t.Context(), opts)
			if err != nil || ep.URL != c.URL+"/toolbox/"+mcpClone+"/mcp" || ep.Headers.Get("Authorization") != "Bearer vmpal_sb_never-log" || !ep.ExpiresAt.Equal(expiry) {
				t.Fatalf("invalid desktop MCP endpoint: %v", err)
			}
		}
		for _, opts := range []*LiveViewOptions{nil, {TTL: 90 * time.Second, Control: true}} {
			link, err := s.LiveView(t.Context(), opts)
			if err != nil || link.URL != c.URL+"/live#"+mcpClone+"/vmpal_sb_never-log" || !link.ExpiresAt.Equal(expiry) {
				t.Fatalf("invalid Live View link: %v", err)
			}
			data, err := json.Marshal(link)
			log := fmt.Sprintf("%v %+v %#v %s", link, *link, link, data)
			if err != nil || strings.Contains(log, "never-log") || strings.Contains(log, "client-secret") {
				t.Error("credential exposed")
			}
		}
		if err := s.RotateSigningKey(t.Context()); err != nil {
			t.Fatal(err)
		}
	}
}

func TestDesktopMCPAndLiveViewPermissions(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// The server must never silently upgrade observation to control.
		json.NewEncoder(w).Encode(map[string]any{"access_token": "vmpal_sb_never-log", "token_type": "Bearer",
			"operations": []string{"live:view", "live:control"}, "ports": []int{}, "expires_at": time.Now().Add(30 * time.Second)})
	}))
	c := &Client{URL: server.URL, Key: "client-secret", keyed: true}
	s := c.sandbox(mcpClone, true)
	if _, err := s.LiveView(t.Context(), nil); err == nil || strings.Contains(err.Error(), "never-log") {
		t.Error("accepted elevated grant")
	}
	if _, err := s.MCPEndpoint(t.Context(), nil); err == nil {
		t.Error("accepted a Live View grant for MCP")
	}
	server.Close()

	reject := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Error("unexpected request") }))
	defer reject.Close()
	c.URL = reject.URL
	for _, ops := range [][]string{{"desktop:input"}, {"live:view"}, {"toolbox:exec"}, {"desktop:view", "desktop:view"}, {}} {
		if _, err := s.MCPEndpoint(t.Context(), &MCPEndpointOptions{Operations: ops}); err == nil {
			t.Error("bad desktop permissions")
		}
	}
	for _, ttl := range []time.Duration{-time.Second, time.Second + 1, time.Hour + time.Second} {
		if _, err := s.LiveView(t.Context(), &LiveViewOptions{TTL: ttl}); err == nil {
			t.Error("bad Live View TTL")
		}
	}
	if _, err := s.CreateAccessToken(t.Context(), nil); err == nil {
		t.Error("unexpected Linux token")
	}
	for _, bad := range []*Sandbox{c.sandbox("b", false), (&Client{}).sandbox(mcpClone, true), c.sandbox("vm_bad", true)} {
		if _, err := bad.LiveView(t.Context(), nil); err == nil {
			t.Error("unexpected Live View target")
		}
	}
	c.URL = "http://example.invalid"
	if _, err := s.LiveView(t.Context(), nil); err == nil || !strings.Contains(err.Error(), "HTTPS") {
		t.Error("unsafe HTTP URL")
	}
}

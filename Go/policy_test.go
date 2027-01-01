package vmpal

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

const networkReply = `{"desired":{"block_all":true,"allow_domains":["api.example.com"]},"applied":{"block_all":true},"desired_revision":3,"applied_revision":3,"status":"applied"}`
const bindingsReply = `{"bindings":[{"name":"TOKEN","env":"TOKEN"}],"secrets":["TOKEN"],"desired_revision":1,"applied_revision":1,"status":"applied"}`

func TestPolicyAndSandboxTokens(t *testing.T) {
	ctx := t.Context()
	for _, prefix := range []string{"", "/v1/sandbox"} {
		var stale atomic.Int32
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !strings.HasPrefix(r.URL.Path, prefix+"/") || r.Header.Get("Authorization") != "Bearer scoped" {
				t.Error("changed endpoint or key")
			}
			body, _ := io.ReadAll(r.Body)
			tag := r.Header.Get("If-Match")
			switch r.Method + " " + strings.TrimPrefix(r.URL.Path, prefix) {
			case "GET /api-keys/current":
				fmt.Fprint(w, `{"id":"local","key_prefix":"start","key_suffix":"end","api_key":"never-log"}`)
			case "GET /sandboxes/b":
				fmt.Fprint(w, `{"id":"b","status":"running"}`)
			case "POST /sandboxes/b/access-token":
				if string(body) != `{"ttl_seconds":600,"operations":[],"ports":[]}` {
					t.Errorf("changed token scope %s", body)
				}
				fmt.Fprint(w, `{"access_token":"never-log","token_type":"Bearer","operations":[],"ports":[]}`)
			case "POST /sandboxes/b/signing-key/rotate":
				w.WriteHeader(204)
			case "GET /sandboxes/b/network-policy":
				w.Header().Set("ETag", `"network-3"`)
				fmt.Fprint(w, networkReply)
			case "PUT /sandboxes/b/network-policy":
				if tag == `"network-2"` {
					stale.Add(1)
					w.WriteHeader(412)
					fmt.Fprint(w, `{"message":"never-log"}`)
					return
				}
				if tag != `"network-3"` || string(body) != `{"block_all":true,"allow_domains":[]}` && string(body) != "null" {
					t.Errorf("tag %q body %q", tag, body)
				}
				w.Header().Set("ETag", `"network-4"`)
				fmt.Fprint(w, networkReply)
			case "GET /sandboxes/b/secrets":
				w.Header().Set("ETag", `"secrets-1"`)
				fmt.Fprint(w, bindingsReply)
			case "PUT /sandboxes/b/secrets":
				if tag != `"secrets-1"` || string(body) != `{"secrets":[]}` && string(body) != `{"secrets":[{"name":"TOKEN","env":"ALT"}]}` {
					t.Errorf("tag %q body %q", tag, body)
				}
				w.Header().Set("ETag", `"secrets-2"`)
				fmt.Fprint(w, bindingsReply)
			default:
				t.Errorf("unexpected %s", r.URL)
				w.WriteHeader(400)
			}
		}))
		t.Cleanup(server.Close)
		c := &Client{URL: server.URL + prefix, Key: "scoped"}
		info, err := c.CurrentAPIKey(ctx)
		if err != nil || info.KeyPrefix != "start" || strings.Contains(fmt.Sprint(info), "never-log") {
			t.Fatal("key metadata", err)
		}
		b, err := c.Connect(ctx, "b")
		if err != nil {
			t.Fatal(err)
		}
		c.Key = "different"
		token, err := b.CreateAccessToken(ctx, &AccessTokenOptions{TTLSeconds: 600, Operations: []string{}, Ports: []int{}})
		if err != nil || token.AccessToken != "never-log" || token.TokenType != "Bearer" {
			t.Fatal("token", err)
		}
		encoded, _ := json.Marshal(token)
		if strings.Contains(fmt.Sprintf("%s %+v %#v", encoded, token, token), "never-log") {
			t.Fatal("credential in representation")
		}
		if err := b.RotateSigningKey(ctx); err != nil {
			t.Fatal(err)
		}
		state, err := b.GetNetworkPolicy(ctx)
		if err != nil || state.ETag != `"network-3"` || !state.Desired.BlockAll {
			t.Fatal("policy", err)
		}
		opts := &RevisionOptions{IfMatch: state.ETag}
		updated, err := b.UpdateNetworkPolicy(ctx, NetworkPolicy{BlockAll: true, AllowDomains: []string{}}, opts)
		if err != nil || updated.ETag != `"network-4"` {
			t.Fatal("update", err)
		}
		if _, err = b.ResetNetworkPolicy(ctx, opts); err != nil {
			t.Fatal(err)
		}
		_, err = b.ResetNetworkPolicy(ctx, &RevisionOptions{IfMatch: `"network-2"`})
		var failure *SandboxError
		if !errors.As(err, &failure) || failure.Status != 412 || strings.Contains(err.Error(), "never-log") || stale.Load() != 1 {
			t.Fatal("stale revision")
		}
		refs, err := b.GetSecrets(ctx)
		if err != nil || refs.Bindings[0].Name != "TOKEN" {
			t.Fatal("bindings", err)
		}
		opts.IfMatch = refs.ETag
		if _, err = b.ReplaceSecrets(ctx, []string{}, opts); err != nil {
			t.Fatal(err)
		}
		if _, err = b.ReplaceSecretBindings(ctx, []SecretBinding{{Name: "TOKEN", Env: "ALT"}}, opts); err != nil {
			t.Fatal(err)
		}
		if _, err = b.ReplaceSecrets(ctx, nil, opts); err == nil {
			t.Fatal("implicit detach")
		}
		if _, err = b.ResetNetworkPolicy(ctx, &RevisionOptions{IfMatch: "*"}); err == nil {
			t.Fatal("wildcard accepted")
		}
		if _, err = b.CreateAccessToken(ctx, &AccessTokenOptions{Ports: []int{0}}); err == nil {
			t.Fatal("invalid port")
		}
	}
}

func TestLocalProjectSecretScope(t *testing.T) {
	ctx := t.Context()
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer local" {
			t.Error("wrong client")
		}
		switch r.Method + " " + r.URL.RequestURI() {
		case "GET /secrets":
			fmt.Fprint(w, `{"secrets":[{"name":"A"}],"next_cursor":"A"}`)
		case "GET /secrets?cursor=A":
			fmt.Fprint(w, `{"secrets":[{"name":"B"}]}`)
		case "GET /secrets/A":
			fmt.Fprint(w, `{"name":"A","value":"never-log"}`)
		case "PUT /secrets/A":
			var body struct {
				Value   string
				Domains []string `json:"allowed_domains"`
			}
			if json.NewDecoder(r.Body).Decode(&body) != nil || body.Value != "never-log" || len(body.Domains) != 1 {
				t.Error("bad payload")
			}
			fmt.Fprint(w, `{"name":"A","value":"never-log"}`)
		case "DELETE /secrets/A":
			w.WriteHeader(204)
		case "PUT /secrets/B":
			w.Header().Set("Location", "/another")
			w.WriteHeader(307)
			fmt.Fprint(w, `{"message":"never-log"}`)
		default:
			t.Error("unexpected endpoint")
			w.WriteHeader(400)
		}
	}))
	defer server.Close()
	c := &Client{URL: server.URL, Key: "local"}
	opts := &ProjectSecretOptions{AllowedDomains: []string{"api.example.com"}}
	meta, err := c.SetProjectSecret(ctx, "A", "never-log", opts)
	if err != nil || meta.Name != "A" || strings.Contains(fmt.Sprint(meta), "never-log") {
		t.Fatal("set", err)
	}
	if meta, err = c.GetProjectSecret(ctx, "A"); err != nil || meta.Name != "A" {
		t.Fatal(err)
	}
	names, err := c.ListProjectSecrets(ctx)
	if err != nil || len(names) != 2 || names[1].Name != "B" {
		t.Fatal("pagination", err)
	}
	if err = c.DeleteProjectSecret(ctx, "A"); err != nil {
		t.Fatal(err)
	}
	if _, err = c.SetProjectSecret(ctx, "B", "never-log", opts); err == nil || strings.Contains(err.Error(), "never-log") {
		t.Fatal("redirect")
	}
	for _, url := range []string{server.URL + "/v1/sandbox", server.URL + "/v1", "https://fleet.invalid"} {
		client := &Client{URL: url, Key: "local"}
		if _, err = client.SetProjectSecret(ctx, "A", "never-log", opts); err == nil {
			t.Fatal("remote write accepted")
		}
	}
	if _, err = c.GetProjectSecret(ctx, "../A"); err == nil || calls.Load() != 6 {
		t.Fatal("request escaped scope")
	}
}

func TestPolicyRejectsMissingOrAmbiguousETag(t *testing.T) {
	for _, tags := range [][]string{nil, {`"network-1"`, `"network-2"`}} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			for _, tag := range tags {
				w.Header().Add("ETag", tag)
			}
			fmt.Fprint(w, networkReply)
		}))
		t.Cleanup(server.Close)
		client := &Client{URL: server.URL, Key: "local", keyed: true}
		if _, err := client.sandbox("b", false).GetNetworkPolicy(t.Context()); err == nil {
			t.Fatal("accepted ambiguous ETag")
		}
	}
}

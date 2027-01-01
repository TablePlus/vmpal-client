package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestSandboxLifecycle(t *testing.T) {
	connected, released := make(chan struct{}), make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test" {
			t.Error("missing credentials")
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /v1/sandboxes":
			var req struct {
				Network, Image string
				Hold           bool
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Hold || req.Network != "off" || req.Image != "alpine" {
				t.Errorf("creation: %+v, %v", req, err)
			}
			fmt.Fprint(w, `{"id":"box","state":"creating"}`)
		case "GET /v1/sandboxes/box/hold":
			fmt.Fprintln(w)
			w.(http.Flusher).Flush()
			close(connected)
			<-r.Context().Done()
			close(released)
		case "GET /v1/sandboxes/box":
			fmt.Fprint(w, `{"id":"box","state":"ready","commands":[{"jobId":"id","state":"running"}]}`)
		case "DELETE /v1/sandboxes/box":
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Errorf("unexpected %s %s", r.Method, r.URL)
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer srv.Close()
	c := Client{URL: srv.URL + "/v1", Key: "test"}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	box, err := c.Create(ctx, "alpine", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer box.release()
	select {
	case <-connected:
	case <-ctx.Done():
		t.Fatal("no hold")
	}
	info, err := box.Info(ctx)
	if err != nil || info.State != "ready" || len(info.Commands) != 1 || info.Commands[0].JobID != "id" {
		t.Fatalf("info: %+v, %v", info, err)
	}
	if err = box.Delete(ctx); err != nil {
		t.Fatal(err)
	}
	select {
	case <-released:
	case <-ctx.Done():
		t.Fatal("hold still open")
	}
}

func TestKeepAndReconnect(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /v1/sandboxes":
			var opts struct {
				Hold bool
				Name string
			}
			if err := json.NewDecoder(r.Body).Decode(&opts); err != nil || opts.Hold || opts.Name != "build" {
				t.Errorf("options: %+v", opts)
			}
		case "GET /v1/sandboxes/build":
		case "DELETE /v1/sandboxes/42":
			w.WriteHeader(http.StatusGone)
			return
		default:
			t.Errorf("unexpected %v", r.URL)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		fmt.Fprint(w, `{"id":"42","state":"ready"}`)
	}))
	defer server.Close()
	c := Client{URL: server.URL + "/v1", Key: "test"}
	held, err := c.Create(t.Context(), "alpine", &CreateOptions{Name: "build", Keep: true})
	if err != nil || held.release != nil {
		t.Fatalf("Keep: %v", err)
	}
	found, err := c.Connect(t.Context(), "build")
	if err != nil || found.ID != held.ID {
		t.Fatalf("Connect: %v", err)
	}
	if err = found.Delete(t.Context()); err != nil {
		t.Fatal(err)
	}
}

func TestRefuseRedirectAndAmbiguousCreate(t *testing.T) {
	var creates atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "GET /v1/sandboxes":
			http.Redirect(w, r, "/other", http.StatusTemporaryRedirect)
		case "POST /v1/sandboxes":
			creates.Add(1)
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			conn.Close()
		default:
			t.Error("followed redirect")
		}
	}))
	defer srv.Close()
	client := Client{URL: srv.URL + "/v1", Key: "test"}
	var response *SandboxError
	if _, err := client.List(t.Context()); !errors.As(err, &response) || response.Status != 307 {
		t.Fatalf("redirect: %v", err)
	}
	if _, err := client.Create(t.Context(), "alpine", nil); err == nil || creates.Load() != 1 {
		t.Fatalf("unexpected create result: %v (%d attempts)", err, creates.Load())
	}
}

func TestCloneExplicitClient(t *testing.T) {
	// Explicit client settings win over the environment and do not need a socket.
	t.Setenv("VMPAL_V1_API_URL", "invalid")
	t.Setenv("VMPAL_API_KEY", "")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer explicit" {
			t.Error("missing explicit credentials")
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /v1/sandbox/sandboxes/from-vm":
			var body map[string]string
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body) != 2 || body["vm"] != "Dev Mac" || body["idempotency_key"] == "" {
				t.Errorf("unexpected clone body: %v (%v)", body, err)
			}
			fmt.Fprint(w, `{"id":"clone","state":"ready"}`)
		case "DELETE /v1/sandbox/sandboxes/clone":
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Errorf("unexpected %s %s", r.Method, r.URL)
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer srv.Close()
	client := Client{URL: srv.URL + "/v1/sandbox/", Key: "explicit"}
	clone, err := client.CreateFromVM(t.Context(), "Dev Mac", nil)
	if err != nil {
		t.Fatal(err)
	}
	if clone.ID != "clone" || clone.release != nil {
		t.Fatal("clone should not open a hold")
	}
	if err = clone.Delete(t.Context()); err != nil {
		t.Fatal(err)
	}
}

func TestListClientImagesAndClones(t *testing.T) {
	t.Setenv("VMPAL_SANDBOX_URL", "")
	t.Setenv("VMPAL_SANDBOX_KEY", "")
	t.Setenv("VMPAL_SANDBOX_SOCKET", "/not-a-real-socket")
	t.Setenv("VMPAL_API_KEY", "key")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer key" || r.URL.Path != "/v1/sandbox/sandboxes" {
			t.Errorf("unexpected request: %s", r.URL.Path)
			http.Error(w, "unexpected request", 400)
			return
		}
		switch r.URL.Query().Get("cursor") {
		case "":
			fmt.Fprint(w, `{"sandboxes":[{"class":"linux","id":"img","name":"Linux builder","status":"running","image":{"name":"alpine"}}],"next_cursor":"next"}`)
		case "next":
			fmt.Fprint(w, `{"sandboxes":[{"class":"vm","id":"vm_123","image":"Dev Mac","state":"ready"}],"next_cursor":null}`)
		default:
			t.Errorf("unexpected query: %s", r.URL.RawQuery)
			http.Error(w, "bad cursor", 400)
		}
	}))
	defer srv.Close()
	t.Setenv("VMPAL_V1_API_URL", srv.URL+"/v1/sandbox")
	var client Client
	all, err := client.List(t.Context())
	if err != nil || len(all) != 2 || all[0].Image != "alpine" || all[0].State != "ready" || all[1].ID != "vm_123" || all[1].Image != "Dev Mac" {
		t.Fatalf("unexpected list: %+v (%v)", all, err)
	}
	box, err := client.Connect(t.Context(), "Linux builder")
	if err != nil || box.ID != "img" || box.toolbox != "/toolbox/img" {
		t.Fatalf("image by name: %+v, %v", box, err)
	}
	if _, err := client.Connect(t.Context(), "Other VM"); !hasStatus(err, 404) {
		t.Fatalf("expected a client key lookup without local discovery: %v", err)
	}
}

func TestClientEnvironmentSelection(t *testing.T) {
	for _, name := range []string{"VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"} {
		t.Setenv(name, "")
	}
	socket := filepath.Join(t.TempDir(), "docker.sock")
	t.Setenv("VMPAL_SANDBOX_SOCKET", socket)
	t.Setenv("DAYTONA_V2_API_URL", "https://unrelated.invalid")
	t.Setenv("DAYTONA_API_KEY", "unrelated")
	var c Client
	local, err := c.configured()
	if err != nil || local.Socket != socket || local.keyed {
		t.Fatal("unrelated environment replaced discovery", err)
	}
	for _, old := range [][2]string{{"https://old.invalid", ""}, {"", "obsolete"}, {"https://old.invalid", "obsolete"}} {
		t.Setenv("VMPAL_SANDBOX_URL", old[0])
		t.Setenv("VMPAL_SANDBOX_KEY", old[1])
		if _, err := c.configured(); err == nil || !strings.Contains(err.Error(), "VMPAL_V1_API_URL") ||
			!strings.Contains(err.Error(), "VMPAL_API_KEY") || !strings.Contains(err.Error(), "VMPAL_SANDBOX_SOCKET") ||
			strings.Contains(err.Error(), "obsolete") {
			t.Fatalf("expected a migration hint without credentials, got %v", err)
		}
	}
	t.Setenv("VMPAL_V1_API_URL", "https://modern.invalid/v1/")
	if _, err := c.configured(); err == nil {
		t.Fatal("paired a modern URL with an obsolete key")
	}
	t.Setenv("VMPAL_API_KEY", "modern")
	client, err := c.configured()
	if err != nil || !client.keyed || client.Key != "modern" || client.URL != "https://modern.invalid/v1" {
		t.Fatal("modern credentials should win", err)
	}
	pinned, err := client.configured()
	if err != nil || !pinned.keyed || pinned.URL != client.URL || pinned.Key != client.Key {
		t.Fatal("resolved client changed API or credentials", err)
	}
}

func TestHandleKeepsDiscoverySocket(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("native discovery uses a Unix-domain socket")
	}
	for _, name := range []string{"VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"} {
		t.Setenv(name, "")
	}
	var original atomic.Int32
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch auth := r.Header.Get("Authorization"); auth {
		case "Bearer old", "Bearer refreshed":
			if r.URL.Path != "/v1/sandboxes/local" {
				t.Error(r.URL)
			}
			if auth == "Bearer old" && original.Load() > 0 {
				w.WriteHeader(401)
				return
			}
			original.Add(1)
			fmt.Fprint(w, `{"id":"local","state":"ready"}`)
		case "Bearer second":
			if r.URL.Path != "/v1/sandboxes" {
				t.Error(r.URL)
			}
			fmt.Fprint(w, `[]`)
		case "Bearer fleet":
			if r.URL.Path != "/v1/sandbox/sandboxes/remote" {
				t.Error(r.URL)
			}
			fmt.Fprint(w, `{"id":"remote","status":"running"}`)
		default:
			t.Error("unexpected credential")
			w.WriteHeader(401)
		}
	}))
	defer api.Close()
	// Keep the paths below Darwin's Unix socket length limit.
	dir, err := os.MkdirTemp("", "vp-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	listen := func(name string) string {
		path := filepath.Join(dir, name)
		listener, err := net.Listen("unix", path)
		if err != nil {
			t.Fatal(err)
		}
		server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			key := name
			if key == "old" && original.Load() > 0 {
				key = "refreshed"
			}
			fmt.Fprintf(w, `{"api":1,"url":"%s/v1","key":%q}`, api.URL, key)
		})}
		t.Cleanup(func() { server.Close() })
		go server.Serve(listener)
		return path
	}
	var c Client
	t.Setenv("VMPAL_SANDBOX_SOCKET", listen("old"))
	local, err := c.Connect(t.Context(), "local")
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("VMPAL_SANDBOX_SOCKET", listen("second"))
	if _, err = c.List(t.Context()); err != nil {
		t.Fatal(err)
	}
	t.Setenv("VMPAL_V1_API_URL", api.URL+"/v1/sandbox")
	t.Setenv("VMPAL_API_KEY", "fleet")
	remote, err := c.Connect(t.Context(), "remote")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := local.Info(t.Context()); err != nil || original.Load() != 2 {
		t.Fatalf("local refresh switched hosts: %v", err)
	}
	t.Setenv("VMPAL_V1_API_URL", "")
	t.Setenv("VMPAL_API_KEY", "")
	if _, err := remote.Info(t.Context()); err != nil {
		t.Fatal(err)
	}
	if _, err := c.List(t.Context()); err != nil {
		t.Fatal(err)
	}
}

package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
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
		case "POST /sandboxes":
			var opts struct {
				Hold bool
				Name string
			}
			if err := json.NewDecoder(r.Body).Decode(&opts); err != nil || opts.Hold || opts.Name != "build" {
				t.Errorf("options: %+v", opts)
			}
		case "GET /sandboxes/build":
		case "DELETE /sandboxes/42":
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
	c := Client{URL: server.URL, Key: "test"}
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
		case "GET /sandboxes":
			http.Redirect(w, r, "/other", http.StatusTemporaryRedirect)
		case "POST /sandboxes":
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
	client := Client{URL: srv.URL, Key: "test"}
	var response *SandboxError
	if _, err := client.List(t.Context()); !errors.As(err, &response) || response.Status != 307 {
		t.Fatalf("redirect: %v", err)
	}
	if _, err := client.Create(t.Context(), "alpine", nil); err == nil || creates.Load() != 1 {
		t.Fatalf("unexpected create result: %v (%d attempts)", err, creates.Load())
	}
}

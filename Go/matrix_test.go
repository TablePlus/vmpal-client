package vmpal

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestMatrixTargets(t *testing.T) {
	var started, deleted atomic.Int32
	both := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/v1/sandbox/sandboxes/from-vm":
			var req struct{ VM, Computer string }
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Error(err)
			}
			if req.VM == "mac" && req.Computer != "Build Mac" {
				t.Error("lost computer selector")
			}
			if started.Add(1) == 2 {
				close(both)
			}
			select {
			case <-both:
			case <-time.After(3 * time.Second):
				t.Error("jobs did not run concurrently")
			}
			fmt.Fprintf(w, `{"id":"vm_%s","state":"ready","class":"vm"}`, req.VM)
		case strings.HasSuffix(r.URL.Path, "/exec"):
			var req struct{ Command []string }
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Error(err)
			}
			if len(req.Command) > 0 && req.Command[0] == "cmd.exe" {
				fmt.Fprint(w, `{"jobId":"job","state":"failed","exitCode":7}`)
			} else {
				fmt.Fprint(w, `{"jobId":"job","state":"succeeded","exitCode":0}`)
			}
		case r.Method == "DELETE":
			deleted.Add(1)
			fmt.Fprint(w, "{}")
		default:
			t.Error("bad path", r.URL.Path)
			http.Error(w, "bad", 400)
		}
	}))
	defer srv.Close()
	c := Client{URL: srv.URL + "/v1/sandbox", Key: "test"}
	cmd := []string{"uname"}
	if _, err := c.RunMatrix(t.Context(), cmd, []MatrixTarget{{Name: "a", VM: "mac"}, {Name: "a", Image: "alpine"}}, nil); err == nil || started.Load() != 0 {
		t.Fatal("duplicate target")
	}
	out, err := c.RunMatrix(t.Context(), cmd, []MatrixTarget{{Name: "macOS", VM: "mac", Computer: "Build Mac"}, {Name: "Windows", VM: "win", Command: []string{"cmd.exe", "/c", "exit 7"}}}, nil)
	if err != nil || len(out) != 2 || !out[0].OK() || out[1].OK() || out[1].Result == nil || *out[1].Result.ExitCode != 7 || deleted.Load() != 2 {
		t.Fatalf("matrix: %+v, %v", out, err)
	}
}

func TestFleetBuildOptIn(t *testing.T) {
	const id = "vmpal-image-12345678-1234-1234-1234-123456789abc"
	var requests atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		body, _ := io.ReadAll(r.Body)
		if r.URL.Path != "/v1/sandbox/images/build" || r.URL.Query().Get("name") != "ci" || r.Header.Get("Content-Type") != "application/x-tar" || !bytes.Contains(body, []byte("marker")) {
			t.Error("bad build request")
		}
		fmt.Fprintf(w, `{"id":"%s","status":"ready","logs":"COPY"}`, id)
	}))
	defer srv.Close()
	c := Client{URL: srv.URL + "/v1/sandbox", Key: "test"}
	const file = "FROM alpine\nCOPY marker /marker"
	for _, o := range []*BuildOptions{nil, {FleetName: "ci", Network: "internet"}} {
		if _, err := c.BuildImage(t.Context(), file, o); err == nil || requests.Load() != 0 {
			t.Fatal("unexpected upload")
		}
	}
	result, err := c.BuildImage(t.Context(), file, &BuildOptions{FleetName: "ci", Files: map[string][]byte{"marker": []byte("contents")}})
	if err != nil || result.ImageID != id || len(c.ListBuilds(id)) != 1 {
		t.Fatal(result, err)
	}
}

package vmpal

import (
	"archive/tar"
	"bytes"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func fileBox(t *testing.T, handler http.HandlerFunc) *Sandbox {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	return &Sandbox{ID: "box", client: &Client{URL: server.URL + "/v1", Key: "local"}}
}

func TestBinaryFile(t *testing.T) {
	const name = "a ?/+日本.bin"
	want := []byte{0xff, 0, 1}
	box := fileBox(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/sandboxes/box/file" || r.URL.Query().Get("path") != name {
			t.Errorf("unexpected file path %s", r.URL)
		}
		switch r.Method {
		case "GET":
			w.Write(want)
		case "PUT":
			b, err := io.ReadAll(r.Body)
			if err != nil || !bytes.Equal(b, want) {
				t.Errorf("written %x, %v", b, err)
			}
		default:
			t.Error(r.Method)
		}
	})
	if err := box.WriteFile(t.Context(), name, want); err != nil {
		t.Fatal(err)
	}
	got, err := box.ReadFile(t.Context(), name)
	if err != nil || !bytes.Equal(got, want) {
		t.Fatalf("read %x, %v", got, err)
	}
}

func TestUploadDestinations(t *testing.T) {
	source := t.TempDir()
	item := filepath.Join(source, "app")
	if err := os.WriteFile(item, []byte("data"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ source, destination, folder, name string }{
		{source, "", "/workspace", "app"},
		{item, "", "/workspace", "app"},
		{item, "/workspace", "/workspace", "app"},
		{item, "bin/run", "/workspace/bin", "run"},
		{item, "/opt/tools/", "/opt/tools", "app"},
		{item, "/opt/program", "/opt", "program"},
	} {
		box := fileBox(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "PUT" || r.URL.Path != "/v1/sandboxes/box/archive" || r.URL.Query().Get("path") != tc.folder {
				t.Errorf("unexpected upload %s %s", r.Method, r.URL)
			}
			stream := tar.NewReader(r.Body)
			h, err := stream.Next()
			if err != nil || h.Name != tc.name {
				t.Errorf("unexpected entry %v, %v", h, err)
				return
			}
			if b, err := io.ReadAll(stream); err != nil || string(b) != "data" {
				t.Errorf("unexpected file content %q, %v", b, err)
			}
			if _, err := stream.Next(); err != io.EOF {
				t.Errorf("unexpected end %v", err)
			}
		})
		if err := box.Upload(t.Context(), tc.source, tc.destination); err != nil {
			t.Fatal(err)
		}
	}
}

func TestDownloadMerge(t *testing.T) {
	tree := sampleArchive(t, tar.Header{Name: "root/a", Mode: 0600}, tar.Header{Name: "root/sub/b", Mode: 0600})
	extra := sampleArchive(t, tar.Header{Name: "one"}, tar.Header{Name: "two"})
	box := fileBox(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/v1/sandboxes/box/archive" {
			t.Errorf("unexpected download %s %s", r.Method, r.URL)
		}
		switch r.URL.Query().Get("path") {
		case "cut":
			w.Header().Set("Content-Length", fmt.Sprint(len(tree)+1))
		case "extra":
			w.Write(extra)
			return
		case "missing":
			w.WriteHeader(404)
			io.WriteString(w, `{"message":"Not found."}`)
			return
		}
		w.Write(tree)
	})
	dir := t.TempDir()
	target := filepath.Join(dir, "target")
	if err := os.MkdirAll(filepath.Join(target, "sub"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"a", "sub/keep"} {
		if err := os.WriteFile(filepath.Join(target, name), []byte("old"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, src := range []string{"cut", "extra", "missing"} {
		err := box.Download(t.Context(), src, target)
		var refusal *SandboxError
		if err == nil || (src == "cut" && !strings.Contains(err.Error(), "dropped")) ||
			(src == "missing" && (!errors.As(err, &refusal) || refusal.Status != 404)) {
			t.Fatalf("%s returned %v", src, err)
		}
	}
	if got, err := os.ReadFile(filepath.Join(target, "a")); err != nil || string(got) != "old" {
		t.Fatalf("failed download changed target: %q %v", got, err)
	}
	if err := box.Download(t.Context(), "root", target); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{"a": "data", "sub/b": "data", "sub/keep": "old"} {
		if got, err := os.ReadFile(filepath.Join(target, name)); err != nil || string(got) != want {
			t.Fatalf("%s after merge: %q %v", name, got, err)
		}
	}
	if files, err := os.ReadDir(dir); err != nil || len(files) != 1 {
		t.Fatalf("staging not cleaned up: %v %v", files, err)
	}
}

func TestDownloadChecksLocalLinksBeforeMoving(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("creating a symlink can require elevated privileges")
	}
	archive := sampleArchive(t, tar.Header{Name: "root/a", Mode: 0600}, tar.Header{Name: "root/z/unsafe", Mode: 0600})
	box := fileBox(t, func(w http.ResponseWriter, r *http.Request) { w.Write(archive) })
	target, outside := t.TempDir(), t.TempDir()
	if err := os.Symlink(outside, filepath.Join(target, "z")); err != nil {
		t.Fatal(err)
	}
	if err := box.Download(t.Context(), "root", target); err == nil || !strings.Contains(err.Error(), "nothing was copied") {
		t.Fatalf("expected conflict, got %v", err)
	}
	for _, p := range []string{filepath.Join(target, "a"), filepath.Join(outside, "unsafe")} {
		if _, err := os.Lstat(p); !os.IsNotExist(err) {
			t.Fatalf("download touched %q: %v", p, err)
		}
	}
}

func TestKeyedSingleFileDefaultUpload(t *testing.T) {
	item := filepath.Join(t.TempDir(), "app + build")
	if err := os.WriteFile(item, []byte("data"), 0600); err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Query().Get("path") != "/workspace/app + build" {
			t.Errorf("unexpected upload: %s %s", r.Method, r.URL)
		}
		switch r.URL.Path {
		case "/toolbox/box/files/upload":
			stream, _, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer stream.Close()
			if data, err := io.ReadAll(stream); err != nil || string(data) != "data" {
				t.Errorf("upload: %q, %v", data, err)
			}
		case "/toolbox/box/files/permissions":
		default:
			t.Errorf("unexpected upload operation: %s", r.URL)
		}
		w.WriteHeader(204)
	}))
	defer srv.Close()
	box := (&Client{URL: srv.URL, Key: "local", keyed: true}).sandbox("box", false)
	for _, dest := range []string{"", "/workspace", "/workspace/"} {
		if err := box.Upload(t.Context(), item, dest); err != nil {
			t.Fatal(err)
		}
	}
}

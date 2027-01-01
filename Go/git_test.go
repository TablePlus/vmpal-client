package vmpal

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestGitOperations(t *testing.T) {
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "GET" && r.URL.Path == "/git/status" {
			if r.URL.Query().Get("path") != "/workspace/copy" {
				t.Error(r.URL)
			}
			fmt.Fprint(w, `{"currentBranch":"main","branchPublished":true,"ahead":2,"behind":0,"fileStatus":[{"name":"new","staging":"?","worktree":"?","extra":""}]}`)
			return
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /git/init":
			if body["path"] != "/workspace/source" {
				t.Error(body)
			}
			w.WriteHeader(201)
		case "POST /git/clone":
			if body["path"] != "/workspace/copy" || body["url"] != "/workspace/source" || body["depth"] != float64(1) || body["branch"] != "main" {
				t.Error(body)
			}
		default:
			t.Error("unexpected route", r.URL)
		}
	})
	git := box.Git()
	ctx := t.Context()
	if err := git.Init(ctx, "source"); err != nil {
		t.Fatal(err)
	}
	if err := git.Clone(ctx, "source", "copy", &GitCloneOptions{Depth: 1, Branch: "main"}); err != nil {
		t.Fatal(err)
	}
	status, err := git.Status(ctx, "copy")
	if err != nil || status.CurrentBranch != "main" || !status.BranchPublished || status.Ahead != 2 || len(status.FileStatus) != 1 || status.FileStatus[0].Name != "new" {
		t.Fatalf("status %v %v", status, err)
	}
	if err := git.Clone(ctx, "source", "../other", nil); err == nil {
		t.Error("accepted traversal")
	}
	if err := git.Clone(ctx, "https://user:fake@example.com/test", "copy", nil); err == nil {
		t.Error("accepted credentials in URL")
	}
	if err := git.Clone(ctx, "source", "copy", &GitCloneOptions{Branch: "main", CommitID: "1234"}); err == nil {
		t.Error("accepted ambiguous checkout")
	}
	if _, err := box.client.sandbox("vm_box", true).Git().Status(ctx, "."); err == nil {
		t.Error("accepted clone")
	}
}

func TestGitAddCommitHistory(t *testing.T) {
	sha1, sha256 := strings.Repeat("a", 40), strings.Repeat("b", 64)
	history := []GitCommit{
		{Hash: sha1, Author: "Alex", Email: "alex@example.org", Timestamp: "2026-06-01T14:15:30+07:00", Message: "Update tests"},
		{Hash: sha256, Author: "Kim", Email: "kim@example.org", Timestamp: "2026-05-31T07:00:00Z", Message: "Initial"},
	}
	const folder = "/workspace/my repo"
	const message = "Update tests\n\nMore detail."
	files := []string{".", "./docs/my file", "*.go", "-name"}
	var calls atomic.Int32
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		switch calls.Add(1) {
		case 1:
			var body struct {
				Path  string
				Files []string
			}
			if r.Method != "POST" || r.URL.Path != "/git/add" || json.NewDecoder(r.Body).Decode(&body) != nil ||
				body.Path != folder || !reflect.DeepEqual(body.Files, files) {
				t.Errorf("add: %s %v", r.URL, body)
			}
		case 2:
			var body map[string]any
			want := map[string]any{"path": folder, "author": "Alex", "email": "alex@example.org", "message": message, "allow_empty": true}
			if r.Method != "POST" || r.URL.Path != "/git/commit" || json.NewDecoder(r.Body).Decode(&body) != nil ||
				!reflect.DeepEqual(body, want) {
				t.Errorf("commit: %s %v", r.URL, body)
			}
			fmt.Fprintf(w, `{"hash":"%s"}`, sha1)
		case 3:
			if r.Method != "GET" || r.URL.Path != "/git/history" || r.URL.Query().Get("path") != folder {
				t.Error("history:", r.URL)
			}
			json.NewEncoder(w).Encode(history)
		default:
			t.Error("unexpected call", r.URL)
		}
	})
	git := box.Git()
	t.Setenv("VMPAL_V1_API_URL", "http://127.0.0.1:1")
	t.Setenv("VMPAL_API_KEY", "another-key")
	ctx := t.Context()
	if err := git.Add(ctx, "my repo", files); err != nil {
		t.Fatal(err)
	}
	result, err := git.Commit(ctx, folder, message, &GitCommitOptions{Author: "Alex", Email: "alex@example.org", AllowEmpty: true})
	if err != nil || result.Hash != sha1 {
		t.Fatalf("commit: %v %v", result, err)
	}
	got, err := git.History(ctx, "my repo")
	if err != nil || !reflect.DeepEqual(got, history) {
		t.Fatalf("history: %v %v", got, err)
	}
}

func TestGitChangesValidation(t *testing.T) {
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected request", r.URL) })
	git, ctx := box.Git(), t.Context()
	for _, files := range [][]string{nil, {""}, {"ok", "../file"}, {"dir/../file"}, {"/etc/passwd"}, {":(top)file"}, {"a\x00"}, {"a\n"}, {"\xff"}} {
		if err := git.Add(ctx, ".", files); err == nil {
			t.Error("accepted", files)
		}
	}
	good := &GitCommitOptions{Author: "Alex", Email: "alex@example.org"}
	for _, opts := range []*GitCommitOptions{nil, {}, {Author: "x"}, {Author: " ", Email: "a"}, {Author: "a\nx", Email: "a"}, {Author: "a", Email: "<b>"}} {
		if _, err := git.Commit(ctx, ".", "message", opts); err == nil {
			t.Error("accepted", opts)
		}
	}
	for _, message := range []string{"", " \n", "foo\x00", "\xff"} {
		if _, err := git.Commit(ctx, ".", message, good); err == nil {
			t.Error("accepted invalid message")
		}
	}
	for _, tc := range []struct {
		git  *Git
		path string
	}{
		{git, "../bad"},
		{(&Client{}).sandbox("native", false).Git(), "."},
		{box.client.sandbox("vm_clone", true).Git(), "."},
	} {
		if err := tc.git.Add(ctx, tc.path, []string{"."}); err == nil {
			t.Error("accepted add")
		}
		if _, err := tc.git.Commit(ctx, tc.path, "test", good); err == nil {
			t.Error("accepted commit")
		}
		if _, err := tc.git.History(ctx, tc.path); err == nil {
			t.Error("accepted history")
		}
	}
}

func TestGitChangesFailure(t *testing.T) {
	var calls atomic.Int32
	git := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Query().Get("path") == "/workspace/broken" {
			fmt.Fprintf(w, `[{"hash":"%s","author":"Alex","email":"alex@example.org","timestamp":"2026-06-01T14:15:30Z"}]`, strings.Repeat("a", 40))
			return
		}
		if r.URL.Path == "/git/commit" {
			var body struct{ Path string }
			json.NewDecoder(r.Body).Decode(&body)
			if body.Path == "/workspace/broken" {
				fmt.Fprint(w, `{"hash":"1234"}`)
				return
			}
		}
		http.Error(w, `{"message":"busy","code":"CONFLICT"}`, 409)
	}).Git()
	ctx := t.Context()
	opts := &GitCommitOptions{Author: "Alex", Email: "alex@example.org"}
	if err := git.Add(ctx, ".", []string{"."}); !hasStatus(err, 409) {
		t.Error(err)
	}
	if _, err := git.Commit(ctx, ".", "test", opts); !hasStatus(err, 409) {
		t.Error(err)
	}
	if _, err := git.History(ctx, "."); !hasStatus(err, 409) {
		t.Error(err)
	}
	if _, err := git.Commit(ctx, "broken", "test", opts); err == nil {
		t.Error("accepted invalid hash")
	}
	if _, err := git.History(ctx, "broken"); err == nil {
		t.Error("accepted invalid history")
	}
	if calls.Load() != 5 {
		t.Errorf("expected 5 calls, got %d", calls.Load())
	}
}

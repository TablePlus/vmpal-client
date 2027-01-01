package vmpal

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestToolboxExtensions(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("endpoint"+prefix, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !strings.HasPrefix(r.URL.Path, prefix+"/") || r.Header.Get("Authorization") != "Bearer fake" {
					t.Error("wrong endpoint or credentials")
					w.WriteHeader(401)
					return
				}
				route := r.Method + " " + strings.TrimPrefix(strings.TrimPrefix(r.URL.Path, prefix), "/toolbox/box")
				body := map[string]any{}
				if r.ContentLength != 0 {
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
					}
				}
				if strings.Contains(route, " /git/") && !strings.HasSuffix(route, "/config") {
					if body["path"] != "/workspace/app" && r.URL.Query().Get("path") != "/workspace/app" {
						t.Error("wrong Git path")
					}
				}
				reply := func(data any) {
					if err := json.NewEncoder(w).Encode(data); err != nil {
						t.Error(err)
					}
				}
				switch route {
				case "GET /git/branches":
					reply(map[string]any{"branches": []string{"main"}})
				case "POST /git/branches":
					if body["name"] != "review" {
						t.Error(body)
					}
				case "POST /git/checkout":
					if body["branch"] != "main" {
						t.Error(body)
					}
				case "DELETE /git/branches":
					if body["force"] != true {
						t.Error(body)
					}
					w.WriteHeader(204)
				case "GET /git/remotes":
					fmt.Fprint(w, "{\"remotes\":[{\"name\":\"origin\",\"url\":\"/r\"}]}")
				case "POST /git/remotes":
					if body["url"] != "/r" {
						t.Error(body)
					}
				case "POST /git/push":
					if body["setUpstream"] != true || body["username"] != "alice" {
						t.Error("missing push fields")
					}
				case "POST /git/pull":
					if body["branch"] != "main" {
						t.Error(body)
					}
				case "POST /git/reset":
					if body["mode"] != "mixed" || body["files"] == nil {
						t.Error(body)
					}
				case "POST /git/restore":
					if body["source"] != "HEAD" || body["staged"] != true {
						t.Error(body)
					}
				case "GET /git/config":
					if r.URL.Query().Get("scope") == "local" {
						reply(map[string]any{"value": ""})
					} else {
						reply(map[string]any{"value": nil})
					}
				case "POST /git/config":
					if body["scope"] != "local" || body["path"] != "/workspace/app" || body["value"] != "" {
						t.Error(body)
					}
				case "POST /files/permissions":
					if r.URL.Query().Get("mode") != "0755" || r.URL.Query().Get("owner") != "alice" {
						t.Error(r.URL)
					}
				case "POST /files/replace":
					if body["newValue"] != "" || body["pattern"] != ".*" {
						t.Error(body)
					}
					reply([]map[string]any{{"file": "/workspace/a", "success": true, "error": nil}, {"file": "/workspace/b", "success": false, "error": "missing"}})
				case "POST /sandboxes/box/files/sign":
					body["signature"] = "private_sig"
					body["url"] = "https://wrong.invalid"
					reply(body)
				case "GET /port":
					reply(map[string]any{"ports": []int{8080}})
				case "GET /port/3000/in-use":
					reply(map[string]bool{"isInUse": false})
				default:
					t.Error("unexpected request", route)
					w.WriteHeader(400)
				}
			}))
			defer srv.Close()
			c := &Client{URL: srv.URL + prefix, Key: "fake", keyed: true}
			box := c.sandbox("box", false)
			ctx := t.Context()
			git := box.Git()
			must := func(err error) {
				t.Helper()
				if err != nil {
					t.Fatal(err)
				}
			}
			branches, err := git.ListBranches(ctx, "app")
			must(err)
			if !slices.Equal(branches, []string{"main"}) {
				t.Error(branches)
			}
			must(git.CreateBranch(ctx, "app", "review"))
			must(git.CheckoutBranch(ctx, "app", "main"))
			must(git.DeleteBranch(ctx, "app", "review", &GitDeleteBranchOptions{Force: true}))
			must(git.AddRemote(ctx, "app", "origin", "/r"))
			remotes, err := git.ListRemotes(ctx, "app")
			must(err)
			if len(remotes) != 1 || remotes[0].URL != "/r" {
				t.Error(remotes)
			}
			must(git.Pull(ctx, "app", &GitPullOptions{Branch: "main"}))
			must(git.Push(ctx, "app", &GitPushOptions{SetUpstream: true, Username: "alice", Password: "fake"}))
			must(git.Reset(ctx, "app", &GitResetOptions{Files: []string{"README"}}))
			must(git.Restore(ctx, "app", []string{"README"}, &GitRestoreOptions{Source: "HEAD", Staged: true}))
			local := &GitConfigOptions{Path: "app"}
			must(git.SetConfig(ctx, "user.name", "", local))
			value, err := git.GetConfig(ctx, "user.name", local)
			must(err)
			if value == nil || *value != "" {
				t.Error("missing empty Git config value")
			}
			value, err = git.GetConfig(ctx, "user.name", nil)
			must(err)
			if value != nil {
				t.Error("unset Git config value must be nil")
			}
			must(box.Chmod(ctx, "run", &FilePermissionsOptions{Mode: "0755", Owner: "alice"}))
			rows, err := box.Replace(ctx, []string{"a", "b"}, ".*", "")
			must(err)
			if len(rows) != 2 || !rows[0].Success || rows[1].Error != "missing" {
				t.Error(rows)
			}
			download, err := box.PresignedDownloadURL(ctx, "a & b", nil)
			must(err)
			upload, err := box.PresignedUploadURL(ctx, "a & b", &SignedFileLinkOptions{ExpiresIn: 2 * time.Minute})
			must(err)
			for operation, link := range map[string]*SignedFileLink{"download": download, "upload": upload} {
				u, err := url.Parse(link.URL)
				must(err)
				if !strings.HasPrefix(link.URL, c.URL+"/toolbox/box/files/"+operation+"?") || u.Query().Get("path") != "/workspace/a & b" || strings.Contains(fmt.Sprintf("%#v", link), "private_sig") {
					t.Error("wrong file link")
				}
			}
			ports, err := box.Ports().ListListening(ctx)
			must(err)
			if !slices.Equal(ports, []int{8080}) {
				t.Error(ports)
			}
			inUse, err := box.Ports().IsInUse(ctx, 3000)
			must(err)
			if inUse {
				t.Error("wrong port status")
			}
		})
	}
}

func TestToolboxInputValidation(t *testing.T) {
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected request", r.URL.Path) })
	ctx := t.Context()
	git := box.Git()
	_, replace := box.Replace(ctx, []string{"a", "./a"}, "x", "")
	_, signed := box.PresignedDownloadURL(ctx, "x", &SignedFileLinkOptions{ExpiresIn: time.Millisecond})
	_, vm := box.client.sandbox("vm_copy", true).PresignedUploadURL(ctx, "x", nil)
	_, port := box.Ports().IsInUse(ctx, 65536)
	for i, err := range []error{replace, signed, vm, port,
		git.DeleteBranch(ctx, ".", "--all", nil), git.AddRemote(ctx, ".", "r", "https://user:pass@example.org/project"),
		git.Reset(ctx, ".", &GitResetOptions{Files: []string{}}), git.Restore(ctx, ".", []string{"../x"}, nil),
		git.SetConfig(ctx, "user.name", "", &GitConfigOptions{Scope: "local"}), box.Chmod(ctx, "run", &FilePermissionsOptions{Mode: "888"}),
	} {
		if err == nil {
			t.Errorf("accepted invalid input %d", i)
		}
	}
}

package vmpal

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestLinuxDesktop(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("root"+prefix, func(t *testing.T) {
			const id = "abcdef012345"
			base := prefix + "/sandboxes/" + id
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer test" {
					t.Error("wrong credential")
				}
				if r.Method == "GET" && r.URL.Path == base {
					json.NewEncoder(w).Encode(map[string]any{"id": id, "status": "running", "class": "linux"})
					return
				}
				var body map[string]any
				if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil {
					t.Error("wrong request")
				}
				switch r.URL.Path {
				case base + "/computer":
					switch body["action"] {
					case "startDesktop", "stopDesktop", "desktopStatus":
						json.NewEncoder(w).Encode(DesktopStatus{body["action"] == "startDesktop", ":99", 1280, 800})
					case "click":
						if body["session"] == nil || body["x"] != float64(12) {
							t.Error("wrong click")
						}
						json.NewEncoder(w).Encode(map[string]bool{"ok": true})
					default:
						t.Error(body)
					}
				case base + "/desktop-token", base + "/access-token":
					if r.URL.Path == base+"/access-token" && body["operations"].([]any)[0] != "toolbox:exec" {
						t.Error("wrong grant endpoint")
					}
					body["access_token"] = "vmpal_sb_private"
					body["token_type"] = "Bearer"
					body["ports"] = []int{}
					body["expires_at"] = time.Now().Add(time.Minute)
					json.NewEncoder(w).Encode(body)
				default:
					t.Error(r.URL.Path)
				}
			}))
			t.Cleanup(server.Close)
			client := &Client{URL: server.URL + prefix, Key: "test"}
			ctx := t.Context()
			s, err := client.Connect(ctx, id)
			if err != nil {
				t.Fatal(err)
			}
			if d, err := s.DesktopStatus(ctx); err != nil || d.Running {
				t.Fatalf("status: %v", err)
			}
			if d, err := s.StartDesktop(ctx); err != nil || !d.Running || d.Display != ":99" {
				t.Fatalf("start: %v", err)
			}
			if err = s.Computer.Click(ctx, 12, 41); err != nil {
				t.Fatal(err)
			}
			if _, err = s.LiveView(ctx, nil); err != nil {
				t.Fatal(err)
			}
			if _, err = s.MCPEndpoint(ctx, nil); err != nil {
				t.Fatal(err)
			}
			if _, err = s.MCPEndpoint(ctx, &MCPEndpointOptions{Operations: []string{"desktop:view"}}); err != nil {
				t.Fatal(err)
			}
			if _, err = s.MCPEndpoint(ctx, &MCPEndpointOptions{Operations: []string{"desktop:view", "toolbox:fs"}}); err == nil {
				t.Fatal("mixed grant")
			}
			if d, err := s.StopDesktop(ctx); err != nil || d.Running {
				t.Fatalf("stop: %v", err)
			}
			if _, err = client.sandbox(id, false).StartDesktop(ctx); err == nil {
				t.Fatal("accepted native endpoint")
			}
		})
	}
}

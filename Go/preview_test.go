package vmpal

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestPreviewAndMetrics(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("key"+prefix, func(t *testing.T) {
			ctx := context.Background()
			const port = `{"url":"http://localhost/","port":8000,"public":false,"created_at":"2026-11-01T12:34:00Z"}`
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer test-key" || !strings.HasPrefix(r.URL.Path, prefix+"/") {
					t.Error("invalid key or prefix")
					w.WriteHeader(401)
					return
				}
				switch r.Method + " " + strings.TrimPrefix(r.URL.Path, prefix) {
				case "POST /sandboxes":
					fmt.Fprint(w, `{"id":"box","status":"running"}`)
				case "GET /toolbox/box/system/metrics":
					fmt.Fprint(w, `{"timestamp":"2026-11-01T12:34:00Z","cpuCount":4,"cpuUtilization":0.25,"memoryUsageBytes":8192,"diskTotalBytes":30000000000}`)
				case "PUT /sandboxes/box/ports/8000":
					var o struct{ Public *bool }
					if json.NewDecoder(r.Body).Decode(&o) != nil || o.Public == nil || *o.Public {
						t.Error("should default to private")
					}
					fmt.Fprint(w, port)
				case "GET /sandboxes/box/ports/8000":
					fmt.Fprint(w, port)
				case "GET /sandboxes/box/ports":
					fmt.Fprintf(w, `{"ports":[%s]}`, port)
				case "POST /sandboxes/box/ports/8000/preview-url":
					fmt.Fprint(w, `{"url":"http://localhost/","token":"hidden"}`)
				case "POST /sandboxes/box/ports/8000/signed-preview-urls":
					var o map[string]int
					if json.NewDecoder(r.Body).Decode(&o) != nil || o["expires_in_seconds"] != 60 {
						t.Error("bad TTL")
					}
					fmt.Fprint(w, `{"url":"http://hidden.localhost/","token":"hidden","expires_at":"2026-11-01T12:35:00Z"}`)
				case "DELETE /sandboxes/box/ports/8000", "POST /sandboxes/box/signed-preview-urls/revoke":
					w.WriteHeader(204)
				case "GET /sandboxes/box/ports/80":
					w.WriteHeader(404)
					fmt.Fprint(w, `{"message":"closed"}`)
				default:
					t.Error("unexpected route", r.Method, r.URL)
					w.WriteHeader(400)
				}
			}))
			defer srv.Close()
			c := Client{URL: srv.URL + prefix, Key: "test-key"}
			b, err := c.Create(ctx, "alpine:3.24", nil)
			if err != nil {
				t.Fatal(err)
			}
			c.URL = "http://localhost:1"
			sample, err := b.Metrics(ctx)
			if err != nil || sample.CPUCount != 4 || sample.CPUUtilization != 0.25 || sample.MemoryUsageBytes != 8192 || sample.DiskTotalBytes != 30000000000 || sample.Timestamp.IsZero() {
				t.Fatal(sample, err)
			}
			p := b.Ports()
			ep, err := p.Expose(ctx, 8000, nil)
			if err != nil || ep.Public || ep.CreatedAt.IsZero() {
				t.Fatal(ep, err)
			}
			got, err := p.Get(ctx, 8000)
			if err != nil || *got != *ep {
				t.Fatal(got, err)
			}
			list, err := p.List(ctx)
			if err != nil || len(list) != 1 || list[0] != *ep {
				t.Fatal(list, err)
			}
			private, err := p.PreviewLink(ctx, 8000)
			if err != nil || private.Token != "hidden" || strings.Contains(fmt.Sprint(private), "hidden") {
				t.Fatal("private link", err)
			}
			signed, err := p.SignedPreviewLink(ctx, 8000, nil)
			if err != nil || signed.ExpiresAt.IsZero() || strings.Contains(fmt.Sprintf("%#v", signed), "hidden") {
				t.Fatal("signed link", err)
			}
			if err := p.RevokeSignedPreviewLinks(ctx); err != nil {
				t.Fatal(err)
			}
			if err := p.Unexpose(ctx, 8000); err != nil {
				t.Fatal(err)
			}
			if _, err := p.Get(ctx, 80); err == nil || err.Error() != "closed" {
				t.Fatal("HTTP error lost")
			}
			if _, err := p.Get(ctx, 65536); err == nil {
				t.Fatal("invalid port")
			}
			if _, err := p.SignedPreviewLink(ctx, 8000, &SignedPreviewLinkOptions{ExpiresIn: 1 * time.Millisecond}); err == nil {
				t.Fatal("invalid duration")
			}
		})
	}
	native := &Sandbox{ID: "vm_clone"}
	if _, err := native.Metrics(context.Background()); err == nil {
		t.Fatal("clone metrics")
	}
	if _, err := native.Ports().Expose(context.Background(), 80, nil); err == nil {
		t.Fatal("clone preview")
	}
}

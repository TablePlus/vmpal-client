package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
)

const hostID = "7bba3ed0-ec44-4b4e-975d-638f559bcd1e"
const hostInfo = `{"id":"` + hostID + `","name":"Build Mac","system":"macos","online":true}`
const listHost = `{"computers":[` + hostInfo + `]}`
const hostReady = `{"kind":"computer","executionAvailable":true}`

type fleetTransport func(*http.Request) (*http.Response, error)

func (f fleetTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func mockFleet(t *testing.T, call func(string, map[string]any) string) *FleetClient {
	t.Helper()
	client := NewFleetClient("vmpft_fixture")
	client.transport = fleetTransport(func(r *http.Request) (*http.Response, error) {
		defer r.Body.Close()
		if r.Method != "POST" || r.URL.String() != "https://vmpal.com/v1/fleet/mcp" || r.Header.Get("Authorization") != "Bearer vmpft_fixture" ||
			r.Header.Get("MCP-Protocol-Version") != "2025-06-18" || r.Header.Get("Content-Type") != "application/json" || !strings.Contains(r.Header.Get("Accept"), "text/event-stream") {
			t.Fatal("unexpected Fleet request")
		}
		var packet struct {
			ID              int
			JSONRPC, Method string
			Params          struct {
				Name      string
				Arguments map[string]any
			}
		}
		if err := json.NewDecoder(r.Body).Decode(&packet); err != nil || packet.JSONRPC != "2.0" || packet.ID != 1 || packet.Method != "tools/call" {
			t.Fatal("invalid request", err)
		}
		name, a := packet.Params.Name, packet.Params.Arguments
		if name != "fleet_list_computers" && name != "fleet_activity" && name != "fleet_list_audit_actions" && (a["computer"] != hostID || a["vm"] != hostID) {
			t.Fatal("target was not the host")
		}
		data := call(name, a)
		code := 200
		switch {
		case data == "redirect":
			code = http.StatusTemporaryRedirect
		case strings.HasPrefix(data, "rpc:"):
			data = data[4:]
		default:
			data = `{"jsonrpc":"2.0","id":1,"result":{"structuredContent":` + data + `}}`
		}
		return &http.Response{StatusCode: code, Header: http.Header{"Location": {"https://example.invalid/"}}, Body: io.NopCloser(strings.NewReader(data))}, nil
	})
	return client
}

func TestFleetHost(t *testing.T) {
	t.Setenv("VMPAL_V1_API_URL", "http://127.0.0.1:39868")
	t.Setenv("VMPAL_API_KEY", "vmpal_sk_wrong")
	calls := 0
	client := mockFleet(t, func(name string, a map[string]any) string {
		calls++
		switch name {
		case "fleet_list_computers":
			if a == nil || len(a) != 0 {
				t.Fatal(a)
			}
			return listHost
		case "vmpal_status":
			return `rpc:{"id":1,"jsonrpc":"2.0","result":{"content":[{"type":"text","text":"{\"kind\":\"computer\",\"executionAvailable\":true}"}]}}`
		case "vmpal_exec":
			if a["command"] != "/bin/sh" || fmt.Sprint(a["args"]) != "[-c exit 7]" || a["cwd"] != "/tmp" || a["timeoutSeconds"] != float64(50) || a["env"].(map[string]any)["LANG"] != "C" {
				t.Fatal(a)
			}
			return `{"jobId":"abc","state":"running","stdout":"early"}`
		case "vmpal_exec_result":
			if a["jobId"] != "abc" || a["waitSeconds"] != float64(20) {
				t.Fatal(a)
			}
			return `{"state":"completed","stdout":"early and late","stderr":"message","exitCode":7,"truncated":true,"user":"build","elevated":false}`
		default:
			t.Fatalf("unexpected tool %s", name)
			return ""
		}
	})
	ctx := t.Context()
	h, err := client.Computer(ctx, "build MAC")
	if err != nil {
		t.Fatal(err)
	}
	r, err := h.Exec(ctx, []string{"/bin/sh", "-c", "exit 7"}, &FleetExecOptions{Cwd: "/tmp", Env: map[string]string{"LANG": "C"}, TimeoutSeconds: 50, Check: true})
	var failed *FleetCommandFailed
	if !errors.As(err, &failed) || failed.Result != r || r.OK || *r.ExitCode != 7 || r.JobID != "abc" || r.Stdout != "early and late" || r.Stderr != "message" || !r.Truncated || calls != 4 {
		t.Fatalf("%+v %v (%d calls)", r, err, calls)
	}
}

func TestFleetNoFallbackFromRemovedID(t *testing.T) {
	c := mockFleet(t, func(_ string, _ map[string]any) string {
		return `{"computers":[{"id":"de49f2df-ddf5-447b-b876-5ee72ca2b07d","name":"` + hostID + `","system":"macos","online":true,"model":"Mac mini","group":"Builds"}]}`
	})
	hosts, err := c.ListComputers(t.Context())
	if err != nil || len(hosts) != 1 || hosts[0].Model != "Mac mini" || hosts[0].Group != "Builds" {
		t.Fatalf("host metadata: %+v %v", hosts, err)
	}
	if _, err = c.Computer(t.Context(), hostID); err == nil {
		t.Fatal("an unrelated host reused the removed computer's ID as its name")
	}
}

func TestFleetGuards(t *testing.T) {
	ctx := context.Background()
	t.Setenv("VMPAL_API_KEY", "vmpal_sk_test")
	for _, token := range []string{"", "bad\nheader", "vmpal_sk_test", "vmpal_sb_test", "vmpfr_refresh"} {
		c := NewFleetClient(token)
		c.transport = nil // no request may be made
		if _, err := c.ListComputers(ctx); err == nil {
			t.Fatal("accepted invalid credential")
		}
	}
	c := mockFleet(t, func(name string, _ map[string]any) string {
		if name != "fleet_list_computers" {
			t.Fatal(name)
		}
		return `{"computers":[` + hostInfo + `,{"name":"build mac","system":"linux","online":false,"id":"de49f2df-ddf5-447b-b876-5ee72ca2b07d"}]}`
	})
	if strings.Contains(fmt.Sprintf("%v %#v", c, *c), "vmpft_fixture") {
		t.Fatal("printed token")
	}
	for _, s := range []string{"", "Build", "Build Mac"} {
		if _, err := c.Computer(ctx, s); err == nil {
			t.Fatal("accepted invalid or ambiguous target", s)
		}
	}
	pin := FleetComputerOptions{FleetUUID: hostID}
	for _, target := range []string{"", "build MAC", strings.ToUpper(hostID)} {
		selected, err := c.Computer(ctx, target, pin)
		if err != nil || selected.ID != hostID {
			t.Fatalf("pinned lookup: %v", err)
		}
	}
	if _, err := c.Computer(ctx, "Other Mac", pin); err == nil {
		t.Fatal("accepted mismatched name")
	}
	for _, bad := range []string{"", "7bba3ed0", "Build Mac"} {
		if _, err := NewFleetClient("").Computer(ctx, "Build Mac", FleetComputerOptions{FleetUUID: bad}); err == nil || !strings.Contains(err.Error(), "UUID") {
			t.Fatal("expected invalid UUID before HTTP")
		}
	}
	h, err := c.Computer(ctx, strings.ToUpper(hostID))
	if err != nil || h.ID != hostID {
		t.Fatal(err)
	}
	if _, err = h.Exec(ctx, nil, nil); err == nil {
		t.Fatal("empty command")
	}
	if _, err = h.Exec(ctx, []string{"pwd"}, &FleetExecOptions{TimeoutSeconds: 86401}); err == nil {
		t.Fatal("invalid timeout")
	}
	h.ID = "another-host"
	if _, err = h.Status(ctx); err == nil {
		t.Fatal("changed target")
	}
	offline, err := c.Computer(ctx, "de49f2df-ddf5-447b-b876-5ee72ca2b07d")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = offline.Exec(ctx, []string{"pwd"}, nil); err == nil {
		t.Fatal("offline")
	}
}

func TestFleetNoFallbackOrReplay(t *testing.T) {
	for _, reply := range []string{`{"kind":"vm","executionAvailable":true}`, `{"kind":"computer","executionAvailable":false}`, "redirect", `rpc:{"jsonrpc":"2.0","id":1,"error":{"message":"denied"}}`, `rpc:{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[{"type":"text","text":"denied vmpft_fixture"}]}}`, `rpc:{}`, `{"state":"running"}`, `{"state":"unknown"}`} {
		execs := 0
		c := mockFleet(t, func(name string, _ map[string]any) string {
			switch name {
			case "fleet_list_computers":
				return listHost
			case "vmpal_status":
				if strings.Contains(reply, "executionAvailable") {
					return reply
				}
				return hostReady
			case "vmpal_exec":
				execs++
				return reply
			default:
				t.Fatal(name)
				return ""
			}
		})
		h, err := c.Computer(t.Context(), hostID)
		if err != nil {
			t.Fatal(err)
		}
		_, err = h.Exec(t.Context(), []string{"whoami"}, nil)
		if err == nil || execs > 1 || (strings.Contains(reply, "executionAvailable") && execs != 0) || strings.Contains(err.Error(), "vmpft_fixture") {
			t.Fatalf("unexpected response to %s: %v", reply, err)
		}
	}
}

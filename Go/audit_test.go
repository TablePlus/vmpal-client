package vmpal

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestFleetAuditActions(t *testing.T) {
	client := mockFleet(t, func(name string, args map[string]any) string {
		if name != "fleet_list_audit_actions" || args == nil || len(args) != 0 {
			t.Fatal("wrong audit catalog request", name, args)
		}
		return `{"targets":[{"targetType":"host","actions":["host.online","host.recoveryKey.view"],"detail":"never-expose"}]}`
	})
	catalog, err := client.ListAuditActions(t.Context())
	if err != nil || len(catalog.Targets) != 1 || catalog.Targets[0].TargetType != "host" ||
		strings.Join(catalog.Targets[0].Actions, ",") != "host.online,host.recoveryKey.view" {
		t.Fatal("expected the host action catalog", err)
	}
	encoded, _ := json.Marshal(catalog)
	if strings.Contains(string(encoded), "never-expose") {
		t.Fatal("unexpected fields in catalog")
	}
	for _, raw := range []string{
		`{"events":[{"detail":"never-expose"}]}`,
		`{"targets":[{"targetType":"host","actions":["agent.tool"]}]}`,
		`{"targets":[{"targetType":"host","actions":["host.online","host.online"]}]}`,
		`{"targets":[{"targetType":"host","actions":["host.bad value"]}]}`,
		`{"targets":[{"targetType":"host","actions":null}]}`,
	} {
		client := mockFleet(t, func(string, map[string]any) string { return raw })
		if c, err := client.ListAuditActions(t.Context()); c != nil || err == nil || strings.Contains(err.Error(), "never-expose") {
			t.Fatal("accepted invalid catalog", err)
		}
	}
}

func TestFleetAuditLogs(t *testing.T) {
	const cursor = "9007199254740993"
	var events []string
	for i := 49; i >= 0; i-- {
		events = append(events, fmt.Sprintf(`{"id":"%d","at":"2026-11-12T10:04:30Z","actorKind":"user","actor":"test","action":"agent.tool","hostId":"%s","host":"Build Mac","tool":"vmpal_exec","outcome":"answered","detail":"never-expose"}`, 9007199254740993+i, hostID))
	}
	calls := 0
	client := mockFleet(t, func(name string, args map[string]any) string {
		calls++
		if name != "fleet_activity" || args["summary"] != true || args["action"] != "agent.tool" {
			t.Fatal("bad summary request", name, args)
		}
		if calls == 1 {
			if len(args) != 2 {
				t.Fatal("unexpected argument", args)
			}
			return `{"summary":true,"events":[` + strings.Join(events, ",") + `],"nextBefore":"` + cursor + `"}`
		}
		if len(args) != 3 || args["cursor"] != cursor {
			t.Fatal("bad cursor", args)
		}
		return `{"summary":true,"events":[],"nextBefore":""}`
	})
	opts := &FleetAuditOptions{Action: "agent.tool"}
	page, err := client.ListAuditLogs(context.Background(), opts)
	if err != nil || len(page.Events) != 50 || page.NextBefore != cursor || page.Events[0].HostID != hostID || page.Events[0].Tool != "vmpal_exec" {
		t.Fatal("bad page", err)
	}
	encoded, _ := json.Marshal(page)
	if strings.Contains(string(encoded), "never-expose") {
		t.Fatal("unexpected metadata")
	}
	opts.Before = page.NextBefore
	page, err = client.ListAuditLogs(context.Background(), opts)
	if err != nil || len(page.Events) != 0 || page.NextBefore != "" || calls != 2 {
		t.Fatal("bad last page", err)
	}
}

func TestFleetAuditValidation(t *testing.T) {
	ctx := context.Background()
	client := mockFleet(t, func(string, map[string]any) string { t.Fatal("sent invalid filter"); return "" })
	for _, opts := range []FleetAuditOptions{{Action: "bad&scope=all"}, {Before: "-1"}, {Before: "9223372036854775808"}, {Before: "01"}} {
		if _, err := client.ListAuditLogs(ctx, &opts); err == nil {
			t.Fatal("accepted", opts)
		}
	}
	const event = `{"id":"8","at":"2026-11-12T10:04:30Z","actorKind":"system","action":"host.online"}`
	for _, raw := range []string{
		`{"events":[{"id":42,"detail":"never-expose"}],"more":false}`,
		`{"summary":true,"nextBefore":"","events":[` + event + `]}`,
		`{"summary":true,"nextBefore":"never-expose","events":[]}`,
		`{"summary":true,"events":[]}`,
	} {
		client := mockFleet(t, func(string, map[string]any) string { return raw })
		if page, err := client.ListAuditLogs(ctx, &FleetAuditOptions{Action: "agent.tool"}); err == nil || page != nil || strings.Contains(err.Error(), "never-expose") {
			t.Fatal("unsafe summary", err)
		}
	}
	client = mockFleet(t, func(_ string, args map[string]any) string {
		if len(args) != 1 || args["summary"] != true {
			t.Fatal("unfiltered request", args)
		}
		return `{"summary":true,"events":[],"nextBefore":""}`
	})
	if _, err := client.ListAuditLogs(ctx, nil); err != nil {
		t.Fatal(err)
	}
}

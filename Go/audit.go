package vmpal

import (
	"context"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// FleetAuditOptions selects events by exact action and continues a previous
// page with the same filter. Leave both fields empty for the latest activity.
type FleetAuditOptions struct {
	Action string
	Before string
}

// FleetAuditEvent is an activity summary without targets, scripts or command
// arguments. HostID is the Fleet UUID when the computer is still visible.
type FleetAuditEvent struct {
	ID        string    `json:"id"`
	At        time.Time `json:"at"`
	ActorKind string    `json:"actorKind"`
	Actor     string    `json:"actor"`
	Action    string    `json:"action"`
	HostID    string    `json:"hostId"`
	Host      string    `json:"host"`
	Tool      string    `json:"tool"`
	// "answered", "failed" or "unanswered" for known agent tools, otherwise empty.
	Outcome string `json:"outcome"`
}

// FleetAuditPage holds at most 50 events, newest first. NextBefore is empty at the end.
type FleetAuditPage struct {
	Events     []FleetAuditEvent `json:"events"`
	NextBefore string            `json:"nextBefore"`
}

var fleetAuditAction = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$`)

// FleetAuditActionGroup lists full action names for one Fleet target type.
type FleetAuditActionGroup struct {
	TargetType string   `json:"targetType"`
	Actions    []string `json:"actions"`
}

type FleetAuditActionList struct {
	Targets []FleetAuditActionGroup `json:"targets"`
}

// ListAuditActions returns Fleet's supported filters, including actions with
// no recorded events. Pass an action unchanged to ListAuditLogs.
func (c *FleetClient) ListAuditActions(ctx context.Context) (*FleetAuditActionList, error) {
	var catalog FleetAuditActionList
	if err := c.call(ctx, "fleet_list_audit_actions", map[string]any{}, &catalog); err != nil {
		return nil, err
	}
	if catalog.Targets == nil {
		return nil, fleetError("expected a Fleet audit action catalog")
	}
	seen := map[string]bool{}
	for _, g := range catalog.Targets {
		if !fleetAuditAction.MatchString(g.TargetType) || strings.Contains(g.TargetType, ".") || seen[g.TargetType] || len(g.Actions) == 0 {
			return nil, fleetError("invalid Fleet audit target")
		}
		seen[g.TargetType] = true
		for _, name := range g.Actions {
			if !fleetAuditAction.MatchString(name) || !strings.HasPrefix(name, g.TargetType+".") || name == g.TargetType+"." || seen[name] {
				return nil, fleetError("invalid Fleet audit action")
			}
			seen[name] = true
		}
	}
	return &catalog, nil
}

func auditID(s string) int64 {
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil || n < 1 || strconv.FormatInt(n, 10) != s {
		return 0
	}
	return n
}

// ListAuditLogs reads Fleet Activity in the token's organization. Pass nil for
// the latest page. A read-only Fleet token is sufficient.
func (c *FleetClient) ListAuditLogs(ctx context.Context, opts *FleetAuditOptions) (*FleetAuditPage, error) {
	var action, before string
	if opts != nil {
		action, before = opts.Action, opts.Before
	}
	args := map[string]any{"summary": true}
	if action != "" {
		if !fleetAuditAction.MatchString(action) {
			return nil, fleetError("invalid Fleet audit action")
		}
		args["action"] = action
	}
	previous := auditID(before)
	if before != "" {
		if previous == 0 {
			return nil, fleetError("invalid Fleet audit cursor")
		}
		args["cursor"] = before
	}
	var data struct {
		Summary    bool
		Events     []FleetAuditEvent
		NextBefore *string
	}
	if err := c.call(ctx, "fleet_activity", args, &data); err != nil {
		return nil, err
	}
	// Do not fall back to an older server's unfiltered full activity response.
	if !data.Summary || data.NextBefore == nil || data.Events == nil || len(data.Events) > 50 {
		return nil, fleetError("expected a Fleet activity summary")
	}
	for _, e := range data.Events {
		id := auditID(e.ID)
		if id == 0 || (previous != 0 && id >= previous) || e.At.IsZero() || e.ActorKind == "" || !fleetAuditAction.MatchString(e.Action) ||
			(action != "" && e.Action != action) || (e.HostID != "" && !fleetUUID.MatchString(e.HostID)) {
			return nil, fleetError("invalid Fleet activity event")
		}
		previous = id
	}
	next := *data.NextBefore
	if next != "" && (len(data.Events) != 50 || next != data.Events[len(data.Events)-1].ID) {
		return nil, fleetError("invalid Fleet activity next cursor")
	}
	return &FleetAuditPage{Events: data.Events, NextBefore: next}, nil
}

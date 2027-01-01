package vmpal

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"
)

// FleetClient runs commands on real computers through Fleet MCP. It never
// uses sandbox settings, local discovery or a caller-supplied destination.
type FleetClient struct {
	token     string
	transport http.RoundTripper
}

// NewFleetClient takes a Fleet API token from Account > AI Apps and API Tokens.
// Commands require "View and make changes". Validation happens on first use.
func NewFleetClient(token string) *FleetClient {
	return &FleetClient{token: token, transport: transport}
}

func (FleetClient) String() string   { return "FleetClient" }
func (FleetClient) GoString() string { return "FleetClient" }

var fleetTokenChars = regexp.MustCompile(`^[!-~]+$`)

// FleetError reports a configuration, transport or Fleet tool error.
type FleetError struct {
	Status  int // HTTP status, or zero if there was no HTTP error
	Message string
}

func (e *FleetError) Error() string   { return e.Message }
func fleetError(message string) error { return &FleetError{Message: message} }

// Fleet MCP is stateless and returns one JSON-RPC response per POST.
// In particular, never replay vmpal_exec after a redirect or lost response.
func (c *FleetClient) call(ctx context.Context, name string, args map[string]any, out any) error {
	if c == nil || !fleetTokenChars.MatchString(c.token) ||
		strings.HasPrefix(c.token, "vmpal_sk_") || strings.HasPrefix(c.token, "vmpal_sb_") || strings.HasPrefix(c.token, "vmpfr_") {
		return fleetError("provide a Fleet API token from Account > AI Apps and API Tokens")
	}
	body, err := json.Marshal(map[string]any{
		"jsonrpc": "2.0", "id": 1, "method": "tools/call",
		"params": map[string]any{"name": name, "arguments": args},
	})
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://vmpal.com/v1/fleet/mcp", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	req.Header.Set("MCP-Protocol-Version", "2025-06-18")
	res, err := c.transport.RoundTrip(req)
	if err != nil {
		return fmt.Errorf("Fleet %s: %w", name, err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return &FleetError{Status: res.StatusCode, Message: fmt.Sprintf("Fleet %s returned HTTP %d", name, res.StatusCode)}
	}
	const limit = 8 << 20
	raw, err := io.ReadAll(io.LimitReader(res.Body, limit+1))
	if err != nil {
		return fmt.Errorf("read Fleet %s: %w", name, err)
	}
	var reply struct {
		JSONRPC string
		ID      int
		Error   *struct{ Message string }
		Result  struct {
			IsError           bool
			StructuredContent json.RawMessage
			Content           []struct{ Type, Text string }
		}
	}
	if len(raw) > limit || json.Unmarshal(raw, &reply) != nil || reply.ID != 1 || reply.JSONRPC != "2.0" {
		return fleetError("invalid Fleet response to " + name)
	}
	result := reply.Result
	var message string
	for _, item := range result.Content {
		if item.Type == "text" {
			message = item.Text
			break
		}
	}
	if reply.Error != nil || result.IsError {
		if reply.Error != nil {
			message = reply.Error.Message
		}
		if message == "" {
			message = "request refused"
		}
		return fleetError(name + ": " + strings.ReplaceAll(message, c.token, "[redacted]"))
	}
	data := result.StructuredContent
	if len(data) == 0 || string(data) == "null" {
		data = []byte(message)
	}
	if string(bytes.TrimSpace(data)) == "null" || json.Unmarshal(data, out) != nil {
		return fleetError("invalid Fleet tool result for " + name)
	}
	return nil
}

// FleetComputer describes a host at lookup time. Targeting uses its resolved
// ID, even if a VM has the same name or the computer is renamed later.
type FleetComputer struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	System string `json:"system"`
	Model  string `json:"model"`
	Group  string `json:"group"`
	Online bool   `json:"online"`
	client *FleetClient
	target string
}

var fleetUUID = regexp.MustCompile(`(?i)^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$`)

// ListComputers lists computers visible to the token's member.
func (c *FleetClient) ListComputers(ctx context.Context) ([]*FleetComputer, error) {
	var answer struct{ Computers []*FleetComputer }
	if err := c.call(ctx, "fleet_list_computers", map[string]any{}, &answer); err != nil {
		return nil, err
	}
	if answer.Computers == nil {
		return nil, fleetError("missing Fleet computers")
	}
	for _, h := range answer.Computers {
		if h == nil || !fleetUUID.MatchString(h.ID) || strings.TrimSpace(h.Name) == "" || h.System == "" {
			return nil, fleetError("invalid Fleet computer")
		}
		h.client, h.target = c, h.ID
	}
	return answer.Computers, nil
}

// FleetComputerOptions pins a name lookup to one computer. When options
// are supplied FleetUUID is mandatory, even if the name is unique.
type FleetComputerOptions struct {
	FleetUUID string
}

// Computer looks up one host by ID or exact, case-insensitive display name.
// UUIDs only match IDs. Offline names count when checking for ambiguity.
// Pass a single FleetComputerOptions to check a name and UUID together.
func (c *FleetClient) Computer(ctx context.Context, nameOrID string, options ...FleetComputerOptions) (*FleetComputer, error) {
	key := strings.TrimSpace(nameOrID)
	var pin string
	if len(options) > 1 {
		return nil, fleetError("pass at most one FleetComputerOptions")
	}
	if len(options) == 1 {
		pin = options[0].FleetUUID
		if !fleetUUID.MatchString(pin) {
			return nil, fleetError("provide a valid Fleet UUID")
		}
	} else if key == "" {
		return nil, fleetError("provide a Fleet computer name or ID")
	}
	hosts, err := c.ListComputers(ctx)
	if err != nil {
		return nil, err
	}
	byID := fleetUUID.MatchString(key)
	var matches []*FleetComputer
	for _, h := range hosts {
		if pin != "" && !strings.EqualFold(pin, h.ID) {
			continue
		}
		field := h.Name
		if byID {
			field = h.ID
		}
		if key == "" || strings.EqualFold(key, field) {
			matches = append(matches, h)
		}
	}
	switch len(matches) {
	case 1:
		return matches[0], nil
	case 0:
		if pin != "" {
			return nil, fleetError("no Fleet computer matches the specified UUID and target")
		}
		return nil, fleetError("Fleet computer not found")
	default:
		return nil, fleetError("multiple Fleet computers have this name, use a computer ID")
	}
}

// FleetStatus reports whether the signed-in host account can run commands.
type FleetStatus struct {
	Kind               string `json:"kind"`
	ExecutionAvailable bool   `json:"executionAvailable"`
	ExecutionNote      string `json:"executionNote,omitempty"`
	ExecStreaming      bool   `json:"execStreaming"`
}

func (h *FleetComputer) call(ctx context.Context, name string, args map[string]any, out any) error {
	if h == nil || h.client == nil || h.target == "" || h.target != h.ID {
		return fleetError("select a computer with FleetClient.Computer")
	}
	if !h.Online {
		return fleetError("Fleet computer is offline")
	}
	args["computer"], args["vm"] = h.target, h.target
	return h.client.call(ctx, name, args, out)
}

// Status checks that Fleet is addressing the computer itself.
func (h *FleetComputer) Status(ctx context.Context) (*FleetStatus, error) {
	var s FleetStatus
	if err := h.call(ctx, "vmpal_status", map[string]any{}, &s); err != nil {
		return nil, err
	}
	if s.Kind != "computer" {
		return nil, fleetError("Fleet target is not a host computer")
	}
	return &s, nil
}

// FleetExecOptions configures a host command. Check returns a
// FleetCommandFailed alongside the result if the command did not succeed.
type FleetExecOptions struct {
	Cwd            string
	Env            map[string]string
	TimeoutSeconds int // 1..86400, zero uses VMPal's default
	Check          bool
}

// FleetResult is the final result. A truncated stream contains its retained tail.
type FleetResult struct {
	OK        bool   `json:"ok"`
	JobID     string `json:"jobId"`
	State     string `json:"state"`
	ExitCode  *int   `json:"exitCode"`
	Stdout    string `json:"stdout"`
	Stderr    string `json:"stderr"`
	Error     string `json:"error,omitempty"`
	User      string `json:"user"`
	Elevated  *bool  `json:"elevated"` // nil if the host did not report elevation
	Truncated bool   `json:"truncated"`
	TimedOut  bool   `json:"timedOut"`
	Cancelled bool   `json:"cancelled"`
}

type FleetCommandFailed struct{ Result *FleetResult }

func (e *FleetCommandFailed) Error() string {
	r := e.Result
	switch {
	case r.TimedOut:
		return "Fleet command timed out"
	case r.Cancelled:
		return "Fleet command cancelled"
	case r.ExitCode != nil:
		return fmt.Sprintf("Fleet command exited with status %d", *r.ExitCode)
	default:
		return "Fleet command failed"
	}
}

// Exec runs argv directly as the host's signed-in user. Use an explicit shell
// for scripts. A context cancellation stops waiting, not the remote command.
func (h *FleetComputer) Exec(ctx context.Context, argv []string, opts *FleetExecOptions) (*FleetResult, error) {
	if len(argv) == 0 || strings.TrimSpace(argv[0]) == "" {
		return nil, fleetError("provide a program and its arguments")
	}
	for _, s := range argv {
		if strings.ContainsRune(s, 0) {
			return nil, fleetError("invalid NUL in command")
		}
	}
	args := map[string]any{"command": argv[0], "args": argv[1:], "waitSeconds": 20}
	if opts != nil {
		if opts.TimeoutSeconds < 0 || opts.TimeoutSeconds > 86400 {
			return nil, fleetError("timeout must be between 1 and 86400 seconds")
		}
		if opts.TimeoutSeconds != 0 {
			args["timeoutSeconds"] = opts.TimeoutSeconds
		}
		if opts.Cwd != "" {
			if strings.ContainsRune(opts.Cwd, 0) {
				return nil, fleetError("invalid working directory")
			}
			args["cwd"] = opts.Cwd
		}
		if len(opts.Env) > 0 {
			for name, value := range opts.Env {
				if name == "" || strings.ContainsAny(name, "=\x00") || strings.ContainsRune(value, 0) {
					return nil, fleetError("invalid environment variable")
				}
			}
			args["env"] = opts.Env
		}
	}
	status, err := h.Status(ctx)
	if err != nil {
		return nil, err
	}
	if !status.ExecutionAvailable {
		return nil, fleetError("Fleet command execution unavailable on this computer")
	}
	// A stalled job must not keep polling forever, even with Background().
	timeout := 30
	if opts != nil && opts.TimeoutSeconds > 0 {
		timeout = opts.TimeoutSeconds
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(timeout+60)*time.Second)
	defer cancel()
	var r struct {
		FleetResult
		PollAfterMs int `json:"pollAfterMs"`
	}
	started := time.Now()
	if err = h.call(ctx, "vmpal_exec", args, &r); err != nil {
		return nil, err
	}
	// Only poll the existing job. Without offsets the final result contains
	// the retained output, so intermediate responses must not be appended.
	for r.State == "running" || r.State == "cancelling" {
		id := r.JobID
		if strings.TrimSpace(id) == "" {
			return nil, fleetError("Fleet returned no job ID")
		}
		pause := r.PollAfterMs
		if pause == 0 {
			pause = 500
		}
		delay := time.Duration(max(100, min(pause, 2000)))*time.Millisecond - time.Since(started)
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(delay):
		}
		r.FleetResult, r.PollAfterMs = FleetResult{}, 0
		started = time.Now()
		if err = h.call(ctx, "vmpal_exec_result", map[string]any{"jobId": id, "waitSeconds": 20}, &r); err != nil {
			return nil, err
		}
		if r.JobID == "" && (r.State == "completed" || r.State == "failed") {
			r.JobID = id // Some hosts omit it from the terminal response.
		} else if r.JobID != id {
			return nil, fleetError("unexpected Fleet job ID")
		}
	}
	if r.State != "completed" && r.State != "failed" {
		return nil, fleetError("invalid Fleet job state")
	}
	r.OK = r.State == "completed" && r.ExitCode != nil && *r.ExitCode == 0 && r.Error == "" && !r.Cancelled && !r.TimedOut
	if opts != nil && opts.Check && !r.OK {
		return &r.FleetResult, &FleetCommandFailed{Result: &r.FleetResult}
	}
	return &r.FleetResult, nil
}

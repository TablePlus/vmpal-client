package vmpal

import (
	"context"
	"errors"
	"net/url"
	"strconv"
	"sync/atomic"
	"time"
)

// The toolbox logs combine stdout and stderr in a single sequence. Only the
// reader changes cursor and terminal. Cancel may run concurrently with Wait.
type toolboxProcess struct {
	cursor    string
	terminal  *processStatus
	cancelled atomic.Bool
}

type processStatus struct {
	ID, State, Reason, Signal string
	ExitCode                  *int
	StartedAt, ExitedAt       time.Time
}

type logPage struct {
	Frames             []struct{ Channel, Data string }
	NextCursor         string
	EOF, TruncatedHead bool
}

func hasStatus(err error, status int) bool {
	var refusal *SandboxError
	return errors.As(err, &refusal) && refusal.Status == status
}

func (s *Sandbox) startProcess(ctx context.Context, argv []string, o ExecOptions, wait bool) (*Command, error) {
	if o.OutputLimit != 0 {
		return nil, errors.New("OutputLimit is controlled by the sandbox toolbox")
	}
	cwd := "/workspace"
	if o.Cwd != "" {
		var err error
		cwd, err = absolute(o.Cwd)
		if err != nil {
			return nil, err
		}
	}
	body := map[string]any{
		"kind": "exec", "argv": argv, "cwd": cwd, "timeoutMs": int64(o.TimeoutSeconds) * 1000,
		"stdin": "closed", "keepLogs": "on_exit_ttl",
	}
	if o.User != "" {
		body["user"] = o.User
	}
	if o.Env != nil {
		body["env"] = o.Env
	}
	waitMs := 0
	if o.Stdin != "" {
		body["stdin"] = "open"
	} else if wait {
		waitMs = waitSeconds * 1000
	}
	q := url.Values{"waitMs": {strconv.Itoa(waitMs)}, "logs": {"text"}}
	var reply struct {
		processStatus
		Logs logPage
	}
	// The toolbox does not deduplicate process starts. Never retry this POST.
	if err := s.client.call(ctx, "POST", s.toolbox+"/processes", q, body, &reply, false); err != nil {
		return nil, err
	}
	if !apiID.MatchString(reply.ID) {
		return nil, errors.New("invalid sandbox process ID")
	}
	cmd := s.newCommand(argv, o, reply.ID, s.toolbox+"/processes/"+reply.ID)
	cmd.process = &toolboxProcess{cursor: "0"}
	if reply.State == "terminal" {
		cmd.process.terminal = &reply.processStatus
	} else if o.Stdin != "" {
		data := map[string]any{"data": o.Stdin, "eof": true}
		if err := s.client.call(ctx, "POST", cmd.path+"/stdin", nil, data, nil, false); err != nil && !hasStatus(err, 409) {
			cmd.abort(ctx)
			return nil, err
		}
	}
	if err := cmd.takeLogs(ctx, reply.Logs); err != nil {
		cmd.abort(ctx)
		return nil, err
	}
	return cmd, nil
}

func (c *Command) pollProcess(ctx context.Context, wait bool) error {
	q := url.Values{"cursor": {c.process.cursor}, "encoding": {"text"}}
	var page logPage
	err := c.box.client.call(ctx, "GET", c.path+"/logs", q, nil, &page, true)
	if hasStatus(err, 409) && c.process.cursor != "0" {
		// Our cursor fell off the ring. Cursor zero requests the oldest page left.
		q.Set("cursor", "0")
		err = c.box.client.call(ctx, "GET", c.path+"/logs", q, nil, &page, true)
		c.truncated = true
	}
	if err != nil {
		return err
	}
	if err = c.takeLogs(ctx, page); err != nil {
		return err
	}
	if wait && !page.EOF && len(page.Frames) == 0 {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(200 * time.Millisecond):
		}
	}
	return nil
}

func (c *Command) takeLogs(ctx context.Context, page logPage) error {
	p := c.process
	if page.EOF && p.terminal == nil {
		var status processStatus
		if err := c.box.client.call(ctx, "GET", c.path, nil, nil, &status, true); err != nil {
			return err
		}
		if status.State == "terminal" {
			p.terminal = &status
		}
	}
	if p.cursor == "0" && page.TruncatedHead {
		c.truncated = true
	}
	if page.NextCursor != "" {
		p.cursor = page.NextCursor
	}
	for _, frame := range page.Frames {
		switch frame.Channel {
		case "stdout":
			c.stdout.WriteString(frame.Data)
			if c.onStdout != nil {
				c.onStdout(frame.Data)
			}
		case "stderr":
			c.stderr.WriteString(frame.Data)
			if c.onStderr != nil {
				c.onStderr(frame.Data)
			}
		}
	}
	if !page.EOF || p.terminal == nil {
		return nil
	}
	status := p.terminal
	answer := commandAnswer{JobID: c.ID, ExitCode: status.ExitCode, State: "failed", Reason: status.Signal}
	if !status.StartedAt.IsZero() && !status.ExitedAt.IsZero() {
		answer.DurationSeconds = status.ExitedAt.Sub(status.StartedAt).Seconds()
	}
	switch {
	case status.Reason == "timed_out":
		answer.State, answer.Reason = "timedOut", "Timed out"
	case p.cancelled.Load():
		answer.State, answer.Reason = "cancelled", "Cancelled"
	case status.ExitCode != nil && *status.ExitCode == 0:
		answer.State = "succeeded"
	}
	return c.take(answer)
}

func (c *Command) stopProcess(ctx context.Context) error {
	if c.process.cancelled.Load() {
		return nil
	}
	body := map[string]any{"signal": "SIGTERM", "escalateAfterMs": 5000, "escalateTo": "SIGKILL"}
	err := c.box.client.call(ctx, "POST", c.path+"/signals", nil, body, nil, false)
	if hasStatus(err, 409) {
		// Already terminal. Collect any unread output.
		return nil
	}
	if err == nil {
		c.process.cancelled.Store(true)
	}
	return err
}

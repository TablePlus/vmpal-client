package vmpal

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"strings"
	"time"
)

// LifecyclePolicy changes just the supplied fields. IdleSeconds = -1 disables
// idle expiry. An action is "delete", or "stop" or "pause" for persistent disks.
// Set WakeOnRequest to a pointer to false to explicitly turn off automatic wake.
type LifecyclePolicy struct {
	LifetimeSeconds int    `json:"timeout_seconds,omitempty"`
	IdleSeconds     int    `json:"idle_expiry_seconds,omitempty"`
	OnTimeout       string `json:"on_timeout,omitempty"`
	OnIdleTimeout   string `json:"on_idle_timeout,omitempty"`
	WakeOnRequest   *bool  `json:"wake_on_request,omitempty"`
}

func (o CreateOptions) lifecyclePolicy() LifecyclePolicy {
	p := LifecyclePolicy{IdleSeconds: o.IdleSeconds, LifetimeSeconds: o.LifetimeSeconds, OnTimeout: o.OnTimeout, OnIdleTimeout: o.OnIdleTimeout}
	if o.WakeOnRequest {
		p.WakeOnRequest = &o.WakeOnRequest
	}
	return p
}

func (o CreateOptions) validateLifecycle(keyed bool) error {
	if !keyed && (o.Persistent || o.WakeOnRequest || o.OnTimeout != "" || o.OnIdleTimeout != "" || len(o.Volumes) > 0 || len(o.Env) > 0 || len(o.Labels) > 0 || o.User != "") {
		return errors.New("persistent disks, lifecycle settings, volumes, env, labels and user require VMPAL_V1_API_URL and VMPAL_API_KEY")
	}
	if !o.Persistent && o.WakeOnRequest {
		return errors.New("WakeOnRequest requires Persistent")
	}
	for _, action := range []string{o.OnTimeout, o.OnIdleTimeout} {
		switch action {
		case "", "delete":
		case "stop", "pause":
			if !o.Persistent {
				return errors.New("stop and pause require Persistent")
			}
			if action == "pause" && len(o.Volumes) > 0 {
				return errors.New("cannot pause a sandbox with a mounted volume")
			}
		default:
			return errors.New("expiry action must be delete, stop or pause")
		}
	}
	return validateMounts(o.Volumes)
}

func (s *Sandbox) checkLifecycle() error {
	if s.toolbox == "" {
		return errors.New("sandbox lifecycle requires a Linux image and a Settings or Fleet client key, not a VM clone or native connection")
	}
	return nil
}

// SetLifecycle changes time limits or wake behavior on a keyed Linux sandbox.
func (s *Sandbox) SetLifecycle(ctx context.Context, policy LifecyclePolicy) error {
	if err := s.checkLifecycle(); err != nil {
		return err
	}
	return s.call(ctx, "PATCH", "/lifecycle-policy", nil, policy, nil, false)
}

// ResetIdleTimer marks the sandbox active now.
func (s *Sandbox) ResetIdleTimer(ctx context.Context) error {
	if err := s.checkLifecycle(); err != nil {
		return err
	}
	return s.call(ctx, "POST", "/reset-idle-timer", nil, struct{}{}, nil, false)
}

// SetLabels replaces all labels. An empty map clears them.
func (s *Sandbox) SetLabels(ctx context.Context, labels map[string]string) error {
	if err := s.checkLifecycle(); err != nil {
		return err
	}
	if labels == nil {
		return errors.New("use an empty map to clear labels")
	}
	return s.call(ctx, "PUT", "/labels", nil, map[string]any{"labels": labels}, nil, false)
}

// Stop shuts down a persistent sandbox, keeping its disk.
func (s *Sandbox) Stop(ctx context.Context) error { return s.transition(ctx, "stop", "stopped") }

// Boot starts a stopped sandbox and waits for readiness. Start runs a command.
func (s *Sandbox) Boot(ctx context.Context) error { return s.transition(ctx, "start", "ready") }

// Restart cold boots a running sandbox.
func (s *Sandbox) Restart(ctx context.Context) error { return s.transition(ctx, "restart", "ready") }

// Pause freezes a running sandbox without detaching its memory.
func (s *Sandbox) Pause(ctx context.Context) error { return s.transition(ctx, "pause", "paused") }

// Resume unfreezes a paused sandbox.
func (s *Sandbox) Resume(ctx context.Context) error { return s.transition(ctx, "resume", "ready") }

// The server owns accepted transitions. Cancellation stops waiting, never
// replays the action and never removes the existing disk.
func (s *Sandbox) transition(ctx context.Context, action, target string) error {
	if err := s.checkLifecycle(); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	var accepted struct{ ID string }
	if err := s.call(ctx, "POST", "/"+action, nil, struct{}{}, &accepted, false); err != nil {
		return err
	}
	if accepted.ID != s.ID {
		return errors.New("VMPal accepted a transition for a different sandbox")
	}
	return s.waitFor(ctx, target)
}

func (s *Sandbox) waitFor(ctx context.Context, target string) error {
	path, err := sandboxPath(s.ID)
	if err != nil {
		return err
	}
	wait := target
	if target == "ready" {
		wait = "running"
	}
	for {
		// Short long-polls also detect an operation that restored the old
		// state with an error, e.g. restart returning to running.
		poll := time.Second
		if target == "deleted" {
			poll = waitSeconds * time.Second
		}
		if deadline, ok := ctx.Deadline(); ok {
			poll = min(poll, time.Until(deadline))
		}
		info, err := s.client.fetchInfo(ctx, "GET", path, waitQuery(wait, poll), nil, true)
		if err != nil {
			return err
		}
		if info.ID != s.ID {
			return errors.New("VMPal returned a different sandbox ID")
		}
		if target == "deleted" {
			// Both deleting and deleted map to State "deleted". Fleet marks
			// unreachable sandboxes lost and reclaims them on reconnect.
			switch cmp.Or(info.Status, info.State) {
			case "deleted", "lost":
				return nil
			case "deleting":
				// A failed startup can retain its error while the disk detaches.
			default:
				return &SandboxError{Message: cmp.Or(info.Error, "VMPal could not confirm deletion.")}
			}
		} else if info.Error != "" {
			return &SandboxError{Message: info.Error}
		} else if info.State == target {
			return nil
		} else if info.State != "creating" && info.State != "pausing" && info.State != "stopping" {
			return &SandboxError{Message: fmt.Sprintf("expected sandbox state %s, got %s", target, info.State)}
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(50 * time.Millisecond):
		}
	}
}

// Fork creates an independent persistent disk, without memory, volumes or
// secrets. The child of a stopped or paused parent stays stopped. The child
// of a running parent is ready on return. Delete the child when finished.
func (s *Sandbox) Fork(ctx context.Context, name ...string) (*Sandbox, error) {
	if err := s.checkLifecycle(); err != nil {
		return nil, err
	}
	if len(name) > 1 {
		return nil, errors.New("supply at most one fork name")
	}
	req := map[string]any{"memory": false}
	if len(name) == 1 {
		req["name"] = name[0]
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	var reply struct {
		ID, Status string
		Source     string `json:"forked_from"`
	}
	if err := s.call(ctx, "POST", "/fork", nil, req, &reply, false); err != nil {
		return nil, err
	}
	if !apiID.MatchString(reply.ID) || reply.ID == s.ID || reply.Source != s.ID || strings.HasPrefix(reply.ID, "vm_") {
		return nil, errors.New("invalid fork identity returned by VMPal")
	}
	child := s.client.sandbox(reply.ID, false)
	if reply.Status == "stopped" || reply.Status == "running" {
		return child, nil
	}
	if err := child.waitFor(ctx, "ready"); err != nil {
		cleanup, stop := context.WithTimeout(context.Background(), 10*time.Second)
		defer stop()
		return nil, errors.Join(err, child.Delete(cleanup))
	}
	return child, nil
}

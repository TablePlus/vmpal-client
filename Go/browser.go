package vmpal

import (
	"context"
	"errors"
	"regexp"
	"time"
)

// WebTerminalOptions configures a single-use, private shell link.
type WebTerminalOptions struct {
	TTL time.Duration // Whole seconds up to one hour. Zero defaults to ten minutes.
}

// WebTerminal creates a private browser link for one PTY on a keyed Linux
// sandbox. The shell starts when the link is opened. Keep the URL private.
func (s *Sandbox) WebTerminal(ctx context.Context, opts *WebTerminalOptions) (*LiveView, error) {
	if s.toolbox == "" {
		return nil, errors.New("use a Linux image with a Settings or Fleet key")
	}
	var ttl time.Duration
	if opts != nil {
		ttl = opts.TTL
	}
	link, _, err := s.browserLink(ctx, ttl, false)
	return link, err
}

type HandoffOptions struct {
	// OnLink must deliver the link privately and return promptly. An error
	// cancels the handoff without waiting for a human to take control.
	OnLink  func(*LiveView) error
	Timeout time.Duration // Whole seconds up to one hour. Zero defaults to ten minutes.
}

var handoffSession = regexp.MustCompile(`^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$`)

func (s *Sandbox) browserLink(ctx context.Context, ttl time.Duration, handoff bool) (*LiveView, string, error) {
	if !s.isDesktop() || !safeDesktopURL(s.client.URL) {
		return nil, "", errors.New("use a Settings or Fleet key with HTTPS or loopback HTTP")
	}
	if ttl == 0 {
		ttl = 10 * time.Minute
	}
	if ttl < time.Second || ttl > time.Hour || ttl%time.Second != 0 {
		return nil, "", errors.New("link lifetime must be 1–3600 whole seconds")
	}
	path, page, ops := "/terminal-token", "/terminal#", []string{"terminal:pty"}
	if handoff {
		path, page, ops = "/handoff", "/live#", []string{"live:view", "live:control", "live:handoff"}
	}
	var response struct {
		AccessToken
		Value   string `json:"access_token"`
		Session string `json:"session_id"`
	}
	err := s.client.credentialRequest(ctx, "POST", "/sandboxes/"+s.ID+path, nil, map[string]int{"ttl_seconds": int(ttl / time.Second)}, &response, "", nil)
	if err != nil {
		return nil, "", err
	}
	response.AccessToken.AccessToken = response.Value
	if handoff && !handoffSession.MatchString(response.Session) {
		return nil, "", errors.New("invalid VMPal handoff session")
	}
	if !s.validScopedToken(&response.AccessToken, ops, ttl) {
		if handoff {
			s.cancelHandoff(ctx, response.Session)
		}
		return nil, "", errors.New("invalid VMPal browser grant")
	}
	return &LiveView{URL: s.client.URL + page + s.ID + "/" + response.Value, ExpiresAt: response.ExpiresAt}, response.Session, nil
}

func (s *Sandbox) cancelHandoff(ctx context.Context, session string) {
	cleanup, stop := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
	defer stop()
	path := "/sandboxes/" + s.ID + "/handoff/" + session + "/cancel"
	_ = s.client.credentialRequest(cleanup, "POST", path, nil, nil, nil, "", nil)
}

// RequestHandoff waits for a human to take control and explicitly return it.
// Cancel ctx to stop waiting and revoke this handoff. A disconnected browser
// does not count as a return. Only a nil result confirms a completed handoff.
func (s *Sandbox) RequestHandoff(ctx context.Context, opts *HandoffOptions) error {
	if opts == nil || opts.OnLink == nil {
		return errors.New("provide OnLink to deliver the handoff link privately")
	}
	ttl := opts.Timeout
	if ttl == 0 {
		ttl = 10 * time.Minute
	}
	ctx, cancel := context.WithTimeout(ctx, ttl)
	defer cancel()
	link, session, err := s.browserLink(ctx, ttl, true)
	if err != nil {
		return err
	}
	path := "/sandboxes/" + s.ID + "/handoff/" + session + "/"
	completed := false
	defer func() {
		if !completed {
			s.cancelHandoff(ctx, session)
		}
	}()
	ctx, stop := context.WithDeadline(ctx, link.ExpiresAt)
	defer stop()
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := opts.OnLink(link); err != nil {
		return err
	}
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		var result struct {
			State string `json:"state"`
		}
		if err := s.client.credentialRequest(ctx, "POST", path+"status", nil, nil, &result, "", nil); err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		switch result.State {
		case "returned":
			completed = true
			return nil
		case "waiting", "controlling":
		default:
			return errors.New("handoff ended without a confirmed return")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(500 * time.Millisecond):
		}
	}
}

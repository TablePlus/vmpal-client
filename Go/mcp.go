package vmpal

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"
)

// MCPEndpointOptions restricts the credential for a sandbox's MCP tools.
type MCPEndpointOptions struct {
	TTL time.Duration // Whole seconds up to one hour. Zero defaults to one hour.
	// Nil grants both toolbox:exec and toolbox:fs for Linux images, or
	// desktop:view and desktop:input for clones. Use desktop:view alone for observation.
	Operations []string
}

// MCPEndpoint configures a Streamable HTTP client. Keep Headers private.
type MCPEndpoint struct {
	URL                string        `json:"url"`
	Headers            http.Header   `json:"-"`
	ExpiresAt          time.Time     `json:"expires_at"`
	RecommendedTimeout time.Duration `json:"recommended_timeout"`
}

func (MCPEndpoint) String() string     { return "vmpal.MCPEndpoint{redacted}" }
func (e MCPEndpoint) GoString() string { return e.String() }

var mcpBearer = regexp.MustCompile(`^vmpal_sb_[A-Za-z0-9_.-]+$`)

var desktopID = regexp.MustCompile(`^vm_[a-fA-F0-9]{8}(-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$`)

func safeDesktopURL(address string) bool {
	if !validURL(address) {
		return false
	}
	u, _ := url.Parse(address)
	return u.Scheme == "https" || strings.EqualFold(u.Hostname(), "localhost") || net.ParseIP(u.Hostname()).IsLoopback()
}

func (s *Sandbox) isDesktopClone() bool {
	return s.Computer.box != nil && s.toolbox == "" && s.client != nil && s.client.keyed && desktopID.MatchString(s.ID)
}

// MCPEndpoint issues a short-lived token for a running Linux image or VM clone.
// It does not connect to the endpoint or start a stopped sandbox.
func (s *Sandbox) MCPEndpoint(ctx context.Context, opts *MCPEndpointOptions) (*MCPEndpoint, error) {
	desktop := s.isDesktopClone()
	path := "/toolbox/" + url.PathEscape(s.ID)
	if !desktop && s.toolbox != path {
		return nil, errors.New("use a Linux image or VM clone with a Settings or Fleet key")
	}
	ttl := time.Hour
	ops := []string{"toolbox:exec", "toolbox:fs"}
	if desktop {
		ops = []string{"desktop:view", "desktop:input"}
	}
	if opts != nil {
		if opts.TTL != 0 {
			ttl = opts.TTL
		}
		if opts.Operations != nil {
			ops = slices.Clone(opts.Operations)
		}
	}
	if desktop || (s.isDesktop() && len(ops) > 0 && ops[0] == "desktop:view") {
		if !slices.Equal(ops, []string{"desktop:view"}) && !slices.Equal(ops, []string{"desktop:view", "desktop:input"}) {
			return nil, errors.New("choose desktop:view, optionally followed by desktop:input")
		}
	} else if !validMCPOperations(ops) {
		return nil, errors.New("choose toolbox:exec, toolbox:fs or both for MCP")
	}
	token, err := s.scopedToken(ctx, ttl, ops)
	if err != nil {
		return nil, err
	}
	return &MCPEndpoint{
		URL:                s.client.URL + path + "/mcp",
		Headers:            http.Header{"Authorization": {"Bearer " + token.AccessToken}},
		ExpiresAt:          token.ExpiresAt,
		RecommendedTimeout: 660 * time.Second,
	}, nil
}

// LiveViewOptions configures temporary browser access to one running desktop.
type LiveViewOptions struct {
	TTL     time.Duration // Whole seconds up to one hour. Zero defaults to ten minutes.
	Control bool          // Allow keyboard and pointer input. Defaults to view only.
}

// LiveView is a browser link. Its URL includes a private bearer in the fragment.
type LiveView struct {
	URL       string    `json:"-"`
	ExpiresAt time.Time `json:"expires_at"`
}

func (LiveView) String() string     { return "vmpal.LiveView{redacted}" }
func (v LiveView) GoString() string { return v.String() }

// LiveView issues a temporary browser link. Keep the URL private.
func (s *Sandbox) LiveView(ctx context.Context, opts *LiveViewOptions) (*LiveView, error) {
	if !s.isDesktop() {
		return nil, errors.New("use a Linux desktop or VM clone with a Settings or Fleet key")
	}
	ttl := 10 * time.Minute
	ops := []string{"live:view"}
	if opts != nil {
		if opts.TTL != 0 {
			ttl = opts.TTL
		}
		if opts.Control {
			ops = append(ops, "live:control")
		}
	}
	token, err := s.scopedToken(ctx, ttl, ops)
	if err != nil {
		return nil, err
	}
	return &LiveView{URL: s.client.URL + "/live#" + s.ID + "/" + token.AccessToken, ExpiresAt: token.ExpiresAt}, nil
}

func (s *Sandbox) scopedToken(ctx context.Context, ttl time.Duration, ops []string) (*AccessToken, error) {
	if ttl < time.Second || ttl > time.Hour || ttl%time.Second != 0 {
		return nil, errors.New("token TTL must be 1–3600 whole seconds")
	}
	var token *AccessToken
	var err error
	seconds := int(ttl / time.Second)
	if len(ops) > 0 && (ops[0] == "live:view" || ops[0] == "desktop:view") {
		token, err = s.issueToken(ctx, "/desktop-token", map[string]any{"ttl_seconds": seconds, "operations": ops})
	} else {
		token, err = s.CreateAccessToken(ctx, &AccessTokenOptions{TTLSeconds: seconds, Operations: ops, Ports: []int{}})
	}
	if err != nil {
		return nil, err
	}
	if !s.validScopedToken(token, ops, ttl) {
		return nil, errors.New("invalid VMPal token grant")
	}
	return token, nil
}

func (s *Sandbox) validScopedToken(token *AccessToken, ops []string, ttl time.Duration) bool {
	// A missing port list means unrestricted access. Never hand that grant to the agent.
	slices.Sort(ops)
	slices.Sort(token.Operations)
	now := time.Now()
	return token.TokenType == "Bearer" && mcpBearer.MatchString(token.AccessToken) && token.AccessToken != s.client.Key &&
		token.Ports != nil && len(token.Ports) == 0 && token.ExpiresAt.After(now) && !token.ExpiresAt.After(now.Add(ttl)) &&
		slices.Equal(ops, token.Operations)
}

func validMCPOperations(ops []string) bool {
	if len(ops) == 0 || len(ops) > 2 || len(ops) == 2 && ops[0] == ops[1] {
		return false
	}
	for _, op := range ops {
		if op != "toolbox:exec" && op != "toolbox:fs" {
			return false
		}
	}
	return true
}

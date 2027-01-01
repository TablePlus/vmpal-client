package vmpal

import (
	"context"
	"errors"
	"strconv"
	"time"
)

// SystemMetrics is one sample from the Linux guest. CPUUtilization is a fraction of all cores.
type SystemMetrics struct {
	Timestamp                          time.Time
	CPUCount                           int
	CPUUtilization                     float64
	MemoryUsageBytes, MemoryTotalBytes uint64
	DiskUsageBytes, DiskTotalBytes     uint64
}

func (s *Sandbox) Metrics(ctx context.Context) (*SystemMetrics, error) {
	if s.toolbox == "" {
		return nil, errors.New("metrics require a Linux image sandbox created with a Settings or Fleet key")
	}
	var sample SystemMetrics
	if err := s.client.call(ctx, "GET", s.toolbox+"/system/metrics", nil, nil, &sample, true); err != nil {
		return nil, err
	}
	return &sample, nil
}

// Ports manages HTTP previews for services in a Linux image sandbox.
type Ports struct{ box *Sandbox }

func (s *Sandbox) Ports() *Ports { return &Ports{s} }

type PreviewEndpoint struct {
	Port      int       `json:"port"`
	URL       string    `json:"url"`
	Public    bool      `json:"public"`
	CreatedAt time.Time `json:"created_at"`
}

// PreviewLink.Token authenticates requests in the x-daytona-preview-token header.
// A signed URL already includes access and should itself be kept private.
type PreviewLink struct {
	URL       string    `json:"url"`
	Token     string    `json:"token"`
	ExpiresAt time.Time `json:"expires_at"` // nonzero for signed links
}

func (PreviewLink) String() string     { return "vmpal.PreviewLink{redacted}" }
func (l PreviewLink) GoString() string { return l.String() }

type ExposePortOptions struct {
	Public bool `json:"public"`
}

type SignedPreviewLinkOptions struct {
	ExpiresIn time.Duration // Whole seconds from one second to seven days. Zero defaults to one minute.
}

func (p *Ports) request(ctx context.Context, method, suffix string, body, out any) error {
	if p.box.toolbox == "" {
		return errors.New("previews require a Linux image sandbox created with a Settings or Fleet key")
	}
	return p.box.call(ctx, method, suffix, nil, body, out, method == "GET")
}

func (p *Ports) port(ctx context.Context, method string, port int, suffix string, body, out any) error {
	if port < 1 || port > 65535 {
		return errors.New("port must be between 1 and 65535")
	}
	return p.request(ctx, method, "/ports/"+strconv.Itoa(port)+suffix, body, out)
}

// Expose opens a private endpoint by default, even if the port was previously public.
func (p *Ports) Expose(ctx context.Context, port int, opts *ExposePortOptions) (*PreviewEndpoint, error) {
	if opts == nil {
		opts = &ExposePortOptions{}
	}
	var result PreviewEndpoint
	if err := p.port(ctx, "PUT", port, "", opts, &result); err != nil {
		return nil, err
	}
	return &result, nil
}

func (p *Ports) Get(ctx context.Context, port int) (*PreviewEndpoint, error) {
	var result PreviewEndpoint
	if err := p.port(ctx, "GET", port, "", nil, &result); err != nil {
		return nil, err
	}
	return &result, nil
}

func (p *Ports) List(ctx context.Context) ([]PreviewEndpoint, error) {
	var page struct{ Ports []PreviewEndpoint }
	if err := p.request(ctx, "GET", "/ports", nil, &page); err != nil {
		return nil, err
	}
	return page.Ports, nil
}

// Unexpose removes a port mapping. RevokeSignedPreviewLinks separately to invalidate signed URLs.
func (p *Ports) Unexpose(ctx context.Context, port int) error {
	return p.port(ctx, "DELETE", port, "", nil, nil)
}

// PreviewLink creates a token for a single port. Existing public ports remain public.
func (p *Ports) PreviewLink(ctx context.Context, port int) (*PreviewLink, error) {
	var link PreviewLink
	if err := p.port(ctx, "POST", port, "/preview-url", nil, &link); err != nil {
		return nil, err
	}
	return &link, nil
}

func (p *Ports) SignedPreviewLink(ctx context.Context, port int, opts *SignedPreviewLinkOptions) (*PreviewLink, error) {
	ttl := time.Minute
	if opts != nil && opts.ExpiresIn != 0 {
		ttl = opts.ExpiresIn
	}
	if ttl < time.Second || ttl > 7*24*time.Hour || ttl%time.Second != 0 {
		return nil, errors.New("preview lifetime must be 1 to 604800 whole seconds")
	}
	var link PreviewLink
	if err := p.port(ctx, "POST", port, "/signed-preview-urls", map[string]int64{"expires_in_seconds": int64(ttl / time.Second)}, &link); err != nil {
		return nil, err
	}
	return &link, nil
}

// RevokeSignedPreviewLinks invalidates all signed URLs for this sandbox.
func (p *Ports) RevokeSignedPreviewLinks(ctx context.Context) error {
	return p.request(ctx, "POST", "/signed-preview-urls/revoke", nil, nil)
}

// ListListening reports TCP listeners, including services without preview mappings.
func (p *Ports) ListListening(ctx context.Context) ([]int, error) {
	var page struct{ Ports []int }
	if err := p.box.fileAPI(ctx, "GET", "/port", nil, nil, &page); err != nil {
		return nil, err
	}
	if page.Ports == nil {
		return nil, errors.New("invalid listening port list")
	}
	for _, port := range page.Ports {
		if port < 1 || port > 65535 {
			return nil, errors.New("invalid listening port")
		}
	}
	return page.Ports, nil
}

// IsInUse reports whether a TCP listener is running in the sandbox.
func (p *Ports) IsInUse(ctx context.Context, port int) (bool, error) {
	if port < 1 || port > 65535 {
		return false, errors.New("port must be between 1 and 65535")
	}
	var data struct{ IsInUse *bool }
	if err := p.box.fileAPI(ctx, "GET", "/port/"+strconv.Itoa(port)+"/in-use", nil, nil, &data); err != nil {
		return false, err
	}
	if data.IsInUse == nil {
		return false, errors.New("invalid listening port response")
	}
	return *data.IsInUse, nil
}

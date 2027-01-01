package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

// APIKeyInfo describes the current sandbox client without returning its key.
type APIKeyInfo struct {
	ID                 string     `json:"id"`
	Name               string     `json:"name"`
	KeyPrefix          string     `json:"key_prefix"`
	KeySuffix          string     `json:"key_suffix"`
	ProjectID          string     `json:"project_id"`
	ProjectPermissions []string   `json:"project_permissions"`
	CreatedAt          time.Time  `json:"created_at"`
	LastUsedAt         *time.Time `json:"last_used_at"`
	ExpiresAt          *time.Time `json:"expires_at"`
	Context            struct {
		ProjectName string `json:"project_name"`
		OrgID       string `json:"org_id"`
		OrgName     string `json:"org_name"`
	} `json:"context"`
}

type AccessTokenOptions struct {
	TTLSeconds int `json:"ttl_seconds,omitempty"` // 1–86400, zero defaults to one hour.
	// A nil slice allows all. An explicit empty slice allows none.
	Operations []string `json:"operations,omitzero"`
	Ports      []int    `json:"ports,omitzero"`
}

type AccessToken struct {
	AccessToken string    `json:"-"`
	TokenType   string    `json:"token_type"`
	ExpiresAt   time.Time `json:"expires_at"`
	Operations  []string  `json:"operations"`
	Ports       []int     `json:"ports"`
}

func (AccessToken) String() string     { return "vmpal.AccessToken{redacted}" }
func (t AccessToken) GoString() string { return t.String() }

// Never include a server error body or transport details that could echo credentials.
func (c *Client) credentialRequest(ctx context.Context, method, path string, query url.Values, body, out any, ifMatch string, tag *string) error {
	if !c.keyed {
		return errors.New("use a Settings or Fleet client key")
	}
	var payload []byte
	var err error
	if body != nil {
		payload, err = json.Marshal(body)
		if err != nil {
			return errors.New("invalid credential or policy request")
		}
	}
	ctx, cancel := context.WithTimeout(ctx, 85*time.Second)
	defer cancel()
	res, err := c.openConditional(ctx, method, path, query, payload, nil, ifMatch)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		var failure *SandboxError
		if errors.As(err, &failure) {
			message := fmt.Sprintf("VMPal credential or policy request failed (HTTP %d)", failure.Status)
			if failure.Status == 412 {
				message = "revision changed, read the resource again"
			}
			return &SandboxError{Status: failure.Status, Message: message}
		}
		return errors.New("VMPal credential or policy request failed")
	}
	defer res.Body.Close()
	if tag != nil {
		tags := res.Header.Values("ETag")
		if len(tags) != 1 || !revisionTag.MatchString(tags[0]) {
			return errors.New("invalid or missing VMPal ETag")
		}
		*tag = tags[0]
	}
	if out != nil && json.NewDecoder(io.LimitReader(res.Body, 4<<20)).Decode(out) != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return errors.New("invalid VMPal credential or policy response")
	}
	return nil
}

func (c *Client) CurrentAPIKey(ctx context.Context) (*APIKeyInfo, error) {
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	var info APIKeyInfo
	if err = client.credentialRequest(ctx, "GET", "/api-keys/current", nil, nil, &info, "", nil); err != nil {
		return nil, err
	}
	return &info, nil
}

func (s *Sandbox) policyRequest(ctx context.Context, method, suffix string, body, out any, opts *RevisionOptions, tag *string) error {
	if s.toolbox == "" {
		return errors.New("use a Linux image with a Settings or Fleet key")
	}
	path, err := sandboxPath(s.ID)
	if err != nil {
		return err
	}
	var match string
	if method == "PUT" {
		if opts == nil || !revisionTag.MatchString(opts.IfMatch) {
			return errors.New("read the resource first and supply its quoted ETag")
		}
		match = opts.IfMatch
	}
	return s.client.credentialRequest(ctx, method, path+suffix, nil, body, out, match, tag)
}

func (s *Sandbox) CreateAccessToken(ctx context.Context, opts *AccessTokenOptions) (*AccessToken, error) {
	if opts == nil {
		opts = &AccessTokenOptions{}
	}
	if opts.TTLSeconds < 0 || opts.TTLSeconds > 86400 || len(opts.Ports) > 128 {
		return nil, errors.New("use a TTL of 1–86400 seconds and at most 128 ports")
	}
	for _, port := range opts.Ports {
		if port < 1 || port > 65535 {
			return nil, errors.New("use a port between 1 and 65535")
		}
	}
	return s.issueToken(ctx, "/access-token", opts)
}

// Only desktop credentials and signing-key rotation also apply to VM clones.
func (s *Sandbox) tokenRequest(ctx context.Context, suffix string, body, out any) error {
	if suffix == "/desktop-token" && s.isDesktop() || suffix == "/signing-key/rotate" && s.isDesktopClone() {
		if !safeDesktopURL(s.client.URL) {
			return errors.New("use HTTPS or loopback HTTP for desktop access")
		}
		return s.client.credentialRequest(ctx, "POST", "/sandboxes/"+s.ID+suffix, nil, body, out, "", nil)
	}
	return s.policyRequest(ctx, "POST", suffix, body, out, nil, nil)
}

func (s *Sandbox) issueToken(ctx context.Context, suffix string, opts any) (*AccessToken, error) {
	var result struct {
		AccessToken
		Value string `json:"access_token"`
	}
	if err := s.tokenRequest(ctx, suffix, opts, &result); err != nil {
		return nil, err
	}
	if result.Value == "" {
		return nil, errors.New("VMPal returned no access token")
	}
	result.AccessToken.AccessToken = result.Value
	return &result.AccessToken, nil
}

// RotateSigningKey invalidates previously issued sandbox tokens.
func (s *Sandbox) RotateSigningKey(ctx context.Context) error {
	return s.tokenRequest(ctx, "/signing-key/rotate", nil, nil)
}

var revisionTag = regexp.MustCompile(`^"[\x21\x23-\x7e]+"$`)
var secretVariable = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]{0,127}$`)

// RevisionOptions must contain the quoted ETag read from the same resource.
type RevisionOptions struct{ IfMatch string }

type NetworkPolicy struct {
	BlockAll     bool     `json:"block_all"`
	AllowDomains []string `json:"allow_domains,omitzero"`
	AllowCIDRs   []string `json:"allow_cidrs,omitzero"`
}

type PolicyRevision struct {
	ETag            string `json:"-"`
	DesiredRevision int64  `json:"desired_revision"`
	AppliedRevision int64  `json:"applied_revision"`
	Status          string `json:"status"`
}

type NetworkPolicyState struct {
	PolicyRevision
	Desired *NetworkPolicy `json:"desired"`
	Applied *NetworkPolicy `json:"applied"`
}

type SecretBinding struct {
	Name string `json:"name"`
	Env  string `json:"env,omitempty"`
}

type SecretBindings struct {
	PolicyRevision
	Secrets  []string        `json:"secrets"`
	Bindings []SecretBinding `json:"bindings"`
}

func (s *Sandbox) networkPolicy(ctx context.Context, method string, body any, opts *RevisionOptions) (*NetworkPolicyState, error) {
	var state NetworkPolicyState
	if err := s.policyRequest(ctx, method, "/network-policy", body, &state, opts, &state.ETag); err != nil {
		return nil, err
	}
	return &state, nil
}

func (s *Sandbox) GetNetworkPolicy(ctx context.Context) (*NetworkPolicyState, error) {
	return s.networkPolicy(ctx, "GET", nil, nil)
}

func (s *Sandbox) UpdateNetworkPolicy(ctx context.Context, spec NetworkPolicy, opts *RevisionOptions) (*NetworkPolicyState, error) {
	return s.networkPolicy(ctx, "PUT", spec, opts)
}

// ResetNetworkPolicy restores default public internet access, preserving bindings.
func (s *Sandbox) ResetNetworkPolicy(ctx context.Context, opts *RevisionOptions) (*NetworkPolicyState, error) {
	return s.networkPolicy(ctx, "PUT", json.RawMessage("null"), opts)
}

func (s *Sandbox) secretBindings(ctx context.Context, method string, body any, opts *RevisionOptions) (*SecretBindings, error) {
	var state SecretBindings
	if err := s.policyRequest(ctx, method, "/secrets", body, &state, opts, &state.ETag); err != nil {
		return nil, err
	}
	return &state, nil
}

func (s *Sandbox) GetSecrets(ctx context.Context) (*SecretBindings, error) {
	return s.secretBindings(ctx, "GET", nil, nil)
}

// ReplaceSecrets replaces all bindings. An explicit empty slice detaches all.
func (s *Sandbox) ReplaceSecrets(ctx context.Context, names []string, opts *RevisionOptions) (*SecretBindings, error) {
	if names == nil {
		return nil, errors.New("use an empty slice to detach all secrets")
	}
	for _, name := range names {
		if !secretVariable.MatchString(name) {
			return nil, errSecretName
		}
	}
	return s.secretBindings(ctx, "PUT", map[string]any{"secrets": names}, opts)
}

// ReplaceSecretBindings additionally supports custom environment variable names.
func (s *Sandbox) ReplaceSecretBindings(ctx context.Context, bindings []SecretBinding, opts *RevisionOptions) (*SecretBindings, error) {
	if bindings == nil {
		return nil, errors.New("use an empty slice to detach all secrets")
	}
	for _, b := range bindings {
		if !secretVariable.MatchString(b.Name) || b.Env != "" && !secretVariable.MatchString(b.Env) {
			return nil, errSecretName
		}
	}
	return s.secretBindings(ctx, "PUT", map[string]any{"secrets": bindings}, opts)
}

var errSecretName = errors.New("use an environment variable name for the secret")

// ProjectSecret contains only metadata. Provision values locally on each computer.
type ProjectSecret struct {
	Name           string    `json:"name"`
	Kind           string    `json:"kind"`
	AllowedDomains []string  `json:"allowed_domains"`
	Description    string    `json:"description,omitempty"`
	CreatedAt      time.Time `json:"created_at"`
	UpdatedAt      time.Time `json:"updated_at"`
}

type ProjectSecretOptions struct {
	AllowedDomains []string `json:"allowed_domains"`
	Description    *string  `json:"description,omitempty"`
}

func (c *Client) localSettings() (*Client, error) {
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	u, err := url.Parse(client.URL)
	if err != nil || !client.keyed || u.Path != "" || !net.ParseIP(u.Hostname()).IsLoopback() {
		return nil, errors.New("use the local Settings URL with a numeric loopback address and its client key")
	}
	return client, nil
}

func (c *Client) ListProjectSecrets(ctx context.Context) ([]ProjectSecret, error) {
	client, err := c.localSettings()
	if err != nil {
		return nil, err
	}
	result := []ProjectSecret{}
	query := url.Values{}
	for {
		var page struct {
			Secrets []ProjectSecret `json:"secrets"`
			Next    *string         `json:"next_cursor"`
		}
		if err = client.credentialRequest(ctx, "GET", "/secrets", query, nil, &page, "", nil); err != nil {
			return nil, err
		}
		result = append(result, page.Secrets...)
		if page.Next == nil {
			return result, nil
		}
		if !secretVariable.MatchString(*page.Next) || *page.Next <= query.Get("cursor") {
			return nil, errors.New("invalid secret cursor")
		}
		query.Set("cursor", *page.Next)
	}
}

func (c *Client) projectSecret(ctx context.Context, method, name string, body, out any) error {
	if !secretVariable.MatchString(name) {
		return errSecretName
	}
	client, err := c.localSettings()
	if err != nil {
		return err
	}
	return client.credentialRequest(ctx, method, "/secrets/"+name, nil, body, out, "", nil)
}

func (c *Client) GetProjectSecret(ctx context.Context, name string) (*ProjectSecret, error) {
	var meta ProjectSecret
	if err := c.projectSecret(ctx, "GET", name, nil, &meta); err != nil {
		return nil, err
	}
	return &meta, nil
}

func (c *Client) SetProjectSecret(ctx context.Context, name, value string, opts *ProjectSecretOptions) (*ProjectSecret, error) {
	if opts == nil || len(opts.AllowedDomains) == 0 || value == "" || len(value) > 16384 || strings.ContainsAny(value, "\x00\r\n") || !utf8.ValidString(value) {
		return nil, errors.New("provide a single-line secret and at least one exact HTTPS domain")
	}
	for _, domain := range opts.AllowedDomains {
		if domain == "" || strings.Contains(domain, "*") {
			return nil, errors.New("provide exact HTTPS domains")
		}
	}
	body := struct {
		ProjectSecretOptions
		Value string `json:"value"`
	}{*opts, value}
	var meta ProjectSecret
	if err := c.projectSecret(ctx, "PUT", name, body, &meta); err != nil {
		return nil, err
	}
	return &meta, nil
}

func (c *Client) DeleteProjectSecret(ctx context.Context, name string) error {
	return c.projectSecret(ctx, "DELETE", name, nil, nil)
}

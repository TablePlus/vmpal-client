// Package vmpal runs commands in disposable sandboxes or directly on Fleet
// computers. The sandbox Client reads VMPAL_V1_API_URL and VMPAL_API_KEY
// or discovers the local engine. NewFleetClient requires a separate Fleet token.
package vmpal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// Client is safe for concurrent use. Set URL and Key together
// for a Settings or Fleet endpoint. An explicit URL ending in /v1 selects
// the native API. Set Socket alone to force local engine discovery.
// A zero Client checks the environment for each top-level operation.
// Returned sandboxes retain their original credentials or discovery socket.
// Do not change these fields or copy the client after the first request.
type Client struct {
	URL, Key, Socket string
	mu               sync.Mutex
	local            *Client // most recently selected discovery socket
	found            *endpoint
	builds           []BuildResult // Completed local builds, protected by mu.
	keyed            bool          // Settings or Fleet, set on the resolved copy only
}

type endpoint struct {
	URL string
	Key string
	API int
}

// SandboxError describes a refusal from the engine. Status is zero for a local failure.
type SandboxError struct {
	Status        int
	Message       string
	Code          string
	TraceID       string
	RetryAfter    time.Duration // Server hint. Zero also represents an absent header.
	HasRetryAfter bool
	Retryable     bool // An explicit, temporary refusal for lack of sandbox capacity.
}

func (e *SandboxError) Error() string { return e.Message }

// ErrNotRunning indicates that the local container engine could not be reached.
var ErrNotRunning = errors.New("VMPal is not running. Turn on Containers in Settings or run vmpal containers on.")

// Use direct connections. A sandbox key must never follow a redirect.
var transport = &http.Transport{
	DialContext:           (&net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
	ResponseHeaderTimeout: 85 * time.Second,
	TLSHandshakeTimeout:   15 * time.Second,
	DisableKeepAlives:     true,
	DisableCompression:    true,
}

// Keep one shared discovery cache for the current socket. If the caller switches
// sockets, existing handles still refresh credentials through their own socket.
func (c *Client) localClient(socket string) (*Client, error) {
	if socket == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return nil, err
		}
		socket = filepath.Join(home, ".vmpal", "docker.sock")
	}
	if !filepath.IsAbs(socket) && !strings.HasPrefix(socket, "@") {
		absolute, err := filepath.Abs(socket)
		if err != nil {
			return nil, err
		}
		socket = absolute
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.local == nil || c.local.Socket != socket {
		c.local = &Client{Socket: socket}
	}
	return c.local, nil
}

func discover(ctx context.Context, socket string) (*endpoint, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	unix := http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://localhost/_vmpal/sandbox-api", nil)
	if err != nil {
		return nil, err
	}
	res, err := unix.RoundTrip(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, ErrNotRunning
	}
	if res.StatusCode == http.StatusNotFound {
		res.Body.Close()
		return nil, &SandboxError{Status: 404, Message: "This VMPal has no sandbox API yet. Please update VMPal."}
	}
	if res.StatusCode != http.StatusOK {
		return nil, refusal(res)
	}
	defer res.Body.Close()
	var ep endpoint
	if err = json.NewDecoder(io.LimitReader(res.Body, 65536)).Decode(&ep); err != nil {
		return nil, fmt.Errorf("VMPal discovery: %w", err)
	}
	u, err := url.Parse(ep.URL)
	if err != nil || u.Scheme != "http" || !net.ParseIP(u.Hostname()).IsLoopback() || u.User != nil || u.Path != "/v1" || u.RawQuery != "" || u.Fragment != "" || ep.Key == "" || ep.API != 1 {
		return nil, errors.New("VMPal returned an invalid local sandbox endpoint")
	}
	return &ep, nil
}

// Resolve credentials as a pair once per sandbox. Its methods cannot switch
// hosts when the environment changes or a client key is refused.
func (c *Client) configured() (*Client, error) {
	if c.Socket != "" {
		if c.URL != "" || c.Key != "" {
			return nil, errors.New("set either Socket or URL and Key")
		}
		return c.localClient(c.Socket)
	}
	address, key := c.URL, c.Key
	u, k := "URL", "Key"
	fromEnv := address == "" && key == ""
	if fromEnv {
		u, k = "VMPAL_V1_API_URL", "VMPAL_API_KEY"
		address, key = os.Getenv(u), os.Getenv(k)
		if address == "" && key == "" {
			if os.Getenv("VMPAL_SANDBOX_URL") != "" || os.Getenv("VMPAL_SANDBOX_KEY") != "" {
				return nil, errors.New("VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY are no longer supported. Use VMPAL_V1_API_URL and VMPAL_API_KEY for Settings or Fleet, or VMPAL_SANDBOX_SOCKET for local discovery")
			}
			return c.localClient(os.Getenv("VMPAL_SANDBOX_SOCKET"))
		}
	}
	if address == "" || strings.TrimSpace(key) == "" {
		return nil, fmt.Errorf("set %s and %s together", u, k)
	}
	if !validURL(address) {
		return nil, fmt.Errorf("invalid %s", u)
	}
	address = strings.TrimRight(address, "/")
	// A client resolved from the environment remains keyed if reused internally.
	keyed := c.keyed || fromEnv || !strings.HasSuffix(address, "/v1")
	return &Client{URL: address, Key: key, keyed: keyed}, nil
}

func validURL(address string) bool {
	u, err := url.Parse(address)
	return err == nil && (u.Scheme == "http" || u.Scheme == "https") && u.Hostname() != "" &&
		u.User == nil && u.Port() != "0" && !strings.ContainsAny(address, " ?#\\")
}

func (c *Client) address(ctx context.Context, stale *endpoint) (*endpoint, error) {
	if c.URL != "" {
		return &endpoint{URL: c.URL, Key: c.Key}, nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.found == nil || c.found == stale {
		ep, err := discover(ctx, c.Socket)
		if err != nil {
			return nil, err
		}
		c.found = ep
	}
	return c.found, nil
}

func (c *Client) open(ctx context.Context, method, path string, q url.Values, payload []byte, stream io.Reader) (io.ReadCloser, error) {
	res, err := c.openResponse(ctx, method, path, q, payload, stream)
	if err != nil {
		return nil, err
	}
	return res.Body, nil
}

// Do not replay a streamed upload. Retrying a JSON create is safe only when
// the server refused authentication or the connection never opened.
func (c *Client) openResponse(ctx context.Context, method, path string, q url.Values, payload []byte, stream io.Reader) (*http.Response, error) {
	return c.openConditional(ctx, method, path, q, payload, stream, "")
}

func (c *Client) openConditional(ctx context.Context, method, path string, q url.Values, payload []byte, stream io.Reader, ifMatch string) (*http.Response, error) {
	ep, err := c.address(ctx, nil)
	if err != nil {
		return nil, err
	}
	if len(q) > 0 {
		path += "?" + q.Encode()
	}
	for attempt := 0; ; attempt++ {
		body := stream
		if payload != nil {
			body = bytes.NewReader(payload)
		}
		req, err := http.NewRequestWithContext(ctx, method, ep.URL+path, body)
		if err != nil {
			return nil, err
		}
		req.Header.Set("Authorization", "Bearer "+ep.Key)
		if method == "GET" && q.Get("follow") == "true" && strings.HasSuffix(req.URL.Path, "/logs") {
			req.Header.Set("Accept", "text/event-stream")
		}
		if ifMatch != "" {
			req.Header.Set("If-Match", ifMatch)
		}
		if payload != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		if stream != nil {
			req.Header.Set("Content-Type", "application/octet-stream")
			if upload, ok := stream.(*multipartUpload); ok {
				req.Header.Set("Content-Type", upload.contentType)
			} else if strings.HasSuffix(req.URL.Path, "/archive") || strings.HasSuffix(req.URL.Path, "/images/build") {
				req.Header.Set("Content-Type", "application/x-tar")
			}
		}
		sender := transport
		if method == "POST" && strings.HasSuffix(req.URL.Path, "/images/build") {
			// runFleetBuild sets the full deadline. A successful build can take several minutes.
			sender = transport.Clone()
			sender.ResponseHeaderTimeout = 0
		}
		res, err := sender.RoundTrip(req)
		var op *net.OpError
		refused := errors.As(err, &op) && op.Op == "dial"
		if attempt == 0 && stream == nil && ep.API == 1 && (refused || (res != nil && res.StatusCode == 401)) {
			fresh, lookupErr := c.address(ctx, ep)
			if lookupErr != nil || *fresh != *ep {
				if res != nil {
					res.Body.Close()
				}
				if lookupErr != nil {
					return nil, lookupErr
				}
				ep = fresh
				continue
			}
		}
		if err != nil {
			return nil, err
		}
		if res.StatusCode < 200 || res.StatusCode >= 300 {
			return nil, refusal(res)
		}
		return res, nil
	}
}

func (c *Client) call(ctx context.Context, method, path string, q url.Values, body, out any, retry bool) error {
	_, data, err := c.callRaw(ctx, method, path, q, body, retry)
	if err != nil || out == nil {
		return err
	}
	return json.Unmarshal(data, out)
}

func (c *Client) callRaw(ctx context.Context, method, path string, q url.Values, body any, retry bool) (int, []byte, error) {
	var payload []byte
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return 0, nil, err
		}
		payload = b
	}
	for {
		callCtx, cancel := context.WithTimeout(ctx, 85*time.Second)
		r, err := c.openResponse(callCtx, method, path, q, payload, nil)
		if err == nil {
			var data []byte
			data, err = io.ReadAll(r.Body)
			r.Body.Close()
			if err == nil {
				cancel()
				return r.StatusCode, data, nil
			}
		}
		cancel()
		if ctx.Err() != nil {
			return 0, nil, ctx.Err()
		}
		var netErr net.Error
		if !retry || !(errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.As(err, &netErr)) {
			return 0, nil, err
		}
		retry = false
	}
}

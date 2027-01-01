// Package vmpal runs commands in disposable sandboxes created from Linux images
// or existing VMs. A zero Client reads VMPAL_V1_API_URL and VMPAL_API_KEY,
// or discovers the local VMPal engine if both are unset.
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
	keyed            bool // Settings or Fleet, set on the resolved copy only
}

type endpoint struct {
	URL string
	Key string
	API int
}

// SandboxError describes a refusal from the engine. Status is zero for a local failure.
type SandboxError struct {
	Status  int
	Message string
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

func refusal(res *http.Response) error {
	defer res.Body.Close()
	var reply struct{ Message string }
	if json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&reply) != nil || reply.Message == "" {
		reply.Message = fmt.Sprintf("VMPal answered %d.", res.StatusCode)
	}
	return &SandboxError{Status: res.StatusCode, Message: reply.Message}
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
	if address == "" && key == "" {
		// Keep the same migration paths as the Python and TypeScript SDKs.
		for _, pair := range [][2]string{
			{"VMPAL_V1_API_URL", "VMPAL_API_KEY"},
			{"VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"},
			{"DAYTONA_V2_API_URL", "DAYTONA_API_KEY"},
		} {
			a, b := os.Getenv(pair[0]), os.Getenv(pair[1])
			if a == "" && b == "" {
				continue
			}
			if address != "" || key != "" {
				return nil, fmt.Errorf("use only one URL and key pair, found both %s and %s", u, pair[0])
			}
			u, k, address, key = pair[0], pair[1], a, b
		}
		if address == "" && key == "" {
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
	keyed := true
	switch u {
	case "URL":
		keyed = !strings.HasSuffix(address, "/v1")
	case "VMPAL_SANDBOX_URL":
		keyed = strings.HasSuffix(address, "/v1/sandbox")
	}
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
		if payload != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		if stream != nil {
			req.Header.Set("Content-Type", "application/octet-stream")
			if upload, ok := stream.(*multipartUpload); ok {
				req.Header.Set("Content-Type", upload.contentType)
			} else if strings.HasSuffix(req.URL.Path, "/archive") {
				req.Header.Set("Content-Type", "application/x-tar")
			}
		}
		res, err := transport.RoundTrip(req)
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
	var payload []byte
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		payload = b
	}
	for {
		callCtx, cancel := context.WithTimeout(ctx, 85*time.Second)
		r, err := c.open(callCtx, method, path, q, payload, nil)
		if err == nil {
			var data []byte
			data, err = io.ReadAll(r)
			r.Close()
			if err == nil {
				cancel()
				if out == nil {
					return nil
				}
				return json.Unmarshal(data, out)
			}
		}
		cancel()
		if ctx.Err() != nil {
			return ctx.Err()
		}
		var netErr net.Error
		if !retry || !(errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.As(err, &netErr)) {
			return err
		}
		retry = false
	}
}

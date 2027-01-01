package vmpal

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// Use errors.Is to classify a refusal, then errors.As to read its SandboxError.
// ErrCapacity also matches ErrRateLimit. Other rate limits do not match ErrCapacity.
var (
	ErrBadRequest         = errors.New("invalid sandbox request")
	ErrAuthentication     = errors.New("sandbox authentication required")
	ErrForbidden          = errors.New("sandbox access forbidden")
	ErrNotFound           = errors.New("sandbox resource not found")
	ErrConflict           = errors.New("sandbox request conflicts with current state")
	ErrRequestTimeout     = errors.New("sandbox request timed out")
	ErrRateLimit          = errors.New("sandbox request limit exceeded")
	ErrCapacity           = errors.New("no sandbox capacity available")
	ErrServiceUnavailable = errors.New("sandbox service unavailable")
)

func (e *SandboxError) Is(target error) bool {
	switch e.Status {
	case 400, 422:
		return target == ErrBadRequest
	case 401:
		return target == ErrAuthentication
	case 403:
		return target == ErrForbidden
	case 404:
		return target == ErrNotFound
	case 408, 504:
		return target == ErrRequestTimeout
	case 409:
		return target == ErrConflict
	case 429:
		return target == ErrRateLimit || (target == ErrCapacity && e.Retryable)
	case 503:
		return target == ErrServiceUnavailable
	}
	return false
}

func retryAfter(header string) (time.Duration, bool) {
	header = strings.TrimSpace(header)
	if header == "" {
		return 0, false
	}
	if strings.Trim(header, "0123456789") == "" {
		n, err := strconv.ParseUint(header, 10, 64)
		if err != nil || n > uint64((1<<63-1)/time.Second) {
			return 1<<63 - 1, true // Never wrap a large delay into a short one.
		}
		return time.Duration(n) * time.Second, true
	}
	if at, err := http.ParseTime(header); err == nil {
		return max(time.Until(at), 0), true
	}
	return 0, false
}

func capacityRefusal(code, message string, retryable json.RawMessage) bool {
	if code != "LIMIT_EXCEEDED" && code != "SANDBOX_CAPACITY_EXHAUSTED" {
		return false
	}
	if retryable != nil {
		return string(retryable) == "true"
	}
	if code == "SANDBOX_CAPACITY_EXHAUSTED" {
		return true
	}
	// Older hosts reused LIMIT_EXCEEDED for both slots and hard quotas.
	switch message {
	case "All sandbox slots are in use. Try again shortly.",
		"No sandbox capacity became available in time. Try again shortly.",
		"32 sandboxes run already, the most at once. Delete one first.":
		return true
	}
	return false
}

func refusal(res *http.Response) error {
	defer res.Body.Close()
	e := &SandboxError{Status: res.StatusCode, Message: fmt.Sprintf("VMPal answered %d.", res.StatusCode)}
	e.RetryAfter, e.HasRetryAfter = retryAfter(res.Header.Get("Retry-After"))
	var reply struct {
		Code      string          `json:"code"`
		Message   string          `json:"message"`
		TraceID   string          `json:"trace_id"`
		Retryable json.RawMessage `json:"retryable"`
	}
	const limit = 1 << 20
	data, err := io.ReadAll(io.LimitReader(res.Body, limit+1))
	if err == nil && len(data) <= limit && json.Unmarshal(data, &reply) == nil {
		if reply.Message != "" {
			e.Message = reply.Message
		}
		e.Code, e.TraceID = reply.Code, reply.TraceID
		e.Retryable = e.Status == http.StatusTooManyRequests && capacityRefusal(e.Code, e.Message, reply.Retryable)
	}
	return e
}

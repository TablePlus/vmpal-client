package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"time"
)

func (c *Client) validateCapacityRetry(budget time.Duration) error {
	if budget < 0 || (budget != 0 && !c.keyed) {
		return errors.New("CapacityRetry requires a positive duration and a Settings or Fleet key")
	}
	return nil
}

// The capacity window governs resubmission only. A request already sent may
// have created a sandbox, so keep its normal startup deadline and read its ID.
func (c *Client) submitCreate(ctx context.Context, route string, req any, budget time.Duration, retryTransport bool) (*Info, error) {
	if budget == 0 {
		return c.fetchInfo(ctx, "POST", route, nil, req, retryTransport)
	}
	if err := c.validateCapacityRetry(budget); err != nil {
		return nil, err
	}
	// Snapshot nested maps, slices and the idempotency key once.
	body, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	var until time.Time
	delay := time.Second
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		info, err := c.fetchInfo(ctx, "POST", route, nil, json.RawMessage(body), retryTransport)
		var refusal *SandboxError
		if !errors.Is(err, ErrCapacity) || !errors.As(err, &refusal) {
			return info, err
		}
		if until.IsZero() {
			until = time.Now().Add(budget)
			if deadline, ok := ctx.Deadline(); ok && deadline.Before(until) {
				until = deadline
			}
		}
		wait := delay
		if refusal.HasRetryAfter {
			wait = max(refusal.RetryAfter, 100*time.Millisecond)
		}
		if wait >= time.Until(until) {
			return nil, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(wait):
		}
		if !time.Now().Before(until) {
			return nil, err
		}
		retryTransport = false
		delay = min(delay*2, 8*time.Second)
	}
}

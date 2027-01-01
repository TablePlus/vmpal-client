package vmpal

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"sync"
	"time"
)

var (
	ErrPoolClosed = errors.New("sandbox pool is closed")
	ErrPoolFull   = errors.New("sandbox pool already has 32 pending requests")
	ErrPoolStale  = errors.New("two consecutive prewarmed sandboxes were unavailable")
)

// PoolStats is a snapshot of idle sandboxes, active factory calls and queued
// requests. A sandbox being checked by Acquire is no longer counted as ready.
type PoolStats struct {
	Ready, Creating, Waiting int
}

// Pool keeps a small reserve of unused sandboxes. The target is the size of
// the reserve, not a limit on running jobs. Every Acquire transfers ownership
// to the caller. There is deliberately no way to return a used sandbox.
type Pool struct {
	mu                           sync.Mutex
	factory                      func(context.Context) (*Sandbox, error)
	size                         int
	lifetime                     context.Context
	cancel                       context.CancelFunc
	closed                       bool
	changed                      chan struct{}
	ready                        []*Sandbox
	seen                         map[string]struct{} // Never hand out or delete the same ID twice.
	creating, checking, retiring int
	waiters                      []uint64
	nextTicket                   uint64
	createErr, cleanupErr        error
}

// NewPool prewarms size sandboxes in parallel (1–8, zero selects one).
// The factory must create a fresh sandbox on each call, be safe for concurrent
// calls and honor cancellation. The factory owns any resources it never returns.
// ctx bounds initial warmup. After startup, call Close to stop the pool,
// and Delete each acquired sandbox independently.
func NewPool(ctx context.Context, size int, factory func(context.Context) (*Sandbox, error)) (*Pool, error) {
	if size < 0 || size > 8 || factory == nil {
		return nil, errors.New("supply a sandbox factory and a pool size between 1 and 8 (0 selects 1)")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	lifetime, cancel := context.WithCancel(context.WithoutCancel(ctx))
	p := &Pool{
		factory: factory, size: max(1, size), lifetime: lifetime, cancel: cancel,
		changed: make(chan struct{}), seen: make(map[string]struct{}),
	}
	p.mu.Lock()
	p.fillLocked()
	for p.creating > 0 && p.createErr == nil && ctx.Err() == nil {
		p.waitLocked(ctx)
	}
	err := ctx.Err()
	if err == nil {
		err = p.createErr
	}
	p.mu.Unlock()
	if err != nil {
		cleanup := p.Close(ctx)
		if cleanup != nil && !errors.Is(cleanup, err) {
			return nil, errors.Join(err, cleanup)
		}
		return nil, err
	}
	return p, nil
}

func (p *Pool) signalLocked() {
	close(p.changed)
	p.changed = make(chan struct{})
}

func (p *Pool) waitLocked(ctx context.Context) {
	changed := p.changed
	p.mu.Unlock()
	select {
	case <-changed:
	case <-ctx.Done():
	}
	p.mu.Lock()
}

// Only warmup or explicit demand can start a new factory call. In particular,
// a factory failure cannot trigger a retry loop in the background.
func (p *Pool) fillLocked() {
	if p.closed || p.createErr != nil {
		return
	}
	for len(p.ready)+p.creating+p.checking+p.retiring < p.size {
		p.creating++
		go p.create()
	}
}

func (p *Pool) create() {
	box, err := p.factory(p.lifetime)
	p.mu.Lock()
	defer p.mu.Unlock()
	p.creating--
	if box != nil {
		if _, invalid := sandboxPath(box.ID); invalid != nil || box.client == nil {
			box, err = nil, errors.New("pool factory returned an invalid sandbox")
		} else if _, duplicate := p.seen[box.ID]; duplicate {
			box, err = nil, errors.New("pool factory reused a sandbox ID")
		} else {
			p.seen[box.ID] = struct{}{}
		}
	} else if err == nil {
		err = errors.New("pool factory returned no sandbox")
	}
	if p.closed || err != nil {
		if box != nil {
			p.discardLocked(box)
		}
		if !p.closed && p.createErr == nil {
			p.createErr = err
		}
	} else {
		p.ready = append(p.ready, box)
	}
	p.signalLocked()
}

func (p *Pool) discardLocked(box *Sandbox) {
	p.retiring++
	go func() {
		ctx, cancel := context.WithTimeout(context.WithoutCancel(p.lifetime), 10*time.Second)
		defer cancel()
		err := box.Delete(ctx)
		p.mu.Lock()
		defer p.mu.Unlock()
		p.retiring--
		if err != nil && p.cleanupErr == nil {
			p.cleanupErr = fmt.Errorf("delete unused sandbox %s: %w", box.ID, err)
		}
		p.signalLocked()
	}()
}

// Stats reports the pool's current state without contacting the server.
func (p *Pool) Stats() PoolStats {
	p.mu.Lock()
	defer p.mu.Unlock()
	return PoolStats{Ready: len(p.ready), Creating: p.creating, Waiting: len(p.waiters)}
}

func (p *Pool) take(ctx context.Context) (*Sandbox, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if p.closed {
		return nil, ErrPoolClosed
	}
	if len(p.waiters) >= 32 {
		return nil, ErrPoolFull
	}
	p.nextTicket++
	ticket := p.nextTicket
	p.waiters = append(p.waiters, ticket)
	defer func() {
		i := slices.Index(p.waiters, ticket)
		p.waiters = slices.Delete(p.waiters, i, i+1)
		p.signalLocked()
	}()
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if p.closed {
			return nil, ErrPoolClosed
		}
		if p.waiters[0] == ticket {
			if len(p.ready) > 0 {
				box := p.ready[0]
				p.ready = slices.Delete(p.ready, 0, 1)
				p.checking++
				return box, nil
			}
			if p.createErr != nil {
				err := p.createErr
				p.createErr = nil
				return nil, err
			}
			p.fillLocked()
		}
		p.waitLocked(ctx)
	}
}

// Acquire claims one fresh sandbox. Up to 32 callers may wait in FIFO order.
// A stale sandbox is discarded and retried once. If a refill failed, the next
// caller that finds the reserve empty gets the error. A later call can retry.
func (p *Pool) Acquire(ctx context.Context) (*Sandbox, error) {
	for range 2 {
		box, err := p.take(ctx)
		if err != nil {
			return nil, err
		}
		check, cancel := context.WithCancel(ctx)
		stop := context.AfterFunc(p.lifetime, cancel)
		info, err := box.Info(check)
		stop()
		cancel()

		// Commit the transfer under the same lock as Close. Any earlier
		// cancellation leaves the sandbox owned by the pool.
		p.mu.Lock()
		p.checking--
		stale := hasStatus(err, 404) || hasStatus(err, 410) || (err == nil && (info.ID != box.ID || info.State != "ready"))
		switch {
		case p.closed:
			p.discardLocked(box)
			err = ErrPoolClosed
		case stale:
			p.discardLocked(box)
			err = ctx.Err()
		case ctx.Err() != nil || err != nil:
			p.ready = append(p.ready, box)
			if ctx.Err() != nil {
				err = ctx.Err()
			}
		default:
			p.fillLocked()
		}
		p.signalLocked()
		p.mu.Unlock()
		if err != nil {
			return nil, err
		}
		if !stale {
			return box, nil
		}
	}
	return nil, ErrPoolStale
}

// Close cancels factory calls and deletes unused sandboxes, including late
// factory results. The caller still owns every successful Acquire. A deadline
// stops only the wait for cleanup. Close can be called again to await it.
func (p *Pool) Close(ctx context.Context) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if !p.closed {
		p.closed = true
		p.cancel()
		for _, box := range p.ready {
			p.discardLocked(box)
		}
		p.ready = nil
		p.signalLocked()
	}
	for p.creating+p.checking+p.retiring+len(p.waiters) > 0 {
		if err := ctx.Err(); err != nil {
			return err
		}
		p.waitLocked(ctx)
	}
	p.seen = nil
	return p.cleanupErr
}

package vmpal

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func ExampleNewPool() {
	ctx := context.Background()
	var client Client
	pool, err := NewPool(ctx, 2, func(createCtx context.Context) (*Sandbox, error) {
		return client.Create(createCtx, "alpine:3.24", nil)
	})
	if err != nil {
		log.Print(err)
		return
	}
	defer pool.Close(ctx)

	// Every job gets a fresh sandbox, even while the reserve refills.
	box, err := pool.Acquire(ctx)
	if err != nil {
		log.Print(err)
		return
	}
	defer box.Delete(ctx)
	result, err := box.Exec(ctx, []string{"uname", "-s"}, &ExecOptions{Check: true})
	if err != nil {
		log.Print(err)
		return
	}
	fmt.Print(result.Stdout)
}

type poolHost struct {
	client  *Client
	created atomic.Int32
	mu      sync.Mutex
	deleted map[string]int
}

func newPoolHost(t *testing.T, inspect func(http.ResponseWriter, *http.Request)) *poolHost {
	h := &poolHost{deleted: map[string]int{}}
	mux := http.NewServeMux()
	if inspect == nil {
		inspect = func(w http.ResponseWriter, r *http.Request) {
			fmt.Fprintf(w, `{"id":%q,"state":"ready"}`, r.PathValue("id"))
		}
	}
	mux.HandleFunc("GET /v1/sandboxes/{id}", inspect)
	mux.HandleFunc("DELETE /v1/sandboxes/{id}", func(w http.ResponseWriter, r *http.Request) {
		h.mu.Lock()
		defer h.mu.Unlock()
		h.deleted[r.PathValue("id")]++
		w.WriteHeader(204)
	})
	server := httptest.NewServer(mux)
	t.Cleanup(server.Close)
	h.client = &Client{URL: server.URL + "/v1", Key: "local"}
	return h
}

func (h *poolHost) create(context.Context) (*Sandbox, error) {
	return h.client.sandbox(fmt.Sprintf("box%d", h.created.Add(1)), false), nil
}

func (h *poolHost) deletions(id string) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.deleted[id]
}

func awaitPool(t *testing.T, condition func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for !condition() {
		if time.Now().After(deadline) {
			t.Fatal("pool did not reach expected state")
		}
		time.Sleep(time.Millisecond)
	}
}

func TestPoolConcurrentOwnership(t *testing.T) {
	h := newPoolHost(t, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	p, err := NewPool(ctx, 3, h.create)
	if err != nil {
		t.Fatal(err)
	}
	if p.Stats().Ready != 3 {
		t.Fatal(p.Stats())
	}
	const jobs = 16
	boxes := make(chan *Sandbox, jobs)
	for range jobs {
		go func() {
			box, err := p.Acquire(ctx)
			if err != nil {
				t.Error(err)
			}
			boxes <- box
		}()
	}
	owned := map[string]*Sandbox{}
	for range jobs {
		box := <-boxes
		if box == nil || owned[box.ID] != nil {
			t.Fatalf("invalid or reused sandbox: %+v", box)
		}
		owned[box.ID] = box
	}
	awaitPool(t, func() bool { return p.Stats() == (PoolStats{Ready: 3}) })
	if err := p.Close(ctx); err != nil {
		t.Fatal(err)
	}
	if h.created.Load() != jobs+3 {
		t.Fatal(h.created.Load())
	}
	for i := 1; i <= jobs+3; i++ {
		id := fmt.Sprintf("box%d", i)
		if box := owned[id]; box != nil {
			if h.deletions(id) != 0 {
				t.Fatal("pool deleted caller's sandbox", id)
			}
			if err := box.Delete(ctx); err != nil {
				t.Fatal(err)
			}
		}
		if h.deletions(id) != 1 {
			t.Fatal("leak or duplicate deletion", id)
		}
	}
	if _, err := p.Acquire(ctx); !errors.Is(err, ErrPoolClosed) {
		t.Fatal(err)
	}
}

func TestConcurrentClientPools(t *testing.T) {
	// Both hosts use the same sandbox IDs. Refills, checks and cleanup must
	// use the credentials and route of the factory's explicit client.
	for label, prefix := range map[string]string{"settings": "", "fleet": "/v1/sandbox"} {
		t.Run(label, func(t *testing.T) {
			t.Parallel()
			var creates, deletes atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer "+label {
					t.Error("wrong client credential")
				}
				switch r.Method + " " + r.URL.Path {
				case "POST " + prefix + "/sandboxes":
					fmt.Fprintf(w, `{"id":"box%d","status":"running"}`, creates.Add(1))
				case "GET " + prefix + "/sandboxes/box1":
					fmt.Fprint(w, `{"id":"box1","status":"running"}`)
				case "DELETE " + prefix + "/sandboxes/box1", "DELETE " + prefix + "/sandboxes/box2":
					deletes.Add(1)
					w.WriteHeader(204)
				default:
					t.Error("unexpected pool request", r.Method, r.URL)
					w.WriteHeader(400)
				}
			}))
			defer server.Close()
			c := &Client{URL: server.URL + prefix, Key: label}
			pool, err := NewPool(t.Context(), 1, func(ctx context.Context) (*Sandbox, error) {
				return c.Create(ctx, "alpine", nil)
			})
			if err != nil {
				t.Fatal(err)
			}
			defer pool.Close(t.Context())
			box, err := pool.Acquire(t.Context())
			if err != nil || box.client.URL != c.URL || box.client.Key != c.Key {
				t.Fatal("acquired from wrong client", err)
			}
			awaitPool(t, func() bool { return pool.Stats().Ready == 1 })
			if err := pool.Close(t.Context()); err != nil || creates.Load() != 2 || deletes.Load() != 1 {
				t.Fatal("pool refill or cleanup failed", err)
			}
			if err := box.Delete(t.Context()); err != nil || deletes.Load() != 2 {
				t.Fatal("caller cleanup failed", err)
			}
		})
	}
}

func TestPoolWarmupAndRefillFailures(t *testing.T) {
	h := newPoolHost(t, nil)
	ctx := t.Context()
	for _, n := range []int{-1, 9} {
		if _, err := NewPool(ctx, n, h.create); err == nil {
			t.Fatal("accepted invalid pool size")
		}
	}
	if _, err := NewPool(ctx, 1, nil); err == nil {
		t.Fatal("accepted nil factory")
	}
	refusal := errors.New("host full")
	var attempts atomic.Int32
	failSecond := func(ctx context.Context) (*Sandbox, error) {
		if attempts.Add(1) == 2 {
			return nil, refusal
		}
		return h.create(ctx)
	}
	if _, err := NewPool(ctx, 2, failSecond); !errors.Is(err, refusal) || h.deletions("box1") != 1 {
		t.Fatalf("warmup error %v or leaked first sandbox", err)
	}
	attempts.Store(0)
	p, err := NewPool(ctx, 0, failSecond)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close(ctx)
	box, err := p.Acquire(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer box.Delete(ctx)
	if _, err := p.Acquire(ctx); !errors.Is(err, refusal) || attempts.Load() != 2 {
		t.Fatalf("expected failure without background retries: %v, %d calls", err, attempts.Load())
	}
	next, err := p.Acquire(ctx)
	if err != nil || next.ID == box.ID {
		t.Fatalf("fresh sandbox after error: %v %v", next, err)
	}
	defer next.Delete(ctx)
}

func TestPoolRejectsReusedSandbox(t *testing.T) {
	h := newPoolHost(t, nil)
	box, _ := h.create(t.Context())
	p, err := NewPool(t.Context(), 1, func(context.Context) (*Sandbox, error) { return box, nil })
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.Acquire(t.Context()); err != nil {
		t.Fatal(err)
	}
	if _, err := p.Acquire(t.Context()); err == nil {
		t.Fatal("reused acquired sandbox")
	}
	if err := p.Close(t.Context()); err != nil || h.deletions(box.ID) != 0 {
		t.Fatal("pool deleted caller's sandbox", err)
	}
	defer box.Delete(t.Context())
}

func TestPoolStaleRetry(t *testing.T) {
	for _, renew := range []bool{true, false} {
		h := newPoolHost(t, func(w http.ResponseWriter, r *http.Request) {
			if r.PathValue("id") == "box1" {
				w.WriteHeader(404)
				return
			}
			if !renew {
				fmt.Fprint(w, `{"id":"box2","state":"deleted"}`)
				return
			}
			fmt.Fprint(w, `{"id":"box2","state":"ready"}`)
		})
		p, err := NewPool(t.Context(), 1, h.create)
		if err != nil {
			t.Fatal(err)
		}
		box, err := p.Acquire(t.Context())
		if renew {
			if err != nil || box.ID != "box2" {
				t.Fatalf("replacement %v %v", box, err)
			}
			defer box.Delete(t.Context())
		} else if !errors.Is(err, ErrPoolStale) || h.created.Load() != 2 {
			t.Fatalf("expected one retry, got %v and %d calls", err, h.created.Load())
		}
		if err := p.Close(t.Context()); err != nil || h.deletions("box1") != 1 {
			t.Fatal("stale cleanup", err)
		}
	}
}

func TestPoolQueueAndLateCreate(t *testing.T) {
	h := newPoolHost(t, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	release := make(chan struct{})
	p, err := NewPool(ctx, 1, func(ctx context.Context) (*Sandbox, error) {
		if h.created.Load() > 0 {
			<-ctx.Done()
			<-release // The host accepted before cancellation and responds late.
		}
		return h.create(ctx)
	})
	if err != nil {
		t.Fatal(err)
	}
	first, err := p.Acquire(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer first.Delete(ctx)
	results := make(chan error, 32)
	wait := func(ctx context.Context) { _, err := p.Acquire(ctx); results <- err }
	waiting, stop := context.WithCancel(ctx)
	defer stop()
	go wait(waiting)
	awaitPool(t, func() bool { return p.Stats().Waiting == 1 })
	for range 31 {
		go wait(ctx)
	}
	awaitPool(t, func() bool { return p.Stats() == (PoolStats{Creating: 1, Waiting: 32}) })
	if _, err = p.Acquire(ctx); !errors.Is(err, ErrPoolFull) {
		t.Fatal(err)
	}
	stop()
	if err := <-results; !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if err := p.Close(waiting); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	close(release)
	if err := p.Close(ctx); err != nil {
		t.Fatal(err)
	}
	for range 31 {
		if err := <-results; !errors.Is(err, ErrPoolClosed) {
			t.Fatal(err)
		}
	}
	if h.deletions("box1") != 0 || h.deletions("box2") != 1 {
		t.Fatal("incorrect ownership after late create")
	}
}

func TestPoolCloseDuringHealthCheck(t *testing.T) {
	checking := make(chan struct{})
	h := newPoolHost(t, func(w http.ResponseWriter, r *http.Request) {
		close(checking)
		<-r.Context().Done()
	})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	p, err := NewPool(ctx, 1, h.create)
	if err != nil {
		t.Fatal(err)
	}
	result := make(chan error, 1)
	go func() { _, err := p.Acquire(ctx); result <- err }()
	select {
	case <-checking:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	if err = p.Close(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-result; !errors.Is(err, ErrPoolClosed) || h.deletions("box1") != 1 {
		t.Fatal("health check race", err)
	}
}

func TestPoolCancelledWarmup(t *testing.T) {
	h := newPoolHost(t, nil)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	_, err := NewPool(ctx, 1, func(create context.Context) (*Sandbox, error) {
		cancel()
		<-create.Done()
		return h.create(create)
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	awaitPool(t, func() bool { return h.deletions("box1") == 1 })
}

func TestPoolCancelledHealthCheck(t *testing.T) {
	var first atomic.Bool
	check, cancel := context.WithCancel(t.Context())
	defer cancel()
	h := newPoolHost(t, func(w http.ResponseWriter, r *http.Request) {
		if !first.Swap(true) {
			cancel()
			<-r.Context().Done()
			return
		}
		fmt.Fprintf(w, `{"id":%q,"state":"ready"}`, r.PathValue("id"))
	})
	p, err := NewPool(t.Context(), 1, h.create)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close(t.Context())
	if _, err = p.Acquire(check); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if p.Stats().Ready != 1 || h.created.Load() != 1 {
		t.Fatal("cancelled acquisition depleted the reserve")
	}
	box, err := p.Acquire(t.Context())
	if err != nil || box.ID != "box1" {
		t.Fatalf("reservation was lost: %v, %v", box, err)
	}
	defer box.Delete(t.Context())
}

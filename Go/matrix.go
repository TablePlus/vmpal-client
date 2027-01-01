package vmpal

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"
)

// MatrixTarget runs an argument vector on a fresh image or a disposable VM
// clone. VM source names, UUIDs and paths resolve on the selected computer.
type MatrixTarget struct {
	Name           string
	Image          string
	VM             string
	Computer       string
	SourceLocation string
	Command        []string // Overrides the shared argv for this target.
	Cwd            string   // An existing working directory in the guest.
}

type MatrixOptions struct {
	Parallelism    int // Default 3, maximum 16.
	TimeoutSeconds int // Per command. Defaults to 600.
}

type MatrixResult struct {
	Name      string
	SandboxID string
	Result    *Result
	Err       error // Startup, transport or cleanup failure. Nonzero exits are in Result.
}

func (r MatrixResult) OK() bool { return r.Err == nil && r.Result != nil && r.Result.OK }

// RunMatrix runs independent targets with bounded concurrency. Results retain
// input order. Every created sandbox is deleted even after cancellation.
func (c *Client) RunMatrix(ctx context.Context, command []string, targets []MatrixTarget, opts *MatrixOptions) ([]MatrixResult, error) {
	o := MatrixOptions{Parallelism: 3}
	if opts != nil {
		o = *opts
		if o.Parallelism == 0 {
			o.Parallelism = 3
		}
	}
	if o.Parallelism < 1 || o.Parallelism > 16 || o.TimeoutSeconds < 0 || len(targets) == 0 {
		return nil, errors.New("supply targets, 1 to 16 workers and a nonnegative timeout")
	}
	seen := map[string]bool{}
	for _, t := range targets {
		image := strings.TrimSpace(t.Image) != "" && t.VM == "" && t.Computer == "" && t.SourceLocation == ""
		clone := strings.TrimSpace(t.VM) != "" && t.Image == ""
		if strings.TrimSpace(t.Name) == "" || seen[t.Name] || (!image && !clone) {
			return nil, errors.New("each matrix target needs a unique name and exactly one image or VM; only VMs take a computer or source location")
		}
		seen[t.Name] = true
		cmd := command
		if t.Command != nil {
			cmd = t.Command
		}
		if len(cmd) == 0 || strings.TrimSpace(cmd[0]) == "" {
			return nil, fmt.Errorf("missing command for %q", t.Name)
		}
	}
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	out := make([]MatrixResult, len(targets))
	jobs := make(chan int)
	var wg sync.WaitGroup
	for range min(len(targets), o.Parallelism) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range jobs {
				out[i] = client.runTarget(ctx, command, targets[i], o.TimeoutSeconds)
			}
		}()
	}
	for i := range targets {
		jobs <- i
	}
	close(jobs)
	wg.Wait()
	return out, ctx.Err()
}

func (c *Client) runTarget(ctx context.Context, command []string, t MatrixTarget, timeout int) (row MatrixResult) {
	row.Name = t.Name
	if row.Err = ctx.Err(); row.Err != nil {
		return
	}
	var box *Sandbox
	if t.VM != "" {
		box, row.Err = c.CreateFromVM(ctx, t.VM, &CloneOptions{Computer: t.Computer, SourceLocation: t.SourceLocation})
	} else {
		box, row.Err = c.Create(ctx, t.Image, nil)
	}
	if box != nil {
		row.SandboxID = box.ID
		defer func() {
			cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
			defer cancel()
			if err := box.Delete(cleanup); err != nil {
				row.Err = errors.Join(row.Err, fmt.Errorf("delete %s: %w", box.ID, err))
			}
		}()
	}
	if row.Err != nil {
		return
	}
	if t.Command != nil {
		command = t.Command
	}
	row.Result, row.Err = box.Exec(ctx, command, &ExecOptions{Cwd: t.Cwd, TimeoutSeconds: timeout})
	return
}

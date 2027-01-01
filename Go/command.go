package vmpal

import (
	"context"
	"crypto/rand"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// ExecOptions configures a command. The defaults are the image's user, /workspace,
// a 600-second timeout and one MiB of retained output per stream.
type ExecOptions struct {
	Cwd            string            `json:"cwd,omitempty"`
	Env            map[string]string `json:"env,omitempty"`
	User           string            `json:"user,omitempty"`
	Stdin          string            `json:"stdin,omitempty"`
	TimeoutSeconds int               `json:"timeoutSeconds,omitempty"`
	OutputLimit    int               `json:"outputLimit,omitempty"`

	// Check returns a *CommandFailed alongside the result on an unsuccessful exit.
	Check bool `json:"-"`
	// These callbacks receive each chunk once, in order, as the caller reads
	// output. They run synchronously and must not call back into the command.
	OnStdout func(string) `json:"-"`
	OnStderr func(string) `json:"-"`
}

// Result describes how a sandbox command ended.
type Result struct {
	OK        bool    `json:"ok"`
	ExitCode  *int    `json:"exitCode"` // nil when the command didn't reach an exit status
	Stdout    string  `json:"stdout"`
	Stderr    string  `json:"stderr"`
	State     string  `json:"state"`
	Reason    string  `json:"reason"`
	Seconds   float64 `json:"seconds"`
	Truncated bool    `json:"truncated"` // some output was dropped before it was read
}

// CommandFailed reports an unsuccessful command run with Check enabled.
type CommandFailed struct {
	Command []string
	Result  *Result
}

func (e *CommandFailed) Error() string {
	reason := e.Result.Reason
	if reason == "" {
		reason = e.Result.State
		if e.Result.ExitCode != nil {
			reason = fmt.Sprintf("exit status %d", *e.Result.ExitCode)
		}
	}
	message := fmt.Sprintf("%.200s: %s", strings.Join(e.Command, " "), reason)
	if tail := strings.TrimSpace(e.Result.Stderr); tail != "" {
		start := len(tail)
		for i := 0; i < 2000 && start > 0; i++ {
			_, size := utf8.DecodeLastRuneInString(tail[:start])
			start -= size
		}
		message += "\n" + tail[start:]
	}
	return message
}

type commandAnswer struct {
	JobID           string  `json:"jobId"`
	State           string  `json:"state"`
	ExitCode        *int    `json:"exitCode"`
	Reason          string  `json:"reason"`
	DurationSeconds float64 `json:"durationSeconds"`
	Stdout          string  `json:"stdout"`
	Stderr          string  `json:"stderr"`
	StdoutOffset    *int64  `json:"stdoutOffset"`
	StderrOffset    *int64  `json:"stderrOffset"`
	StdoutSkipped   int64   `json:"stdoutSkipped"`
	StderrSkipped   int64   `json:"stderrSkipped"`
}

// Command tracks a job started by Sandbox.Start. Multiple callers can wait
// for its result or cancel it while another caller waits.
type Command struct {
	process            *toolboxProcess
	ID                 string
	box                *Sandbox
	path               string
	args               []string
	check              bool
	onStdout, onStderr func(string)

	// Serialize readers of the two offsets, but let a cancel request through
	// even while another goroutine is waiting on a long poll.
	reading                    chan struct{}
	done                       chan struct{}
	stdout, stderr             strings.Builder
	stdoutOffset, stderrOffset int64
	truncated                  bool
	result                     *Result
}

// Exec runs a program and its arguments. For shell syntax, pass []string{"sh", "-c", script}.
// If the context ends while waiting, Exec asks VMPal to cancel the job.
func (s *Sandbox) Exec(ctx context.Context, command []string, opts *ExecOptions) (*Result, error) {
	wait := ctx.Done() == nil && (opts == nil || (opts.OnStdout == nil && opts.OnStderr == nil))
	cmd, err := s.start(ctx, command, opts, wait)
	if err != nil {
		return nil, err
	}
	result, err := cmd.Wait(ctx)
	if err != nil && result == nil {
		cmd.abort(ctx)
	}
	return result, err
}

func (c *Command) abort(ctx context.Context) {
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
	defer cancel()
	_ = c.requestCancel(cleanup)
}

// Start submits the command and returns without waiting for it to finish.
// The context controls submission only. Use Command.Cancel to stop the job.
func (s *Sandbox) Start(ctx context.Context, command []string, opts *ExecOptions) (*Command, error) {
	return s.start(ctx, command, opts, false)
}

func (s *Sandbox) start(ctx context.Context, command []string, opts *ExecOptions, wait bool) (*Command, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(command) == 0 {
		return nil, &SandboxError{Message: "A command needs a program."}
	}
	// Keep the key in the request so a dropped response cannot run the command twice.
	request := struct {
		ExecOptions
		Command        []string `json:"command"`
		IdempotencyKey string   `json:"idempotencyKey"`
	}{Command: command, IdempotencyKey: rand.Text()}
	if opts != nil {
		request.ExecOptions = *opts
	}
	if request.TimeoutSeconds == 0 {
		request.TimeoutSeconds = 600
	}
	if s.toolbox != "" {
		return s.startProcess(ctx, command, request.ExecOptions, wait)
	}
	q := url.Values{}
	if wait {
		q.Set("wait", strconv.Itoa(waitSeconds))
	}
	var a commandAnswer
	if err := s.call(ctx, http.MethodPost, "/exec", q, request, &a, true); err != nil {
		return nil, err
	}
	if a.JobID == "" || a.JobID == "." || a.JobID == ".." || strings.ContainsAny(a.JobID, "/\r\n") {
		return nil, &SandboxError{Message: "VMPal returned an invalid job ID."}
	}
	c := s.newCommand(command, request.ExecOptions, a.JobID, "/exec/"+url.PathEscape(a.JobID))
	if err := c.take(a); err != nil {
		return nil, err
	}
	return c, nil
}

func (s *Sandbox) newCommand(command []string, o ExecOptions, id, path string) *Command {
	return &Command{
		ID: id, box: s, path: path,
		args: append([]string(nil), command...), check: o.Check,
		onStdout: o.OnStdout, onStderr: o.OnStderr,
		reading: make(chan struct{}, 1), done: make(chan struct{}),
	}
}

func (c *Command) take(a commandAnswer) error {
	if a.State == "" || (a.JobID != "" && a.JobID != c.ID) {
		return &SandboxError{Message: "VMPal returned an invalid command status."}
	}
	if a.StdoutOffset != nil {
		c.stdoutOffset = *a.StdoutOffset
	}
	if a.StderrOffset != nil {
		c.stderrOffset = *a.StderrOffset
	}
	c.truncated = c.truncated || a.StdoutSkipped > 0 || a.StderrSkipped > 0
	c.stdout.WriteString(a.Stdout)
	c.stderr.WriteString(a.Stderr)
	if a.Stdout != "" && c.onStdout != nil {
		c.onStdout(a.Stdout)
	}
	if a.Stderr != "" && c.onStderr != nil {
		c.onStderr(a.Stderr)
	}
	if a.State != "starting" && a.State != "running" {
		c.result = &Result{
			OK: a.State == "succeeded", State: a.State, ExitCode: a.ExitCode,
			Stdout: c.stdout.String(), Stderr: c.stderr.String(), Reason: a.Reason,
			Seconds: a.DurationSeconds, Truncated: c.truncated,
		}
		close(c.done)
	}
	return nil
}

func (c *Command) read(ctx context.Context, wait bool) (*Result, error) {
	select {
	case <-c.done:
		return c.result, nil
	default:
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if wait {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case c.reading <- struct{}{}:
		}
	} else {
		select {
		case c.reading <- struct{}{}:
		default:
			// Another caller is already reading the running job's output.
			return nil, nil
		}
	}
	defer func() { <-c.reading }()
	for c.result == nil {
		if c.process != nil {
			if err := c.pollProcess(ctx, wait); err != nil {
				return nil, err
			}
			if !wait {
				break
			}
			continue
		}
		q := url.Values{
			"stdout": {strconv.FormatInt(c.stdoutOffset, 10)},
			"stderr": {strconv.FormatInt(c.stderrOffset, 10)},
		}
		if wait {
			q.Set("wait", strconv.Itoa(waitSeconds))
		}
		var a commandAnswer
		if err := c.box.call(ctx, http.MethodGet, c.path, q, nil, &a, true); err != nil {
			return nil, err
		}
		if err := c.take(a); err != nil {
			return nil, err
		}
		if !wait {
			break
		}
	}
	return c.result, nil
}

// Running checks the job and collects any new output.
func (c *Command) Running(ctx context.Context) (bool, error) {
	result, err := c.read(ctx, false)
	return err == nil && result == nil, err
}

// Wait collects the command's output. If ctx expires, the job continues and
// Wait can be called again. A completed command keeps its final result.
func (c *Command) Wait(ctx context.Context) (*Result, error) {
	result, err := c.read(ctx, true)
	if err == nil && c.check && !result.OK {
		return result, &CommandFailed{Command: c.args, Result: result}
	}
	return result, err
}

func (c *Command) requestCancel(ctx context.Context) error {
	select {
	case <-c.done:
		return nil
	default:
		if c.process != nil {
			return c.stopProcess(ctx)
		}
		// The cancel response repeats old output. Read only new bytes via Wait.
		return c.box.call(ctx, http.MethodPost, c.path+"/cancel", nil, nil, nil, true)
	}
}

// Cancel requests termination, then waits for the final state and output.
func (c *Command) Cancel(ctx context.Context) (*Result, error) {
	if err := c.requestCancel(ctx); err != nil {
		return nil, err
	}
	return c.Wait(ctx)
}

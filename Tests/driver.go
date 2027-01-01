// Runs the native Go library for libraries.py, one JSON object per line.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sync"
	"time"

	vmpal "github.com/TablePlus/vmpal-client/Go"
)

var (
	client          vmpal.Client
	boxes, commands sync.Map
	output          = json.NewEncoder(os.Stdout)
	stdout          sync.Mutex
)

type request struct {
	X, Y, DeltaX, DeltaY                                  int
	Text, Key                                             string
	FromX, FromY, ToX, ToY                                int
	DurationMs                                            *int
	Role, Ref, Value                                      string
	Number                                                int `json:"id_"`
	Op, ID, Name, Image, VM, Box, Path, Archive, From, To string
	Command                                               json.RawMessage
	Options                                               json.RawMessage
	Data                                                  []byte
}

func (r request) run(ctx context.Context) (any, error) {
	if r.Options == nil {
		r.Options = json.RawMessage("{}")
	}
	switch r.Op {
	case "list":
		return client.List(ctx)
	case "create", "clone", "connect":
		var box *vmpal.Sandbox
		var err error
		if r.Op == "connect" {
			box, err = client.Connect(ctx, r.Name)
		} else if r.Op == "clone" {
			var opts struct {
				vmpal.CloneOptions
				AllowDomains, Secrets []string
				IdempotencyKey        string
			}
			if err = json.Unmarshal(r.Options, &opts); err != nil {
				return nil, err
			}
			opts.CloneOptions.IdempotencyKey = opts.IdempotencyKey
			opts.CloneOptions.AllowDomains, opts.CloneOptions.Secrets = opts.AllowDomains, opts.Secrets
			box, err = client.CreateFromVM(ctx, r.VM, &opts.CloneOptions)
		} else {
			var opts struct {
				vmpal.CreateOptions
				AllowDomains, Secrets []string
				IdempotencyKey        string
				Keep                  bool
				Timeout               float64
			}
			if err = json.Unmarshal(r.Options, &opts); err != nil {
				return nil, err
			}
			opts.CreateOptions.Timeout = time.Duration(opts.Timeout * float64(time.Second))
			opts.CreateOptions.Keep = opts.Keep
			opts.CreateOptions.IdempotencyKey = opts.IdempotencyKey
			opts.CreateOptions.AllowDomains, opts.CreateOptions.Secrets = opts.AllowDomains, opts.Secrets
			box, err = client.Create(ctx, r.Image, &opts.CreateOptions)
		}
		if err != nil {
			return nil, err
		}
		boxes.Store(box.ID, box)
		return box.ID, nil
	case "pack":
		f, err := os.Create(r.Archive)
		if err != nil {
			return nil, err
		}
		err = vmpal.Pack(f, r.From, r.Name)
		return nil, errors.Join(err, f.Close())
	case "unpack":
		f, err := os.Open(r.Archive)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		return nil, vmpal.Unpack(f, r.To)
	case "running", "wait", "cancel":
		c, ok := commands.Load(r.ID)
		if !ok {
			return nil, errors.New("unknown command")
		}
		cmd := c.(*vmpal.Command)
		if r.Op == "running" {
			return cmd.Running(ctx)
		}
		if r.Op == "cancel" {
			return cmd.Cancel(ctx)
		}
		return cmd.Wait(ctx)
	}
	b, ok := boxes.Load(r.Box)
	if !ok {
		return nil, errors.New("unknown sandbox")
	}
	box := b.(*vmpal.Sandbox)
	switch r.Op {
	case "screenshot":
		return box.Computer.Screenshot(ctx)
	case "tree":
		return box.Computer.Tree(ctx)
	case "display":
		return box.Computer.Display(ctx)
	case "windows":
		return box.Computer.Windows(ctx)
	case "find":
		return box.Computer.Find(ctx, &vmpal.FindOptions{Name: r.Name, Role: r.Role})
	case "position":
		return box.Computer.Position(ctx)
	case "clickElement":
		return nil, box.Computer.ClickElement(ctx, r.Ref)
	case "clickText":
		return nil, box.Computer.ClickText(ctx, r.Name)
	case "focus":
		return nil, box.Computer.Focus(ctx, r.Ref)
	case "setValue":
		return nil, box.Computer.SetValue(ctx, r.Ref, r.Value)
	case "drag":
		if r.DurationMs == nil {
			return nil, box.Computer.Drag(ctx, r.FromX, r.FromY, r.ToX, r.ToY)
		}
		return nil, box.Computer.Drag(ctx, r.FromX, r.FromY, r.ToX, r.ToY, time.Duration(*r.DurationMs)*time.Millisecond)
	case "holdKey":
		if r.DurationMs == nil {
			return nil, errors.New("missing durationMs")
		}
		return nil, box.Computer.HoldKey(ctx, r.Key, time.Duration(*r.DurationMs)*time.Millisecond)
	case "keyDown":
		return nil, box.Computer.KeyDown(ctx, r.Key)
	case "keyUp":
		return nil, box.Computer.KeyUp(ctx, r.Key)
	case "mouseDown":
		return nil, box.Computer.MouseDown(ctx)
	case "mouseUp":
		return nil, box.Computer.MouseUp(ctx)
	case "releaseInput":
		return nil, box.Computer.ReleaseInput(ctx)
	case "click":
		return nil, box.Computer.Click(ctx, r.X, r.Y)
	case "move":
		return nil, box.Computer.Move(ctx, r.X, r.Y)
	case "scroll":
		return nil, box.Computer.Scroll(ctx, r.X, r.Y, r.DeltaX, r.DeltaY)
	case "type":
		return nil, box.Computer.Type(ctx, r.Text)
	case "press":
		return nil, box.Computer.Press(ctx, r.Key)
	case "info":
		return box.Info(ctx)
	case "delete":
		return nil, box.Delete(ctx)
	case "read":
		return box.ReadFile(ctx, r.Path)
	case "write":
		return nil, box.WriteFile(ctx, r.Path, r.Data)
	case "upload":
		return nil, box.Upload(ctx, r.From, r.To)
	case "download":
		return nil, box.Download(ctx, r.From, r.To)
	case "start", "exec":
		var argv []string
		if err := json.Unmarshal(r.Command, &argv); err != nil {
			var shell string
			if err := json.Unmarshal(r.Command, &shell); err != nil {
				return nil, err
			}
			argv = []string{"sh", "-c", shell}
		}
		var opts struct {
			vmpal.ExecOptions
			Check, Stream bool
			Timeout       int
		}
		if err := json.Unmarshal(r.Options, &opts); err != nil {
			return nil, err
		}
		opts.ExecOptions.Check = opts.Check
		opts.TimeoutSeconds = opts.Timeout
		if r.Op == "start" {
			cmd, err := box.Start(ctx, argv, &opts.ExecOptions)
			if err != nil {
				return nil, err
			}
			commands.Store(cmd.ID, cmd)
			return cmd.ID, nil
		}
		if !opts.Stream {
			return box.Exec(ctx, argv, &opts.ExecOptions)
		}
		var pieces [][2]string
		opts.OnStdout = func(s string) { pieces = append(pieces, [2]string{"stdout", s}) }
		opts.OnStderr = func(s string) { pieces = append(pieces, [2]string{"stderr", s}) }
		result, err := box.Exec(ctx, argv, &opts.ExecOptions)
		return struct {
			*vmpal.Result
			Pieces [][2]string `json:"pieces"`
		}{result, pieces}, err
	}
	return nil, fmt.Errorf("unknown operation %q", r.Op)
}

func answer(r request) {
	value, err := r.run(context.Background())
	reply := map[string]any{"id": r.Number}
	if err != nil {
		reply["error"], reply["kind"], reply["status"] = err.Error(), "SandboxError", 0
		var api *vmpal.SandboxError
		var failed *vmpal.CommandFailed
		switch {
		case errors.As(err, &api):
			reply["status"] = api.Status
			if errors.Is(err, vmpal.ErrNotFound) {
				reply["kind"] = "NotFoundError"
			}
		case errors.As(err, &failed):
			reply["kind"], reply["result"] = "CommandFailed", failed.Result
		case errors.Is(err, vmpal.ErrNotRunning):
			reply["kind"] = "VMPalNotRunning"
		}
	} else {
		reply["value"] = value
	}
	stdout.Lock()
	defer stdout.Unlock()
	if err := output.Encode(reply); err != nil {
		panic(err)
	}
}

func main() {
	if err := output.Encode(map[string]int{"ready": os.Getpid()}); err != nil {
		panic(err)
	}
	input := json.NewDecoder(os.Stdin)
	for {
		var r request
		if input.Decode(&r) != nil || r.Op == "exit" {
			return
		}
		go answer(r)
	}
}

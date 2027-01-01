package vmpal

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"iter"
	"mime"
	"net"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// ProcessLogEvent carries a log Frame, a warning Message about missing
// output, the terminal State, or an explicit "eof". Resume after Cursor.
type ProcessLogEvent struct {
	Type, Cursor string
	Frame        *ProcessFrame
	State        *ProcessInfo
	Message      string
}

// StreamLogs follows a process, reconnecting up to twice after a dropped
// connection. Set Cursor and Encoding as for Logs and leave Limit at zero.
// Break the loop or cancel ctx to disconnect without stopping the process.
func (p *ProcessHandle) StreamLogs(ctx context.Context, opts *ProcessLogOptions) iter.Seq2[ProcessLogEvent, error] {
	var o ProcessLogOptions
	if opts != nil {
		o = *opts
	}
	if o.Cursor == "" {
		o.Cursor = "0"
	}
	if o.Encoding == "" {
		o.Encoding = "text"
	}
	return func(yield func(ProcessLogEvent, error) bool) {
		last, err := strconv.ParseUint(o.Cursor, 10, 63)
		if err != nil || o.Limit != 0 || (o.Encoding != "text" && o.Encoding != "base64") {
			yield(ProcessLogEvent{}, errors.New("invalid process stream options"))
			return
		}
		stream := processLogStream{last: last, yield: yield}
		for attempt := 0; ; attempt++ {
			if attempt > 0 {
				select {
				case <-ctx.Done():
					yield(ProcessLogEvent{}, ctx.Err())
					return
				case <-time.After(time.Duration(attempt) * 100 * time.Millisecond):
				}
			}
			err = stream.follow(ctx, p, o.Encoding)
			if err == nil {
				return
			}
			if ctx.Err() != nil {
				yield(ProcessLogEvent{}, ctx.Err())
				return
			}
			var network net.Error
			if attempt == 2 || !(errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, io.EOF) ||
				errors.As(err, &network) || hasStatus(err, 502) || hasStatus(err, 503) || hasStatus(err, 504)) {
				yield(ProcessLogEvent{}, err)
				return
			}
		}
	}
}

type processLogStream struct {
	last      uint64
	stateSent bool
	yield     func(ProcessLogEvent, error) bool
}

func (s *processLogStream) follow(ctx context.Context, p *ProcessHandle, encoding string) error {
	query := url.Values{"cursor": {strconv.FormatUint(s.last, 10)}, "follow": {"true"}, "encoding": {encoding}}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	response, err := p.box.client.openResponse(ctx, "GET", p.path+"/logs", query, nil, nil)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	kind, _, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || kind != "text/event-stream" {
		return errors.New("expected a process log stream")
	}
	const maxEvent = 1 << 20 // a JSON-escaped 64 KiB frame can exceed Scanner's default
	scanner := bufio.NewScanner(response.Body)
	scanner.Buffer(nil, maxEvent)
	var name, id string
	var data strings.Builder
	// The server sends heartbeats every 15 seconds. Time out only while
	// reading, so a slow consumer can still resume the same stream.
	for idle := time.AfterFunc(time.Minute, cancel); ; idle.Reset(time.Minute) {
		ok := scanner.Scan()
		if !idle.Stop() {
			return io.ErrUnexpectedEOF
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if !ok {
			if err := scanner.Err(); err != nil {
				return err
			}
			return io.ErrUnexpectedEOF
		}
		line := scanner.Text()
		if line != "" {
			field, value, _ := strings.Cut(line, ":")
			value = strings.TrimPrefix(value, " ")
			switch field {
			case "event":
				name = value
			case "id":
				id = value
			case "data":
				if data.Len()+len(value) >= maxEvent {
					return errors.New("process log event exceeds 1 MiB")
				}
				data.WriteString(value)
				data.WriteByte('\n')
			}
			continue
		}
		if name != "" || data.Len() != 0 {
			more, err := s.event(ctx, p.ID, name, id, []byte(data.String()))
			if !more || err != nil {
				return err
			}
		}
		name, id = "", ""
		data.Reset()
	}
}

func (s *processLogStream) event(ctx context.Context, processID, name, id string, data []byte) (bool, error) {
	var payload struct {
		Cursor, Channel, Message string
		Data                     *string
		Timestamp                *int64
	}
	if err := json.Unmarshal(data, &payload); err != nil {
		return false, errors.New("invalid process log event")
	}
	if name == "error" {
		if payload.Message == "" {
			payload.Message = "process log stream failed"
		}
		return false, &SandboxError{Message: payload.Message}
	}
	n, err := strconv.ParseUint(payload.Cursor, 10, 63)
	if err != nil || id != payload.Cursor {
		return false, errors.New("invalid process log cursor")
	}
	event := ProcessLogEvent{Type: name, Cursor: payload.Cursor}
	before := n
	switch name {
	case "log":
		if payload.Channel == "" || payload.Data == nil || payload.Timestamp == nil || n == 0 {
			return false, errors.New("invalid process log frame")
		}
		if n <= s.last {
			return true, nil
		}
		before--
		event.Frame = &ProcessFrame{Cursor: payload.Cursor, Channel: payload.Channel, Data: *payload.Data, Timestamp: *payload.Timestamp}
	case "warning":
		if n <= s.last {
			return true, nil
		}
		event.Message = payload.Message
	case "state":
		event.State = new(ProcessInfo)
		if json.Unmarshal(data, event.State) != nil || event.State.ID != processID || event.State.Kind == "" || event.State.State != "terminal" {
			return false, errors.New("invalid process stream state")
		}
		if s.stateSent && n == s.last {
			return true, nil
		}
		s.stateSent = true
	case "eof":
		if !s.stateSent || n != s.last {
			return false, errors.New("unexpected process stream end")
		}
	default:
		return false, errors.New("unknown process log event")
	}
	if n < s.last {
		return false, errors.New("process log cursor moved backwards")
	}
	// Cursor zero starts at the oldest retained frame, without a server warning.
	if name != "warning" && before > s.last {
		if !s.yield(ProcessLogEvent{Type: "warning", Cursor: strconv.FormatUint(before, 10), Message: "Earlier output is no longer available."}, nil) {
			return false, nil
		}
	}
	if err := ctx.Err(); err != nil {
		return false, err
	}
	s.last = n
	return s.yield(event, nil) && name != "eof", nil
}

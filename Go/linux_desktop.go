package vmpal

import (
	"context"
	"errors"
	"regexp"
)

// DesktopStatus describes the X server inside a Linux sandbox. New processes
// inherit DISPLAY while it is running. Existing shells can use Display directly.
type DesktopStatus struct {
	Running bool   `json:"running"`
	Display string `json:"display"`
	Width   int    `json:"width"`
	Height  int    `json:"height"`
}

var linuxDesktopID = regexp.MustCompile(`^[a-f0-9]{12}$`)
var xDisplayName = regexp.MustCompile(`^:[0-9]{1,5}$`)

func (s *Sandbox) isDesktop() bool {
	return s.isDesktopClone() || (s.client != nil && s.client.keyed && linuxDesktopID.MatchString(s.ID) && s.toolbox == "/toolbox/"+s.ID)
}

// StartDesktop starts a local-only X server in an image with Xvfb, xdotool
// and scrot installed. Repeated calls return the same display.
func (s *Sandbox) StartDesktop(ctx context.Context) (*DesktopStatus, error) {
	return s.linuxDesktop(ctx, "startDesktop")
}

// DesktopStatus checks the Linux display without launching it.
func (s *Sandbox) DesktopStatus(ctx context.Context) (*DesktopStatus, error) {
	return s.linuxDesktop(ctx, "desktopStatus")
}

// StopDesktop ends the Linux display and disconnects its graphical applications.
func (s *Sandbox) StopDesktop(ctx context.Context) (*DesktopStatus, error) {
	return s.linuxDesktop(ctx, "stopDesktop")
}

func (s *Sandbox) linuxDesktop(ctx context.Context, action string) (*DesktopStatus, error) {
	if s.toolbox == "" || !s.isDesktop() {
		return nil, errors.New("use a Linux image with a Settings or Fleet key")
	}
	var reply struct {
		Running       *bool
		Display       string
		Width, Height int
	}
	if err := s.call(ctx, "POST", "/computer", nil, map[string]string{"action": action}, &reply, false); err != nil {
		return nil, err
	}
	if reply.Running == nil || action == "startDesktop" && !*reply.Running || action == "stopDesktop" && *reply.Running ||
		!xDisplayName.MatchString(reply.Display) || reply.Width < 1 || reply.Height < 1 || reply.Width > 65535 || reply.Height > 65535 {
		return nil, errors.New("invalid Linux desktop status")
	}
	return &DesktopStatus{*reply.Running, reply.Display, reply.Width, reply.Height}, nil
}

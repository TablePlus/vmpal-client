# Linux desktop in an image sandbox

Use a Settings or Fleet client key and a host with the updated sandbox helper. The example image installs Xvfb, xdotool and scrot for display, input and screenshots. The optional Openbox and xterm packages provide a window manager and a terminal.

Build the image on the intended sandbox host with its VMPal container engine selected. For Fleet, make the image available on every eligible host or use a registry image the chosen host can pull. Set `VMPAL_V1_API_URL` and `VMPAL_API_KEY` to the corresponding endpoint and client key, then run the example from this directory.

```sh
docker build -t sandbox-desktop:v1 .
python3 example.py sandbox-desktop:v1
```

The sandbox can run offline. Starting the desktop launches Xvfb on display `:99` at 1280 × 800 with TCP disabled. New processes inherit `DISPLAY` while the desktop runs. For a shell that was already open, use `export DISPLAY=:99`. On a custom image without xterm, start your own graphical application through the process API. The helper runs desktop programs as the sandbox user.

| Action | Python | TypeScript | Go |
| --- | --- | --- | --- |
| Start or reuse | `box.start_desktop()` | `await box.startDesktop()` | `box.StartDesktop(ctx)` |
| Check status | `box.desktop_status()` | `await box.desktopStatus()` | `box.DesktopStatus(ctx)` |
| Stop | `box.stop_desktop()` | `await box.stopDesktop()` | `box.StopDesktop(ctx)` |

Use the sandbox's Computer API for PNG or JPEG screenshots, visible window titles and bounds, pointer position, movement, clicks, scrolling, drags, typing and shortcuts. Accessibility references, held input and recordings require VM clones. Stopping the display disconnects graphical applications and may discard unsaved work. Start the display again after a cold sandbox restart.

For browser viewing, use `box.live_view()`. For desktop-only MCP access, use `box.mcp_endpoint(operations=["desktop:view"])`. Append `"desktop:input"` to allow control. An MCP endpoint without an explicit operations list retains the Linux file and process tools. Keep links and tokens private. Anyone with desktop input access can type commands in a terminal.

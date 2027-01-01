"""Use a Settings or Fleet client with a prepared image. See README.md."""
import argparse

from vmpal import Sandbox

parser = argparse.ArgumentParser()
parser.add_argument("image", help="Image tag or ID available on the sandbox host")
args = parser.parse_args()

with Sandbox.create(args.image, network="off", user="desktop") as box:
    desktop = box.start_desktop()
    print(f"X11 display {desktop.display} at {desktop.width} × {desktop.height}")
    # The example image opens an xterm. Send only trusted text to a shell.
    box.computer.click(200, 160)
    box.computer.type("echo Hello from VMPal")
    box.computer.press("Enter")
    frame = box.computer.screenshot(format="jpeg", max_width=640, cursor=True)
    print(f"Captured {len(frame)} JPEG bytes")
    box.stop_desktop()

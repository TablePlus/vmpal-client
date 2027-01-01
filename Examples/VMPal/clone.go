// Use a clean VM approved for sandbox clones. The clone can read the entire source disk.
// Start Containers. On macOS or Linux, leave both variables unset for local discovery.
// On Windows, update VMPal Service, shut down the source VM and set both variables.
// Local client: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the address shown in Settings).
// Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
// Set VMPAL_API_KEY in the same environment using the matching key from Add Client.

package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"time"

	vmpal "github.com/TablePlus/vmpal-client/Go"
)

func main() {
	desktop := len(os.Args) == 3 && os.Args[2] == "--desktop"
	if (len(os.Args) != 2 && !desktop) || os.Args[1] == "--desktop" {
		log.Fatal("Usage: go run clone.go \"Dev Mac\" [--desktop]")
	}
	if err := run(os.Args[1], desktop); err != nil {
		log.Fatal(err)
	}
}

func run(vm string, desktop bool) (err error) {
	ctx := context.Background()
	var client vmpal.Client
	box, err := client.CreateFromVM(ctx, vm, &vmpal.CloneOptions{
		// SourceLocation: "/Volumes/VMs/Templates",
		// Location:       "/Volumes/VMs/Scratch",
		// Computer:       "Build Mac", // Fleet only
	})
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, box.Delete(ctx)) }()

	// For a Windows shell command, use []string{"cmd.exe", "/c", "ver"}.
	result, err := box.Exec(ctx, []string{"whoami"}, &vmpal.ExecOptions{Check: true})
	if err != nil {
		return err
	}
	fmt.Print(result.Stdout)
	if desktop {
		ui := box.Computer
		// Capture while the clone still exists. Only log the action timeline.
		defer func() {
			if err != nil {
				capture, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				log.Print(ui.CaptureFailure(capture, result).Steps)
			}
		}()
		if err = ui.WaitForIdle(ctx); err != nil {
			return err
		}
		screen, err := ui.Display(ctx)
		if err != nil {
			return err
		}
		windows, err := ui.Windows(ctx)
		if err != nil {
			return err
		}
		buttons, err := ui.Find(ctx, &vmpal.FindOptions{Role: "button"})
		if err != nil {
			return err
		}
		fmt.Printf("%dx%d pixels, windows=%d, accessible buttons=%d\n", screen.Width, screen.Height, len(windows), len(buttons))
	}
	return nil
}

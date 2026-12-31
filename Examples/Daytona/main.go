// For local VMPal, use DAYTONA_V2_API_URL from Settings › Sandboxes (usually http://127.0.0.1:39868).
// For Fleet, use DAYTONA_V2_API_URL=https://vmpal.com/v1/sandbox
// Set DAYTONA_API_KEY to the matching key from Add Client in VMPal or Fleet.

package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"

	"go.daytona.com/sdk/v2"
)

func main() {
	for _, name := range []string{"DAYTONA_V2_API_URL", "DAYTONA_API_KEY"} {
		if strings.TrimSpace(os.Getenv(name)) == "" {
			fmt.Fprintln(os.Stderr, "Set", name, "before running this example.")
			os.Exit(1)
		}
	}
	if err := run(); err != nil {
		fmt.Fprintf(os.Stderr, "Sandbox example failed (%T).\n", err)
		os.Exit(1)
	}
}

func run() (err error) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	client, err := daytona.New()
	if err != nil {
		return err
	}
	defer client.Close()
	box, err := client.Create(ctx, "python:3.12-slim", &daytona.CreateOptions{Wait: daytona.NoWait})
	if box != nil {
		defer func() {
			cleanup, stop := context.WithTimeout(context.Background(), time.Minute)
			defer stop()
			err = errors.Join(err, box.Delete(cleanup, nil))
		}()
	}
	if err != nil {
		return err
	}
	if err = box.Wait(ctx, &daytona.WaitOptions{Timeout: 4 * time.Minute}); err != nil {
		return err
	}
	result, err := box.Exec(ctx, "python3 -c 'print(6 * 7)'", nil)
	if err != nil {
		return err
	}
	if result.ExitCode == nil || *result.ExitCode != 0 {
		return errors.New("the command failed")
	}
	fmt.Print(result.Stdout)
	return nil
}

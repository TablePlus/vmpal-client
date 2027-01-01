// From Go/: go run ../Examples/Fleet/main.go [computer-name]
// Set VMPAL_FLEET_TOKEN in the caller's environment. With no argument, list
// computers. For a command, also set VMPAL_FLEET_UUID to the chosen ID.
package main

import (
	"context"
	"fmt"
	"log"
	"os"

	vmpal "github.com/TablePlus/vmpal-client/Go"
)

func main() {
	ctx := context.Background()
	fleet := vmpal.NewFleetClient(os.Getenv("VMPAL_FLEET_TOKEN"))
	if len(os.Args) == 1 {
		hosts, err := fleet.ListComputers(ctx)
		if err != nil {
			log.Fatal(err)
		}
		for _, h := range hosts {
			fmt.Printf("%s\t%s\t%s\t%s\tonline=%t\n", h.ID, h.Name, h.Model, h.Group, h.Online)
		}
		return
	}
	if len(os.Args) != 2 {
		log.Fatal("Expected one computer name or no arguments")
	}
	host, err := fleet.Computer(ctx, os.Args[1], vmpal.FleetComputerOptions{
		FleetUUID: os.Getenv("VMPAL_FLEET_UUID"),
	})
	if err != nil {
		log.Fatal(err)
	}
	// This script runs on the real computer as its signed-in user.
	argv := []string{"/bin/sh", "-c", "set -eu\nuname -s\nwhoami"}
	if host.System == "windows" {
		argv = []string{"powershell.exe", "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString(); whoami.exe"}
	}
	result, err := host.Exec(ctx, argv, &vmpal.FleetExecOptions{TimeoutSeconds: 60, Check: true})
	if result != nil {
		fmt.Print(result.Stdout)
		fmt.Fprint(os.Stderr, result.Stderr)
	}
	if err != nil {
		log.Fatal(err)
	}
}

// Use a clean VM approved for sandbox clones. The clone can read the entire source disk.
// On the host Mac, start Containers and leave both variables unset for local discovery.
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

	vmpal "github.com/TablePlus/vmpal-client/Go"
)

func main() {
	if len(os.Args) != 2 {
		log.Fatal("Usage: go run clone.go \"Dev Mac\"")
	}
	if err := run(os.Args[1]); err != nil {
		log.Fatal(err)
	}
}

func run(vm string) (err error) {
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
	return nil
}

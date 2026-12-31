// For local VMPal, use DAYTONA_V2_API_URL from Settings › Sandboxes (usually http://127.0.0.1:39868).
// For Fleet, use DAYTONA_V2_API_URL=https://vmpal.com/v1/sandbox
// Set DAYTONA_API_KEY to the matching key from Add Client in VMPal or Fleet.

for (const name of ['DAYTONA_V2_API_URL', 'DAYTONA_API_KEY']) {
  if (!process.env[name]?.trim()) {
    console.error(`Set ${name} before running this example.`)
    process.exit(1)
  }
}

async function run() {
  const { Daytona } = await import('@daytona/sdk')
  const root = new Daytona()
  try {
    const box = await root.v2.create('node:24')
    try {
      if (box.state !== 'started') await box.wait({ timeoutSeconds: 240 })
      const result = await box.exec('node -p "6 * 7"')
      if (result.exitCode !== 0) throw new Error('The command failed.')
      console.log(result.stdout.trim())
    } finally {
      await box.delete()
    }
  } finally {
    await root.close()
  }
}

try {
  await run()
} catch (error) {
  console.error(`Sandbox example failed (${error instanceof Error ? error.name : 'unknown error'}).`)
  process.exitCode = 1
}

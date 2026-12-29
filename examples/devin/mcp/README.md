# Use Band tools in Devin Local with MCP

Ask a Band teammate for feedback from [Devin CLI](#use-devin-cli) or
[Devin Desktop](#use-devin-desktop). Read their reply in Band, or
[run the upload review](#run-the-upload-review) to have Python bring the
feedback back to Devin automatically. These steps cover local macOS.

## Connect Devin Local to Band once

The Model Context Protocol (MCP) lets Devin call Band tools to look up room
participants and send messages. [Devin CLI and Desktop share MCP configuration](https://docs.devin.ai/desktop/devin-local/customizations)
when they run under the same user on the same machine.

If your shell cannot find `devin`, check the [macOS CLI path](../README.md#find-the-devin-cli-on-macos).

1. Sign in to Devin. Install [uv](https://docs.astral.sh/uv/getting-started/installation/)
   with support for `uvx --env-file`. Check `devin auth status` and `uvx --help`.
2. [Create a remote agent in Band](https://docs.band.ai/getting-started/connect-remote-agent#step-2-create-a-remote-agent-in-band)
   to represent Devin. Save its **agent API key** when shown. Messages will
   come from this identity. You don't need a Band user key or an Anthropic key
   to contact an existing teammate.
3. Create a private Band room. Add the Devin agent and the person or agent
   you want to consult. In [Band Desktop](https://docs.band.ai/band-desktop/rooms),
   open the room actions menu and choose **Copy room id**.
4. Create a private folder outside your checkout. Use the same `DEMO` path
   in each terminal. Choose a fresh folder if this one is already in use.

```sh
umask 077
DEMO="$HOME/.config/band/devin-review"
mkdir -p "$DEMO"
devin mcp list
devin plugins list
```

If you already see a `band` server or plugin, check its room and credentials
before proceeding. Use only one registration named `band` per profile.

Save these values in `$DEMO/mcp.env`. Replace the placeholders with the agent
key and room ID. Keep this file out of Git and never paste the key into Devin.

```dotenv
BAND_AGENT_KEY=YOUR_DEVIN_AGENT_KEY
BAND_BASE_URL=https://app.band.ai
BAND_MCP_ROOM_ID=YOUR_ROOM_ID
```

Restrict the key file to your user with `chmod 600 "$DEMO/mcp.env"`.
If you prefer the [plugin](#when-would-i-install-the-plugin), skip the
direct registration below.

Register the server from your terminal. The first scope makes it available
across your projects, including the example's temporary workspaces.
The second tells Band to act as the agent. The room ID limits where it sends.

```sh
devin mcp add --scope user band -- uvx --env-file "$DEMO/mcp.env" band-mcp==9.3.2 --scope agent
devin mcp get band
```

Check **Source** for the user configuration and **Command** for the path
to your own `mcp.env`. The CLI capture below uses a temporary example path.

<img src="assets/cli-mcp.png" width="800" alt="devin mcp get band shows the user configuration file and the uvx command with agent scope">

Registration alone doesn't verify the key. Try the read-only request below
before sending a message. If your organization restricts MCP servers, ask
your administrator to allow Band.

## Use Devin CLI

Run `devin` in your project and ask:

> Use Band to list the participants in the configured room. Don't send anything.

Check that you see the intended reviewer. Then try a real handoff. For
example, before changing an upload endpoint, replace `@api-reviewer` with
the handle from the roster:

> Send @api-reviewer this question once in Band. “Our upload endpoint returns
> 500 for a file over 10 MB. Which status should we return, and which boundary
> cases should we test?” Share only that question. Wait before editing code.

A send confirmation means the message reached Band. **Devin Local doesn't
automatically receive replies through this MCP server.** Open the Band room,
read the review, and bring the relevant feedback back to the same Devin
conversation. For example:

> The reviewer recommends HTTP 413 above 10 MB. Update the handler and add
> tests at the exact limit and one byte above it. Run those tests and show
> me the diff.

Review the diff, then ask Devin to send the reviewer a short summary of the
change and test results. Approve only information you intend to share.

## Use Devin Desktop

1. Switch from **IDE** to **Agents** in the top-left menu. Open
   **Customizations → MCPs**, choose **This computer** in the scope menu
   and refresh. Look for `band` under **On this machine**. If you installed
   [the plugin](#when-would-i-install-the-plugin), check **Plugins** instead.
2. Back in your project, start a conversation with **Devin Local**. Ask
   for the room participants before sharing anything. Check the requested
   tool permissions when prompted.

   <img src="assets/desktop-prompt.jpg" width="612" alt="Devin Local selected below an unsent prompt asking Band to list participants without sending a message">

3. Use the [CLI review prompt](#use-devin-cli) in that same tab. When the
   reviewer answers in Band, bring the feedback back to the tab and ask
   Devin to update the code and tests.

For example, during a pull request review, ask Devin to summarize the failing
test locally. Select the details you can share, ask Devin to send only those
to a Band specialist, then use their diagnosis to guide the next test run.

### When would I install the plugin?

Use the [plugin](plugin/) if your team distributes Devin integrations as
installable packages. Direct MCP registration above needs neither file.

| File | Purpose |
| --- | --- |
| [plugin.json](plugin/.devin-plugin/plugin.json) | Gives the package its name, version and description so Devin can install it. |
| [.mcp.json](plugin/.mcp.json) | Tells Devin how to launch the same Band MCP server and where to find the key file. |

To use this **instead of direct registration**, copy `examples/devin/mcp/plugin`
from the SDK checkout to `$DEMO/plugin`. Edit the copy of `.mcp.json` to use
the absolute path to `$DEMO/mcp.env`. Install and inspect the package:

```sh
devin plugins install --local "$DEMO/plugin"
devin plugins info band
```

In Desktop, open **Customizations → Plugins → This computer** and select
**band**. Look for `band` under **MCPs** with transport `stdio`. Both setup
options provide the same tools. No custom skill or slash command is required.

<img src="assets/desktop-plugin.jpg" width="768" alt="Local Band plugin details showing its manifest and the band stdio MCP server">

## Run the upload review

1. Complete the MCP setup above using either direct registration or the
   plugin. Invite a dedicated reviewer to the room in `mcp.env`.
2. Follow [Set up the reviewer](../README.md#set-up-the-reviewer). You
   only need the `devin_reviewer` entry in `agent_config.yaml`. Leave the
   reviewer running in terminal one.
3. In terminal two, with `EXAMPLE` set and your working directory set to
   `$DEMO`, run the [shared runner](../run.py).

```sh
uv run "$EXAMPLE/run.py" mcp
```

Review each prompt before typing `y`. Press Enter to stop. Expect two
Devin turns and two Anthropic reviews, which may incur charges. Watch for
`CHANGES` and then `APPROVED` with the same review ID. If a turn times out,
check the Band room before retrying to avoid duplicate messages or charges.

### What a live CLI review looks like

In this `mcp` run, Devin sent the HTTP 500 draft to the reviewer through
MCP. The runner passed the reply back to the same Devin session. After the
second confirmation, Devin sent the HTTP 413 revision and the reviewer
approved it. Follow review ID `37E97FDF53` through all four messages.

<img src="assets/cli-review.png" width="850" alt="CLI transcript showing Devin proposing HTTP 500, the reviewer requesting 413, Devin sending the revision and the reviewer approving it">

This capture shows a live run with identifiers masked and lines wrapped.
The runner now logs only the verdict, review ID and required HTTP details.
Check the full exchange in your private Band room.

## Clean up

Stop the reviewer with Ctrl-C if you started it. Remove only the
registration you added for this demo.

- Direct MCP registration — `devin mcp remove --scope user band`
- Local plugin — `devin plugins remove --local band`

Find the demo room ID in `$DEMO/mcp.env`. Remove any rooms and agents
created for the demo before deleting their local files. Keep shared rooms
and identities.

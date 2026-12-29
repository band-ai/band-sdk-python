# Review a rate-limit response with Band over ACP

The [Band ACP server](server.py) creates a Band room for each session and
invites a reviewer. The example uses the Agent Client Protocol (ACP) with
two different clients.

| Client | Who sends the proposal and revision? |
| --- | --- |
| [Devin Desktop](#use-band-review-in-devin-desktop) | You type both messages in a **Band Review** conversation. |
| [Python runner](#run-the-acp-example-from-the-cli) | Devin CLI writes both messages. The runner sends them over ACP and brings the feedback back to Devin. |

Both use the server in this checkout, which negotiates the ACP version
Desktop needs to display replies. You can skip MCP registration and plugin
installation. These steps cover local macOS. Windows with Remote SSH has
not been validated.

## Set up the ACP bridge and reviewer

1. Install uv and Python 3.11+. Create two [Band agents](https://docs.band.ai/getting-started/connect-remote-agent#step-2-create-a-remote-agent-in-band).
   The bridge needs permission to create rooms and invite the reviewer.
2. Create a private directory outside the checkout. Use a fresh path if
   you already have credentials there.

   ```sh
   umask 077
   DEMO="$HOME/.config/band/devin-review"
   mkdir -p "$DEMO"
   ```

3. Follow [Set up the reviewer](../README.md#set-up-the-reviewer) with both
   `devin_acp` and `devin_reviewer` in `agent_config.yaml`. Leave the
   reviewer running. It uses Anthropic and may incur charges.
4. Choose one client at a time so only one process uses the bridge identity.

## Run the ACP example from the CLI

Sign in to Devin CLI and check `devin auth status`. If your shell cannot find
`devin`, see the [macOS CLI path](../README.md#find-the-devin-cli-on-macos).
In terminal two, with `EXAMPLE` set and your working directory set to
`$DEMO` as in the reviewer setup, run the [shared runner](../run.py).

```sh
uv run "$EXAMPLE/run.py" acp
```

The runner starts [server.py](server.py) and asks before each of two Devin
turns. Press Enter to stop or type `y` to proceed. Expect `CHANGES` for the
HTTP 503 proposal, then `APPROVED` for HTTP 429 with a `Retry-After` header.
Both replies should carry the same review ID. If a turn times out, check
the room before retrying to avoid duplicate charges.

## Use Band Review in Devin Desktop

Choose this option to **talk to the reviewer yourself** in Desktop. Selecting
Band opens a separate conversation. Your coding tab stays with Devin Local.

1. Stop the scripted ACP client if it is running. Keep the reviewer open.
2. From the private folder with `EXAMPLE` and `DEMO` set as above, create
   `$DEMO/start-band.sh` with the following contents. Substitute the absolute
   paths from `pwd`, `command -v uv` and `echo "$EXAMPLE/acp/server.py"`.

```sh
#!/bin/sh
set -eu
cd "/absolute/path/to/private-folder"
exec "/absolute/path/to/uv" run "/absolute/path/to/examples/devin/acp/server.py"
```

3. In `~/.windsurf/acp/registry.json`, add the following entry to the
   existing `agents` array. Preserve other agents. For a new file use
   `{"version":"1.0.0","agents":[]}` as the starting point. This example
   is for Apple Silicon. See [Devin's ACP setup](https://docs.devin.ai/desktop/acp)
   for other platforms and registry locations.

```json
{
  "id": "band-review",
  "name": "Band Review",
  "version": "9.3.2",
  "description": "Review API proposals with a Band agent",
  "authors": ["Band"],
  "license": "MIT",
  "distribution": {
    "binary": {
      "darwin-aarch64": {
        "archive": "",
        "cmd": "sh",
        "args": ["/absolute/path/to/private-folder/start-band.sh"]
      }
    }
  }
}
```

4. Run **Devin: Reload ACP Connections** from the Command Palette before
   starting a conversation. Run **Open Devin User Settings**, find **Agents**,
   search for `Band Review` and enable it.

   <img src="assets/desktop-agents.jpg" width="688" alt="Devin Settings showing Band Review enabled under Agents">

5. Open a new conversation. In the picker below the message box, choose
   **Band Review**. If prompted, select an empty project folder you trust.
   The session shares its directory path with the reviewer.

   <img src="assets/desktop-picker.jpg" width="668" alt="Devin Local is selected. Band Review is the last option in the agent picker.">

6. Send `[review DESK03] Rate limiting returns HTTP 503.` Wait for
   `CHANGES DESK03`. In the **same tab**, apply the feedback. For example,
   send `[revision DESK03] Return HTTP 429 (Too Many Requests) with a Retry-After: 60 header.`

### What a live Desktop review looks like

The reviewer suggested a 60-second retry interval. The engineer used it
in the revision and received `APPROVED DESK03` directly in Desktop.
The gray boxes cover the account handle.

<img src="assets/desktop-review.jpg" width="685" alt="Band Review in Desktop requests HTTP 429 with Retry-After, then approves the corrected proposal in the same conversation">

Switch back to your **Devin Local** tab to implement and test the agreed
change. If you reload the server while reviewing, start a fresh conversation
with a new ID. An existing tab can lose its connection to the room.

## Clean up

Stop the reviewer with Ctrl-C. In Desktop, disable **Band Review** and
remove only its entry from the registry. The server records room IDs in
`$DEMO/review-rooms.txt`. Remove the demo rooms and agents before deleting
their local files. Keep any reviewer you still use with MCP.

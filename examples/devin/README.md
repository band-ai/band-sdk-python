# Review and fix an upload handler with Devin and Band

A 10 MiB upload should succeed. The handler rejects it and returns a server
error for larger files. A Band reviewer identifies both bugs, Devin CLI
writes the fix, and the [runner](run.py) checks it before asking for approval.

```diff
 def upload_status(size: int, limit: int) -> int:
-    return 500 if size >= limit else 201
+    return 413 if size > limit else 201
```

This diff came from a live run with Devin CLI 3000.18.13 on macOS.
The runner sends the code and results through the [Band ACP server](server.py)
to a [reviewer](reviewer.py) in a new Band room. It leaves your project untouched.

| Choose a client | What you do |
| --- | --- |
| [CLI](#run-the-upload-fix) | Inspect the proposed prompt and patch. The runner handles both review rounds. |
| [Desktop](#use-band-review-in-devin-desktop) | Talk to Band Review in a separate tab and revise a rate-limit proposal yourself. |

Both use the Agent Client Protocol (ACP). Use one client at a time with
the bridge identity. No plugin or Devin SaaS key is required. For general
Band tool access see the [MCP examples](../band_mcp/). Windows with a
remote Linux workspace has not been validated.

## Set up the reviewer

Use Python 3.11+, [uv](https://docs.astral.sh/uv/getting-started/installation/)
and this SDK checkout. The server uses the checkout for ACP negotiation.
Set `ANTHROPIC_API_KEY` in the ignored `.env.test` at the checkout root.
Optionally set `E2E_ANTHROPIC_MODEL`. For private deployments also set
`BAND_REST_URL` and `BAND_WS_URL` there.

Create two [Band agents](https://docs.band.ai/getting-started/connect-remote-agent#step-2-create-a-remote-agent-in-band).
The bridge must be able to create rooms and invite the reviewer. Keep
credentials outside the checkout. **In each terminal**, start at the
checkout root and run the following. Choose a fresh path if already in use.

```sh
umask 077
EXAMPLE="$PWD/examples/devin"
DEMO="$HOME/.config/band/devin-review"
mkdir -p "$DEMO"
cd "$DEMO"
```

Save the following as `$DEMO/agent_config.yaml` with the two agents’ IDs
and keys. Run `chmod 600 "$DEMO/agent_config.yaml"`.

```yaml
devin_reviewer:
  agent_id: "REVIEWER_ID"
  api_key: "REVIEWER_KEY"
devin_acp:
  agent_id: "BRIDGE_ID"
  api_key: "BRIDGE_KEY"
```

In terminal one, start the reviewer and wait for `Reviewer ready`.

```sh
uv run "$EXAMPLE/reviewer.py"
```

## Run the upload fix

In terminal two, sign in to Devin and check `devin auth status`.
If the CLI is missing, try the bundled macOS executable.

```sh
bin="/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin"
if [ -x "$bin/devin" ]; then export PATH="$bin:$PATH"; fi
devin auth status
```

From `$DEMO`, run the example. A complete run uses one Devin turn and
two Anthropic reviews, which may incur charges.

```sh
uv run "$EXAMPLE/run.py"
```

1. Look for `[201, 500, 500]` and `CHANGES` with a review ID. Check the
   proposed prompt before typing `y` to send it to Devin. The runner
   disables workspace trust checks only in its fresh temporary directory.
2. Inspect the entire diff. **Typing `y` runs the proposed Python locally
   with your user permissions.** The temporary directory is not a sandbox.
   Decline unexpected code. Press Enter at either prompt to stop.
3. Check for `[201, 201, 413]` and `APPROVED` with the same review ID.
   The runner sends the revision only if all three checks pass.

| File size | Original | Fixed |
| --- | --- | --- |
| 10 MiB − 1 byte | 201 | 201 |
| 10 MiB | 500 | 201 |
| 10 MiB + 1 byte | 500 | 413 |

If the review times out, check the reviewer terminal and Band room before
retrying to avoid duplicate charges. If Devin exits early, check login
and remaining usage. After the run, [remove the demo resources](#clean-up).

## Use Band Review in Devin Desktop

Choose this option to **talk to the reviewer yourself** in Desktop. Selecting
Band opens a separate conversation. Your coding tab stays with Devin Local.

On Enterprise plans, third-party agents are disabled by default. Ask your
administrator to arrange access with Devin before editing the registry.
See [Devin’s ACP prerequisites](https://docs.devin.ai/desktop/acp).

1. Stop the scripted ACP client if it is running. Keep the reviewer open.
2. From the private folder with `EXAMPLE` and `DEMO` set as above, create
   `$DEMO/start-band.sh` with the following contents. Substitute the absolute
   paths from `pwd`, `command -v uv` and `echo "$EXAMPLE/server.py"`.

```sh
#!/bin/sh
set -eu
cd "/absolute/path/to/private-folder"
exec "/absolute/path/to/uv" run "/absolute/path/to/examples/devin/server.py"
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
their local files.

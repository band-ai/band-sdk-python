# Review two API proposals with Devin Local and Band

Two Devin Local conversations ask the same Anthropic agent for an API review.
Each starts with a deliberate mistake, receives a correction, and resumes the
conversation to send a revision. Each run uses a fresh review ID.

| Command | Draft | What the reviewer requires | How feedback reaches Devin |
| --- | --- | --- | --- |
| `run.py native` | Oversized upload returns 500 | HTTP 413 | The Band plugin sends through MCP. Python reads the reviewer's text from room history and passes it to Devin. |
| `run.py acp` | Rate limiting returns 503 | HTTP 429 and a Retry-After header | Python acts as the editor, sends Devin's draft to the Band ACP server over stdio and returns the streamed review to Devin. |

Both routes use `devin -p` followed by `devin --continue` in separate temporary
workspaces. Each asks before **each Devin turn**. Run one route at a time to
pace a free account. Completing both takes four Devin turns and normally four
Anthropic reviews. Provider usage may incur charges. There is no automatic
retry of model prompts.

This example uses the local CLI on macOS. It needs no Devin SaaS REST token.
The ACP client exercises the server protocol directly. It does not drive the
Desktop UI or establish Windows or Remote SSH compatibility.

## Prepare a private test environment

Use Python 3.11+, a current `uv` with `uvx --env-file`, and a signed-in
[Devin Local](https://docs.devin.ai/desktop/devin-local/overview) CLI on
`PATH`. Check `devin auth status`, `devin plugins install --help` and
`uvx --help`. The scripts pin Band SDK and MCP to 9.3.2. Use a dedicated
test account or profile without unrelated global tools or hooks.

If the macOS Desktop app bundles the CLI but your shell cannot find it,
check the installed path before adding it to each terminal's PATH.

```sh
bin="/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin"
if [ -x "$bin/devin" ]; then export PATH="$bin:$PATH"; fi
devin auth status
```

1. Register three **separate** Band agents in the same environment. Give the
   reviewer and the ACP bridge distinct agent IDs and keys. For the native
   plugin, create a third agent and a dedicated room with just that agent,
   the reviewer and you. Make sure the ACP bridge can invite the reviewer.
   Keep the reviewer out of other rooms to avoid unintended inference.
2. Set `BAND_REST_URL`, `BAND_WS_URL` and `ANTHROPIC_API_KEY` in the checkout's
   root `.env.test`. Optionally set `E2E_ANTHROPIC_MODEL`. The example uses
   manually registered agents and needs no Band user key.
3. From the checkout root create a private working directory **outside Git**.
   Use the same values for `DEMO` and `EXAMPLE` in each terminal.

```sh
umask 077
EXAMPLE="$PWD/examples/devin"
DEMO="$(mktemp -d)"
echo "$DEMO"
cp -R "$EXAMPLE/plugin" "$DEMO/plugin"
cd "$DEMO"
```

Create `$DEMO/agent_config.yaml` with the two SDK identities.

```yaml
devin_reviewer:
  agent_id: "REVIEWER_ID"
  api_key: "REVIEWER_KEY"
devin_acp:
  agent_id: "ACP_ID"
  api_key: "ACP_KEY"
```

For the native route, create `$DEMO/mcp.env` with only these values.
Use the same REST base URL as in `.env.test`. Start from a clean shell
without conflicting exported Band variables.

```dotenv
BAND_AGENT_KEY=PLUGIN_AGENT_KEY
BAND_BASE_URL=YOUR_BAND_REST_URL
BAND_MCP_ROOM_ID=YOUR_TEST_ROOM_ID
```

In the **copy** at `$DEMO/plugin/.mcp.json`, replace
`/absolute/path/to/mcp.env` with the actual absolute path. Keep the key in
the private file. Check for an existing plugin named `band` before installing.
If you already use one, use a separate test profile to avoid replacing it.

```sh
devin plugins list
devin plugins install --local "$DEMO/plugin"
devin plugins info band
```

Check that `band` appears under **MCP servers**. The plugin supplies only
the MCP configuration. The runner asks Devin to contact the reviewer in
plain language.

## Run the review

In terminal one, start the reviewer and wait for `Reviewer ready`.

```sh
cd "$DEMO"
uv run "$EXAMPLE/reviewer.py"
```

In terminal two, run either command. To exercise concurrent rooms, run the
second command in another terminal while the first review is open.

```sh
cd "$DEMO"
uv run "$EXAMPLE/run.py" native
uv run "$EXAMPLE/run.py" acp
```

Inspect each prompt before typing `y`. Press Enter to stop. The runner uses
`--respect-workspace-trust false` only in a new private temporary directory
containing its generated CLI permissions. Never reuse that flag in an
existing checkout. The CLI gets a small environment without the provider
keys. The native plugin's MCP process reads its own agent key.

Look for the same ID in both replies, for example `CHANGES A12BC34DEF`
with the required correction, then `APPROVED A12BC34DEF`. Check the Band
room for the original proposal and revision. A successful send alone is
insufficient. The plugin has no push inbox. The runner polls the last 50
messages every two seconds for a matching reviewer, text type, verdict
and ID. ACP collects text updates through the end of each turn.

If a turn times out after 120 seconds, check the room before trying again.
For a missing native reply, verify the pinned room, reviewer membership and
plugin path. For ACP startup problems, check that another editor is not
already running the same Band identity. Use separate IDs for concurrent
editors. On quota errors, stop and wait for the account to reset.

## Try the server in Devin Desktop

Stop the scripted ACP client first. Configure a custom stdio agent with
command `sh` and the absolute path to a private launcher as its sole argument.
The launcher can use the following contents with your own absolute paths.

```sh
#!/bin/sh
set -eu
cd /absolute/path/to/private-demo
exec /absolute/path/to/uv run /absolute/path/to/examples/devin/server.py
```

Select that agent in a new conversation. Send
`[review DESK01] Rate limiting returns HTTP 503.` and then apply the
feedback in a message starting with `[revision DESK01]`. In this mode the
human supplies the two prompts. Desktop hosts Band as the selected agent.
Use a disposable workspace because ACP session context includes the
working directory. Each new session creates a room and invites the reviewer.

## Clean up

Stop the reviewer with Ctrl-C and disable any test Desktop entry. If you
installed the local plugin for this demo, run `devin plugins remove --local band`.
Remove the test rooms and test identities in Band before deleting the
private directory. The native room is listed in `mcp.env`. ACP room IDs
are appended to `review-rooms.txt`, including on invitation failure.
The server uses the pinned adapter's internal session event hook to record
each room before publishing the event. Recheck that hook when upgrading.

# Use Band with Devin Desktop and CLI

**[Start with the ACP example](acp/)** to review an API change with a Band
agent. In Devin Desktop, select **Band Review** and exchange messages in a
separate conversation. From the CLI, the Python runner takes a draft from
Devin, sends it to the reviewer over ACP and returns the feedback to Devin.

To give your existing Devin Local conversation access to Band tools, use
[MCP](mcp/). The optional plugin packages
the same MCP connection.

| Workflow | Where to start | Where the reply appears |
| --- | --- | --- |
| ACP in Desktop | [Choose Band Review](acp/README.md#use-band-review-in-devin-desktop) | In the Band Review conversation |
| ACP from the CLI | [Run the rate-limit review](acp/README.md#run-the-acp-example-from-the-cli) | The runner passes the review to Devin |
| MCP in Devin Local | [CLI](mcp/README.md#use-devin-cli) or [Desktop](mcp/README.md#use-devin-desktop) | In your Band room |
| MCP with the Python runner | [Run the upload review](mcp/README.md#run-the-upload-review) | The runner reads the room and resumes Devin |

These instructions use a local macOS workspace. You don't need a Devin SaaS
API token. For Windows with Remote SSH, first confirm where Devin launches
tools, which host has the credentials and whether that host can reach Band.
The macOS commands below haven't been validated in that setup.

## Find the Devin CLI on macOS

If your shell can't find `devin` but you installed Desktop on macOS, check
for the bundled CLI. Run this in each terminal that needs it.

```sh
bin="/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin"
if [ -x "$bin/devin" ]; then export PATH="$bin:$PATH"; fi
devin auth status
```

## Set up the reviewer

The [sample reviewer](reviewer.py) handles the rate-limit and upload
examples. You can use the same reviewer for both, with separate identities
for the ACP bridge and the Devin MCP agent. Start with the [ACP](acp/) or
[MCP](mcp/) guide to create your private `$DEMO` folder.

1. Use Python 3.11+, uv and a checkout of this SDK. In the checkout root, set
   `ANTHROPIC_API_KEY` in the ignored `.env.test` file. Optionally set
   `E2E_ANTHROPIC_MODEL`. For a private Band deployment, set `BAND_REST_URL`
   and `BAND_WS_URL` there. For MCP, also use that REST URL for
   `BAND_BASE_URL` in `mcp.env`.
2. Use a dedicated Band reviewer. For `mcp`, invite it to the room
   in `mcp.env`. For `acp`, create a separate bridge identity. Save their
   credentials in `$DEMO/agent_config.yaml`. Restrict the file to your user
   with `chmod 600 "$DEMO/agent_config.yaml"`. Omit `devin_acp` for MCP alone.

```yaml
devin_reviewer:
  agent_id: "REVIEWER_ID"
  api_key: "REVIEWER_KEY"
devin_acp:
  agent_id: "BRIDGE_ID"
  api_key: "BRIDGE_KEY"
```

In **each terminal**, start in the SDK checkout root and run:

```sh
EXAMPLE="$PWD/examples/devin"
DEMO="$HOME/.config/band/devin-review"
cd "$DEMO"
```

In terminal one, run `uv run "$EXAMPLE/reviewer.py"` and wait for
`Reviewer ready`.

## Run a review

In terminal two, follow the [ACP rate-limit review](acp/README.md#run-the-acp-example-from-the-cli)
or the [MCP upload review](mcp/README.md#run-the-upload-review).
The [runner](run.py) asks for confirmation before each of two Devin turns.
Press Enter to stop. Each run normally uses two Anthropic reviews and may
incur charges. Run one route at a time on a limited plan.

Check each proposed prompt before typing `y`. Expect `CHANGES` and then
`APPROVED` with the same review ID. In Band, verify the draft and revision
came from the expected identity. If a turn times out, check the room before
retrying to avoid duplicate messages or charges.

The runner starts Devin in a fresh private directory with generated tool
permissions. It passes `--respect-workspace-trust false` only for that
temporary workspace. Don't use that flag in your own repository.

## Disconnect or remove the demo

Stop the reviewer with Ctrl-C. Follow the cleanup steps for
[ACP](acp/README.md#clean-up) or [MCP](mcp/README.md#clean-up).
Remove only the rooms and agents you created for the demo before deleting
their local files.

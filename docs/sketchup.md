# SketchUp bridge

Barney controls SketchUp 2026 on the Mac through the full SketchUp Ruby API.
The bridge has two parts:

| Part | Runs on | File |
| --- | --- | --- |
| Bridge plugin | SketchUp on the Mac | `sketchup/plugin/barney_sketchup/server.rb` |
| MCP server `sketchup` | The container, started by Claude Code | `sketchup/mcp_server.py` |

The plugin listens on `127.0.0.1:9878` on the Mac. Docker Desktop forwards
`host.docker.internal:9878` from the container to that port. The port is not
open to the network.

## One bridge for all topics

There is one MCP server and one SketchUp process. All topics use the same
bridge, and the bridge acts on the model that is open in SketchUp. Two topics
must not work in SketchUp at the same time. Each topic checks the open model
with `sketchup_status` before it makes changes.

Topics learn the rules from these files:

| File | Content |
| --- | --- |
| `workspace/AGENTS.md`, section "SketchUp" | Shared rules. Every topic loads it through `/workspace/CLAUDE.md`. |
| Tool descriptions in `sketchup/mcp_server.py` | How to call each tool. Claude sees them in every session. |
| `CLAUDE.md` in the project folder | The model path, the project scripts, and project rules. |

For example, a topic named `studio` could use the folder
`/workspace/projects/studio`. Keep the actual model path, save policy and
project commands in that folder's private instructions.

To add a project, mount its folder in `docker-compose.override.yml`, add a
`CLAUDE.md` with the model path and scripts, and send `/add <folder>` in the
Telegram group.

Some project scripts in Python load `SketchUpAPI.framework` from the Mac. They
do not run in the Linux container.

## Security

The `eval` operation runs any Ruby code in SketchUp, with the Mac user's
rights. For this reason, every request must contain the shared token. The token
is in `workspace/.sketchup/token` (mode 600). The container reads the same file
at `/workspace/.sketchup/token`. Git ignores the `.sketchup/` directory. Do not copy the
token to another place.

To change the token, delete the file and run `sketchup/install.sh` again. The
plugin reads the token for each request, so you do not have to restart SketchUp.

## Install on the Mac

1. Run `sketchup/install.sh` on the Mac. It creates the token and copies the
   loader `barney_sketchup.rb` into the SketchUp 2026 `Plugins` folder.
2. Restart SketchUp.

The loader loads the plugin from this repository. SketchUp starts the plugin
after a model opens. If the Welcome window is open, the bridge does not answer.
Load errors go to `/tmp/barney-sketchup-loader.log` on the Mac. The plugin
writes its log to `workspace/.sketchup/bridge.log`.

## Register in the container

`container/entrypoint.sh` registers the MCP server in Claude's user scope when
the container starts. The registration is in `/home/node/.claude.json`. Every
Telegram topic session and `barney claude` session gets the tools. To register
it by hand:

```sh
claude mcp add --scope user sketchup -- python3 /workspace/src/sketchup/mcp_server.py
```

## Tools

| Tool | Use |
| --- | --- |
| `sketchup_status` | Check the connection. Show the open model and the container to Mac path map. |
| `sketchup_eval` | Run Ruby code. Return the value, the printed output, or the error with its backtrace. |
| `sketchup_run_file` | Run a Ruby file. Accept a container path or a Mac path. |
| `sketchup_screenshot` | Capture the viewport. Show the image and save it in `/workspace/.sketchup/shots`. |
| `sketchup_reload_plugin` | Load the changed plugin source without a SketchUp restart. |

By default, `sketchup_eval` and `sketchup_run_file` run the code as one undo
step. If the code raises an error, the bridge rolls back the full step. Set
`operation` to false for code that opens, saves, or closes a model.

Local variables stay between calls. SketchUp's UI stops while code runs.

Ruby code runs on the Mac. Use Mac paths in Ruby. `sketchup_status` shows how
each container folder maps to a Mac folder. To use project scripts, mount the
project folder in `docker-compose.override.yml`.

## Test

```sh
python3 -m unittest sketchup/test_mcp_server.py
```

The unit tests use a fake bridge and do not need SketchUp. To test the real
bridge, open a model in SketchUp and call `sketchup_status` from a session in
the container.

## Configuration

| Variable | Default |
| --- | --- |
| `BARNEY_SKETCHUP_PORT` | `9878`. Set it in SketchUp's environment and in the MCP server's environment. |
| `BARNEY_SKETCHUP_HOST` | `host.docker.internal` |
| `BARNEY_SKETCHUP_TOKEN` | The contents of `/workspace/.sketchup/token` |

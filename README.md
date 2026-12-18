# DSH Cinema 4D MCP bridge

A local DeepSeek Harness (DSH) plugin and Cinema 4D plugin pair that lets an agent control **Cinema 4D 2024** live through the Model Context Protocol. It registers as a managed MCP server row under **Plugins → Connectors → Custom MCP servers** with server name `c4d`.

## Features

- `c4d_status` — bridge status, active document, port, process; optional on-demand launch and logs.
- `c4d_scene` — scene info, new/load/save `.c4d`, export FBX/OBJ/GLTF and other available formats, document settings, time, undo/redo, installed plugins, logs.
- `c4d_object` — create/list/get/transform/delete/select objects and read/write parameters; supports cube, sphere, cylinder, cone, torus, plane, tube, pyramid, disc, platonic, null, camera, and light; `look_at` aims cameras and lights at a world-space target.
- `c4d_material` — create standard materials (color, luminance/emission, transparency, reflection), assign, modify, list, delete.
- `c4d_render` — render real images with Cinema 4D’s CPU Standard renderer by default and optionally return the picture inline; change render settings.
- `c4d_python` — **full local Python API access** in Cinema 4D’s main thread: arbitrary C4D API code, scene edits, automation, and filesystem access available to the current user.

## Architecture

```text
DSH (mcp__c4d__*)
        │ stdio, newline-delimited JSON
        ▼
server.py (stdlib Python)
        │ TCP 127.0.0.1:18765, JSON lines
        ▼
c4d_mcp_bridge.pyp (inside Cinema 4D)
        │ MessageData queue + SpecialEventAdd / timer
        ▼
Cinema 4D main thread: structured actions + Python API
```

Cinema 4D’s Python API is not thread-safe. The socket thread only parses/queues requests; all C4D operations execute on the main thread via a `MessageData` plugin. The server launches `/Applications/Maxon Cinema 4D 2024/Cinema 4D.app` in the background when needed, then waits for the loopback bridge.

## Requirements

- macOS and Cinema 4D 2024.x (developed and tested on 2024.2.0).
- DeepSeek Harness 0.3.0-rc.4 or compatible with MCP manager server rows and custom MCP servers UI.
- `/usr/bin/python3` (the system Python already on macOS) for the MCP server. No third-party Python packages are required.

## Install

```bash
git clone https://github.com/Uplivel/dsh-c4d-mcp.git
cd dsh-c4d-mcp
./setup.sh
```

`setup.sh`:

1. Finds your `~/Library/Preferences/Maxon/Maxon Cinema 4D 2024_*/plugins` directory and copies `c4d_mcp_bridge.pyp` into `C4DMCP/`. Override with `C4D_PLUGIN_DIR=/custom/path/C4DMCP`.
2. Generates `cordis.patch.yml` with this checkout’s absolute path and the Cinema 4D executable path. The generated config is git-ignored.

Then restart Cinema 4D if it is open, and in DeepSeek Harness choose **Plugins → Add plugin**, select this repository directory, and enable it. The custom server appears as `c4d` under **Plugins → Connectors → Custom MCP servers**.

If Cinema 4D is not running, the first `mcp__c4d__*` operation launches it automatically (about 7–10 seconds in testing) and waits for the bridge. If Cinema 4D was already running before the plugin was installed, restart it once so it loads the bridge plugin.

To update only the Cinema 4D-side plugin after editing `c4d_mcp_bridge.pyp`:

```bash
./copy_plugin_to_c4d.sh
```

## Example prompts

- “Use Cinema 4D to build an orange cube and blue sphere on a floor with a camera, key light, and a 1280×720 preview render.”
- “Open this `.c4d` project, change the hero material to teal, render the current frame, and export FBX.”
- “Use Python inside Cinema 4D to build a parametric array of objects and animate them.”
- “Render the active document at 1920×1080 with the Standard renderer and save the PNG next to the project.”

## Runtime and security notes

- The bridge listens only on `127.0.0.1:18765`; any local process running as your user can connect. There is no additional authentication layer.
- `c4d_python` can mutate the active document, load/save files, and invoke arbitrary C4D APIs with your user permissions. Treat it as a full-trust local tool.
- `c4d_render` uses the CPU Standard renderer (`RDATA_RENDERENGINE=0`) by default. In testing, this machine’s default Redshift engine failed with `RENDERRESULT_OUTOFMEMORY` because the Maxon App licensing service was absent. Standard rendering, geometry, Python, save/load, and FBX/OBJ/GLTF export worked. You can explicitly pass `renderer` in render args if another engine is properly licensed.
- C4D prints Maxon App/licensing warnings in its startup log when Maxon App is not installed. Those warnings are independent of the bridge plugin; see `~/.c4d-mcp/logs/c4d_stdout.log` and `~/.c4d-mcp/bridge.log` for diagnosis.
- Runtime state and logs are written to `~/.c4d-mcp/`.

## Tested capabilities

Through the MCP tools (and direct bridge tests) the integration has been exercised for: scene creation with multiple objects/materials/cameras/lights; camera `look_at`; object and material parameter edits; actual Standard render to PNG and inline image return; `.c4d` save/reload; FBX, OBJ, and GLTF export; undo/redo; raw Python `exec`/`eval`; scene discovery; and automatic launch after Cinema 4D is closed.

## Files

| File | Purpose |
|---|---|
| `c4d_mcp_bridge.pyp` | Cinema 4D MessageData/socket bridge installed into the user plugins folder |
| `server.py` | Zero-dependency MCP stdio server that launches/bridges to Cinema 4D |
| `setup.sh` | Installs the bridge `.pyp` and renders local `cordis.patch.yml` |
| `copy_plugin_to_c4d.sh` | Re-deploys the bridge plugin only |
| `cordis.patch.yml.template` | DSH MCP manager server-row template |
| `package.json` / `locale/*.json` / `icon.svg` | DSH bundle manifest and display metadata |

## Uninstall

1. Remove **Cinema 4D MCP bridge** in DSH’s plugin manager.
2. Quit Cinema 4D and delete `~/Library/Preferences/Maxon/Maxon Cinema 4D 2024_*/plugins/C4DMCP/`.
3. Optionally remove `~/.c4d-mcp/` for logs and runtime state.

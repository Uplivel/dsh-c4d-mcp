#!/bin/zsh
set -euo pipefail

ROOT="${0:A:h}"
MODE="${1:-all}"
C4D_EXE="${C4D_APP_PATH:-/Applications/Maxon Cinema 4D 2024/Cinema 4D.app/Contents/MacOS/Cinema 4D}"

if [[ -z "${C4D_PLUGIN_DIR:-}" ]]; then
  setopt nullglob
  PREF_DIRS=("$HOME/Library/Preferences/Maxon/Maxon Cinema 4D 2024_"*/)
  if (( ${#PREF_DIRS[@]} == 0 )); then
    echo "No Cinema 4D 2024 preferences directory found. Launch Cinema 4D once, or set C4D_PLUGIN_DIR=/path/to/plugins/C4DMCP." >&2
    exit 1
  fi
  C4D_PLUGIN_DIR="${PREF_DIRS[1]}plugins/C4DMCP"
fi
mkdir -p "$C4D_PLUGIN_DIR"
cp "$ROOT/c4d_mcp_bridge.pyp" "$C4D_PLUGIN_DIR/c4d_mcp_bridge.pyp"
echo "Installed Cinema 4D bridge plugin: $C4D_PLUGIN_DIR/c4d_mcp_bridge.pyp"

if [[ "$MODE" == "--plugin-only" ]]; then exit 0; fi

PY="$(command -v python3)"
"$PY" - "$ROOT" "$C4D_EXE" <<'PY'
import pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
c4d_exe = sys.argv[2]
template = (root / "cordis.patch.yml.template").read_text(encoding="utf-8")
for key, value in {"{{ROOT}}": str(root), "{{HOME}}": str(pathlib.Path.home()), "{{C4D_EXE}}": c4d_exe}.items():
    template = template.replace(key, value)
(root / "cordis.patch.yml").write_text(template, encoding="utf-8")
print("Wrote", root / "cordis.patch.yml")
PY

echo "Cinema 4D MCP plugin is ready."
echo "Restart Cinema 4D if it is already open, then install this directory as a local plugin in DSH (Plugins > Add plugin)."
echo "It will appear under Plugins > Connectors > Custom MCP servers as c4d and launch Cinema 4D on demand."

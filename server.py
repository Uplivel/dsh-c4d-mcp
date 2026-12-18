#!/usr/bin/env python3
"""Cinema 4D 2024 MCP server (stdio, zero third-party dependencies).

Bridges MCP stdio calls to the loopback C4D bridge plugin running inside
Cinema 4D. The plugin dispatches every operation onto Cinema 4D's main thread.
"""
import os
import sys
import json
import time
import socket
import base64
import subprocess
import traceback
from collections import deque

SERVER_NAME = "cinema4d-mcp"
SERVER_VERSION = "1.0.0"
HOME = os.path.expanduser("~/.c4d-mcp")
STATE_PATH = os.path.join(HOME, "bridge.json")
LOG_DIR = os.path.join(HOME, "logs")
BOOT_LOG = os.path.join(HOME, "boot.log")
BRIDGE_LOG = os.path.join(HOME, "bridge.log")
STDOUT_LOG = os.path.join(LOG_DIR, "c4d_stdout.log")
DEFAULT_EXE = "/Applications/Maxon Cinema 4D 2024/Cinema 4D.app/Contents/MacOS/Cinema 4D"
C4D_EXE = os.path.expanduser(os.environ.get("C4D_APP_PATH", DEFAULT_EXE))
PORT_HINT = int(os.environ.get("C4D_MCP_PORT", "18765"))
DEFAULT_TIMEOUT = float(os.environ.get("C4D_MCP_TIMEOUT", "120"))
LAUNCH_TIMEOUT = float(os.environ.get("C4D_MCP_LAUNCH_TIMEOUT", "90"))
AUTO_LAUNCH = os.environ.get("C4D_MCP_AUTO_LAUNCH", "1").strip().lower() not in ("0", "false", "no", "off")
_REQ_ID = [0]

INSTRUCTIONS = (
    "Local Cinema 4D 2024 bridge with full Cinema 4D Python API access. "
    "Start with c4d_status; use c4d_scene action=info to inspect the active document, "
    "c4d_object and c4d_material for structured edits, c4d_render for actual rendered images, "
    "and c4d_python for unrestricted code in the live Cinema 4D main thread. "
    "Changes mutate the active document; save explicit paths when needed. "
    "Camera and light look_at targets are [x,y,z] world coordinates. "
    "When Cinema 4D is not running the server can launch it automatically on the first operation."
)


class BridgeUnavailable(RuntimeError):
    pass


def _ensure_home():
    os.makedirs(LOG_DIR, exist_ok=True)


def _mcp_log(message):
    try:
        _ensure_home()
        with open(os.path.join(LOG_DIR, "mcp.log"), "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except Exception:
        pass


def _tail(path, limit=12000):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
        return data[-limit:]
    except Exception:
        return ""


def _state_info():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _port_candidates():
    ports = []
    st = _state_info()
    for p in (PORT_HINT, st.get("port") if st else None, 18765, 18766):
        try:
            p = int(p)
        except Exception:
            continue
        if p not in ports:
            ports.append(p)
    return ports


def _rpc_port(port, command, params=None, timeout=DEFAULT_TIMEOUT):
    _REQ_ID[0] += 1
    req_id = _REQ_ID[0]
    payload = {"id": req_id, "command": command, "params": params or {}, "timeout": float(timeout)}
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        s.settimeout(float(timeout) + 8.0)
        s.sendall(raw)
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 64 * 1024 * 1024:
                raise RuntimeError("Bridge response exceeded 64 MiB")
    finally:
        s.close()
    if b"\n" not in buf:
        raise BridgeUnavailable("Cinema 4D bridge closed the connection without a response")
    try:
        resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    except Exception as exc:
        raise BridgeUnavailable("Invalid response from C4D bridge: " + str(exc))
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or "Cinema 4D bridge returned an error")
    return resp.get("result")


def _try_ping(ports, timeout=5.0):
    last = None
    for port in ports:
        try:
            result = _rpc_port(port, "ping", {}, timeout=timeout)
            return port, result
        except Exception as exc:
            last = exc
    return None, last


def _launch_c4d():
    _ensure_home()
    if not os.path.isfile(C4D_EXE):
        raise RuntimeError("Cinema 4D executable not found: " + C4D_EXE)
    # Never start a duplicate instance. If one is running but not bridged, the
    # plugin needs a restart (it is loaded at application startup).
    try:
        pg = subprocess.run(["pgrep", "-f", "Cinema 4D.app/Contents/MacOS/Cinema 4D"], capture_output=True, text=True, timeout=5)
        if pg.returncode == 0 and pg.stdout.strip():
            raise RuntimeError(
                "Cinema 4D is already running but the MCP bridge is not reachable. "
                "Quit and reopen Cinema 4D once so the installed bridge plugin is loaded."
            )
    except subprocess.TimeoutExpired:
        pass
    log = open(os.path.join(LOG_DIR, "c4d_stdout.log"), "ab")
    env = os.environ.copy()
    env["C4D_MCP_PORT"] = str(PORT_HINT)
    proc = subprocess.Popen(
        [C4D_EXE], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        cwd=os.path.dirname(C4D_EXE), env=env, start_new_session=True,
    )
    return proc.pid


def _bridge(command, params=None, timeout=DEFAULT_TIMEOUT, allow_launch=True):
    ports = _port_candidates()
    port = _try_ping(ports, timeout=4.0)[0]
    if port is not None:
        return _rpc_port(port, command, params or {}, timeout=timeout)
    if not allow_launch or not AUTO_LAUNCH:
        raise BridgeUnavailable(
            "Cinema 4D MCP bridge is not reachable on 127.0.0.1. "
            "Start Cinema 4D with the bridge plugin installed, or call c4d_status with launch=true."
        )
    pid = _launch_c4d()
    deadline = time.time() + LAUNCH_TIMEOUT
    last_err = None
    while time.time() < deadline:
        port, result = _try_ping(_port_candidates(), timeout=3.0)
        if port is not None:
            return _rpc_port(port, command, params or {}, timeout=timeout)
        last_err = result
        time.sleep(1.0)
    detail = _tail(BRIDGE_LOG, 1500) or _tail(BOOT_LOG, 1500) or _tail(STDOUT_LOG, 1500)
    raise BridgeUnavailable(
        "Cinema 4D was launched (pid %s) but the bridge did not become ready within %.0fs. Last error: %s. Logs: %s" %
        (pid, LAUNCH_TIMEOUT, last_err, detail)
    )


def _base_tools():
    action = lambda values, desc: {"type": "string", "enum": values, "description": desc}
    obj = {"type": "object", "additionalProperties": True}
    return [
        {
            "name": "c4d_status",
            "description": "Check the local Cinema 4D MCP bridge, active document, port and process. Optionally launch Cinema 4D and wait for the bridge (launch=true). Read-only by default.",
            "inputSchema": {"type": "object", "properties": {"launch": {"type": "boolean", "description": "Launch Cinema 4D if the bridge is not already running.", "default": False}, "logs": {"type": "boolean", "description": "Include recent bridge/C4D log tails.", "default": False}}},
        },
        {
            "name": "c4d_scene",
            "description": "Inspect or manage the active Cinema 4D document. Actions: info (full scene snapshot), new (blank document), load (args.path), save (args.path .c4d), export (args.path + args.format fbx/obj/gltf/…), set_settings (fps, min_frame, max_frame, loop_min_frame, loop_max_frame, frame), set_time (frame or seconds), undo, redo, plugins (list installed C4D plugins), logs (plugin/C4D logs). All args go in the args object.",
            "inputSchema": {"type": "object", "properties": {"action": action(["info", "new", "load", "save", "export", "set_settings", "set_time", "undo", "redo", "plugins", "logs"], "Operation to perform."), "args": dict(obj, description="Action arguments, e.g. {path:'/abs/scene.c4d'} or {frame:30}.")}, "required": ["action"]},
        },
        {
            "name": "c4d_object",
            "description": "Read or modify objects in the active Cinema 4D document. Actions: list/get; create (type cube/sphere/cylinder/cone/torus/plane/tube/pyramid/disc/platonic/null/camera/light, name, size/radius/height, position, rotation_deg [H,P,B], scale, look_at [x,y,z] for cameras/lights, material, params dict); transform (target, position, rotation_deg, scale, look_at, relative, space); set_params (target, params dict with C4D names or numeric IDs); get_params (target, limit); delete (target); select (targets list or [] to clear). Targets resolve by unique object name, hierarchy path or GUID.",
            "inputSchema": {"type": "object", "properties": {"action": action(["list", "get", "create", "transform", "set_params", "get_params", "delete", "select"], "Operation to perform."), "args": dict(obj, description="Action arguments.")}, "required": ["action"]},
        },
        {
            "name": "c4d_material",
            "description": "Read or modify Cinema 4D materials. Actions: list; create (name, color [r,g,b] 0-1 or 0-255, brightness, emission/luminance, transparency, reflection, params, assign_to object name or list, replace); assign (material, targets list or selected when omitted, replace); set (target material name, params dict of C4D material parameter names/IDs); delete (target). Standard materials use a real color channel; advanced shaders can be added through c4d_python.",
            "inputSchema": {"type": "object", "properties": {"action": action(["list", "create", "assign", "set", "delete"], "Operation to perform."), "args": dict(obj, description="Action arguments.")}, "required": ["action"]},
        },
        {
            "name": "c4d_render",
            "description": "Render real images from the active Cinema 4D document using the CPU Standard renderer by default. Action frame: args.output_path, width, height, frame, renderer (0=Standard; 1023342=Physical if installed), format png/jpg/tif/bmp/exr, inline (default true; returns image when under 4 MiB). Action settings: width/height/resolution, engine, params dict. Standard renderer is forced by default because this machine's default Redshift engine is unavailable without licensing.",
            "inputSchema": {"type": "object", "properties": {"action": action(["frame", "settings"], "Operation to perform."), "args": dict(obj, description="Render arguments.")}, "required": ["action"]},
        },
        {
            "name": "c4d_python",
            "description": "HIGHEST PRIVILEGE: execute unrestricted Python inside the live Cinema 4D 2024 process on its main thread with full Python API access. Globals include c4d, doc, op, selected, arg, plugins, documents, bitmaps, utils, find_object(name), find_material(name), get_objects(), selected_objects(), begin_undo(), end_undo(), emit_undo_change(node), emit_undo_new(node), event_add(). Set RESULT (or use mode='eval') to return a JSON-serializable value. stdout/stderr are captured; tracebacks are returned on error. Default execution mutates the active document; pass undo=true to bracket StartUndo/EndUndo.",
            "inputSchema": {"type": "object", "properties": {"code": {"type": "string", "description": "Python source, or an expression with mode='eval'."}, "mode": {"type": "string", "enum": ["exec", "eval"], "default": "exec"}, "undo": {"type": "boolean", "default": False, "description": "Bracket execution with Cinema 4D StartUndo/EndUndo."}, "args": {"description": "Any JSON value available as 'arg' inside the script."}, "timeout": {"type": "number", "default": 120, "description": "Seconds to wait for Cinema 4D's main thread."}}, "required": ["code"]},
        },
    ]


def _text_result(text, is_error=False, structured=None):
    res = {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}
    if structured is not None:
        res["structuredContent"] = structured
    return res


def _json_text(obj, limit=30000):
    s = json.dumps(obj, ensure_ascii=False, indent=2)
    if len(s) > limit:
        s = s[:limit] + "\n… (truncated)"
    return s


def _handle_status(args):
    launch = bool(args.get("launch", False))
    ports = _port_candidates()
    port, info = _try_ping(ports, timeout=4.0)
    if port is None and launch:
        _launch_c4d()
        deadline = time.time() + LAUNCH_TIMEOUT
        while time.time() < deadline:
            port, info = _try_ping(_port_candidates(), timeout=3.0)
            if port is not None:
                break
            time.sleep(1.0)
    out = {"connected": port is not None, "port": port, "app_path": C4D_EXE, "auto_launch": AUTO_LAUNCH, "bridge": info if port is not None else None, "state": _state_info()}
    if port is None:
        out["error"] = str(info) if info else "Cinema 4D bridge is not reachable"
        out["hint"] = "Start Cinema 4D, or call c4d_status with launch=true. The bridge plugin is loaded at application startup."
    if args.get("logs"):
        out["logs"] = {"bridge": _tail(BRIDGE_LOG, 3000), "boot": _tail(BOOT_LOG, 1500), "c4d_stdout": _tail(STDOUT_LOG, 3000)}
    return _json_text(out), out


def _handle_scene(args):
    action = str(args.get("action", "info"))
    a = args.get("args") or {}
    if action == "info":
        return _bridge("get_scene", a, timeout=float(args.get("timeout", 60)))
    if action == "new":
        return _bridge("new_document", a, timeout=60)
    if action == "load":
        return _bridge("load_document", a, timeout=180)
    if action == "save":
        return _bridge("save_document", a, timeout=120)
    if action == "export":
        return _bridge("export_scene", a, timeout=180)
    if action == "set_settings":
        return _bridge("set_doc_settings", a, timeout=60)
    if action == "set_time":
        return _bridge("set_time", a, timeout=60)
    if action in ("undo", "redo"):
        return _bridge("undo_redo", {"action": action}, timeout=60)
    if action == "plugins":
        return _bridge("list_plugins", a, timeout=120)
    if action == "logs":
        return {"bridge": _tail(BRIDGE_LOG, 12000), "boot": _tail(BOOT_LOG, 5000), "c4d_stdout": _tail(STDOUT_LOG, 12000)}
    raise ValueError("Unknown c4d_scene action: " + action)


def _handle_object(args):
    action = str(args.get("action", "list"))
    a = args.get("args") or {}
    if action == "list":
        return _bridge("get_scene", a, timeout=float(args.get("timeout", 60)))
    if action == "get":
        return _bridge("get_object", a, timeout=60)
    if action == "create":
        return _bridge("create_object", a, timeout=60)
    if action == "transform":
        return _bridge("transform_object", a, timeout=60)
    if action == "set_params":
        p = {"scope": "object", "target": a.get("target"), "params": a.get("params") or {}}
        return _bridge("set_params", p, timeout=60)
    if action == "get_params":
        return _bridge("get_params", {"scope": "object", "target": a.get("target"), "limit": a.get("limit", 400)}, timeout=60)
    if action == "delete":
        return _bridge("delete_object", a, timeout=60)
    if action == "select":
        return _bridge("select_objects", a, timeout=60)
    raise ValueError("Unknown c4d_object action: " + action)


def _handle_material(args):
    action = str(args.get("action", "list"))
    a = dict(args.get("args") or {})
    if action == "list":
        return _bridge("material_op", {"action": "list"}, timeout=60)
    if action == "create":
        a["action"] = "create"
        return _bridge("material_op", a, timeout=60)
    if action == "assign":
        return _bridge("assign_material", a, timeout=60)
    if action == "set":
        a["action"] = "set"
        return _bridge("material_op", a, timeout=60)
    if action == "delete":
        a["action"] = "delete"
        return _bridge("material_op", a, timeout=60)
    raise ValueError("Unknown c4d_material action: " + action)


def _handle_render(args):
    action = str(args.get("action", "frame"))
    a = dict(args.get("args") or {})
    if action == "settings":
        return _bridge("set_render_settings", a, timeout=60)
    if action != "frame":
        raise ValueError("Unknown c4d_render action: " + action)
    timeout = float(args.get("timeout", a.pop("timeout", 300)))
    inline = bool(a.pop("inline", True))
    result = _bridge("render_frame", a, timeout=timeout)
    blocks = [{"type": "text", "text": _json_text(result)}]
    path = result.get("path") if isinstance(result, dict) else None
    if inline and path and os.path.isfile(path):
        size = os.path.getsize(path)
        if size <= 4 * 1024 * 1024:
            ext = os.path.splitext(path)[1].lower()
            mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".bmp": "image/bmp", ".tif": "image/tiff"}.get(ext)
            if mime:
                try:
                    with open(path, "rb") as fh:
                        blocks.append({"type": "image", "data": base64.b64encode(fh.read()).decode("ascii"), "mimeType": mime})
                except Exception:
                    pass
    return ("RICH", blocks, result)


def _handle_python(args):
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code must be a non-empty string")
    p = {"code": code, "mode": args.get("mode", "exec"), "undo": bool(args.get("undo", False)), "event": bool(args.get("event", True))}
    if "args" in args:
        p["args"] = args.get("args")
    timeout = float(args.get("timeout", 120))
    return _bridge("execute_python", p, timeout=timeout)


def call_tool(name, args):
    args = args or {}
    if name == "c4d_status":
        text, _ = _handle_status(args)
        return _text_result(text)
    if name == "c4d_scene":
        result = _handle_scene(args)
        return _text_result(_json_text(result), structured=result if isinstance(result, dict) else None)
    if name == "c4d_object":
        result = _handle_object(args)
        return _text_result(_json_text(result), structured=result if isinstance(result, dict) else None)
    if name == "c4d_material":
        result = _handle_material(args)
        return _text_result(_json_text(result), structured=result if isinstance(result, dict) else None)
    if name == "c4d_render":
        out = _handle_render(args)
        if isinstance(out, tuple) and len(out) == 3 and out[0] == "RICH":
            _, blocks, result = out
            res = {"content": blocks, "isError": False}
            if isinstance(result, dict):
                res["structuredContent"] = result
            return res
        return _text_result(_json_text(out), structured=out if isinstance(out, dict) else None)
    if name == "c4d_python":
        result = _handle_python(args)
        lines = [json.dumps(result, ensure_ascii=False, indent=2)]
        return _text_result("\n".join(lines), structured=result if isinstance(result, dict) else None)
    raise ValueError("Unknown tool: " + str(name))


def _read_message(stream):
    # MCP stdio is newline-delimited JSON. A Content-Length header is also
    # accepted for compatibility with older manual test clients.
    while True:
        line = stream.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hline = stream.readline()
                if not hline or hline in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None
            return json.loads(body.decode("utf-8"))
        return json.loads(stripped.decode("utf-8"))


def _write_message(stream, obj):
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(data + b"\n")
    stream.flush()


def _send(stream, obj):
    _write_message(stream, obj)


def main():
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    _mcp_log("server start pid=%s args=%r" % (os.getpid(), sys.argv))
    while True:
        try:
            msg = _read_message(stdin)
        except Exception as exc:
            _mcp_log("read error: %r" % (exc,))
            break
        if msg is None:
            _mcp_log("stdin closed")
            break
        method = msg.get("method")
        req_id = msg.get("id")
        _mcp_log("recv method=%s id=%s" % (method, req_id))
        if method == "initialize":
            params = msg.get("params") or {}
            version = params.get("protocolVersion") or "2025-06-18"
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            }})
            _mcp_log("initialize reply protocol=%s client=%r" % (version, params.get("clientInfo")))
        elif method == "notifications/initialized" or method == "initialized":
            continue
        elif method == "ping":
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _base_tools()}})
            _mcp_log("tools/list replied %d tools" % len(_base_tools()))
        elif method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            try:
                result = call_tool(name, arguments)
            except Exception as exc:
                _mcp_log("tool error %s: %r" % (name, exc))
                result = _text_result("Cinema 4D MCP error: " + str(exc) + "\n" + traceback.format_exc()[-2000:], is_error=True)
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": result})
        elif method == "resources/list":
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
        elif method == "prompts/list":
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
        elif method == "shutdown":
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method and method.startswith("notifications/"):
            continue
        elif req_id is not None:
            _mcp_log("unknown method %s" % method)
            _send(stdout, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found: " + str(method)}})


if __name__ == "__main__":
    main()

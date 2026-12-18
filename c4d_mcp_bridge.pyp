"""Cinema 4D MCP Bridge plugin.

Runs inside Cinema 4D 2024 and exposes a loopback-only JSON-lines RPC socket.
All scene operations are dispatched to Cinema 4D's main thread through a
MessageData plugin. The companion MCP server lives in ../server.py.
"""
import os
import sys
import io
import json
import math
import time
import queue
import socket
import threading
import traceback
import contextlib
import base64

try:
    import c4d
    from c4d import plugins, documents, bitmaps, utils
except Exception:  # pragma: no cover - allows syntax checking outside C4D
    c4d = None
    plugins = documents = bitmaps = utils = None

BRIDGE_VERSION = "1.0.0"
PLUGIN_ID = 1069877
HOME_DIR = os.path.expanduser("~/.c4d-mcp")
LOG_DIR = os.path.join(HOME_DIR, "logs")
BRIDGE_STATE_FILE = os.path.join(HOME_DIR, "bridge.json")
BRIDGE_LOG_FILE = os.path.join(HOME_DIR, "bridge.log")
MAX_COMMAND_BYTES = 16 * 1024 * 1024
MAX_RESPONSE_CHARS = 2_000_000
DEFAULT_TIMEOUT = 120.0
_SPECIAL_EVENT_ID = PLUGIN_ID
_BOOT_WRITTEN = False
_LOG_LOCK = threading.Lock()

_DEFAULT_PORT = 18765
try:
    _PORT = int(os.environ.get("C4D_MCP_PORT", str(_DEFAULT_PORT)))
except Exception:
    _PORT = _DEFAULT_PORT
_HOST = "127.0.0.1"


def _log(message):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {message}\n"
        with _LOG_LOCK:
            with open(BRIDGE_LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
        try:
            if sys.stderr is not None:
                sys.stderr.write("[C4D-MCP] " + str(message) + "\n")
                sys.stderr.flush()
        except Exception:
            pass
    except Exception:
        pass


def _boot(extra=""):
    global _BOOT_WRITTEN
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if _BOOT_WRITTEN and not extra:
            return
        _BOOT_WRITTEN = True
        with open(os.path.join(HOME_DIR, "boot.log"), "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] import ok pid={os.getpid()} {extra}\n")
    except Exception:
        pass


def _write_state(port, status="starting"):
    try:
        os.makedirs(HOME_DIR, exist_ok=True)
        obj = {
            "pid": os.getpid(),
            "port": int(port),
            "status": status,
            "bridge_version": BRIDGE_VERSION,
            "plugin_id": PLUGIN_ID,
            "updated_at": time.time(),
            "c4d_version": int(c4d.GetC4DVersion()) if c4d is not None else None,
            "python": sys.version.split()[0],
        }
        tmp = BRIDGE_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
        os.replace(tmp, BRIDGE_STATE_FILE)
    except Exception as exc:
        _log("write_state failed: " + str(exc))


def _num(v, default=0.0):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except Exception:
        return default


def _vec(value, default=None):
    if default is None:
        default = (0.0, 0.0, 0.0)
    if isinstance(value, c4d.Vector) if c4d is not None else False:
        return value
    if isinstance(value, (list, tuple)):
        if len(value) == 1:
            s = _num(value[0])
            return c4d.Vector(s, s, s)
        vals = list(value) + list(default)
        return c4d.Vector(_num(vals[0]), _num(vals[1]), _num(vals[2]))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        s = _num(value)
        return c4d.Vector(s, s, s)
    return c4d.Vector(*default)


def _vec3(value, default=None):
    if default is None:
        default = (0.0, 0.0, 0.0)
    if isinstance(value, (list, tuple)):
        vals = list(value) + list(default)
        return c4d.Vector(_num(vals[0], default[0]), _num(vals[1], default[1]), _num(vals[2], default[2]))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        s = _num(value)
        return c4d.Vector(s, s, s)
    return c4d.Vector(*default)


def _v3(v):
    try:
        return [float(v.x), float(v.y), float(v.z)]
    except Exception:
        return [0.0, 0.0, 0.0]


def jsonable(value, depth=0, seen=None):
    """Convert C4D values into bounded JSON-safe Python structures."""
    if seen is None:
        seen = set()
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if c4d is not None and isinstance(value, c4d.Vector):
        return _v3(value)
    if c4d is not None and isinstance(value, c4d.Matrix):
        return {"off": _v3(value.off), "v1": _v3(value.v1), "v2": _v3(value.v2), "v3": _v3(value.v3)}
    if isinstance(value, dict):
        if depth >= 8:
            return str(value)[:500]
        out = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 200:
                out["_truncated"] = True
                break
            out[str(k)] = jsonable(v, depth + 1, seen)
        return out
    if isinstance(value, (list, tuple, set)):
        if depth >= 8:
            return str(value)[:500]
        vals = list(value)
        return [jsonable(v, depth + 1, seen) for v in vals[:500]]
    if isinstance(value, (bytes, bytearray)):
        return {"_type": "bytes", "base64": base64.b64encode(bytes(value[:4096])).decode("ascii"), "size": len(value)}
    oid = id(value)
    if oid in seen:
        return f"<recursive {type(value).__name__}>"
    seen.add(oid)
    try:
        if c4d is not None and isinstance(value, c4d.BaseList2D):
            d = {"_type": type(value).__name__, "name": _name_of(value), "type_id": _type_id(value)}
            if isinstance(value, c4d.BaseObject):
                d["guid"] = _guid(value)
            return d
        if c4d is not None and isinstance(value, c4d.BaseContainer):
            out = {}
            for i, (k, v) in enumerate(value):
                if i >= 200:
                    out["_truncated"] = True
                    break
                out[str(k)] = jsonable(v, depth + 1, seen)
            return out
        if hasattr(value, "tolist"):
            try:
                return jsonable(value.tolist(), depth + 1, seen)
            except Exception:
                pass
        return f"<{type(value).__name__}: {repr(value)[:400]}>"
    finally:
        seen.discard(oid)


def _guid(obj):
    try:
        return int(obj.GetGUID())
    except Exception:
        return None


def _type_id(obj):
    try:
        return int(obj.GetType())
    except Exception:
        return None


def _type_name(obj):
    try:
        return str(obj.GetTypeName())
    except Exception:
        try:
            return type(obj).__name__
        except Exception:
            return "Unknown"


def _name_of(obj):
    try:
        return str(obj.GetName())
    except Exception:
        return _type_name(obj)


_CONST_NAMES = {}
try:
    if c4d is not None:
        for _n in dir(c4d):
            if _n.startswith("_"):
                continue
            try:
                _v = getattr(c4d, _n)
            except Exception:
                continue
            if isinstance(_v, (int, float)) and not isinstance(_v, bool):
                _CONST_NAMES.setdefault(int(_v), _n)
except Exception:
    pass


def _param_id(key, scope="object"):
    if isinstance(key, int):
        return key
    key = str(key).strip()
    if key.isdigit() or (key.startswith("-") and key[1:].isdigit()):
        return int(key)
    if key.startswith("c4d."):
        key = key[4:]
    if scope == "render" and not key.startswith("RDATA_") and not key.startswith("RENDER"):
        cand = "RDATA_" + key.upper()
        if hasattr(c4d, cand):
            return getattr(c4d, cand)
    val = getattr(c4d, key, None)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val)
    return None


def iter_objects(doc):
    """Yield (object, path, depth) in scene hierarchy order."""
    if doc is None:
        return
    def walk(first, parent_path, depth):
        obj = first
        while obj is not None:
            name = _name_of(obj)
            path = (parent_path + "/" + name) if parent_path else name
            yield obj, path, depth
            child = obj.GetDown()
            if child is not None:
                yield from walk(child, path, depth + 1)
            obj = obj.GetNext()
    yield from walk(doc.GetFirstObject(), "", 0)


def resolve_object(doc, target):
    if doc is None:
        raise RuntimeError("No active Cinema 4D document")
    if target is None or str(target).strip() == "":
        raise ValueError("Object target is required (name, path, or numeric GUID)")
    if c4d is not None and isinstance(target, c4d.BaseObject):
        return target
    text = str(target).strip()
    if text.startswith("guid:"):
        text = text[5:]
    all_items = list(iter_objects(doc))
    if text.lstrip("-").isdigit():
        gid = int(text)
        for obj, path, depth in all_items:
            if _guid(obj) == gid:
                return obj
    exact = []
    low = text.lower()
    for obj, path, depth in all_items:
        if _name_of(obj).lower() == low or path.lower() == low:
            exact.append((obj, path))
    if len(exact) == 1:
        return exact[0][0]
    if len(exact) > 1:
        paths = [p for _, p in exact[:20]]
        raise ValueError(f"Object target {target!r} is ambiguous; use a unique path or GUID: {paths}")
    partial = [(obj, path) for obj, path, depth in all_items if low in _name_of(obj).lower() or low in path.lower()]
    if len(partial) == 1:
        return partial[0][0]
    if len(partial) > 1:
        raise ValueError(f"Object target {target!r} not found exactly; matches: {[p for _, p in partial[:20]]}")
    raise ValueError(f"Object target {target!r} was not found")


def resolve_material(doc, target, required=True):
    if doc is None:
        raise RuntimeError("No active Cinema 4D document")
    if target is None or str(target).strip() == "":
        if required:
            raise ValueError("Material target is required")
        return None
    text = str(target).strip().lower()
    mats = list(doc.GetMaterials() or [])
    exact = [m for m in mats if _name_of(m).lower() == text]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError(f"Material target {target!r} is ambiguous; use set name unique first")
    if text.startswith("guid:"):
        text = text[5:]
    if text.lstrip("-").isdigit():
        for m in mats:
            if _guid(m) == int(text):
                return m
    partial = [m for m in mats if text in _name_of(m).lower()]
    if len(partial) == 1:
        return partial[0]
    if required:
        raise ValueError(f"Material {target!r} not found; available: {[ _name_of(m) for m in mats ]}")
    return None


def _active_doc():
    doc = documents.GetActiveDocument() if documents is not None else None
    if doc is None:
        raise RuntimeError("Cinema 4D has no active document")
    return doc


def _event_add():
    try:
        c4d.EventAdd()
    except Exception:
        pass


def _draw_views():
    try:
        documents.DrawViews(documents.DRAWFLAGS_FORCEFULLREDRAW | documents.DRAWFLAGS_NO_THREAD | documents.DRAWFLAGS_NO_ANIMATION)
    except Exception:
        pass


def _start_undo(doc):
    try:
        doc.StartUndo()
        return True
    except Exception:
        return False


def _end_undo(doc):
    try:
        doc.EndUndo()
    except Exception:
        pass


def _undo_change(doc, node):
    try:
        doc.AddUndo(c4d.UNDOTYPE_CHANGE, node)
    except Exception:
        pass


def _undo_new(doc, node):
    try:
        doc.AddUndo(c4d.UNDOTYPE_NEW, node)
    except Exception:
        pass


def _undo_delete(doc, node):
    try:
        doc.AddUndo(c4d.UNDOTYPE_DELETEOBJ, node)
    except Exception:
        pass


def _object_info(obj, path="", depth=0, doc=None, selected_guids=None, include_tags=True, include_children=False):
    info = {
        "name": _name_of(obj),
        "type": _type_name(obj),
        "type_id": _type_id(obj),
        "guid": _guid(obj),
        "path": path,
        "depth": depth,
        "selected": bool(selected_guids and _guid(obj) in selected_guids),
    }
    for label, getter in (("position", "GetRelPos"), ("rotation_rad", "GetRelRot"), ("scale", "GetRelScale")):
        try:
            info[label] = _v3(getattr(obj, getter)())
        except Exception:
            pass
    try:
        info["world_position"] = _v3(obj.GetMg().off)
    except Exception:
        pass
    if "rotation_rad" in info:
        info["rotation_deg"] = [float(v) * 180.0 / math.pi for v in info["rotation_rad"]]
    for label, const_name in (("visibility_editor", "ID_BASEOBJECT_VISIBILITY_EDITOR"), ("visibility_render", "ID_BASEOBJECT_VISIBILITY_RENDER")):
        try:
            pid = getattr(c4d, const_name, None)
            if pid is not None:
                info[label] = int(obj[pid])
        except Exception:
            pass
    try:
        if hasattr(obj, "GetPointCount"):
            info["points"] = int(obj.GetPointCount())
        if hasattr(obj, "GetPolygonCount"):
            info["polygons"] = int(obj.GetPolygonCount())
    except Exception:
        pass
    if include_tags:
        tags = []
        try:
            tag = obj.GetFirstTag()
            while tag is not None:
                t = {"name": _name_of(tag), "type": _type_name(tag), "type_id": _type_id(tag)}
                try:
                    if tag.CheckType(c4d.Ttexture):
                        mat = tag.GetMaterial()
                        if mat is not None:
                            t["material"] = _name_of(mat)
                except Exception:
                    pass
                tags.append(t)
                tag = tag.GetNext()
        except Exception:
            pass
        if tags:
            info["tags"] = tags
    return info


def object_summaries(doc, target=None, max_count=2000, include_tags=True):
    selected = set()
    try:
        for o in doc.GetActiveObjects(0) or []:
            selected.add(_guid(o))
    except Exception:
        pass
    items = []
    target_obj = resolve_object(doc, target) if target not in (None, "") else None
    if target_obj is not None:
        cur = target_obj
        items = [(cur, _name_of(cur), 0)]
        # Add immediate children summary for a single-object request.
        sub = cur.GetDown()
        while sub is not None:
            items.append((sub, _name_of(cur) + "/" + _name_of(sub), 1))
            sub = sub.GetNext()
    else:
        items = list(iter_objects(doc))
    out = []
    for obj, path, depth in items[:max_count]:
        out.append(_object_info(obj, path, depth, doc, selected, include_tags))
    return out, len(items) > max_count


def scene_snapshot(doc=None, params=None):
    params = params or {}
    doc = doc or _active_doc()
    include_tags = bool(params.get("include_tags", True))
    max_objects = int(params.get("max_objects", 1500) or 1500)
    out = {"document": document_info(doc), "objects": [], "materials": material_summaries(doc)}
    items = list(iter_objects(doc))
    selected = set()
    try:
        for o in doc.GetActiveObjects(0) or []:
            selected.add(_guid(o))
    except Exception:
        pass
    for obj, path, depth in items[:max_objects]:
        out["objects"].append(_object_info(obj, path, depth, doc, selected, include_tags))
    out["object_count"] = len(items)
    out["truncated"] = len(items) > max_objects
    return out


def document_info(doc):
    fps = 24.0
    frame = 0.0
    min_frame = 0.0
    max_frame = 0.0
    try:
        fps = float(doc.GetFps() or 24.0)
    except Exception:
        pass
    try:
        frame = float(doc.GetTime().GetFrame(fps))
    except Exception:
        pass
    try:
        min_frame = float(doc.GetMinTime().GetFrame(fps))
    except Exception:
        pass
    try:
        max_frame = float(doc.GetMaxTime().GetFrame(fps))
    except Exception:
        pass
    info = {
        "name": "",
        "path": "",
        "fps": fps,
        "frame": frame,
        "min_frame": min_frame,
        "max_frame": max_frame,
        "object_count": sum(1 for _ in iter_objects(doc)),
        "material_count": len(list(doc.GetMaterials() or [])),
    }
    for label, getter in (("name", "GetDocumentName"), ("path", "GetDocumentPath")):
        try:
            info[label] = str(getattr(doc, getter)() or "")
        except Exception:
            pass
    try:
        rd = doc.GetActiveRenderData()
        info["render"] = {
            "width": int(rd[c4d.RDATA_XRES]) if hasattr(c4d, "RDATA_XRES") else None,
            "height": int(rd[c4d.RDATA_YRES]) if hasattr(c4d, "RDATA_YRES") else None,
            "engine": int(rd[c4d.RDATA_RENDERENGINE]) if hasattr(c4d, "RDATA_RENDERENGINE") else None,
        }
    except Exception:
        pass
    return info


def material_summaries(doc):
    mats = []
    for mat in list(doc.GetMaterials() or []):
        m = {"name": _name_of(mat), "type": _type_name(mat), "type_id": _type_id(mat), "guid": _guid(mat)}
        try:
            pid = getattr(c4d, "MATERIAL_COLOR_COLOR", None)
            if pid is not None:
                m["color"] = _v3(mat[pid])
        except Exception:
            pass
        for label, cname in (("use_color", "MATERIAL_USE_COLOR"), ("use_luminance", "MATERIAL_USE_LUMINANCE"), ("use_transparency", "MATERIAL_USE_TRANSPARENCY"), ("use_reflection", "MATERIAL_USE_REFLECTION")):
            try:
                pid = getattr(c4d, cname, None)
                if pid is not None:
                    m[label] = bool(mat[pid])
            except Exception:
                pass
        mats.append(m)
    return mats


def set_transform_impl(obj, params, doc):
    space = str(params.get("space", "rel")).lower()
    if "position" in params:
        val = _vec3(params["position"])
        if params.get("relative"):
            cur = obj.GetRelPos() if space == "rel" else obj.GetAbsPos()
            val = cur + val
        (obj.SetRelPos(val) if space == "rel" else obj.SetAbsPos(val))
    if "rotation_deg" in params:
        r = _vec3(params["rotation_deg"])
        rr = c4d.Vector(math.radians(r.x), math.radians(r.y), math.radians(r.z))
        if params.get("relative"):
            cur = obj.GetRelRot() if space == "rel" else obj.GetAbsRot()
            rr = cur + rr
        (obj.SetRelRot(rr) if space == "rel" else obj.SetAbsRot(rr))
    if "scale" in params:
        val = _vec3(params["scale"], (1, 1, 1))
        if params.get("relative"):
            cur = obj.GetRelScale() if space == "rel" else obj.GetAbsScale()
            val = c4d.Vector(cur.x * val.x, cur.y * val.y, cur.z * val.z)
        (obj.SetRelScale(val) if space == "rel" else obj.SetAbsScale(val))
    _undo_change(doc, obj) if False else None


def _aim_object(obj, target):
    """Rotate a camera/light (or any object) to look at a world-space point."""
    target_v = _vec3(target)
    try:
        origin = obj.GetAbsPos()
        obj.SetAbsRot(c4d.utils.VectorToHPB(target_v - origin))
    except Exception:
        origin = obj.GetMg().off
        obj.SetRelRot(c4d.utils.VectorToHPB(target_v - origin))


def _set_primitive_dimensions(obj, kind, p):
    size = p.get("size")
    if kind == "cube":
        if size is not None:
            obj[getattr(c4d, "PRIM_CUBE_LEN")] = _vec3(size, (200, 200, 200))
    elif kind == "sphere":
        rad = p.get("radius", size[0] if isinstance(size, (list, tuple)) and size else size)
        if rad is not None and hasattr(c4d, "PRIM_SPHERE_RAD"):
            obj[c4d.PRIM_SPHERE_RAD] = _num(rad, 100.0)
        if "segments" in p and hasattr(c4d, "PRIM_SPHERE_SUB"):
            obj[c4d.PRIM_SPHERE_SUB] = int(p["segments"])
    elif kind == "cylinder":
        rad = p.get("radius", 50.0)
        height = p.get("height", size[1] if isinstance(size, (list, tuple)) and len(size) >= 2 else 100.0)
        for nm, val in (("PRIM_CYLINDER_RADIUS", rad), ("PRIM_CYLINDER_HEIGHT", height)):
            pid = getattr(c4d, nm, None)
            if pid is not None:
                obj[pid] = _num(val)
        if "segments" in p and hasattr(c4d, "PRIM_CYLINDER_SEG"):
            obj[c4d.PRIM_CYLINDER_SEG] = int(p["segments"])
    elif kind == "cone":
        for nm, key, dflt in (("PRIM_CONE_BRAD", "bottom_radius", 100.0), ("PRIM_CONE_TRAD", "top_radius", 0.0), ("PRIM_CONE_HEIGHT", "height", 150.0)):
            pid = getattr(c4d, nm, None)
            if pid is not None:
                obj[pid] = _num(p.get(key, dflt))
        if "segments" in p and hasattr(c4d, "PRIM_CONE_SEG"):
            obj[c4d.PRIM_CONE_SEG] = int(p["segments"])
    elif kind == "torus":
        for names, key, dflt in ((["PRIM_TORUS_OUTERRAD", "PRIM_TORUS_RINGRAD"], "outer_radius", 100.0), (["PRIM_TORUS_INNERRAD", "PRIM_TORUS_PIPERAD"], "inner_radius", 25.0)):
            for nm in names:
                pid = getattr(c4d, nm, None)
                if pid is not None:
                    obj[pid] = _num(p.get(key, dflt))
                    break
    elif kind == "plane":
        for nm, key, dflt in (("PRIM_PLANE_WIDTH", "width", 400.0), ("PRIM_PLANE_HEIGHT", "height", 400.0)):
            pid = getattr(c4d, nm, None)
            if pid is not None:
                obj[pid] = _num(p.get(key, dflt))
    elif kind == "tube":
        for names, key, dflt in ((["PRIM_TUBE_OUTERRAD", "PRIM_TUBE_RADIUS", "PRIM_TUBE_ORAD"], "outer_radius", 100.0), (["PRIM_TUBE_INNERRAD", "PRIM_TUBE_IRADIUS", "PRIM_TUBE_IRAD"], "inner_radius", 50.0), (["PRIM_TUBE_HEIGHT"], "height", 200.0)):
            for nm in names:
                pid = getattr(c4d, nm, None)
                if pid is not None:
                    obj[pid] = _num(p.get(key, dflt))
                    break
    elif kind == "pyramid":
        pid = getattr(c4d, "PRIM_PYRAMID_LEN", None)
        if pid is not None and size is not None:
            obj[pid] = _vec3(size, (200, 200, 200))
    elif kind == "disc":
        for nm, key, dflt in (("PRIM_DISC_ORAD", "outer_radius", 100.0), ("PRIM_DISC_IRAD", "inner_radius", 0.0)):
            pid = getattr(c4d, nm, None)
            if pid is not None:
                obj[pid] = _num(p.get(key, dflt))
    elif kind == "platonic":
        if hasattr(c4d, "PRIM_PLATONIC_RAD"):
            obj[c4d.PRIM_PLATONIC_RAD] = _num(p.get("radius", 100.0))


def create_object_impl(doc, params):
    kind = str(params.get("type", "cube")).strip().lower()
    const_map = {
        "cube": "Ocube", "sphere": "Osphere", "cylinder": "Ocylinder", "cone": "Ocone",
        "torus": "Otorus", "plane": "Oplane", "tube": "Otube", "pyramid": "Opyramid",
        "disc": "Odisc", "platonic": "Oplatonic", "null": "Onull", "camera": "Ocamera", "light": "Olight",
    }
    const_name = const_map.get(kind, kind if kind.startswith("O") else None)
    oid = getattr(c4d, const_name, None) if const_name else None
    if oid is None:
        raise ValueError(f"Unknown primitive/object type {kind!r}. Supported: {', '.join(const_map)}")
    obj = c4d.BaseObject(oid)
    if obj is None:
        raise RuntimeError(f"Cinema 4D failed to create object type {kind!r}")
    name = str(params.get("name") or kind.capitalize())
    obj.SetName(name)
    _set_primitive_dimensions(obj, kind, params)
    parent = resolve_object(doc, params["parent"]) if params.get("parent") else None
    material = resolve_material(doc, params["material"]) if params.get("material") else None
    undo_ok = _start_undo(doc)
    inserted = False
    try:
        if undo_ok:
            _undo_new(doc, obj)
        doc.InsertObject(obj, parent=parent) if parent is not None else doc.InsertObject(obj)
        inserted = True
        if any(k in params for k in ("position", "rotation_deg", "scale")):
            try:
                set_transform_impl(obj, params, doc)
            except Exception:
                pass
        for vis_key, cname in (("visible", "ID_BASEOBJECT_VISIBILITY_EDITOR"), ("visible_render", "ID_BASEOBJECT_VISIBILITY_RENDER")):
            if vis_key in params:
                pid = getattr(c4d, cname, None)
                if pid is not None:
                    mode_on = getattr(c4d, "MODE_ON", 0)
                    mode_off = getattr(c4d, "MODE_OFF", 1)
                    obj[pid] = mode_on if bool(params[vis_key]) else mode_off
        if params.get("look_at") is not None:
            _aim_object(obj, params["look_at"])
        if material is not None:
            assign_material_to_object(doc, obj, material)
        if params.get("params") and isinstance(params["params"], dict):
            set_params_impl(doc, "object", obj, params["params"], record_undo=False)
        # Optional display color.
        if params.get("display_color") is not None:
            try:
                uc = getattr(c4d, "ID_BASEOBJECT_USECOLOR", None)
                col = getattr(c4d, "ID_BASEOBJECT_COLOR", None)
                if uc is not None and col is not None:
                    obj[uc] = getattr(c4d, "OBJECT_USECOLOR_ALWAYS", 2)
                    obj[col] = _vec3(params["display_color"], (0.8, 0.8, 0.8))
            except Exception:
                pass
    except Exception:
        if inserted:
            try:
                obj.Remove()
            except Exception:
                pass
        raise
    finally:
        if undo_ok:
            _end_undo(doc)
    try:
        doc.SetActiveObject(obj, c4d.SELECTION_NEW)
    except Exception:
        pass
    _event_add()
    path = name
    if parent is not None:
        for o, p, d in iter_objects(doc):
            if o == obj:
                path = p
                break
    return {"object": _object_info(obj, path, 0, doc, None, True), "primitive": kind}


def set_params_impl(doc, scope, node, params, record_undo=True):
    if not isinstance(params, dict) or not params:
        raise ValueError("'params' must be a non-empty object mapping parameter names/IDs to values")
    ok_undo = False
    if record_undo:
        try:
            doc.StartUndo()
            ok_undo = True
        except Exception:
            ok_undo = False
    changed = []
    errors = []
    if ok_undo:
        _undo_change(doc, node)
    for key, val in params.items():
        pid = _param_id(key, scope)
        if pid is None:
            errors.append({"key": str(key), "error": "unknown parameter name or ID"})
            continue
        try:
            try:
                current = node[pid]
            except Exception:
                current = None
            if c4d is not None and isinstance(current, c4d.Vector):
                value = _vec3(val)
            elif isinstance(current, bool):
                value = bool(val)
            elif isinstance(current, int) and not isinstance(current, bool):
                value = int(val)
            elif isinstance(current, float):
                value = _num(val)
            elif isinstance(current, str):
                value = str(val)
            elif isinstance(val, list) and len(val) >= 2:
                value = _vec3(val)
            else:
                value = val
            node[pid] = value
            changed.append({"key": str(key), "id": pid, "value": jsonable(value)})
        except Exception as exc:
            errors.append({"key": str(key), "id": pid, "error": str(exc)})
    if ok_undo:
        try:
            doc.EndUndo()
        except Exception:
            pass
    try:
        node.Message(c4d.MSG_UPDATE)
    except Exception:
        pass
    _event_add()
    if errors and not changed:
        raise ValueError("Could not set parameters: " + json.dumps(errors, ensure_ascii=False))
    return {"changed": changed, "errors": errors}


def get_params_impl(scope, node, limit=400):
    out = []
    try:
        desc = node.GetDescription(getattr(c4d, "DESCFLAGS_DESC_0", 0))
        seen = set()
        for bc, did, gid in desc:
            if len(out) >= int(limit):
                break
            try:
                try:
                    lvl = did[0]
                except Exception:
                    lvl = did
                pid = getattr(lvl, "id", None)
                if pid is None and isinstance(lvl, int):
                    pid = lvl
                if pid is None or int(pid) in seen:
                    continue
                seen.add(int(pid))
                try:
                    name = str(bc.GetString(getattr(c4d, "DESC_NAME", 0)) or "")
                except Exception:
                    name = ""
                if not name:
                    try:
                        name = str(bc.GetString(getattr(c4d, "DESC_SHORT_NAME", 0)) or "")
                    except Exception:
                        name = ""
                try:
                    val = node[int(pid)]
                except Exception:
                    continue
                if val is not None and isinstance(val, (c4d.Vector, int, float, str, bool)):
                    out.append({"id": int(pid), "name": name or str(pid), "value": jsonable(val)})
            except Exception:
                continue
    except Exception as exc:
        return {"parameters": [], "error": str(exc)}
    return {"parameters": out, "count": len(out)}


def assign_material_to_object(doc, obj, mat, replace=False):
    if replace:
        try:
            tag = obj.GetFirstTag()
            while tag is not None:
                nxt = tag.GetNext()
                if tag.CheckType(c4d.Ttexture):
                    tag.Remove()
                tag = nxt
        except Exception:
            pass
    tag = c4d.TextureTag()
    if tag is None:
        raise RuntimeError("Could not create TextureTag")
    tag.SetName(str(_name_of(mat)) + " Tag")
    tag.SetMaterial(mat)
    try:
        tag[c4d.TEXTURETAG_PROJECTION] = getattr(c4d, "TEXTURETAG_PROJECTION_UVW", 6)
    except Exception:
        pass
    _undo_new(doc, tag)
    obj.InsertTag(tag)
    obj.Message(c4d.MSG_UPDATE)


def create_material_impl(doc, params):
    name = str(params.get("name") or "MCP Material")
    mat = c4d.BaseMaterial(c4d.Mmaterial)
    if mat is None:
        raise RuntimeError("Could not create standard Cinema 4D material")
    mat.SetName(name)
    color = _vec3(params.get("color", (0.8, 0.8, 0.8)), (0.8, 0.8, 0.8))
    # Convenience: accept 0-255 RGB triples.
    if max(color.x, color.y, color.z) > 1.0:
        color = c4d.Vector(color.x / 255.0, color.y / 255.0, color.z / 255.0)
    raw = {
        "MATERIAL_USE_COLOR": True,
        "MATERIAL_COLOR_COLOR": color,
        "MATERIAL_COLOR_BRIGHTNESS": _num(params.get("brightness", 1.0)),
    }
    if "emission" in params or "luminance" in params:
        raw["MATERIAL_USE_LUMINANCE"] = True
        raw["MATERIAL_LUMINANCE_COLOR"] = color
        raw["MATERIAL_LUMINANCE_BRIGHTNESS"] = _num(params.get("emission", params.get("luminance", 0.0)))
    if "transparency" in params:
        raw["MATERIAL_USE_TRANSPARENCY"] = True
        raw["MATERIAL_TRANSPARENCY_BRIGHTNESS"] = _num(params.get("transparency", 0.0))
        if "refraction" in params:
            raw["MATERIAL_TRANSPARENCY_REFRACTION"] = _num(params.get("refraction", 1.0))
    if params.get("reflection") is not None:
        raw["MATERIAL_USE_REFLECTION"] = bool(params.get("reflection"))
    if params.get("lum_brightness") is not None:
        raw["MATERIAL_USE_LUMINANCE"] = True
        raw["MATERIAL_LUMINANCE_BRIGHTNESS"] = _num(params.get("lum_brightness"))
    target = params.get("assign_to")
    assigned = []
    target_objs = []
    if target not in (None, ""):
        targets = target if isinstance(target, list) else [target]
        for t in targets:
            target_objs.append(resolve_object(doc, t))
    undo_ok = _start_undo(doc)
    inserted = False
    try:
        if undo_ok:
            _undo_new(doc, mat)
        doc.InsertMaterial(mat)
        inserted = True
        for key, value in raw.items():
            pid = getattr(c4d, key, None)
            if pid is None:
                continue
            try:
                mat[pid] = value
            except Exception:
                pass
        if params.get("params") and isinstance(params["params"], dict):
            set_params_impl(doc, "material", mat, params["params"], record_undo=False)
        try:
            mat.Message(c4d.MSG_UPDATE)
            mat.Update(True, True)
        except Exception:
            pass
        for obj in target_objs:
            assign_material_to_object(doc, obj, mat, bool(params.get("replace", False)))
            assigned.append(_name_of(obj))
    except Exception:
        if inserted:
            try:
                mat.Remove()
            except Exception:
                pass
        raise
    finally:
        if undo_ok:
            _end_undo(doc)
    _event_add()
    return {"material": {"name": _name_of(mat), "guid": _guid(mat), "type": _type_name(mat)}, "assigned_to": assigned}


def set_time_impl(doc, params):
    fps = float(doc.GetFps() or 24.0)
    if "frame" in params:
        frame = _num(params.get("frame"), 0.0)
    elif "seconds" in params:
        frame = _num(params.get("seconds"), 0.0) * fps
    else:
        raise ValueError("set_time requires 'frame' or 'seconds'")
    doc.SetTime(c4d.BaseTime(frame, fps))
    try:
        doc.ExecutePasses(None, True, True, True, getattr(c4d, "BUILDFLAGS_NONE", 0))
    except Exception:
        pass
    _event_add()
    return {"frame": frame, "fps": fps, "seconds": frame / fps if fps else 0.0}


def set_doc_settings_impl(doc, params):
    if "fps" in params:
        doc.SetFps(float(params["fps"]))
    fps = float(doc.GetFps() or 24.0)
    for key, setter in (("min_frame", "SetMinTime"), ("max_frame", "SetMaxTime")):
        if key in params:
            getattr(doc, setter)(c4d.BaseTime(_num(params[key]), fps))
    if "loop_min_frame" in params or "loop_max_frame" in params:
        lo = _num(params.get("loop_min_frame", 0.0))
        hi = _num(params.get("loop_max_frame", 90.0))
        doc.SetLoopMinTime(c4d.BaseTime(lo, fps))
        doc.SetLoopMaxTime(c4d.BaseTime(hi, fps))
    if "frame" in params:
        set_time_impl(doc, {"frame": params["frame"]})
    _event_add()
    return document_info(doc)


def set_render_settings_impl(doc, params):
    rd = doc.GetActiveRenderData()
    if rd is None:
        raise RuntimeError("No active render settings")
    raw = {}
    if "width" in params:
        raw["RDATA_XRES"] = int(params["width"])
    if "height" in params:
        raw["RDATA_YRES"] = int(params["height"])
    if "resolution" in params and isinstance(params["resolution"], (list, tuple)) and len(params["resolution"]) >= 2:
        raw["RDATA_XRES"] = int(params["resolution"][0])
        raw["RDATA_YRES"] = int(params["resolution"][1])
    if "engine" in params:
        raw["RDATA_RENDERENGINE"] = int(params["engine"])
    if isinstance(params.get("params"), dict):
        for k, v in params["params"].items():
            raw[str(k)] = v
    converted = {}
    for k, v in raw.items():
        if k.isdigit():
            converted[int(k)] = v
        else:
            converted[k] = v
    res = set_params_impl(doc, "render", rd, converted, record_undo=True)
    return {"render": document_info(doc).get("render", {}), "changed": res["changed"], "errors": res["errors"]}


def render_frame_impl(doc, params):
    out_path = params.get("output_path") or os.path.join(HOME_DIR, "renders", "c4d_render_" + time.strftime("%Y%m%d_%H%M%S") + ".png")
    out_path = os.path.abspath(os.path.expanduser(str(out_path)))
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    rd = doc.GetActiveRenderData()
    if rd is None:
        raise RuntimeError("No active render settings")
    try:
        rdata = rd.GetDataInstance().GetClone(getattr(c4d, "COPYFLAGS_0", 0))
    except Exception:
        rdata = rd.GetData()
    # Make sure the render writes one frame with the requested dimensions.
    for key, cname in (("RESOLUTION", "RDATA_FRAMESEQUENCE"),):
        pass
    seq_const = getattr(c4d, "RDATA_FRAMESEQUENCE_CURRENTFRAME", None)
    if seq_const is not None:
        rdata[c4d.RDATA_FRAMESEQUENCE] = seq_const
    width = int(params.get("width") or rdata[c4d.RDATA_XRES] or 1280)
    height = int(params.get("height") or rdata[c4d.RDATA_YRES] or 720)
    width = max(32, min(8192, width))
    height = max(32, min(8192, height))
    rdata[c4d.RDATA_XRES] = width
    rdata[c4d.RDATA_YRES] = height
    rdata[c4d.RDATA_SAVEIMAGE] = False
    engine = params.get("renderer")
    if engine is None:
        engine = getattr(c4d, "RDATA_RENDERENGINE_STANDARD", 0)
    rdata[c4d.RDATA_RENDERENGINE] = int(engine)
    if params.get("antialiasing") is not None:
        cname = "RDATA_ANTIALIASING"
        pid = getattr(c4d, cname, None)
        if pid is not None:
            rdata[pid] = int(params["antialiasing"])
    old_time = doc.GetTime()
    fps = float(doc.GetFps() or 24.0)
    changed_time = False
    if params.get("frame") is not None:
        try:
            doc.SetTime(c4d.BaseTime(_num(params["frame"]), fps))
            changed_time = True
        except Exception:
            pass
    ext = os.path.splitext(out_path)[1].lower()
    fmt = params.get("format")
    if fmt is None:
        fmt = {".jpg": "jpg", ".jpeg": "jpg", ".tif": "tif", ".tiff": "tif", ".bmp": "bmp", ".exr": "exr"}.get(ext, "png")
    fmt_map = {"png": getattr(c4d, "FILTER_PNG", 1023671), "jpg": getattr(c4d, "FILTER_JPG", 1023672), "jpeg": getattr(c4d, "FILTER_JPG", 1023672), "tif": getattr(c4d, "FILTER_TIF", 1023673), "bmp": getattr(c4d, "FILTER_BMP", 1023674), "exr": getattr(c4d, "FILTER_EXR", 1023677)}
    fmt_id = fmt_map.get(str(fmt).lower(), fmt_map["png"])
    try:
        colormode = getattr(c4d, "COLORMODE_RGB", 0)
        bmp = bitmaps.MultipassBitmap(int(width), int(height), colormode)
        if bmp is None:
            raise RuntimeError("Could not allocate render bitmap")
        bmp.AddChannel(True, True)
        try:
            rdata[c4d.RDATA_MULTIPASS_ENABLE] = False
        except Exception:
            pass
        res = documents.RenderDocument(doc, rdata, bmp, getattr(c4d, "RENDERFLAGS_EXTERNAL", 0))
        if res != getattr(c4d, "RENDERRESULT_OK", 0):
            raise RuntimeError(f"RenderDocument failed with result {res}")
        save_ok = False
        save_err = None
        for args in ((out_path, fmt_id, c4d.BaseContainer(), getattr(c4d, "SAVEBIT_0", 0)), (out_path, fmt_id), (out_path, fmt_id, None, getattr(c4d, "SAVEBIT_0", 0))):
            try:
                sr = bmp.Save(*args)
                if sr in (getattr(c4d, "IMAGERESULT_OK", 0), 0, None) and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                    save_ok = True
                    break
                save_err = str(sr)
            except Exception as exc:
                save_err = str(exc)
        if not save_ok:
            raise RuntimeError(f"Bitmap save failed: {save_err}")
    finally:
        if changed_time:
            try:
                doc.SetTime(old_time)
            except Exception:
                pass
    _event_add()
    return {"path": out_path, "width": width, "height": height, "frame": _num(params.get("frame"), 0.0) if params.get("frame") is not None else float(doc.GetTime().GetFrame(int(fps))), "format": str(fmt).lower(), "size_bytes": os.path.getsize(out_path)}


def load_document_impl(doc, params):
    path = params.get("path") or params.get("filepath")
    if not path:
        raise ValueError("load requires 'path'")
    path = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    flags = getattr(c4d, "SCENEFILTER_OBJECTS", 1) | getattr(c4d, "SCENEFILTER_MATERIALS", 2)
    loaded = documents.LoadDocument(path, flags, None)
    if loaded is None:
        raise RuntimeError(f"Cinema 4D could not load {path}")
    documents.InsertBaseDocument(loaded)
    documents.SetActiveDocument(loaded)
    _event_add()
    _draw_views()
    return {"loaded": True, "document": document_info(loaded)}


def new_document_impl(doc, params):
    nd = documents.BaseDocument()
    if nd is None:
        raise RuntimeError("Could not create new document")
    documents.InsertBaseDocument(nd)
    documents.SetActiveDocument(nd)
    _event_add()
    return {"new": True, "document": document_info(nd)}


def save_document_impl(doc, params):
    path = params.get("path") or params.get("filepath")
    if not path:
        raise ValueError("save requires 'path'")
    path = os.path.abspath(os.path.expanduser(str(path)))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    res = documents.SaveDocument(doc, path, getattr(c4d, "SAVEDOCUMENTFLAGS_DONTADDTORECENTLIST", 0), getattr(c4d, "FORMAT_C4DEXPORT", 0))
    if not res:
        raise RuntimeError(f"SaveDocument returned false for {path}")
    try:
        doc.SetDocumentName(os.path.basename(path))
        doc.SetDocumentPath(parent)
    except Exception:
        pass
    _event_add()
    return {"saved": True, "path": path, "size_bytes": os.path.getsize(path) if os.path.isfile(path) else None}


def export_scene_impl(doc, params):
    path = params.get("path") or params.get("filepath")
    if not path:
        raise ValueError("export requires 'path'")
    kind = str(params.get("format") or os.path.splitext(str(path))[1].lstrip(".") or "fbx").lower()
    candidates = {"fbx": ["FORMAT_FBX_EXPORT", "FORMAT_FBX_IMPORT"], "obj": ["FORMAT_OBJ2EXPORT", "FORMAT_OBJ_EXPORT", "FORMAT_OBJEXPORT"], "abc": ["FORMAT_ALEMBICEXPORT", "FORMAT_ALEMBIC_EXPORT"], "gltf": ["FORMAT_GLTF2EXPORT", "FORMAT_GLTFEXPORT", "FORMAT_GLTF_2_EXPORT"], "usd": ["FORMAT_USDEXPORT", "FORMAT_USD_EXPORT"], "dae": ["FORMAT_DAE_EXPORT", "FORMAT_DAEEXPORT"], "3ds": ["FORMAT_3DS_EXPORT", "FORMAT_3DSEXPORT"]}
    fmt = None
    used = None
    for cname in candidates.get(kind, ["FORMAT_" + kind.upper() + "_EXPORT", "FORMAT_" + kind.upper() + "EXPORT"]):
        if hasattr(c4d, cname):
            fmt = getattr(c4d, cname)
            used = cname
            break
    if fmt is None:
        raise ValueError(f"Export format {kind!r} is not available in this Cinema 4D build")
    path = os.path.abspath(os.path.expanduser(str(path)))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    ok = documents.SaveDocument(doc, path, getattr(c4d, "SAVEDOCUMENTFLAGS_DONTADDTORECENTLIST", 0), fmt)
    if not ok:
        raise RuntimeError(f"Export failed for {kind} to {path}")
    return {"exported": True, "path": path, "format": kind, "format_constant": used, "size_bytes": os.path.getsize(path) if os.path.isfile(path) else None}


def undo_impl(doc, params):
    action = str(params.get("action", "undo")).lower()
    fn = None
    for cname in (("DoUndo", "Undo") if action == "undo" else ("DoRedo", "Redo")):
        if hasattr(doc, cname):
            fn = getattr(doc, cname)
            break
    if fn is None:
        raise RuntimeError(f"Current Cinema 4D API exposes no {action} method")
    res = fn()
    _event_add()
    return {"action": action, "result": jsonable(res)}


def execute_python_impl(doc, params):
    code = params.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("execute_python requires non-empty 'code'")
    mode = str(params.get("mode", "exec")).lower()
    full_ns = {
        "__builtins__": __builtins__,
        "c4d": c4d, "doc": doc, "plugins": plugins, "documents": documents, "bitmaps": bitmaps, "utils": utils,
        "path": os.path.dirname(os.path.abspath(__file__)),
    }
    try:
        full_ns["op"] = doc.GetActiveObject()
        full_ns["selected"] = list(doc.GetActiveObjects(0) or [])
    except Exception:
        full_ns["op"] = None
        full_ns["selected"] = []
    full_ns["arg"] = params.get("args")
    full_ns["find_object"] = lambda target: resolve_object(doc, target)
    full_ns["find_material"] = lambda target: resolve_material(doc, target)
    full_ns["get_objects"] = lambda: [{"name": _name_of(o), "path": p, "guid": _guid(o), "depth": d} for o, p, d in iter_objects(doc)]
    full_ns["selected_objects"] = lambda: list(doc.GetActiveObjects(0) or [])
    full_ns["emit_undo_change"] = lambda node: _undo_change(doc, node)
    full_ns["emit_undo_new"] = lambda node: _undo_new(doc, node)
    full_ns["begin_undo"] = lambda: _start_undo(doc)
    full_ns["end_undo"] = lambda: _end_undo(doc)
    full_ns["event_add"] = _event_add
    out = io.StringIO()
    err = io.StringIO()
    started = time.monotonic()
    undo_requested = bool(params.get("undo", False))
    if undo_requested:
        _start_undo(doc)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            src = code.strip()
            if mode == "eval" or src.startswith("="):
                result = eval(src[1:] if src.startswith("=") else src, full_ns)
            else:
                exec(compile(code, "<c4d-mcp>", "exec"), full_ns)
                result = full_ns.get("RESULT", full_ns.get("result"))
    finally:
        if undo_requested:
            _end_undo(doc)
    if params.get("event", True):
        _event_add()
    return {
        "result": jsonable(result),
        "stdout": out.getvalue()[-64000:],
        "stderr": err.getvalue()[-32000:],
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
    }


def plugin_list_impl():
    out = []
    try:
        for p in plugins.FilterPluginList(getattr(c4d, "PLUGINTYPE_ANY", 0), True):
            try:
                item = {"name": p.GetName(), "id": p.GetID(), "filename": p.GetFilename()}
                out.append(item)
            except Exception:
                pass
    except Exception:
        try:
            for p in plugins.FilterPluginList(0, True):
                out.append({"name": p.GetName(), "id": p.GetID(), "filename": p.GetFilename()})
        except Exception as exc:
            return {"plugins": [], "error": str(exc)}
    out.sort(key=lambda x: (str(x.get("name", "")).lower(), int(x.get("id", 0) or 0)))
    return {"count": len(out), "plugins": out[:500]}


def ping_impl(doc):
    info = {"ok": True, "bridge_version": BRIDGE_VERSION, "pid": os.getpid(), "port": _PORT, "c4d_version": int(c4d.GetC4DVersion()) if hasattr(c4d, "GetC4DVersion") else None, "python": sys.version.split()[0]}
    try:
        info["document"] = document_info(doc) if doc is not None else None
    except Exception as exc:
        info["document_error"] = str(exc)
    return info


def dispatch_request(command, params):
    params = params or {}
    doc = _active_doc()
    cmd = str(command or "").lower()
    if cmd == "ping":
        return ping_impl(doc)
    if cmd == "get_scene":
        return scene_snapshot(doc, params)
    if cmd == "get_object":
        target = params.get("target")
        obj = resolve_object(doc, target)
        selected = set(_guid(o) for o in (doc.GetActiveObjects(0) or []))
        path = target
        depth = 0
        for o, p, d in iter_objects(doc):
            if o == obj:
                path, depth = p, d
                break
        return {"object": _object_info(obj, path, depth, doc, selected, True)}
    if cmd == "create_object":
        return create_object_impl(doc, params)
    if cmd == "transform_object":
        obj = resolve_object(doc, params.get("target"))
        _start_undo(doc)
        _undo_change(doc, obj)
        set_transform_impl(obj, params, doc)
        if params.get("look_at") is not None:
            _aim_object(obj, params["look_at"])
        _end_undo(doc)
        _event_add()
        try:
            pos = _v3(obj.GetRelPos()); rot = _v3(obj.GetRelRot()); scl = _v3(obj.GetRelScale())
        except Exception:
            pos = rot = scl = None
        return {"object": _name_of(obj), "guid": _guid(obj), "position": pos, "rotation_rad": rot, "scale": scl}
    if cmd == "set_params":
        scope = str(params.get("scope", "object")).lower()
        values = params.get("params") or {}
        if scope == "object":
            node = resolve_object(doc, params.get("target"))
        elif scope == "material":
            node = resolve_material(doc, params.get("target"))
        elif scope == "render":
            node = doc.GetActiveRenderData()
        else:
            raise ValueError("scope must be object, material, or render")
        res = set_params_impl(doc, scope, node, values, record_undo=True)
        res["scope"] = scope
        return res
    if cmd == "get_params":
        scope = str(params.get("scope", "object")).lower()
        node = resolve_object(doc, params.get("target")) if scope == "object" else (resolve_material(doc, params.get("target")) if scope == "material" else doc.GetActiveRenderData())
        return get_params_impl(scope, node, int(params.get("limit", 400)))
    if cmd == "delete_object":
        obj = resolve_object(doc, params.get("target"))
        name = _name_of(obj); gid = _guid(obj)
        _start_undo(doc)
        _undo_delete(doc, obj)
        obj.Remove()
        _end_undo(doc)
        _event_add()
        return {"deleted": True, "name": name, "guid": gid}
    if cmd == "select_objects":
        targets = params.get("targets") or []
        if isinstance(targets, str):
            targets = [targets]
        objs = []
        for t in targets:
            try:
                objs.append(resolve_object(doc, t))
            except Exception:
                pass
        try:
            if objs:
                doc.SetActiveObject(objs[0], getattr(c4d, "SELECTION_NEW", 0))
                for o in objs[1:]:
                    doc.SetActiveObject(o, getattr(c4d, "SELECTION_ADD", 0))
            else:
                doc.SetActiveObject(None, getattr(c4d, "SELECTION_NEW", 0))
        except Exception as exc:
            raise RuntimeError("SetActiveObject failed: " + str(exc))
        _event_add()
        return {"selected": [_name_of(o) for o in objs], "count": len(objs)}
    if cmd == "assign_material":
        mat = resolve_material(doc, params.get("material"))
        targets = params.get("targets")
        if targets is None:
            targets = [_name_of(o) for o in (doc.GetActiveObjects(0) or [])]
        if isinstance(targets, str):
            targets = [targets]
        if not targets:
            raise ValueError("No target objects provided or selected")
        _start_undo(doc)
        assigned = []
        for t in targets:
            obj = resolve_object(doc, t)
            _undo_change(doc, obj)
            assign_material_to_object(doc, obj, mat, bool(params.get("replace", False)))
            assigned.append(_name_of(obj))
        _end_undo(doc)
        _event_add()
        return {"material": _name_of(mat), "assigned_to": assigned}
    if cmd == "material_op":
        action = str(params.get("action", "list")).lower()
        if action == "list":
            return {"materials": material_summaries(doc)}
        if action == "create":
            return create_material_impl(doc, params)
        if action == "set":
            mat = resolve_material(doc, params.get("target") or params.get("name"))
            values = params.get("params") or {}
            res = set_params_impl(doc, "material", mat, values, record_undo=True)
            return {"material": _name_of(mat), "changed": res["changed"], "errors": res["errors"]}
        if action == "delete":
            mat = resolve_material(doc, params.get("target") or params.get("name"))
            name = _name_of(mat); gid = _guid(mat)
            _start_undo(doc); _undo_delete(doc, mat); mat.Remove(); _end_undo(doc); _event_add()
            return {"deleted": True, "name": name, "guid": gid}
        if action == "assign":
            return dispatch_request("assign_material", params)
        raise ValueError("Unknown material action: " + action)
    if cmd == "create_material":
        return create_material_impl(doc, params)
    if cmd == "set_time":
        return set_time_impl(doc, params)
    if cmd == "set_doc_settings":
        return set_doc_settings_impl(doc, params)
    if cmd == "set_render_settings":
        return set_render_settings_impl(doc, params)
    if cmd == "render_frame":
        return render_frame_impl(doc, params)
    if cmd == "new_document":
        return new_document_impl(doc, params)
    if cmd == "load_document":
        return load_document_impl(doc, params)
    if cmd == "save_document":
        return save_document_impl(doc, params)
    if cmd == "export_scene":
        return export_scene_impl(doc, params)
    if cmd == "undo_redo":
        return undo_impl(doc, params)
    if cmd == "execute_python":
        return execute_python_impl(doc, params)
    if cmd == "list_plugins":
        return plugin_list_impl()
    if cmd == "get_capabilities":
        return {"bridge_version": BRIDGE_VERSION, "rules": "Full local Cinema 4D Python API access, main-thread dispatched. Bound to 127.0.0.1 only.", "plugin_id": PLUGIN_ID, "python": sys.version.split()[0], "c4d_version": int(c4d.GetC4DVersion())}
    raise ValueError("Unknown bridge command: " + str(command))


class _BridgeMessage(plugins.MessageData):
    def __init__(self, request_queue, stats):
        super().__init__()
        self._q = request_queue
        self._stats = stats

    def GetTimer(self):
        return 80

    def _drain(self):
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            func, args, kwargs, box = item
            try:
                box["result"] = func(*args, **kwargs)
            except Exception as exc:
                box["error"] = str(exc)
                box["traceback"] = traceback.format_exc()
            finally:
                box["done"] = True
                box["event"].set()
            self._stats["processed"] = self._stats.get("processed", 0) + 1

    def CoreMessage(self, mid, bc):
        if mid == _SPECIAL_EVENT_ID or mid == getattr(c4d, "MSG_TIMER", -1):
            self._drain()
        return True


class _BridgeSocket(threading.Thread):
    def __init__(self, request_queue, stats):
        super().__init__(name="C4D-MCP-Socket", daemon=True)
        self._q = request_queue
        self._stats = stats
        self._running = True
        self._sock = None
        self._clients = []
        self._clients_lock = threading.Lock()

    def submit(self, command, params, timeout):
        box = {"done": False, "event": threading.Event(), "result": None, "error": None, "traceback": None}
        self._q.put((dispatch_request, (command, params), {}, box))
        try:
            c4d.SpecialEventAdd(_SPECIAL_EVENT_ID)
        except Exception:
            pass
        if not box["event"].wait(timeout + 5.0):
            raise TimeoutError(f"Cinema 4D main thread did not handle {command!r} within {timeout + 5.0:.1f}s")
        if box.get("error") is not None:
            raise RuntimeError(box.get("traceback") or box["error"])
        return box.get("result")

    def _send(self, conn, obj):
        data = (json.dumps(jsonable(obj), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if len(data) > MAX_RESPONSE_CHARS:
            data = (json.dumps({"id": obj.get("id"), "ok": False, "error": "Response too large; limit with params or execute Python that returns a summary"}, ensure_ascii=False) + "\n").encode("utf-8")
        conn.sendall(data)

    def _client(self, conn):
        buf = b""
        try:
            while self._running:
                data = conn.recv(65536)
                if not data:
                    break
                buf += data
                if len(buf) > MAX_COMMAND_BYTES and b"\n" not in buf:
                    self._send(conn, {"id": None, "ok": False, "error": "Request too large"})
                    break
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    if not raw.strip():
                        continue
                    req_id = None
                    started = time.monotonic()
                    try:
                        req = json.loads(raw.decode("utf-8"))
                        req_id = req.get("id")
                        command = str(req.get("command") or "")
                        params = req.get("params") or {}
                        timeout = float(req.get("timeout") or DEFAULT_TIMEOUT)
                        timeout = max(1.0, min(timeout, 3600.0))
                        result = self.submit(command, params, timeout)
                        self._send(conn, {"id": req_id, "ok": True, "result": result, "duration_ms": round((time.monotonic() - started) * 1000.0, 1)})
                    except Exception as exc:
                        self._send(conn, {"id": req_id, "ok": False, "error": str(exc), "duration_ms": round((time.monotonic() - started) * 1000.0, 1)})
        except Exception as exc:
            _log("client handler error: " + str(exc))
        finally:
            try:
                conn.close()
            except Exception:
                pass
            with self._clients_lock:
                if conn in self._clients:
                    self._clients.remove(conn)

    def run(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((_HOST, _PORT))
            s.listen(16)
            self._sock = s
            self._stats["listening"] = True
            _write_state(_PORT, "ready")
            _log(f"listening on {_HOST}:{_PORT} bridge={BRIDGE_VERSION} pid={os.getpid()}")
            while self._running:
                try:
                    conn, _addr = s.accept()
                except OSError:
                    break
                conn.settimeout(None)
                with self._clients_lock:
                    self._clients.append(conn)
                threading.Thread(target=self._client, args=(conn,), daemon=True, name="C4D-MCP-Client").start()
        except Exception as exc:
            _log("socket server error: " + str(exc))
            try:
                _write_state(_PORT, "error: " + str(exc))
            except Exception:
                pass

    def stop(self):
        self._running = False
        for c in list(self._clients):
            try:
                c.close()
            except Exception:
                pass
        try:
            if self._sock is not None:
                self._sock.close()
        except Exception:
            pass


def _install_bridge():
    _boot("starting bridge install")
    request_queue = queue.Queue()
    stats = {"listening": False, "processed": 0}
    message = _BridgeMessage(request_queue, stats)
    registered = plugins.RegisterMessagePlugin(PLUGIN_ID, "C4D MCP Bridge", 0, message)
    _boot(f"RegisterMessagePlugin -> {registered!r}")
    server = _BridgeSocket(request_queue, stats)
    server.start()
    return message, server


if __name__ == "__main__":
    try:
        _message, _server = _install_bridge()
    except Exception:
        _log("plugin startup failed: " + traceback.format_exc())
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            with open(os.path.join(HOME_DIR, "boot.log"), "a", encoding="utf-8") as _fh:
                _fh.write("STARTUP FAILED\n" + traceback.format_exc() + "\n")
        except Exception:
            pass

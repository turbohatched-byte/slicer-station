"""Read a 3MF the way Bambu Studio / OrcaSlicer (and MakerWorld) write it, keeping what matters
for re-slicing on another printer:

- every object on the build plate, with its parts merged into one mesh in plate coordinates
- which filament each part uses (Metadata/model_settings.config "extruder", part over object)
- which plate each object is on (<plate> ... <model_instance>), plates in order
- painted supports / seams (paint_supports, paint_seam triangle attributes)
- the project's filament colours and types (Metadata/project_settings.config)

Plain 3MFs from other programs work too: no config just means one plate and filament 1.
Modifier, negative and support-blocker/enforcer parts are left out (reported in "skipped").
"""
import array
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile

UNITS = {"micron": 0.001, "millimeter": 1.0, "centimeter": 10.0, "inch": 25.4, "foot": 304.8, "meter": 1000.0}
ROOT = "/3D/3dmodel.model"
MAX_TRIANGLES = 6_000_000


class Bad3MF(ValueError):
    pass


def local(tag):
    return tag.rsplit("}", 1)[-1]


def attr(el, name):
    """An attribute by local name, whatever its namespace (p:path, path, ...)."""
    for k, v in el.attrib.items():
        if local(k) == name:
            return v
    return None


def parse_transform(text):
    """3MF "m00 m01 m02 m10 m11 m12 m20 m21 m22 m30 m31 m32" (row vectors) -> 3x4 for column vectors."""
    if not text:
        return None
    m = [float(v) for v in text.split()]
    if len(m) != 12:
        raise Bad3MF("bad transform")
    return [[m[0], m[3], m[6], m[9]], [m[1], m[4], m[7], m[10]], [m[2], m[5], m[8], m[11]]]


IDENTITY = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]]


def compose(a, b):
    """a after b."""
    if a is None:
        return b
    if b is None:
        return a
    out = []
    for i in range(3):
        row = [sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)]
        row.append(sum(a[i][k] * b[k][3] for k in range(3)) + a[i][3])
        out.append(row)
    return out


def read_models(z):
    """All model files: {path: {"unit": factor, "objects": {id: object}, "build": [(objectid, transform)]}}."""
    files = {}
    names = [n for n in z.namelist() if n.lower().endswith(".model")]
    for name in names:
        path = "/" + name.lstrip("/")
        objects, build, unit = {}, [], 1.0
        cur = None
        verts = tris = paint = None
        with z.open(name) as f:
            for event, el in ET.iterparse(f, events=("start", "end")):
                tag = local(el.tag)
                if event == "start":
                    if tag == "model":
                        unit = UNITS.get(el.get("unit", "millimeter"), 1.0)
                    elif tag == "object":
                        cur = {"id": el.get("id"), "name": el.get("name") or "", "type": el.get("type") or "model",
                               "verts": None, "tris": None, "paint": {}, "components": []}
                        objects[cur["id"]] = cur
                    elif tag == "mesh" and cur is not None:
                        verts, tris, paint = array.array("f"), array.array("i"), {}
                        cur["verts"], cur["tris"], cur["paint"] = verts, tris, paint
                    continue
                # end events: the element is complete
                if tag == "vertex" and verts is not None:
                    verts.extend((float(el.get("x")), float(el.get("y")), float(el.get("z"))))
                elif tag == "triangle" and tris is not None:
                    t = len(tris) // 3
                    tris.extend((int(el.get("v1")), int(el.get("v2")), int(el.get("v3"))))
                    for key, layer in (("paint_supports", "supports"), ("slic3rpe:custom_supports", "supports"),
                                       ("paint_seam", "seam"), ("slic3rpe:custom_seam", "seam")):
                        code = el.get(key)
                        if code:
                            paint.setdefault(layer, {})[t] = code
                    if el.get("paint_color") or el.get("slic3rpe:mmu_segmentation"):
                        paint["colors"] = True
                    if len(tris) > MAX_TRIANGLES * 3:
                        raise Bad3MF("This model has too many triangles")
                elif tag == "component" and cur is not None:
                    cur["components"].append((attr(el, "path") or path, el.get("objectid"),
                                              parse_transform(el.get("transform"))))
                elif tag == "mesh":
                    verts = tris = paint = None
                elif tag == "object":
                    cur = None
                elif tag == "item":
                    build.append((attr(el, "path") or path, el.get("objectid"), parse_transform(el.get("transform"))))
                if tag in ("vertex", "triangle", "component", "item"):
                    el.clear()
        files[path] = {"unit": unit, "objects": objects, "build": build}
    return files


def read_config(z):
    """Metadata/model_settings.config: per-object names/filaments/parts and the plate list."""
    out = {"objects": {}, "plates": []}
    try:
        data = z.read("Metadata/model_settings.config")
    except KeyError:
        return out
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return out
    meta = lambda el: {m.get("key"): m.get("value") for m in el if local(m.tag) == "metadata"}
    for obj in root:
        if local(obj.tag) == "object":
            md = meta(obj)
            parts = {}
            for part in obj:
                if local(part.tag) == "part":
                    pm = meta(part)
                    parts[part.get("id")] = {"name": pm.get("name") or "", "extruder": pm.get("extruder"),
                                             "subtype": part.get("subtype") or "normal_part"}
            out["objects"][obj.get("id")] = {"name": md.get("name") or "", "extruder": md.get("extruder"),
                                             "parts": parts}
        elif local(obj.tag) == "plate":
            md = meta(obj)
            inst = []
            for mi in obj:
                if local(mi.tag) == "model_instance":
                    im = meta(mi)
                    inst.append((im.get("object_id"), int(im.get("instance_id") or 0)))
            out["plates"].append((int(md.get("plater_id") or len(out["plates"]) + 1), md.get("plater_name") or "", inst))
    out["plates"].sort(key=lambda p: p[0])
    return out


def read_project_settings(z):
    try:
        data = json.loads(z.read("Metadata/project_settings.config").decode("utf-8", "replace") or "{}")
    except (KeyError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def extruder_of(*values):
    for v in values:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return 1


def read_3mf(data):
    """Returns {"objects": [...], "plates": n, "filaments": [{"color", "type"}], "skipped": [...],
    "colors_painted": bool}. Each object: {"name", "plate", "verts" (array 'f', 9 per triangle,
    plate coordinates in mm), "parts": [{"name", "extruder", "triangles"}], "paint": {...}}."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Bad3MF("This 3MF file is damaged")
    with z:
        files = read_models(z)
        config = read_config(z)
        settings = read_project_settings(z)
    root = files.get(ROOT) or next((f for p, f in files.items() if f["build"]), None)
    if not root or not root["build"]:
        raise Bad3MF("This 3MF has no models on its plate")
    skipped = []
    colors_painted = False

    def find(path, oid):
        f = files.get(path) or files.get(ROOT)
        obj = f["objects"].get(oid) if f else None
        if obj is None:   # some writers leave out the path for objects in the same file
            for f2 in files.values():
                if oid in f2["objects"]:
                    return f2, f2["objects"][oid]
            raise Bad3MF(f"This 3MF refers to a missing object ({oid})")
        return f, obj

    def gather(path, oid, xf, out, paint, depth=0):
        """Append the triangles of an object (and its components) to out, in plate coordinates."""
        nonlocal colors_painted
        if depth > 16:
            raise Bad3MF("This 3MF nests its objects too deeply")
        f, obj = find(path, oid)
        unit = f["unit"]
        if obj["verts"] is not None:
            v, t = obj["verts"], obj["tris"]
            m = xf or IDENTITY
            a, b, c, d = m[0]
            e, g, h, i = m[1]
            j, k, l, n = m[2]
            pts = array.array("f", bytes(len(v) * 4))
            for p in range(0, len(v), 3):
                x, y, zz = v[p] * unit, v[p + 1] * unit, v[p + 2] * unit
                pts[p] = a * x + b * y + c * zz + d
                pts[p + 1] = e * x + g * y + h * zz + i
                pts[p + 2] = j * x + k * y + l * zz + n
            base = len(out) // 9
            nv = len(v) // 3
            for q in range(0, len(t), 3):
                i0, i1, i2 = t[q], t[q + 1], t[q + 2]
                if not (0 <= i0 < nv and 0 <= i1 < nv and 0 <= i2 < nv):
                    raise Bad3MF("This 3MF has a broken triangle")
                out.extend(pts[i0 * 3:i0 * 3 + 3])
                out.extend(pts[i1 * 3:i1 * 3 + 3])
                out.extend(pts[i2 * 3:i2 * 3 + 3])
            for layer in ("supports", "seam"):
                for tri, code in obj["paint"].get(layer, {}).items():
                    paint.setdefault(layer, {})[str(base + tri)] = code
            if obj["paint"].get("colors"):
                colors_painted = True
        for cpath, cid, cxf in obj["components"]:
            # component offsets are in the units of the file they are written in
            if cxf and unit != 1.0:
                cxf = [row[:3] + [row[3] * unit] for row in cxf]
            gather(cpath, cid, compose(xf, cxf), out, paint, depth + 1)

    # instance number of each build item, per object, in order
    seen = {}
    items = []
    for path, oid, xf in root["build"]:
        inst = seen.get(oid, 0)
        seen[oid] = inst + 1
        items.append((path, oid, xf, inst))

    plate_of = {}
    for n, (_pid, _name, inst) in enumerate(config["plates"]):
        for oid, i in inst:
            plate_of[(oid, i)] = n
    nplates = max(1, len(config["plates"]))

    objects = []
    for path, oid, xf, inst in items:
        f, obj = find(path, oid)
        if obj["type"] not in ("model", "solidsupport") and not obj["components"]:
            continue
        cfg = config["objects"].get(oid, {})
        obj_ext = extruder_of(cfg.get("extruder"))
        name = cfg.get("name") or obj["name"] or f"Object {oid}"
        verts, paint, parts = array.array("f"), {}, []
        unit = f["unit"]
        if obj["components"]:
            for cpath, cid, cxf in obj["components"]:
                pc = cfg.get("parts", {}).get(cid, {})
                sub = pc.get("subtype", "normal_part")
                if sub != "normal_part":
                    skipped.append(f"{name}: {pc.get('name') or 'part'} ({sub.replace('_', ' ')})")
                    continue
                if cxf and unit != 1.0:
                    cxf = [row[:3] + [row[3] * unit] for row in cxf]
                before = len(verts) // 9
                gather(cpath, cid, compose(xf, cxf), verts, paint)
                ntri = len(verts) // 9 - before
                if ntri:
                    parts.append({"name": pc.get("name") or "", "extruder": extruder_of(pc.get("extruder"), obj_ext),
                                  "triangles": ntri})
        else:
            gather(path, oid, xf, verts, paint)
            parts.append({"name": name, "extruder": obj_ext, "triangles": len(verts) // 9})
        if not len(verts):
            continue
        objects.append({"name": name, "plate": plate_of.get((oid, inst), 0), "verts": verts,
                        "parts": parts, "paint": paint})
    if not objects:
        raise Bad3MF("This 3MF has no printable models")

    # drop plates that ended up empty, keeping their order
    used = sorted({o["plate"] for o in objects})
    renum = {p: n for n, p in enumerate(used)}
    for o in objects:
        o["plate"] = renum[o["plate"]]

    colours = settings.get("filament_colour") or []
    types = settings.get("filament_type") or []
    filaments = [{"color": c if isinstance(c, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", c) else None,
                  "type": types[i] if i < len(types) and isinstance(types[i], str) else ""}
                 for i, c in enumerate(colours)]
    return {"objects": objects, "plates": len(used), "filaments": filaments, "skipped": skipped,
            "colors_painted": colors_painted}

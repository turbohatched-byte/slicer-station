"""Read OrcaSlicer's packed profile files (resources/profiles/<Vendor>.opc).

OrcaSlicer 2.5 ships its printer, process and filament profiles as one binary
file per vendor instead of JSON. This reads just enough of that format to list
each profile with what decides which printers it suits: its parent profile
(inherits), compatible_printers and compatible_printers_condition, plus a few
printer facts.

Format (see OrcaSlicer src/libslic3r/PresetCacheFormat.cpp, cache version 2):
20-byte header, then a cereal binary body: version, vendor name, vendor
version, an option dictionary, the vendor profile map, then the process,
filament and machine entries and a parse error count. The vendor profile map
is skipped by finding where the entries start.
"""

import struct

KEEP = {"compatible_printers", "compatible_printers_condition", "nozzle_diameter", "printer_model",
        "printer_variant", "printer_notes", "print_settings_id", "inherits", "filament_type",
        "printer_technology", "default_print_profile", "default_filament_profile"}

CO_VECTOR = 0x4000
CO_FLOAT, CO_INT, CO_STRING, CO_PERCENT, CO_FOP, CO_POINT, CO_POINT3, CO_BOOL, CO_ENUM = 1, 2, 3, 4, 5, 6, 7, 8, 9
CO_POINTS_GROUPS, CO_INTS_GROUPS = 10 + CO_VECTOR, 11 + CO_VECTOR


class Bad(Exception):
    pass


class Reader:
    def __init__(self, data, pos=0):
        self.b = data
        self.p = pos
        self.n = len(data)

    def take(self, k):
        if k < 0 or self.p + k > self.n:
            raise Bad("past end")
        out = self.b[self.p:self.p + k]
        self.p += k
        return out

    def u16(self):
        return struct.unpack("<H", self.take(2))[0]

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]

    def u64(self):
        v = struct.unpack("<Q", self.take(8))[0]
        if v > self.n:
            raise Bad("size too large")
        return v

    def string(self):
        return self.take(self.u64()).decode("utf-8", "replace")

    def strings(self):
        return [self.string() for _ in range(self.u64())]


def _value(r, typ, keep, enums):
    """Read one option value of a recorded type. Returns it when keep is True."""
    base = typ & ~CO_VECTOR
    if typ in (CO_ENUM, CO_ENUM | CO_VECTOR):
        vals = []
        for _ in range(r.u32()):
            idx = r.u16()
            if idx == 0:
                r.take(4)
                vals.append("")
            else:
                if idx >= len(enums):
                    raise Bad("enum index")
                vals.append(enums[idx])
        return vals if keep else None
    if typ == CO_POINTS_GROUPS:
        for _ in range(r.u64()):
            r.take(16 * r.u64())
        return None
    if typ == CO_INTS_GROUPS:
        for _ in range(r.u64()):
            r.take(4 * r.u64())
        return None
    size = {CO_FLOAT: 8, CO_PERCENT: 8, CO_INT: 4, CO_BOOL: 1, CO_FOP: 9, CO_POINT: 16, CO_POINT3: 24}
    if typ & CO_VECTOR:
        count = r.u64()
        if base == CO_STRING:
            vals = [r.string() for _ in range(count)]
            return vals if keep else None
        if base not in size:
            raise Bad(f"type {typ}")
        raw = r.take(size[base] * count)
        if keep and base in (CO_FLOAT, CO_PERCENT):
            return list(struct.unpack(f"<{count}d", raw))
        return None
    if base == CO_STRING:
        s = r.string()
        return s if keep else None
    if base not in size:
        raise Bad(f"type {typ}")
    raw = r.take(size[base])
    if keep and base in (CO_FLOAT, CO_PERCENT):
        return struct.unpack("<d", raw)[0]
    return None


def _entries(r, keys, types, enums):
    out = []
    count = r.u32()
    if count > 20000:
        raise Bad("count")
    for _ in range(count):
        name = r.string()
        if not name or len(name) > 300:
            raise Bad("name")
        sub_path = r.string()
        cfg = {}
        nopt = r.u32()
        if nopt > 5000:
            raise Bad("options")
        for _ in range(nopt):
            idx = r.u16()
            if idx >= len(keys):
                raise Bad("key index")
            key = keys[idx]
            v = _value(r, types[idx], key in KEEP, enums)
            if key in KEEP:
                cfg[key] = v
        inherits = r.string()
        includes = r.strings()
        r.string()                      # description
        instantiation = r.string()
        r.string()                      # setting_id
        r.string()                      # filament_id
        r.strings()                     # renamed_from
        out.append({"name": name, "sub_path": sub_path, "inherits": inherits, "includes": includes,
                    "instantiation": instantiation, "config": cfg})
    return out


def read_opc(path):
    """Return {"vendor", "version", "process": [...], "filament": [...], "machine": [...]}."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"ZCRO":
        raise Bad("not a profile pack")
    r = Reader(data, 20)
    if r.u32() != 2:
        raise Bad("unsupported pack version")
    vendor, version = r.string(), r.string()
    keys = r.strings()
    types = [r.u16() for _ in range(r.u64())]
    enums = r.strings()
    if len(keys) != len(types):
        raise Bad("dictionary")
    start = r.p
    # The vendor profile map comes next; rather than decode it, try each position
    # until the three entry lists parse and end exactly at the end of the file.
    for p in range(start, len(data) - 12):
        c = data[p:p + 4]
        cnt = int.from_bytes(c, "little")
        if cnt > 20000:
            continue
        if cnt:
            ln = int.from_bytes(data[p + 4:p + 12], "little")
            if not 0 < ln < 300:
                continue
        try:
            rr = Reader(data, p)
            process = _entries(rr, keys, types, enums)
            filament = _entries(rr, keys, types, enums)
            machine = _entries(rr, keys, types, enums)
            rr.take(8)
            if rr.p == len(data):
                return {"vendor": vendor, "version": version, "process": process,
                        "filament": filament, "machine": machine}
        except (Bad, struct.error, UnicodeDecodeError):
            continue
    raise Bad("couldn't find the profiles in this pack")


if __name__ == "__main__":
    import sys
    import time
    for path in sys.argv[1:]:
        t = time.time()
        try:
            d = read_opc(path)
            print(f"{d['vendor']:24} {len(d['machine']):4} machines {len(d['process']):4} processes "
                  f"{len(d['filament']):5} filaments  {time.time() - t:.2f}s")
        except Exception as exc:
            print(path, "FAILED", exc)

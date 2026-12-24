#!/usr/bin/env python
"""nif_convert.py -- convert a legacy NiTriShape (+ its NiTriShapeData) into a Skyrim SE BSTriShape, in place.

READS : one .nif. Nothing on disk unless --apply.
WRITES: nothing unless --apply (or the studio calls `to_bstri` on its in-memory Nif); with --apply the source is
        rewritten, or written to -o.

How the conversion is done, and where it comes from
---------------------------------------------------
The two implementations asked about both hand the job to the same library, nifly:

* Cathedral Assets Optimizer calls `btu::nif::convert` -> `NifFile::OptimizeFor(OptOptions{targetVersion = getSSE()})`
  (bethutil `src/nif/functions.cpp:26-44`). OptimizeFor's `toSSE` branch (`nifly src/NifFile.cpp:1554`) builds a NEW
  `BSTriShape` per shape: it copies name, controller, skin, shader, alpha, collision, extra data and the transform;
  calls `BSTriShape::Create(version, vertices, triangles, uvs, normals)` (`Geometry.cpp:1148`); restores the old
  bounds for a non-skinned shape; copies vertex colours byte by byte (`floor(v == 1 ? 255 : v*256)`); and replaces the
  old block in place.
* PyNifly creates a fresh shape of the target block type from raw vertex arrays
  (`nif/export_nif.py:1233-1250`: `blocktype = 'NiTriShape'` for SKYRIM, `'BSTriShape'` otherwise; then
  `createShapeFromData(obj_name, verts, tris, uvmap, norms, props=...)`).

So this does what those do, in pure Python against `nif_vertex`'s block reader:

    BSTriShape prologue | VertexDesc | counts | dataSize | vertex records | u16 triangles | particleDataSize(0)

with the VertexDesc attribute order nifly's `BSTriShape::CalcDataSizes` produces (`Geometry.cpp:1088-1148`):
position (16 B: xyz + bitangentX), UV (half2), normal (3 bytes + bitangentY), tangent (3 bytes + bitangentZ),
colour (4 bytes). That is the same order the AIO's own BSShader meshes use (measured on the same file's existing
BSTriShape `triRockSkirt`: desc 0x0003B00007650408, offsets 0 / 4 / 5 / 6 / 7 in 4-byte units, stride 32).

The data block is left in the file but emptied to a valid zero-vertex NiTriShapeData (48 bytes). It cannot be
*removed* without renumbering every block index above it, and block indices are references written inside blocks
of types this tool does not parse -- so an empty block that nothing points at is the safe state, and NifSkope / CAO
(which do track references) can prune it.

Usage
  python tools\\nif_convert.py <file.nif>            report which shapes are convertible
  python tools\\nif_convert.py <file.nif> --apply [-o out.nif]
  python tools\\nif_convert.py --selftest
"""

import argparse
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import nif_vertex as nv                                                    # noqa: E402

EMPTY_DATA_LEN = 48


def _byte(v):
    """-1..1 float to a 0..255 normal component, as nifly rounds it."""
    x = ((v + 1.0) / 2.0) * 255.0
    i = int(round(x))
    return 0 if i < 0 else (255 if i > 255 else i)


def _half(v):
    return struct.pack("<e", v)


def _empty_tri_shape_data():
    """A NiTriShapeData with 0 vertices and 0 triangles -- what the converted-from block becomes."""
    body = bytearray()
    body += struct.pack("<I", 0)             # group id
    body += struct.pack("<H", 0)             # num vertices
    body += bytes((0, 0))                    # keep flags, compress flags
    body += bytes((0,))                      # has vertices
    body += struct.pack("<H", 0)             # data flags
    body += struct.pack("<I", 0)             # material CRC
    body += bytes((0,))                      # has normals
    body += b"\x00" * 16                     # bounding sphere
    body += bytes((0,))                      # has vertex colours
    body += struct.pack("<H", 0)             # consistency flags
    body += struct.pack("<i", -1)            # additional data ref
    body += struct.pack("<H", 0)             # num triangles
    body += struct.pack("<I", 0)             # num triangle points
    body += bytes((0,))                      # has triangles
    body += struct.pack("<H", 0)             # num match groups
    assert len(body) == EMPTY_DATA_LEN, len(body)
    return body


def convertible(nif):
    out = []
    for sh in nif.shapes():
        if sh.type != "NiTriShape":
            continue
        why = ""
        if not sh.ok:
            why = sh.reason
        elif sh.vert > 0xFFFF or sh.tri > 0xFFFF:
            why = "%d vertices / %d triangles exceeds the u16 counts" % (sh.vert, sh.tri)
        elif sh.vert == 0:
            why = "no vertices"
        out.append((sh, why))
    return out


def _build_block(nif, sh, desc, counts, data):
    orig = bytes(nif.blocks[sh.index])
    dblk = bytes(nif.blocks[sh.data_ref])
    g = sh.geom
    head = bytearray()
    head += orig[:4 + 4 + 4 * sh.n_extra]                      # name index, extra data list
    head += orig[sh.controller_off:sh.controller_off + 4]      # controller
    head += orig[sh.flags_off:sh.flags_off + 4]                # flags
    head += orig[sh.transform_off:sh.transform_off + 52]       # transform
    head += orig[sh.collision_off:sh.collision_off + 4]        # collision object ref
    head += dblk[g["bounds_off"]:g["bounds_off"] + 16]         # bounding sphere from the geometry data
    head += orig[sh.skin_ref_off:sh.skin_ref_off + 4]          # skin ref
    head += orig[sh.shader_ref_off:sh.shader_ref_off + 4]      # shader property ref
    head += orig[sh.alpha_ref_off:sh.alpha_ref_off + 4]        # alpha property ref
    head += struct.pack("<Q", desc)
    head += struct.pack("<II", counts[0], counts[1])           # packed counts (tri | vert<<16), dataSize
    return head + data


def to_bstri(nif, index):
    """Convert shape block `index` from NiTriShape to BSTriShape, in place. Returns a report dict."""
    sh = nv.Shape(nif, index)
    if sh.type != "NiTriShape":
        raise nv.NifError("block %d is a %s, not a NiTriShape" % (index, sh.type))
    if not sh.ok:
        raise nv.NifError("%s: %s" % (sh.name, sh.reason))
    n = sh.vert
    if n == 0 or n > 0xFFFF or sh.tri > 0x65535:
        raise nv.NifError("%s: %d vertices / %d triangles cannot be written as a BSTriShape"
                          % (sh.name, n, sh.tri))

    pos = sh.positions()
    tris = sh.triangles()
    uvs = sh.uvs() if sh.geom.get("uv_sets") else []
    norms = sh.normals()
    tans, bitans = sh.tangents()
    cols = sh.colors()
    if len(pos) != n or len(tris) != sh.tri:
        raise nv.NifError("%s: geometry arrays do not match the counts" % sh.name)

    # attribute offsets in 4-byte units, in nifly's order: vertex, uv, normal, tangent, colour
    d = dict(stride4=0, uv0=0, uv1=0, normal=0, tangent=0, color=0, skin=0, land=0, eye=0, vf=0, vf8=0)
    vf = nv.VF_VERTEX
    off = 16
    if uvs:
        d["uv0"] = off // 4; off += 4; vf |= nv.VF_UV
    if norms:
        d["normal"] = off // 4; off += 4; vf |= nv.VF_NORMAL
        if tans:
            d["tangent"] = off // 4; off += 4; vf |= nv.VF_TANGENT
    if cols is not None:
        d["color"] = off // 4; off += 4; vf |= nv.VF_COLORS
    d["stride4"] = off // 4
    d["vf"] = vf
    desc = nv.encode_desc(d)
    stride = off

    verts = bytearray()
    for v in range(n):
        x, y, z = pos[v]
        bx = bitans[v][0] if bitans else 0.0
        verts += struct.pack("<4f", x, y, z, bx)
        if uvs:
            verts += _half(uvs[v][0]) + _half(uvs[v][1])
        if norms:
            nx, ny, nz = norms[v]
            verts += bytes((_byte(nx), _byte(ny), _byte(nz),
                            _byte(bitans[v][1]) if bitans else 0))
            if tans:
                tx, ty, tz = tans[v]
                verts += bytes((_byte(tx), _byte(ty), _byte(tz),
                                _byte(bitans[v][2]) if bitans else 0))
        if cols is not None:
            verts += cols[v]
    flat = [i for t in tris for i in t]
    tris_bytes = struct.pack("<%dH" % len(flat), *flat)
    data_size = len(verts) + len(tris_bytes)
    counts = (len(tris) | (n << 16), data_size)

    tail = struct.pack("<I", 0)                                  # particleDataSize
    new_block = _build_block(nif, sh, desc, counts, bytes(verts) + tris_bytes + tail)

    orphan = sh.data_ref
    for other in nif.shapes():
        if other.index != index and getattr(other, "data_ref", None) == orphan:
            raise nv.NifError("%s: block %d is still referenced by %s" % (sh.name, orphan, other.name))

    # swap the block in and verify by re-reading what would be written, before anything commits
    saved = nif.blocks[index]
    saved_type = nif.index[index]
    nif.blocks[index] = bytearray(new_block)
    nif.index[index] = nif.need_type("BSTriShape")
    probe = nv.Nif(nif.serialize())
    psh = [s for s in probe.shapes() if s.index == index]
    problems = []
    if not psh:
        problems.append("shape missing")
    elif not psh[0].ok:
        problems.append(psh[0].reason)
    else:
        psh = psh[0]
        if (psh.vert, psh.tri) != (n, sh.tri):
            problems.append("counts %d/%d vs %d/%d" % (psh.vert, psh.tri, n, sh.tri))
        if any(abs(a - b) > 1e-3 for pa, pb in zip(pos, psh.positions()) for a, b in zip(pa, pb)):
            problems.append("positions differ")
        if psh.triangles() != tris:
            problems.append("triangles differ")
        if cols is not None:
            worst = max(abs(a - b) for ca, cb in zip(cols, psh.colors()) for a, b in zip(ca, cb))
            if worst > 1:
                problems.append("colour byte differs by %d" % worst)
    if problems:
        nif.blocks[index] = saved
        nif.index[index] = saved_type
        raise nv.NifError("%s: conversion failed verification: %s" % (sh.name, "; ".join(problems)))

    # the NiTriShapeData block is now unreferenced: empty it (kept, because removing it needs a block reindex)
    nif.blocks[orphan] = _empty_tri_shape_data()

    return dict(index=index, name=sh.name, verts=n, tris=sh.tri, stride=stride, desc=desc,
                colors=cols is not None, norms=bool(norms), tangents=bool(tans), uvs=bool(uvs),
                orphan_block=orphan, block_bytes=len(new_block))


def convert_file(data, only=None):
    """Convert every NiTriShape (or the given block indices). Returns (bytes, [reports])."""
    nif = nv.Nif(data)
    reports = []
    for sh, why in convertible(nif):
        if only is not None and sh.index not in only:
            continue
        if why:
            reports.append(dict(index=sh.index, name=sh.name, refused=why))
            continue
        reports.append(to_bstri(nif, sh.index))
    return nif.serialize(), reports


# ---------------------------------------------------------------------------------------------
# self-test
# ---------------------------------------------------------------------------------------------
SELFTEST_FILES = [
    r"F:\Modlists\OctoRim\mods\Discover Landscapes\meshes\landscape\rocks\RockPileM01.nif",
]


def selftest():
    ok = True

    def check(label, got, want):
        nonlocal ok
        good = got == want
        ok = ok and good
        print("   %-66s %s" % (label, "ok" if good else "FAIL got=%r want=%r" % (got, want)))

    check("empty NiTriShapeData is 48 bytes", len(_empty_tri_shape_data()), 48)
    src = next((p for p in SELFTEST_FILES if os.path.isfile(p)), None)
    if not src:
        print("   (skipping the real-file checks: no test nif present)")
        return 0 if ok else 1
    with open(src, "rb") as fh:
        raw = fh.read()
    nif = nv.Nif(raw)
    legacy = [s for s in nif.shapes() if s.type == "NiTriShape"]
    check("test file has NiTriShape shapes", len(legacy) > 0, True)
    sh = legacy[0]
    before_pos = sh.positions()
    before_tris = sh.triangles()
    before_cols = sh.colors()
    rep = to_bstri(nif, sh.index)
    out = nv.Nif(nif.serialize())
    new = nv.Shape(out, sh.index)
    check("converted shape is a BSTriShape", new.type, "BSTriShape")
    check("converted shape parses and validates", new.ok, True)
    check("vertex count kept", new.vert, len(before_pos))
    check("triangle count kept", new.tri, len(before_tris))
    check("triangles identical", new.triangles(), before_tris)
    check("colours preserved (alpha byte at worst 1 off)",
          max(abs(a - b) for ca, cb in zip(before_cols, new.colors()) for a, b in zip(ca, cb)) <= 1, True)
    check("data block emptied", len(out.blocks[rep["orphan_block"]]), 48)
    # the serialised output must still parse and keep every block count
    check("block count unchanged", len(out.blocks), len(nif.blocks))
    check("no shape is left un-validated", all(s.ok for s in out.shapes()), True)
    print("\nRESULT: %s" % ("all checks passed" if ok else "FAILURES above"))
    return 0 if ok else 1


def main(argv):
    ap = argparse.ArgumentParser(description="convert NiTriShape shapes to BSTriShape")
    ap.add_argument("path", nargs="?")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("-o", "--out", default="")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv[1:])
    if args.selftest:
        return selftest()
    if not args.path:
        ap.print_help()
        return 2
    data = open(args.path, "rb").read()
    nif = nv.Nif(data)
    rows = convertible(nif)
    if not rows:
        print("no NiTriShape shapes")
        return 0
    for sh, why in rows:
        print("%-32s block %-4d verts=%-6d tris=%-6d %s" % (sh.name, sh.index, sh.vert, sh.tri,
                                                           why or "convertible"))
    if not args.apply:
        print("\nreport only - add --apply to convert")
        return 0
    out_bytes, reports = convert_file(data)
    out_path = args.out or args.path
    with open(out_path, "wb") as fh:
        fh.write(out_bytes)
    for r in reports:
        if "refused" in r:
            print("refused  %-28s %s" % (r["name"], r["refused"]))
        else:
            print("converted %-27s %d verts %d tris stride %d orphan block %d"
                  % (r["name"], r["verts"], r["tris"], r["stride"], r["orphan_block"]))
    print("written %s" % out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

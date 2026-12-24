#!/usr/bin/env python
r"""nif_collision.py -- collision material (footstep sound) editing and collision transplant for SSE NIFs.

READS : one .nif (or two, for a transplant). Nothing is written by a scan.
WRITES: nothing on disk unless --apply; the studio calls these functions on its in-memory Nif.

What a "footstep sound" is in a mesh
------------------------------------
The sound and impact effects of ground collision come from the **Havok material** recorded on each collision
chunk. On Skyrim SE the value is a CRC32 of the material name (nif.xml `SkyrimHavokMaterial`), e.g. Snow
398949039, Dirt 3106094762, Grass 1848600814, Stone 3741512247. Landscape Fixer does exactly this to "make
footsteps match": it remaps `Dirt` and `Grass` chunks to `Snow` on its generated snow meshes, per chunk
(`D:\dev\LandscapeFixer\src\LandscapeFixer.Core\Pipeline\ExtractOrchestrator.cs:1239-1352`), noting that

* `bhkCompressedMeshShapeData` stores a **material table** (`Num Materials`, then `bhkMeshMaterial` = material
  u32 + filter 4 bytes, 8 bytes each) and each chunk carries `material_index` into it;
* `hkPackedNiTriStripsData` stores the material per sub-part the same way;
* the simple shapes (`bhkConvexShape` family, `bhkTransformShape`, a list shape's own header) carry a **single**
  material u32 directly.

So this tool rewrites those u32s. It does not guess a type: every parser is the exact-consumption walk in
`nif_structure_check.py` (which was proven on a vanilla SSE mesh) trimmed to the offsets needed.

Collision transplant
--------------------
Generating Havok collision from scratch needs a MOPP compiler; the Dovah Nif Workbench reports show the lengths
that takes (its own `mopper.exe` / Havok bridge). What is both safe and useful here is the other direction:
copy a **real** collision graph (bhkCollisionObject -> bhkRigidBody -> bhkMoppBvTreeShape ->
bhkCompressedMeshShape -> bhkCompressedMeshShapeData, or a box / convex chain) from a donor .nif onto this root
node, renumbering its internal references and re-pointing its node pointers at this file's root.

Usage
  python tools\\nif_collision.py <file.nif>                 report every collision material in the file
  python tools\\nif_collision.py <file.nif> --set snow      set every collision material to Snow (report only)
  python tools\\nif_collision.py <file.nif> --set snow --apply
  python tools\\nif_collision.py --selftest
"""

import argparse
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import nif_vertex as nv                                                    # noqa: E402

# SkyrimHavokMaterial values from NifSkope's nif.xml (CRC32 of the lowercase Creation Kit material name).
HAVOK_MATERIALS = {
    0: "None",
    131151687: "Stone Broken",
    165778930: "Weapon Blade 1 Hand Block",
    220124585: "Meat",
    322207473: "Carriage Wheel",
    346811165: "Metal Light",
    365420259: "Wood Light",
    398949039: "Snow",
    428587608: "Gravel",
    438912228: "Metal Chain",
    493553910: "Bottle",
    500811281: "Wood",
    534864873: "Ash",
    551270354: "Stairs Metal",
    591247106: "Skin",
    593401068: "Weapon Blunt 1 Hand Block",
    668408902: "Insect",
    732141076: "Barrel",
    781661019: "Ceramic",
    790784366: "Basket",
    873356572: "Ice",
    880200008: "Stairs Glass",
    899511101: "Stairs Stone",
    1024582599: "Water",
    1060167844: "Weapon Blade 1 Hand",
    1264672850: "Book",
    1286705471: "Carpet",
    1288358971: "Metal Solid",
    1305674443: "Weapon Axe",
    1312943906: "Weapon Blade 2 Hand Block",
    1322093133: "Organic Large",
    1461712277: "Stairs Wood",
    1486385281: "Mud",
    1550912982: "Boulder Small",
    1560365355: "Stairs Snow",
    1570821952: "Stone Heavy",
    1607128641: "Weapon Bows And Staves",
    1730220269: "Alduin",
    1763418903: "Weapon Bows And Staves Block",
    1803571212: "Wood As Stairs",
    1848600814: "Grass",
    1885326971: "Boulder Large",
    1886078335: "Stone As Stairs",
    2022742644: "Weapon Blade 2 Hand",
    2025794648: "Bottle Small",
    2058949504: "Bone Actor",
    2168343821: "Sand",
    2229413539: "Metal Heavy",
    2431524493: "Ice Form",
    2518321175: "Dragon",
    2617944780: "Weapon Blade 1 Hand Small",
    2632367422: "Skin Small",
    2742858142: "Pots And Pans",
    2821299363: "Skin Skeleton",
    2872791301: "Weapon Blunt 1 Hand",
    2892392795: "Stairs Broken Stone",
    2965929619: "Skin Large",
    2974920155: "Organic",
    3049421844: "Bone",
    3070783559: "Wood Heavy",
    3074114406: "Chain",
    3106094762: "Dirt",
    3312543676: "Ghost",
    3387452107: "Skin Metal Large",
    3400476823: "Weapon Axe Block",
    3424720541: "Armor Light",
    3448167928: "Shield Light",
    3589100606: "Coin",
    3662306947: "Weapon Blunt 2 Hand Block",
    3702389584: "Shield Heavy",
    3708432437: "Armor Heavy",
    3725505938: "Arrow",
    3739830338: "Glass",
    3741512247: "Stone",
    3764646153: "Water Puddle",
    3839073443: "Cloth",
    3855001958: "Skin Metal Small",
    3895166727: "Ward",
    3934839107: "Web",
    3969592277: "Weapon Blunt 2 Hand",
    4283869410: "Boulder Medium",
}

# The names a user actually picks in the studio. Everything in HAVOK_MATERIALS can still be used by number.
QUICK_MATERIALS = ["Snow", "Stone", "Stone Heavy", "Stone Broken", "Dirt", "Grass", "Gravel", "Mud", "Sand",
                   "Ice", "Ice Form", "Ash", "Wood", "Wood Heavy", "Metal Solid", "Boulder Large", "Cloth",
                   "Stairs Snow", "Stairs Stone", "None"]

# the simple shapes that carry one Material u32 at offset 0 (bhkSphereRepShape -> bhkConvexShape -> ...)
_SIMPLE_SHAPE_TYPES = ("bhkBoxShape", "bhkSphereShape", "bhkCapsuleShape", "bhkCylinderShape",
                       "bhkConvexVerticesShape", "bhkMultiSphereShape", "bhkPlaneShape")


def by_name(name):
    """Havok material CRC from its display name (case-insensitive) or from a decimal/hex number string."""
    t = str(name).strip()
    if t.lower().startswith("0x"):
        return int(t, 16)
    try:
        return int(t)
    except ValueError:
        pass
    for crc, nm in HAVOK_MATERIALS.items():
        if nm.lower() == t.lower():
            return crc
    raise KeyError("unknown Havok material %r" % name)


def material_name(crc):
    return HAVOK_MATERIALS.get(crc, "unknown 0x%08X" % crc)


# ---------------------------------------------------------------------------------------------
# scanning: where the material u32s are, byte-exactly
# ---------------------------------------------------------------------------------------------
def _cms_data_materials(blk):
    """(offset of the chunk-material table, count, whole-block-ok) for bhkCompressedMeshShapeData.

    Walk is the one in nif_structure_check.p_cms_data (proven on a vanilla SSE mesh); this stops at the
    material table because that is all it needs.
    """
    o = 0
    o += 16                                     # bits/index, bits/windex, masks
    o += 4                                      # error
    o += 32                                     # hkAabb (two Vector4)
    o += 2                                      # welding type u8, material type u8
    for _ in range(3):                          # materials32 / 16 / 8 (all uint arrays)
        n, = struct.unpack_from("<I", blk, o); o += 4
        o += 4 * n
    nm, = struct.unpack_from("<I", blk, o); o += 4
    return o, nm


def entries(nif):
    """Every collision material in the file: [dict(kind, block, offset, index, value, name)]. Report-only."""
    out = []
    for i in range(len(nif.blocks)):
        t = nif.type_of(i)
        blk = bytes(nif.blocks[i])
        try:
            if t == "bhkCompressedMeshShapeData":
                off, nm = _cms_data_materials(blk)
                if off + 8 * nm > len(blk):
                    continue
                for k in range(nm):
                    val, = struct.unpack_from("<I", blk, off + 8 * k)
                    out.append(dict(kind="chunk material", block=i, offset=off + 8 * k, index=k,
                                    value=val, name=material_name(val)))
            elif t in _SIMPLE_SHAPE_TYPES:
                val, = struct.unpack_from("<I", blk, 0)
                out.append(dict(kind="%s material" % t, block=i, offset=0, index=0, value=val,
                                name=material_name(val)))
            elif t == "bhkTransformShape":
                val, = struct.unpack_from("<I", blk, 4)
                out.append(dict(kind="transform shape material", block=i, offset=4, index=0, value=val,
                                name=material_name(val)))
            elif t == "bhkListShape":
                n, = struct.unpack_from("<I", blk, 0)
                off = 4 + 4 * n
                if off + 4 <= len(blk):
                    val, = struct.unpack_from("<I", blk, off)
                    out.append(dict(kind="list shape material", block=i, offset=off, index=0, value=val,
                                    name=material_name(val)))
        except struct.error:
            continue
    return out


def summary(nif):
    """{'materials': {name: count}, 'entries': [...], 'collision_blocks': [types]}."""
    ents = entries(nif)
    counts = {}
    for e in ents:
        counts[e["name"]] = counts.get(e["name"], 0) + 1
    kinds = sorted(set(nif.type_of(i) for i in range(len(nif.blocks)) if nif.type_of(i).startswith("bhk")
                       or nif.type_of(i).startswith("hk")))
    return dict(materials=counts, entries=ents, collision_blocks=kinds)


def set_material(nif, entry, crc):
    """Write one material u32 in place. Returns the old value."""
    old, = struct.unpack_from("<I", nif.blocks[entry["block"]], entry["offset"])
    struct.pack_into("<I", nif.blocks[entry["block"]], entry["offset"], crc)
    return old


def set_all(nif, crc):
    """Set every collision material in the file to `crc`. Returns [(block, kind, index, old, new)]."""
    changed = []
    for e in entries(nif):
        if e["value"] != crc:
            set_material(nif, e, crc)
            changed.append((e["block"], e["kind"], e["index"], e["value"], crc))
    return changed


def remap(nif, table, skip_dirt_for=("dirtcliff",), source_path=""):
    """Landscape Fixer's snow rule: {Dirt: Snow, Grass: Snow} per material entry.

    `skip_dirt_for` mirrors Landscape Fixer's own carve-out: on a mesh whose path contains one of these words a
    DIRT chunk is the exposed cliff face, not a flat path, so it is left alone (ExtractOrchestrator.cs:1250-1262).
    """
    dirt = by_name("Dirt")
    changed = []
    low = source_path.lower()
    skip_dirt = any(w.lower() in low for w in skip_dirt_for) if low else False
    for e in entries(nif):
        new = table.get(e["value"])
        if new is None:
            continue
        if e["value"] == dirt and skip_dirt:
            continue
        set_material(nif, e, new)
        changed.append((e["block"], e["kind"], e["index"], e["value"], new))
    return changed


# ---------------------------------------------------------------------------------------------
# collision transplant (donor .nif -> this file's root)
# ---------------------------------------------------------------------------------------------
def _node_collision_off(nif, node):
    """Byte offset of the Collision Object ref in a NiNode/BSFadeNode block."""
    blk = nif.blocks[node]
    n_extra, = struct.unpack_from("<I", blk, 4)
    return 16 + 4 * n_extra + 52


def _node_collision_ref(nif, node):
    off = _node_collision_off(nif, node)
    return off, struct.unpack_from("<i", nif.blocks[node], off)[0]


def _collision_refs(nif, index):
    """[(byte offset, type, target index, as_node_ptr)] for the collision block types this walks.

    `as_node_ptr` marks a pointer at a scene-graph node (bhkCollisionObject.Target, bhkCompressedMeshShape.Target)
    rather than at another collision block.
    """
    t = nif.type_of(index)
    blk = nif.blocks[index]
    refs = []
    if t == "bhkCollisionObject":
        refs.append((0, "u32", struct.unpack_from("<i", blk, 0)[0], True))
        refs.append((6, "u32", struct.unpack_from("<i", blk, 6)[0], False))
    elif t in ("bhkRigidBody", "bhkRigidBodyT"):
        refs.append((0, "u32", struct.unpack_from("<i", blk, 0)[0], False))
    elif t == "bhkMoppBvTreeShape":
        refs.append((0, "u32", struct.unpack_from("<i", blk, 0)[0], False))
    elif t == "bhkCompressedMeshShape":
        refs.append((0, "u32", struct.unpack_from("<i", blk, 0)[0], True))
        refs.append((52, "u32", struct.unpack_from("<i", blk, 52)[0], False))
    elif t == "bhkListShape":
        n, = struct.unpack_from("<I", blk, 0)
        for k in range(n):
            refs.append((4 + 4 * k, "u32", struct.unpack_from("<i", blk, 4 + 4 * k)[0], False))
    elif t == "bhkTransformShape":
        refs.append((0, "u32", struct.unpack_from("<i", blk, 0)[0], False))
    return refs


def _gather(nif, start):
    """Every collision block reachable from `start` (a block index), plus the node pointers it uses."""
    seen, order, node_refs = set(), [], {}
    stack = [start]
    while stack:
        i = stack.pop()
        if i in seen or i < 0 or i >= len(nif.blocks):
            continue
        seen.add(i)
        order.append(i)
        for off, _k, ref, is_node in _collision_refs(nif, i):
            if is_node:
                node_refs.setdefault(i, []).append((off, ref))
                continue
            if ref >= 0 and ref not in seen:
                stack.append(ref)
    return sorted(order), node_refs


def copy_from(target, donor, target_node=None, donor_node=None):
    """Append `donor`'s collision graph to `target` and point `target`'s root node at it.

    Returns a report dict. Raises NifError when either side is not in a shape this transplant understands.
    """
    def root_node(nif, want):
        if want is not None:
            return want
        for i in range(len(nif.blocks)):
            if nif.type_of(i) in ("NiNode", "BSFadeNode", "BSLeafAnimNode", "NiLODNode"):
                return i
        raise nv.NifError("no node in the file")

    tnode = root_node(target, target_node)
    dnode = root_node(donor, donor_node)
    _off, dref = _node_collision_ref(donor, dnode)
    if dref < 0:
        raise nv.NifError("the donor's root node has no collision object")
    dref &= 0xFFFFFFFF
    if donor.type_of(dref) != "bhkCollisionObject":
        raise nv.NifError("the donor's node collision ref points at a %s" % donor.type_of(dref))

    order, node_refs = _gather(donor, dref)
    for i in order:
        for off, _k, ref, is_node in _collision_refs(donor, i):
            if not is_node and ref >= 0 and ref not in order:
                raise nv.NifError("collision block %d (%s) references block %d outside the graph"
                                  % (i, donor.type_of(i), ref))
    mapping = {}
    for i in order:
        target.blocks.append(bytearray(donor.blocks[i]))
        target.index.append(target.need_type(donor.type_of(i)))
        mapping[i] = len(target.blocks) - 1

    # renumber the internal refs, and move node pointers onto this file's root node
    for i in order:
        new_i = mapping[i]
        blk = target.blocks[new_i]
        for off, _k, ref, is_node in _collision_refs(donor, i):
            if is_node:
                new_ref = tnode if ref >= 0 else ref
            elif ref < 0:
                new_ref = ref
            else:
                new_ref = mapping.get(ref, ref)
            struct.pack_into("<i", blk, off, new_ref)

    # point this node at the copied collision object, and make its Target field name this node
    coff = _node_collision_off(target, tnode)
    old_ref, = struct.unpack_from("<i", target.blocks[tnode], coff)
    new_root = mapping[dref]
    struct.pack_into("<i", target.blocks[tnode], coff, new_root)

    return dict(node=tnode, old_collision=old_ref, new_collision=new_root,
                blocks={donor.type_of(i): mapping[i] for i in order},
                copied=len(order))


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
        print("   %-68s %s" % (label, "ok" if good else "FAIL got=%r want=%r" % (got, want)))

    check("by_name('Snow') is 398949039", by_name("Snow"), 398949039)
    check("material_name(3106094762)", material_name(3106094762), "Dirt")
    src = next((p for p in SELFTEST_FILES if os.path.isfile(p)), None)
    if not src:
        print("   (skipping the real-file checks: no test nif present)")
        return 0 if ok else 1
    raw = open(src, "rb").read()

    nif = nv.Nif(raw)
    ents = entries(nif)
    check("Discover RockPileM01 has 2 chunk materials", len(ents), 2)
    check("its chunk materials are Stone + Dirt",
          sorted(e["name"] for e in ents), ["Dirt", "Stone"])
    changed = set_all(nif, by_name("Snow"))
    check("set_all changed both", len(changed), 2)
    again = entries(nv.Nif(nif.serialize()))
    check("after set_all every material reads Snow", [e["name"] for e in again], ["Snow", "Snow"])
    check("the file still parses after the material edit",
          len(nv.Nif(nif.serialize()).blocks), len(nif.blocks))

    # remap with the dirtcliff carve-out
    nif2 = nv.Nif(raw)
    table = {by_name("Dirt"): by_name("Snow"), by_name("Grass"): by_name("Snow")}
    c = remap(nif2, table, source_path=r"meshes\landscape\rocks\RockPileM01.nif")
    check("snow remap changes only the Dirt chunk", [material_name(x[3]) + "->" + material_name(x[4]) for x in c],
          ["Dirt->Snow"])
    nif3 = nv.Nif(raw)
    c3 = remap(nif3, table, source_path=r"meshes\landscape\dirtcliffs\dirtcliffs01.nif")
    check("the dirtcliff carve-out leaves a Dirt chunk alone", len(c3), 0)

    # transplant: donor and target are the same file, so the copy must be a second valid graph
    tgt = nv.Nif(raw)
    before_blocks = len(tgt.blocks)
    rep = copy_from(tgt, nv.Nif(raw))
    check("transplant appended the 5 collision blocks", len(tgt.blocks) - before_blocks, 5)
    out = nv.Nif(tgt.serialize())
    check("after transplant the root points at the new collision object",
          _node_collision_ref(out, 0)[1], rep["new_collision"])
    ne = entries(out)
    check("materials are still readable through the copied graph", len(ne), 4)
    print("\nRESULT: %s" % ("all checks passed" if ok else "FAILURES above"))
    return 0 if ok else 1


def main(argv):
    ap = argparse.ArgumentParser(description="collision materials (footsteps) and collision transplant")
    ap.add_argument("path", nargs="?")
    ap.add_argument("--set", default="", help="Havok material name or CRC for every collision material")
    ap.add_argument("--snow-remap", action="store_true", help="Dirt/Grass -> Snow (Landscape Fixer's rule)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv[1:])
    if args.selftest:
        return selftest()
    if not args.path:
        ap.print_help()
        return 2
    raw = open(args.path, "rb").read()
    nif = nv.Nif(raw)
    s = summary(nif)
    print("%s: collision blocks %s" % (args.path, ", ".join(s["collision_blocks"]) or "(none)"))
    for e in s["entries"]:
        print("  block %-3d %-28s #%d  %s" % (e["block"], e["kind"], e["index"], e["name"]))
    if not (args.set or args.snow_remap):
        return 0
    if args.set:
        changed = set_all(nif, by_name(args.set))
    else:
        changed = remap(nif, {by_name("Dirt"): by_name("Snow"), by_name("Grass"): by_name("Snow")},
                        source_path=args.path)
    for b, kind, idx, old, new in changed:
        print("  %s block %d #%d: %s -> %s" % (kind, b, idx, material_name(old), material_name(new)))
    if args.apply:
        with open(args.path, "wb") as fh:
            fh.write(nif.serialize())
        print("written %s" % args.path)
    else:
        print("report only - add --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

"""
KitsunePaint Bundle Builder
============================
Takes user PNG textures from a modlet's Resources/ folder and
injects them into Atlas.unity3d bundles using UnityPy.

Generates one bundle per paint for unlimited scalability.
No Unity installation required.

Asset paths inside the bundles are prefixed with the pack ID so
multiple paint packs can coexist without internal name collisions
(Unity refuses to load two bundles whose contents share the same
asset paths). The pack ID is read from ../ModInfo.xml's <Name>
field, or falls back to the parent folder name.

Your painting.xml entries must reference the namespaced paths,
e.g. assets/<packId>_<paint>_diffuse.png

Usage:
    python scripts/build_bundle.py <modlet_resources_dir> [template_bundle] [--pack-id <id>]

The --pack-id flag overrides auto-detection. Pass "" (empty) to disable
namespacing entirely (used by the web tool, which prefixes filenames
upstream and doesn't want a second prefix applied).

Example:
    python scripts/build_bundle.py "F:/72D2D-Server/Mods/my_pack/Resources"

Requirements:
    pip install UnityPy Pillow
"""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from PIL import Image, ImageOps
import UnityPy
from UnityPy.export.Texture2DConverter import image_to_texture2d

SCRIPT_DIR = Path(__file__).parent
DEFAULT_TEMPLATE = SCRIPT_DIR / "Atlas.template.unity3d"
TARGET_SIZE = (512, 512)

DEFAULT_NORMAL_COLOR = (255, 128, 0, 128)
DEFAULT_SPECULAR_COLOR = (16, 200, 0, 235)

FMT_DXT1 = 10
FMT_DXT5 = 12
# The full chain down to 1x1: 10 levels for 512x512. The game's paint array has
# all of them, and OcbCustomTextures copies a paint into it level by level. A
# shorter chain makes OCB 1.0.0 stop the world from loading ("Source dimensions
# do not match block paint texture slice").
MIP_COUNT = max(TARGET_SIZE).bit_length()


def sanitize_pack_id(name: str) -> str:
    """Match the web tool's sanitizeId: lowercase, spaces -> _, strip non-[a-z0-9_]."""
    s = name.lower()
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    return s


def resolve_pack_id(resources_dir: Path) -> str:
    """Determine the pack ID for asset namespacing.

    Looks for ../ModInfo.xml relative to the resources dir and parses its
    <Name> value. Falls back to the parent folder name if the manifest is
    missing or unreadable.
    """
    modlet_dir = resources_dir.parent
    modinfo = modlet_dir / "ModInfo.xml"
    if modinfo.is_file():
        try:
            root = ET.parse(modinfo).getroot()
            for el in root.iter():
                tag = el.tag.lower()
                if tag == "name":
                    val = el.attrib.get("value")
                    if val:
                        return sanitize_pack_id(val)
        except Exception as ex:
            print(f"  WARN: could not parse {modinfo}: {ex}")
    return sanitize_pack_id(modlet_dir.name) or "pack"


def resize_to_512(img: Image.Image) -> Image.Image:
    # Bug fix 1: honor JPEG EXIF Orientation tags. Phone-camera JPGs often
    # carry orientation metadata (3 = 180°, 6 = 90° CW, 8 = 90° CCW). PIL
    # doesn't auto-rotate; web previews do. Without this, those JPGs ship
    # to the bundle upside-down or sideways. ImageOps.exif_transpose() applies
    # the rotation and strips the tag.
    img = ImageOps.exif_transpose(img)

    # Bug fix 2: refuse to build non-square sources. 7DTD paint blocks render
    # 1:1 on every wall face, so silently squashing a wide image to a square
    # produces visibly distorted in-game art. The right answer for a wide or
    # tall source is to use the grid-split feature on the web tool, which
    # carves it into square tiles before submit. Hard error with a clear
    # explanation here is more useful than a silently broken pack.
    if img.size[0] != img.size[1]:
        raise ValueError(
            f"non-square source ({img.size[0]}×{img.size[1]}) cannot be packed "
            f"into a 1:1 paint texture without distortion. "
            f"Crop it square first, or use the grid-split feature on the web "
            f"tool to slice it into matching square tiles before upload."
        )

    if img.size != TARGET_SIZE:
        print(f"    Resizing from {img.size} to {TARGET_SIZE}")
        img = img.resize(TARGET_SIZE, Image.LANCZOS)
    return img.convert("RGBA")


def collect_paint_files(resources_dir: Path) -> dict:
    paint_files: dict[str, dict[str, Path]] = {}
    for f in sorted(resources_dir.glob("*")):
        if f.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            continue
        stem = f.stem.lower()
        if stem.endswith("_diffuse"):
            paint_files.setdefault(stem[:-8], {})["diffuse"] = f
        elif stem.endswith("_normal"):
            paint_files.setdefault(stem[:-7], {})["normal"] = f
        elif stem.endswith("_specular"):
            paint_files.setdefault(stem[:-9], {})["specular"] = f
        else:
            paint_files.setdefault(stem, {})["diffuse"] = f
    return {k: v for k, v in paint_files.items() if "diffuse" in v}


def rename_cab(bundle, paint_name: str) -> None:
    """Give each bundle a unique internal CAB name to avoid Unity conflicts."""
    cab_name = f"CAB-{paint_name}"
    ress_name = f"CAB-{paint_name}.resS"
    old_files = dict(bundle.files)
    bundle.files.clear()
    for key, val in old_files.items():
        if key.endswith(".resS"):
            bundle.files[ress_name] = val
        else:
            if hasattr(val, 'name'):
                val.name = cab_name
            bundle.files[cab_name] = val


def check_preload_ranges(ab_data) -> None:
    """Every container entry's preload range must sit inside m_PreloadTable
    and include the entry's own asset."""
    table = ab_data.m_PreloadTable
    for path, info in ab_data.m_Container:
        start, size = info.preloadIndex, info.preloadSize
        if start < 0 or size < 1 or start + size > len(table):
            raise ValueError(f"{path}: preload range {start}+{size} is outside the {len(table)}-entry table")
        if info.asset.m_PathID not in {p.m_PathID for p in table[start:start + size]}:
            raise ValueError(f"{path}: preload range {start}+{size} does not include its own asset")


def set_image_all_mips(tex_data, img: Image.Image) -> None:
    """UnityPy's set_image, plus the 2x2 and 1x1 levels it leaves out.

    UnityPy stops at 4x4, the size of one DXT block, and lowers m_MipCount
    without a word. The smaller levels still take one whole block each, of which
    the GPU reads the first 2x2 or 1x1 pixels, so repeat the pixels to fill it.
    """
    tex_data.set_image(img, mipmap_count=MIP_COUNT)
    data = tex_data.image_data
    for mip in range(tex_data.m_MipCount, MIP_COUNT):
        size = TARGET_SIZE[0] >> mip
        small = img.resize((size, size), Image.BOX)
        block = Image.new("RGBA", (4, 4))
        for x in range(0, 4, size):
            for y in range(0, 4, size):
                block.paste(small, (x, y))
        data += image_to_texture2d(block, tex_data.m_TextureFormat)[0]
    tex_data.image_data = data
    tex_data.m_CompleteImageSize = len(data)
    tex_data.m_MipCount = MIP_COUNT
    check_mip_chain(tex_data)


def check_mip_chain(tex_data) -> None:
    """A saved texture must hold every mip level down to 1x1, with all its pixels."""
    block_bytes = 8 if int(tex_data.m_TextureFormat) == FMT_DXT1 else 16
    width, height = TARGET_SIZE
    expected = sum(
        max(1, ((width >> mip) + 3) // 4) * max(1, ((height >> mip) + 3) // 4) * block_bytes
        for mip in range(MIP_COUNT)
    )
    if tex_data.m_MipCount != MIP_COUNT or len(tex_data.image_data) != expected:
        raise ValueError(
            f"{tex_data.m_Name}: {tex_data.m_MipCount} mip levels in {len(tex_data.image_data)} bytes, "
            f"expected {MIP_COUNT} in {expected}"
        )


def prune_template_leftovers(bundle, ab_data, written_path_ids: set) -> int:
    """Drop the template assets this paint never used, and the stream file
    they lived in. Returns the number of objects removed.

    The template holds 7 textures (3 DXT1 + 4 DXT5) with their pixels in a
    shared `CAB-Atlas.resS` stream, and a paint overwrites 3 of them.
    `set_image` stores the new pixels INLINE and clears `m_StreamData`, but
    the stream file itself was copied to the output untouched, so each
    bundle shipped our 3 inline textures plus all 7 original payloads: about
    1.8 MB of dead weight in a 2.7 MB bundle.

    The 4 untouched objects were dangling as well as unused, since they
    still pointed at `archive:/CAB-Atlas/CAB-Atlas.resS` and `rename_cab`
    had already renamed that stream.

    Dropping the stream is only safe because every texture left in the
    container is one we just wrote inline, which this function verifies
    rather than assumes.
    """
    keep = {info.asset.m_PathID for _, info in ab_data.m_Container}

    unwritten = keep - written_path_ids
    if unwritten:
        raise ValueError(
            f"container references {len(unwritten)} texture(s) this build did not write "
            f"({sorted(unwritten)}); refusing to drop the stream file they may read from"
        )

    keep |= {ab_object.path_id for ab_object in _bundle_objects(bundle)
             if getattr(ab_object.type, "name", ab_object.type) == "AssetBundle"}

    dropped = 0
    for sf in bundle.files.values():
        objects = getattr(sf, "objects", None)
        if not objects:
            continue
        for path_id in [pid for pid in objects if pid not in keep]:
            del objects[path_id]
            dropped += 1

    for name in [n for n in bundle.files if n.endswith(".resS")]:
        del bundle.files[name]

    return dropped


def _bundle_objects(bundle):
    for sf in bundle.files.values():
        for obj in (getattr(sf, "objects", None) or {}).values():
            yield obj


def build_single_bundle(
    paint_name: str,
    diffuse: Image.Image,
    normal: Image.Image,
    specular: Image.Image,
    template_path: Path,
    output_path: Path,
) -> None:
    env = UnityPy.load(str(template_path))
    bundle = env.file

    rename_cab(bundle, paint_name)

    ab_object = next(obj for obj in env.objects if obj.type.name == "AssetBundle")
    ab_data = ab_object.parse_as_object()
    container_entries = list(ab_data.m_Container)
    tex_by_pathid = {obj.path_id: obj for obj in env.objects if obj.type.name == "Texture2D"}

    fmt12_slots = []
    diffuse_slots = []
    for i, (path, info) in enumerate(container_entries):
        path_id = info.asset.m_PathID
        tex = tex_by_pathid[path_id].parse_as_object()
        fmt = int(tex.m_TextureFormat)
        if fmt == FMT_DXT1:
            diffuse_slots.append((i, path, info, path_id))
        else:
            fmt12_slots.append((i, path, info, path_id))

    specular_slots = [fmt12_slots[-1]] if fmt12_slots else []
    normal_slots = fmt12_slots[:-1] if len(fmt12_slots) > 1 else []

    new_container = []
    # Every texture we overwrite gets its pixels stored inline by set_image.
    # prune_template_leftovers needs that list to prove the template's stream
    # file is dead before it drops it.
    written_path_ids = set()

    if diffuse_slots:
        slot_i, _, asset_info, path_id = diffuse_slots[0]
        tex_data = tex_by_pathid[path_id].parse_as_object()
        tex_data.m_Name = f"{paint_name}_diffuse"
        set_image_all_mips(tex_data, diffuse)
        tex_data.save()
        written_path_ids.add(path_id)
        new_container.append((slot_i, f"assets/{paint_name}_diffuse.png", asset_info))

    if normal_slots:
        slot_i, _, asset_info, path_id = normal_slots[0]
        tex_data = tex_by_pathid[path_id].parse_as_object()
        tex_data.m_Name = f"{paint_name}_normal"
        set_image_all_mips(tex_data, normal)
        tex_data.save()
        written_path_ids.add(path_id)
        new_container.append((slot_i, f"assets/{paint_name}_normal.png", asset_info))

    if specular_slots:
        slot_i, _, asset_info, path_id = specular_slots[0]
        tex_data = tex_by_pathid[path_id].parse_as_object()
        tex_data.m_Name = f"{paint_name}_specular"
        set_image_all_mips(tex_data, specular)
        tex_data.save()
        written_path_ids.add(path_id)
        new_container.append((slot_i, f"assets/{paint_name}_specular.png", asset_info))

    new_container.sort(key=lambda x: x[0])
    ab_data.m_Container = [(path, info) for _, path, info in new_container]

    # Rebuild the preload table with only our 3 textures (drops the leftover
    # template entries) and point each container entry at its own slot.
    # The template's preloadIndex values index the template's 7-entry table,
    # so they must be renumbered: Unity does not bounds check the range, and
    # an index past the end makes LoadAsset preload random objects, which
    # can crash the game (OCB fork notes, "the paint-load crash").
    by_pathid = {p.m_PathID: p for p in ab_data.m_PreloadTable}
    preload = []
    for _, info in ab_data.m_Container:
        info.preloadIndex = len(preload)
        info.preloadSize = 1
        preload.append(by_pathid.get(info.asset.m_PathID, info.asset))
    ab_data.m_PreloadTable = preload
    check_preload_ranges(ab_data)

    ab_data.save()

    prune_template_leftovers(bundle, ab_data, written_path_ids)

    with open(output_path, "wb") as f:
        f.write(bundle.save())


def build_bundles(resources_dir: Path, template_path: Path, pack_id_override=None) -> None:
    paint_files = collect_paint_files(resources_dir)

    if not paint_files:
        print(f"ERROR: No diffuse textures found in {resources_dir}")
        sys.exit(1)

    # pack_id_override: None = auto-detect, "" = explicitly disabled
    if pack_id_override is None:
        pack_id = resolve_pack_id(resources_dir)
    else:
        pack_id = pack_id_override

    if pack_id:
        print(f"\nPack ID:  {pack_id} (asset paths will be prefixed)")
    else:
        print(f"\nPack ID:  <none> (asset names used as-is, expects upstream prefix)")
    print(f"Found {len(paint_files)} paint(s): {list(paint_files.keys())}")

    neutral_normal = Image.new("RGBA", TARGET_SIZE, DEFAULT_NORMAL_COLOR)
    default_specular = Image.new("RGBA", TARGET_SIZE, DEFAULT_SPECULAR_COLOR)

    for old in resources_dir.glob("Atlas_*.unity3d"):
        old.unlink()
    old_single = resources_dir / "Atlas.unity3d"
    if old_single.exists():
        old_single.unlink()

    for i, (paint_name, files) in enumerate(paint_files.items(), 1):
        bundle_name = f"Atlas_{i:03d}.unity3d"
        output_path = resources_dir / bundle_name
        # Asset paths inside each bundle are namespaced by pack ID so
        # multiple packs can coexist without Unity bundle collisions.
        asset_name = f"{pack_id}_{paint_name}" if pack_id else paint_name

        print(f"\n  [{i}/{len(paint_files)}] {paint_name} -> {bundle_name}")
        print(f"    assets:   assets/{asset_name}_(diffuse|normal|specular).png")

        diffuse_img = resize_to_512(Image.open(files["diffuse"]))
        print(f"    diffuse:  {files['diffuse'].name}")

        if "normal" in files:
            normal_img = resize_to_512(Image.open(files["normal"]))
            print(f"    normal:   {files['normal'].name}")
        else:
            normal_img = neutral_normal.copy()
            print(f"    normal:   [default neutral]")

        if "specular" in files:
            specular_img = resize_to_512(Image.open(files["specular"]))
            print(f"    specular: {files['specular'].name}")
        else:
            specular_img = default_specular.copy()
            print(f"    specular: [default]")

        build_single_bundle(
            paint_name=asset_name,
            diffuse=diffuse_img,
            normal=normal_img,
            specular=specular_img,
            template_path=template_path,
            output_path=output_path,
        )

        size_kb = output_path.stat().st_size / 1024
        print(f"    saved {bundle_name} ({size_kb:.0f} KB)")

    print(f"\n✅ Built {len(paint_files)} bundle(s) in {resources_dir}")
    if pack_id:
        print(f"   painting.xml must reference: assets/{pack_id}_<paint>_(diffuse|normal|specular).png")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)

    # Parse optional --pack-id flag (can be empty string to disable namespacing)
    pack_id_override = None
    if "--pack-id" in args:
        idx = args.index("--pack-id")
        if idx + 1 >= len(args):
            print("ERROR: --pack-id requires a value (use \"\" to disable)")
            sys.exit(1)
        pack_id_override = sanitize_pack_id(args[idx + 1])
        del args[idx:idx + 2]

    if not args:
        print(__doc__)
        sys.exit(1)

    resources_dir = Path(args[0])
    template_path = Path(args[1]) if len(args) > 1 else DEFAULT_TEMPLATE

    if not resources_dir.exists():
        print(f"ERROR: Resources directory not found: {resources_dir}")
        sys.exit(1)
    if not template_path.exists():
        print(f"ERROR: Template not found: {template_path}")
        sys.exit(1)

    print(f"KitsunePaint Bundle Builder 🦊")
    print(f"Resources: {resources_dir}")
    print(f"Template:  {template_path}")

    build_bundles(resources_dir, template_path, pack_id_override=pack_id_override)
    print("\nRestart your server and client to see the new paints!")


if __name__ == "__main__":
    main()

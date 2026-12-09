"""Spine 角色背景独立超分模块（多页 Atlas，人物原图保持不变）。

原理：
  1. 结合骨骼树祖先分支、slots 绘制顺序与区域关键词，识别仅属于背景层的切片；
  2. 按 .atlas 标称尺寸对齐源图后，裁剪背景切片并附加 12px 边缘复制填充；
  3. 按目标倍率（2x / 4x）自动装箱到 <= 4096x4096 的一个或多个分页；
  4. 通过 tools/realesrgan-ncnn-vulkan（支持 4x-UltraSharp 与 realesrgan-x4plus-anime）
     在保持 PMA 预乘 Alpha 与 Alpha-Guard 通道分离的前提下执行 GPU 超分；
  5. 生成多页 character.atlas 与 character_bg_*.png，同时保留 character.orig.atlas
     支持在各算法间无损重跑或一键还原。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from PIL import Image

Image.MAX_IMAGE_PIXELS = None

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PAD = 12
_MAX_OUT_PAGE = 4096

if getattr(sys, "frozen", False):
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent

ALGORITHMS: dict[str, dict[str, str]] = {
    "ultrasharp": {
        "label": "4x-UltraSharp（写实/厚涂背景首选）",
        "model": "4x-UltraSharp-fp16",
    },
    "realesr": {
        "label": "Real-ESRGAN x4plus-anime（动漫锐化）",
        "model": "realesrgan-x4plus-anime",
    },
}

_BG_KW = re.compile(
    r"(^|[^a-z])(bg|bj|background|backdrop|beijing|scene|sky|floor|wall|curtain|carpet|treebg)($|[^a-z])",
    re.I,
)
_CHAR_BONE_KW = re.compile(
    r"(^|[^a-z])(role|body|pelvis|plevis|hip|waist|chest|torso|head|face|neck|hair|houfa|backhair|"
    r"arm|hand|leg|foot|thigh|calf|skirt|cloth|dress|boob|breast)($|[^a-z])",
    re.I,
)
_PAGE_META_KEYS = {"size", "format", "filter", "repeat", "pma", "scale"}


def find_realesr_exe() -> tuple[Path, Path]:
    """定位 realesrgan-ncnn-vulkan.exe 及其 models 目录。"""
    base = BASE_DIR / "tools" / "realesrgan-ncnn-vulkan"
    if base.is_dir():
        for child in sorted(base.iterdir()):
            if child.is_dir():
                exe = child / "realesrgan-ncnn-vulkan.exe"
                models = child / "models"
                if exe.is_file() and models.is_dir():
                    return exe, models
    raise FileNotFoundError("未找到 realesrgan-ncnn-vulkan 引擎，请检查 tools/realesrgan-ncnn-vulkan 目录")


def parse_atlas(atlas_path: Path) -> list[dict]:
    """解析 Spine 4.x .atlas 文件为 [{name, meta, regions}, ...]。"""
    lines = atlas_path.read_text(encoding="utf-8", errors="replace").splitlines()
    pages: list[dict] = []
    cur_page: dict | None = None
    cur_reg: dict | None = None
    i = 0
    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        i += 1
        if not s:
            cur_reg = None
            continue
        if cur_page is None or (":" not in raw and not raw.startswith((" ", "\t")) and cur_reg is None):
            if cur_page is None or (
                i < len(lines)
                and ":" in lines[i]
                and lines[i].split(":", 1)[0].strip() in _PAGE_META_KEYS
            ):
                cur_page = {"name": s, "meta": [], "regions": []}
                pages.append(cur_page)
                cur_reg = None
                continue
        if ":" in raw:
            k, v = raw.split(":", 1)
            k, v = k.strip(), v.strip()
            if cur_reg is None:
                cur_page["meta"].append((k, v))
            else:
                cur_reg["attrs"].append((k, v))
                if k == "bounds":
                    cur_reg["bounds"] = [int(x) for x in v.split(",")]
                elif k == "offsets":
                    cur_reg["offsets"] = [int(x) for x in v.split(",")]
                elif k == "rotate":
                    cur_reg["rotate"] = 90 if v == "true" else (0 if v == "false" else int(v))
        else:
            cur_reg = {"name": s, "attrs": [], "rotate": 0, "bounds": None, "offsets": None}
            cur_page["regions"].append(cur_reg)
    return pages


def atlas_page_files(atlas_path: Path) -> list[str]:
    """读取 .atlas 中声明的所有纹理页文件名（保持出现顺序去重）。"""
    if not atlas_path.is_file():
        return []
    seen: set[str] = set()
    out: list[str] = []
    for page in parse_atlas(atlas_path):
        name = str(page.get("name") or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def detect_bg_regions(skel: dict) -> set[str]:
    """结合骨骼树分支、slots 渲染顺序与命名特征，识别纯背景 atlas region 集合。"""
    bones = {b["name"]: b.get("parent") for b in (skel.get("bones") or [])}
    slots = skel.get("slots") or []

    def ancestors(bname: str) -> list[str]:
        out: list[str] = []
        cur = bname
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            out.append(cur)
            cur = bones.get(cur)
        return out

    def is_bg_name(nm: str) -> bool:
        return bool(_BG_KW.search(nm.replace("_", " ")) or nm.lower().startswith(("bg", "bj")))

    def is_char_name(nm: str) -> bool:
        return bool(_CHAR_BONE_KW.search(nm.replace("_", " ")) or _CHAR_BONE_KW.search(nm))

    has_explicit_bg = any(
        is_bg_name(s["name"]) or any(is_bg_name(b) for b in ancestors(s.get("bone", "")))
        for s in slots
    )
    if not has_explicit_bg:
        return set()

    first_char_idx = len(slots)
    for i, s in enumerate(slots):
        anc = ancestors(s.get("bone", ""))
        if any(is_char_name(b) for b in anc) and not any(is_bg_name(b) for b in anc):
            first_char_idx = i
            break

    bg_slots: set[str] = set()
    non_bg_slots: set[str] = set()
    for i, s in enumerate(slots):
        anc = ancestors(s.get("bone", ""))
        b_bg = any(is_bg_name(b) for b in anc)
        b_char = any(is_char_name(b) for b in anc)
        s_bg = is_bg_name(s["name"])
        if b_bg or s_bg or (i < first_char_idx and not b_char):
            bg_slots.add(s["name"])
        else:
            non_bg_slots.add(s["name"])

    skins = skel.get("skins") or {}
    skin_iter = [sk.get("attachments") or {} for sk in skins] if isinstance(skins, list) else list(skins.values())

    bg_regions: set[str] = set()
    non_bg_regions: set[str] = set()
    for sk_att in skin_iter:
        for slot_name, att_map in (sk_att or {}).items():
            for att_name, att in (att_map or {}).items():
                if not isinstance(att, dict):
                    continue
                if att.get("type", "region") not in ("region", "mesh", "linkedmesh"):
                    continue
                rname = att.get("path") or att.get("name") or att_name
                if slot_name in bg_slots:
                    bg_regions.add(rname)
                elif slot_name in non_bg_slots:
                    non_bg_regions.add(rname)

    return bg_regions - non_bg_regions


def _replicate_pad(im: Image.Image, pad: int) -> Image.Image:
    w, h = im.size
    canvas = Image.new(im.mode, (w + pad * 2, h + pad * 2))
    canvas.paste(im, (pad, pad))
    canvas.paste(im.crop((0, 0, w, 1)).resize((w, pad), Image.NEAREST), (pad, 0))
    canvas.paste(im.crop((0, h - 1, w, h)).resize((w, pad), Image.NEAREST), (pad, pad + h))
    canvas.paste(
        canvas.crop((pad, 0, pad + 1, h + pad * 2)).resize((pad, h + pad * 2), Image.NEAREST),
        (0, 0),
    )
    canvas.paste(
        canvas.crop((pad + w - 1, 0, pad + w, h + pad * 2)).resize((pad, h + pad * 2), Image.NEAREST),
        (pad + w, 0),
    )
    return canvas


def _unpremultiply(im: Image.Image) -> Image.Image:
    rgba = im.convert("RGBA")
    return Image.frombytes("RGBa", rgba.size, rgba.tobytes()).convert("RGBA")


def _premultiply(im: Image.Image) -> Image.Image:
    pma = im.convert("RGBA").convert("RGBa")
    return Image.frombytes("RGBA", pma.size, pma.tobytes())


def _pack_into_pages(bg_regs: list[dict], scale: int) -> list[dict]:
    """按输出最大 4096x4096 限制，将背景切片装箱为一个或多个纹理页。"""
    max_in_dim = max(512, _MAX_OUT_PAGE // scale)
    crops = []
    for r in bg_regs:
        x, y, w, h = r["bounds"]
        pw, ph = (h, w) if r["rotate"] == 90 else (w, h)
        crops.append((r, pw, ph, pw + _PAD * 2, ph + _PAD * 2))
    crops.sort(key=lambda it: -it[4])

    pages_out: list[dict] = []
    cur_placements: list[tuple] = []
    shelf_x = shelf_y = shelf_h = used_w = 0

    def flush_page():
        if cur_placements:
            pages_out.append({
                "width": used_w,
                "height": shelf_y + shelf_h,
                "placements": list(cur_placements),
            })

    for item in crops:
        r, pw, ph, bw, bh = item
        page_limit_w = max(max_in_dim, bw)
        page_limit_h = max(max_in_dim, bh)

        if shelf_x + bw > page_limit_w and shelf_x > 0:
            next_y = shelf_y + shelf_h
            if next_y + bh > page_limit_h:
                flush_page()
                cur_placements.clear()
                shelf_x = shelf_y = shelf_h = used_w = 0
            else:
                shelf_y = next_y
                shelf_x = shelf_h = 0
        elif shelf_y + max(shelf_h, bh) > page_limit_h and cur_placements:
            flush_page()
            cur_placements.clear()
            shelf_x = shelf_y = shelf_h = used_w = 0

        cur_placements.append((r, shelf_x, shelf_y, pw, ph, bw, bh))
        shelf_x += bw
        used_w = max(used_w, shelf_x)
        shelf_h = max(shelf_h, bh)

    flush_page()
    return pages_out


def _upscale_packed_page(
    batch_in: Image.Image,
    scale: int,
    model_name: str,
    exe: Path,
    models_dir: Path,
    pma: bool,
    tmp_dir: Path,
    page_idx: int,
) -> Image.Image:
    if pma:
        batch_in = _unpremultiply(batch_in)
    rr, gg, bb, aa = batch_in.split()
    rgb_in = tmp_dir / f"_tmp_bg_in_{page_idx}.png"
    rgb_out = tmp_dir / f"_tmp_bg_out_{page_idx}.png"
    try:
        Image.merge("RGB", (rr, gg, bb)).save(rgb_in, "PNG")
        cmd = [
            str(exe),
            "-i", str(rgb_in),
            "-o", str(rgb_out),
            "-m", str(models_dir),
            "-n", model_name,
            "-s", "4",
            "-g", "0",
            "-j", "1:1:1",
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=_NO_WINDOW)
        if res.returncode != 0 or not rgb_out.is_file():
            err = res.stderr.decode("utf-8", errors="replace")[-600:]
            raise RuntimeError(f"超分引擎运行失败 ({model_name}): {err}")

        with Image.open(rgb_out) as up_im:
            up_rgb = up_im.convert("RGBA")
        final_w, final_h = batch_in.width * scale, batch_in.height * scale
        if up_rgb.size != (final_w, final_h):
            up_rgb = up_rgb.resize((final_w, final_h), Image.LANCZOS)
        up_rgb.putalpha(aa.resize((final_w, final_h), Image.LANCZOS))
        if pma:
            up_rgb = _premultiply(up_rgb)
        return up_rgb
    finally:
        rgb_in.unlink(missing_ok=True)
        rgb_out.unlink(missing_ok=True)


def _format_atlas_page(name: str, metas: list[tuple[str, str]], regs: list[dict]) -> list[str]:
    lines = [name]
    for k, v in metas:
        lines.append(f"{k}:{v}")
    for reg in regs:
        lines.append(reg["name"])
        for k, v in reg["attrs"]:
            lines.append(f"{k}:{v}")
    return lines


def _clean_bg_pages(spine_dir: Path) -> None:
    for p in spine_dir.glob("character_bg*.png"):
        p.unlink(missing_ok=True)
    for p in spine_dir.glob("_tmp_bg_*.png"):
        p.unlink(missing_ok=True)
    (spine_dir / "bg_upscale.json").unlink(missing_ok=True)


def get_bg_upscale_status(spine_dir: str | Path) -> dict:
    """查看指定 Spine 提取目录的背景识别与当前超分状态。"""
    d = Path(spine_dir)
    skel_path = d / "character.json"
    orig_atlas = d / "character.orig.atlas"
    atlas_path = orig_atlas if orig_atlas.is_file() else (d / "character.atlas")
    if not skel_path.is_file() or not atlas_path.is_file():
        return {"supported": False, "reason": "缺少 Spine 模型文件"}

    skel = json.loads(skel_path.read_text(encoding="utf-8"))
    bg_names = detect_bg_regions(skel)
    pages = parse_atlas(atlas_path)
    bg_count = sum(1 for r in pages[0]["regions"] if r["name"] in bg_names and r.get("bounds")) if pages else 0

    meta_path = d / "bg_upscale.json"
    applied = None
    if meta_path.is_file():
        try:
            applied = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            applied = None

    return {
        "supported": bg_count > 0,
        "bg_regions": bg_count,
        "applied": applied,
        "has_backup": orig_atlas.is_file(),
    }


def restore_spine_background(spine_dir: str | Path) -> dict:
    """将已做过背景超分的 Spine 目录恢复为原始单页图集。"""
    d = Path(spine_dir)
    orig_atlas = d / "character.orig.atlas"
    if orig_atlas.is_file():
        (d / "character.atlas").write_text(orig_atlas.read_text(encoding="utf-8"), encoding="utf-8")
        orig_atlas.unlink(missing_ok=True)
    _clean_bg_pages(d)
    return {"ok": True, "restored": True}


def upscale_spine_background(
    spine_dir: str | Path,
    algorithm: str = "ultrasharp",
    scale: int = 2,
) -> dict:
    """仅对 Spine 角色背景切片执行超分并拆分到额外 Atlas 分页（人物原图保持不变）。"""
    if algorithm not in ALGORITHMS:
        raise ValueError(f"不支持的超分算法: {algorithm}")
    scale = int(scale)
    if scale not in (2, 4):
        raise ValueError(f"背景超分仅支持 2x 或 4x（当前: {scale}x）")

    exe, models_dir = find_realesr_exe()
    model_name = ALGORITHMS[algorithm]["model"]

    d = Path(spine_dir)
    skel_path = d / "character.json"
    atlas_path = d / "character.atlas"
    orig_atlas = d / "character.orig.atlas"
    if not skel_path.is_file() or not atlas_path.is_file():
        raise FileNotFoundError(f"Spine 文件缺失: {d}")

    # 始终保留并从原始 character.orig.atlas 切分，避免切换算法时二次套娃
    if not orig_atlas.is_file():
        orig_atlas.write_text(atlas_path.read_text(encoding="utf-8"), encoding="utf-8")

    skel = json.loads(skel_path.read_text(encoding="utf-8"))
    pages = parse_atlas(orig_atlas)
    if not pages:
        raise ValueError("Atlas 文件为空")
    page0 = pages[0]
    src_img_path = d / page0["name"]
    if not src_img_path.is_file():
        raise FileNotFoundError(f"原始图集图片缺失: {src_img_path}")

    bg_names = detect_bg_regions(skel)
    bg_regs = [r for r in page0["regions"] if r["name"] in bg_names and r.get("bounds")]
    if not bg_regs:
        return {"ok": False, "error": "该装束未检测到独立背景层（可能是无背景基础形态）"}
    keep_regs = [r for r in page0["regions"] if r["name"] not in bg_names]

    pma = any(k == "pma" and v == "true" for k, v in page0["meta"])
    with Image.open(src_img_path) as im:
        img0 = im.convert("RGBA")
    atlas_size = next((v for k, v in page0["meta"] if k == "size"), "")
    if "," in atlas_size:
        aw, ah = (int(n) for n in atlas_size.split(","))
        if img0.size != (aw, ah):
            img0 = img0.resize((aw, ah), Image.LANCZOS)

    _clean_bg_pages(d)
    packed_pages = _pack_into_pages(bg_regs, scale)

    out_lines = _format_atlas_page(page0["name"], page0["meta"], keep_regs)
    generated_files: list[str] = []

    for idx, pinfo in enumerate(packed_pages, start=1):
        pw, ph = pinfo["width"], pinfo["height"]
        batch_in = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        page_regs: list[dict] = []
        for r, sx, sy, crop_w, crop_h, _bw, _bh in pinfo["placements"]:
            x, y, w, h = r["bounds"]
            sub = img0.crop((x, y, x + crop_w, y + crop_h))
            batch_in.paste(_replicate_pad(sub, _PAD), (sx, sy))
            new_bounds = [(sx + _PAD) * scale, (sy + _PAD) * scale, w * scale, h * scale]
            new_attrs = []
            for k, v in r["attrs"]:
                if k == "bounds":
                    new_attrs.append(("bounds", ",".join(str(n) for n in new_bounds)))
                elif k == "offsets":
                    offs = [int(n) * scale for n in v.split(",")]
                    new_attrs.append(("offsets", ",".join(str(n) for n in offs)))
                else:
                    new_attrs.append((k, v))
            page_regs.append({**r, "attrs": new_attrs})

        up_img = _upscale_packed_page(batch_in, scale, model_name, exe, models_dir, pma, d, idx)
        fname = f"character_bg_{algorithm}_{scale}x_{idx}.png"
        up_img.save(d / fname, "PNG")
        generated_files.append(fname)

        bg_metas = [
            ("size", f"{up_img.width},{up_img.height}") if k == "size" else (k, v)
            for k, v in page0["meta"]
        ]
        out_lines.append("")
        out_lines.extend(_format_atlas_page(fname, bg_metas, page_regs))

    atlas_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    info = {
        "algorithm": algorithm,
        "model": model_name,
        "scale": scale,
        "bg_regions": len(bg_regs),
        "pages": generated_files,
    }
    (d / "bg_upscale.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"ok": True, **info}

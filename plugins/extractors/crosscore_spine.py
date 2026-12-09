"""Spine 动态立绘提取：prefabs_spine_* → character.json/atlas/png。

游戏使用 Spine 4.2（Unity spine-unity SkeletonGraphic）。资源包里同时带
角色骨架与特效骨架，取体积最大的 skeleton JSON 作为角色本体。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from PIL import Image, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = True

from core.registry import ExtractorPlugin
from core.unityfs import largest_texture, load_bundle, texture_to_png


def _asset_path(bundle_dir: Path) -> Path:
    for name in ("asset.bin", "bundle.bin"):
        path = bundle_dir / name
        if path.is_file():
            return path
    for path in sorted(bundle_dir.iterdir()):
        if path.is_file() and path.stat().st_size > 1024:
            return path
    raise FileNotFoundError(f"目录中没有资源包: {bundle_dir}")


def _text_of(text_asset) -> str:
    text = text_asset.m_Script
    return text.decode("utf-8", "replace") if isinstance(text, bytes) else text


def _save_image_file_as_png(src: Path, dest: Path) -> tuple[int, int]:
    """把普通图片文件（PNG/WebP/JPG 等）转存为 RGBA PNG。"""
    with Image.open(src) as img:
        if img.mode != "RGBA":
            img = img.convert("RGBA")
        dest.parent.mkdir(parents=True, exist_ok=True)
        img.save(dest)
        return img.size


_PAGE_META_KEYS = {"size", "format", "filter", "repeat", "pma", "scale"}


def _atlas_page_indices(lines: list[str]) -> list[int]:
    """返回 .atlas 中每一页贴图文件名所在的行号。"""
    indices: list[int] = []
    for idx, raw in enumerate(lines):
        s = raw.strip()
        if not s or ":" in raw or raw.startswith((" ", "\t")):
            continue
        if idx + 1 < len(lines) and ":" in lines[idx + 1]:
            key = lines[idx + 1].split(":", 1)[0].strip()
            if key in _PAGE_META_KEYS:
                indices.append(idx)
    if not indices:
        for idx, raw in enumerate(lines):
            if raw.strip():
                indices.append(idx)
                break
    return indices


def _rewrite_atlas_pages(atlas_text: str) -> tuple[str, list[str]]:
    """把第 1 页贴图名统一改为 character.png，其余页保留原文件名并返回原始页列表。"""
    lines = atlas_text.splitlines()
    page_indices = _atlas_page_indices(lines)
    orig_pages = [lines[i].strip() for i in page_indices]
    if page_indices:
        lines[page_indices[0]] = "character.png"
    rebuilt = "\n".join(lines) + ("\n" if atlas_text.endswith("\n") else "")
    return rebuilt, orig_pages


def _write_spine_outputs(
    out: Path,
    skeleton: dict,
    atlas_text: str,
    width: int,
    height: int,
    source_key: str,
    ui_transform: dict | None,
) -> tuple[dict, list[str]]:
    out.mkdir(parents=True, exist_ok=True)
    atlas_text, pages = _rewrite_atlas_pages(atlas_text)
    (out / "character.json").write_text(
        json.dumps(skeleton, ensure_ascii=False), encoding="utf-8"
    )
    (out / "character.atlas").write_text(atlas_text, encoding="utf-8")

    animations = skeleton.get("animations") or {}
    skins = skeleton.get("skins") or {}
    meta = {
        "version": str((skeleton.get("skeleton") or {}).get("spine") or ""),
        "size": [
            (skeleton.get("skeleton") or {}).get("width"),
            (skeleton.get("skeleton") or {}).get("height"),
        ],
        "animations": list(animations.keys()) if isinstance(animations, dict)
        else [item.get("name") for item in animations],
        "skins": list(skins.keys()) if isinstance(skins, dict)
        else [item.get("name") for item in skins],
        "atlas_page": pages[0] if pages else "",
        "atlas_pages": pages,
        "texture": {"width": width, "height": height},
        "source_key": source_key,
        "ui": ui_transform,
    }
    (out / "spine.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return meta, pages


def _extract_cover(bundle_dir: Path, out: Path) -> None:
    """提取附带的静态封面立绘 → cover.png（支持官方 draw.bin 与直链 cover.bin）。"""
    draw = bundle_dir / "draw.bin"
    if draw.is_file():
        try:
            cover_env = load_bundle(draw)
            cover_tex = largest_texture(cover_env)
            if cover_tex is not None:
                texture_to_png(cover_tex, out / "cover.png")
                return
        except Exception as ex:  # noqa: BLE001
            print(f"[spine] 封面立绘提取失败（忽略）: {ex}", flush=True)

    cover = bundle_dir / "cover.bin"
    if cover.is_file():
        try:
            _save_image_file_as_png(cover, out / "cover.png")
        except Exception as ex:  # noqa: BLE001
            print(f"[spine] 封面图片转换失败（忽略）: {ex}", flush=True)


class CrossCoreSpineExtractor(ExtractorPlugin):
    id = "spine"
    name = "交错战线 Spine 提取"

    def extract(self, bundle_path: str, out_dir: str) -> dict:
        bundle_dir = Path(bundle_path)
        out = Path(out_dir)

        direct_json = bundle_dir / "character.json"
        direct_atlas = bundle_dir / "character.atlas"
        direct_png = bundle_dir / "character.png"
        if direct_json.is_file() and direct_atlas.is_file() and direct_png.is_file():
            atlas_text = direct_atlas.read_text(encoding="utf-8", errors="replace")
            pages = _atlas_page_indices(atlas_text.splitlines())
            # 若 direct_atlas 声明了多页但 bundle_dir 缺页且存在 asset.bin，走 asset.bin 全量解包分支
            all_pages_present = len(pages) <= 1 or all(
                (bundle_dir / Path(atlas_text.splitlines()[idx].strip()).name).is_file()
                for idx in pages[1:]
            )
            if all_pages_present:
                skeleton = json.loads(direct_json.read_text(encoding="utf-8"))
                width, height = _save_image_file_as_png(direct_png, out / "character.png")
                meta, orig_pages = _write_spine_outputs(
                    out, skeleton, atlas_text, width, height, direct_json.name, None
                )
                for extra_page in orig_pages[1:]:
                    src_extra = bundle_dir / Path(extra_page).name
                    dst_extra = out / Path(extra_page).name
                    if src_extra.is_file() and src_extra.resolve() != dst_extra.resolve():
                        shutil.copy2(src_extra, dst_extra)
                _extract_cover(bundle_dir, out)
                return {"type": "spine", **meta}

        source = _asset_path(bundle_dir)
        env = load_bundle(source)
        ui_transform = None
        texts: dict[str, str] = {}
        for obj in env.objects:
            if obj.type.name == "RectTransform" and ui_transform is None:
                rect = obj.read()
                try:
                    go = rect.m_GameObject.read()
                except Exception:  # noqa: BLE001
                    go = None
                if go is not None and go.m_Name == "pos":
                    anchored = rect.m_AnchoredPosition
                    scale = rect.m_LocalScale
                    ui_transform = {
                        "pos": [float(anchored.x), float(anchored.y)],
                        "scale": float(scale.x) or 1.0,
                    }
            if obj.type.name == "TextAsset":
                data = obj.read()
                texts[data.m_Name] = _text_of(data)

        atlas_name = next((name for name in texts if name.lower().endswith(".atlas")), None)
        json_names = [
            name for name, text in texts.items()
            if text.lstrip().startswith("{") and '"skeleton"' in text[:400]
        ]
        if not atlas_name or not json_names:
            raise ValueError(f"资源包内没有 Spine 资源: {source}（texts={list(texts)[:5]}）")
        skeleton_name = max(json_names, key=lambda name: len(texts[name]))
        skeleton = json.loads(texts[skeleton_name])
        atlas_text = texts[atlas_name]

        textures: dict[str, object] = {}
        for obj in env.objects:
            if obj.type.name == "Texture2D":
                tex = obj.read()
                tname = str(getattr(tex, "m_Name", "") or "").lower()
                if tname:
                    textures[tname] = tex
        texture = largest_texture(env)
        if texture is None:
            raise ValueError(f"资源包内没有 Spine 贴图: {source}")

        out.mkdir(parents=True, exist_ok=True)
        meta, orig_pages = _write_spine_outputs(
            out, skeleton, atlas_text, int(texture.m_Width), int(texture.m_Height),
            source.name, ui_transform,
        )
        # 导出 .atlas 引用的所有贴图分页（第 1 页写入 character.png，其余分页按原名写出）
        first_stem = Path(orig_pages[0]).stem.lower() if orig_pages else ""
        first_tex = textures.get(first_stem) or texture
        width, height = texture_to_png(first_tex, out / "character.png")
        if (width, height) != (meta["texture"]["width"], meta["texture"]["height"]):
            meta["texture"] = {"width": width, "height": height}
            (out / "spine.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        for extra_page in orig_pages[1:]:
            extra_tex = textures.get(Path(extra_page).stem.lower())
            if extra_tex is not None:
                texture_to_png(extra_tex, out / Path(extra_page).name)
        asset_dest = out / "asset.bin"
        if source.resolve() != asset_dest.resolve():
            shutil.copy2(source, asset_dest)
        _extract_cover(bundle_dir, out)
        return {"type": "spine", **meta}

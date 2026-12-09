# -*- coding: utf-8 -*-
"""AI 超分模块（支持 Waifu2x / Real-CUGAN / Real-ESRGAN NCNN Vulkan 引擎）。

按无期迷途超分架构复刻并适配交错战线（Spine 4.2 + 静态立绘）：
- 通过 tools/<engine>-ncnn-vulkan/<version>/<engine>.exe 调用 GPU Vulkan 引擎
- Windows 下以 CREATE_NO_WINDOW 启动子进程（无命令行黑弹窗）
- Alpha-Guard 通道保护：拆分 RGB 与 Alpha 分开处理（RGB 深度学习超分，
  Alpha 通道由 PIL Lanczos 放大后重组，彻底杜绝黑边与边缘杂色）
- Spine PMA 支持：若 .atlas 页声明 `pma:true`，先解预乘再超分、输出后再重预乘
- 支持 4x->2x 超采样方案（先 4x 引擎超分再 Lanczos 缩小至 2x）
- 非破坏性多版本管理：原始贴图/atlas 永不覆盖，生成独立命名的
  character_<tag>.atlas / character_<tag>.png 或 painting_<tag>.png
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from PIL import Image

from core.bg_upscaler import (
    _format_atlas_page,
    _premultiply,
    _unpremultiply,
    parse_atlas,
)

Image.MAX_IMAGE_PIXELS = None

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

if getattr(sys, "frozen", False):
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent

ALGORITHMS: dict[str, str] = {
    "waifu2x": "Waifu2x (极佳兼容，线条锐利)",
    "realcugan": "Real-CUGAN (二次元专属柔和)",
    "realesr": "Real-ESRGAN (精细动漫渲染)",
    "ultrasharp": "4x-UltraSharp (写实/厚涂纹理)",
}

UPSCALE_TAG_RE = re.compile(
    r"(waifu2x|realcugan|realesr|ultrasharp)_(\d+x)(?:_n(\d+))?(?:_(tta))?(?:_(ds))?",
    re.IGNORECASE,
)


def _has_alpha(path: Path | str) -> bool:
    """源图是否带 Alpha 通道（决定超分产物是否必须带 Alpha）。"""
    try:
        with Image.open(path) as im:
            return "A" in im.getbands() or im.mode in ("LA", "PA")
    except Exception:  # noqa: BLE001
        return False


def output_is_valid(path: Path | str, require_alpha: bool = False) -> bool:
    """校验产物图片是否可用：存在、非空、带必须的 Alpha 通道且能被 PIL 解码。"""
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size == 0:
            return False
        with Image.open(p) as im:
            bands = im.getbands()
            mode = im.mode
            im.verify()
        if require_alpha and "A" not in bands and mode not in ("LA", "PA"):
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


def find_engine_exe(engine_name: str) -> str:
    """定位指定引擎的 exe 可执行文件路径。"""
    base = BASE_DIR / "tools" / f"{engine_name}-ncnn-vulkan"
    if not base.is_dir():
        return ""
    for child in sorted(base.iterdir()):
        if child.is_dir():
            exe = child / f"{engine_name}-ncnn-vulkan.exe"
            if exe.is_file():
                return str(exe)
    return ""


def _process_with_alpha_guard(
    src_png: str,
    out_png: str,
    engine_runner,
    scale: int,
) -> str:
    """若图片带 Alpha 通道，拆分 RGB 与 Alpha 分别处理后重组。"""
    with Image.open(src_png) as im:
        has_alpha = ("A" in im.getbands()) or (im.mode in ("RGBA", "LA", "PA"))
        if not has_alpha:
            return engine_runner(src_png, out_png)

        orig_rgba = im.convert("RGBA")
        r, g, b, a = orig_rgba.split()
        rgb_im = Image.merge("RGB", (r, g, b))

    out_p = Path(out_png)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_rgb = out_p.parent / f"_tmp_rgb_{out_p.name}"
    tmp_up = out_p.parent / f"_tmp_up_{out_p.name}"
    try:
        rgb_im.save(tmp_rgb, "PNG")
        upscaled_rgb_path = engine_runner(str(tmp_rgb), str(tmp_up))

        with Image.open(upscaled_rgb_path) as up_rgb:
            up_w, up_h = up_rgb.size
            a_resized = a.resize((up_w, up_h), Image.LANCZOS)
            up_rgb_conv = up_rgb.convert("RGBA")
            up_rgb_conv.putalpha(a_resized)
            up_rgb_conv.save(out_p, "PNG")

        return str(out_p)
    finally:
        for tmp in (tmp_rgb, tmp_up):
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:  # noqa: BLE001
                    pass


def upscale_waifu2x(
    png_path: str,
    out_path: str,
    scale: int = 2,
    denoise: int = 0,
    timeout: int = 600,
    tta: bool = False,
) -> str:
    """调用 waifu2x-ncnn-vulkan 执行超分。"""
    exe = find_engine_exe("waifu2x")
    if not exe:
        raise FileNotFoundError("未找到 waifu2x-ncnn-vulkan 引擎，请检查 tools 目录")

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    def _run(src: str, dst: str) -> str:
        d = max(0, min(3, int(denoise)))
        cmd = [exe, "-i", str(src), "-o", str(dst), "-s", str(scale), "-n", str(d), "-g", "0"]
        if tta:
            cmd.append("-x")
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW
        )
        if result.returncode != 0 or not output_is_valid(Path(dst)):
            err = result.stderr.decode("utf-8", errors="replace")[-600:] if result.stderr else ""
            raise RuntimeError(f"waifu2x 放大失败 (exit={result.returncode}): {err}")
        return str(dst)

    return _process_with_alpha_guard(png_path, out_path, _run, scale)


def upscale_realcugan(
    png_path: str,
    out_path: str,
    scale: int = 2,
    noise: int = -1,
    timeout: int = 600,
    tta: bool = False,
) -> str:
    """调用 realcugan-ncnn-vulkan 执行超分。"""
    exe = find_engine_exe("realcugan")
    if not exe:
        raise FileNotFoundError("未找到 realcugan-ncnn-vulkan 引擎，请检查 tools 目录")

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    def _run(src: str, dst: str) -> str:
        n = max(-1, min(3, int(noise)))
        cmd = [exe, "-i", str(src), "-o", str(dst), "-m", "models-se", "-n", str(n), "-s", str(scale), "-g", "0"]
        if tta:
            cmd.append("-x")
        res = subprocess.run(
            cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW
        )
        if res.returncode != 0 or not output_is_valid(Path(dst)):
            err = res.stderr.decode("utf-8", errors="replace")[-600:] if res.stderr else ""
            raise RuntimeError(f"realcugan 放大失败 (exit={res.returncode}): {err}")
        return str(dst)

    return _process_with_alpha_guard(png_path, out_path, _run, scale)


def upscale_realesr(
    png_path: str,
    out_path: str,
    scale: int = 2,
    timeout: int = 600,
    tta: bool = False,
) -> str:
    """调用 realesrgan-ncnn-vulkan 执行超分（遇驱动错误自动回退到 waifu2x）。"""
    exe = find_engine_exe("realesrgan")
    if not exe:
        raise FileNotFoundError("未找到 realesrgan-ncnn-vulkan 引擎，请检查 tools 目录")

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    def _run(src: str, dst: str) -> str:
        model_name = "realesrgan-x4plus-anime" if scale == 4 else "realesr-animevideov3-x2"
        cmd = [exe, "-i", str(src), "-o", str(dst), "-n", model_name, "-s", str(scale), "-g", "0", "-j", "1:1:1"]
        if tta:
            cmd.append("-x")
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW
        )
        has_vk_error = result.stderr and b"vkQueueSubmit failed" in result.stderr
        if result.returncode != 0 or not output_is_valid(Path(dst)) or has_vk_error:
            if Path(dst).is_file():
                try:
                    Path(dst).unlink()
                except Exception:  # noqa: BLE001
                    pass
            return upscale_waifu2x(src, dst, scale=scale, denoise=0, timeout=timeout, tta=tta)
        return str(dst)

    return _process_with_alpha_guard(png_path, out_path, _run, scale)


def upscale_ultrasharp(
    png_path: str,
    out_path: str,
    timeout: int = 600,
    tta: bool = False,
) -> str:
    """调用 realesrgan-ncnn-vulkan 的 4x-UltraSharp-fp16 模型执行写实/厚涂超分（固定 4x 输出）。"""
    exe = find_engine_exe("realesrgan")
    if not exe:
        raise FileNotFoundError("未找到 realesrgan-ncnn-vulkan 引擎，请检查 tools 目录")
    models_dir = Path(exe).parent / "models"
    if not (models_dir / "4x-UltraSharp-fp16.param").is_file():
        raise FileNotFoundError("未找到 4x-UltraSharp-fp16 模型文件")

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    def _run(src: str, dst: str) -> str:
        cmd = [
            exe, "-i", str(src), "-o", str(dst),
            "-m", str(models_dir), "-n", "4x-UltraSharp-fp16", "-s", "4", "-g", "0", "-j", "1:1:1",
        ]
        if tta:
            cmd.append("-x")
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW
        )
        has_vk_error = result.stderr and b"vkQueueSubmit failed" in result.stderr
        if result.returncode != 0 or not output_is_valid(Path(dst)) or has_vk_error:
            if Path(dst).is_file():
                try:
                    Path(dst).unlink()
                except Exception:  # noqa: BLE001
                    pass
            err = result.stderr.decode("utf-8", errors="replace")[-600:] if result.stderr else ""
            raise RuntimeError(f"4x-UltraSharp 放大失败 (exit={result.returncode}): {err}")
        return str(dst)

    return _process_with_alpha_guard(png_path, out_path, _run, 4)


def upscale_image(
    src_path: str | Path,
    out_path: str | Path,
    scale: int = 2,
    algorithm: str = "waifu2x",
    denoise: int = 0,
    tta: bool = False,
    downsample: bool = False,
    timeout: int = 600,
) -> str:
    """统一单张图片超分入口，支持 4x->2x 超采样。"""
    src_p = Path(src_path)
    out_p = Path(out_path)
    if not src_p.is_file():
        raise FileNotFoundError(f"源图片不存在: {src_p}")

    if scale not in (2, 4):
        scale = 2
    if algorithm not in ALGORITHMS:
        algorithm = "waifu2x"

    # 4x-UltraSharp 模型原生倍率为 4x；目标 2x 时固定走 4x->2x Lanczos 下采样
    need_downsample = (scale == 2) and (downsample or algorithm == "ultrasharp")
    run_scale = 4 if need_downsample else scale
    intermediate_file = str(out_p) if run_scale == scale else str(out_p.parent / f"_tmp_{out_p.name}")

    try:
        if algorithm == "realcugan":
            cugan_noise = -1 if denoise <= 0 else (denoise - 1)
            out = upscale_realcugan(str(src_p), intermediate_file, scale=run_scale, noise=cugan_noise, tta=tta, timeout=timeout)
        elif algorithm == "realesr":
            out = upscale_realesr(str(src_p), intermediate_file, scale=run_scale, tta=tta, timeout=timeout)
        elif algorithm == "ultrasharp":
            out = upscale_ultrasharp(str(src_p), intermediate_file, tta=tta, timeout=timeout)
        else:
            out = upscale_waifu2x(str(src_p), intermediate_file, scale=run_scale, denoise=denoise, tta=tta, timeout=timeout)

        if run_scale == 4 and scale == 2 and need_downsample:
            with Image.open(out) as im:
                ds_im = im.resize((im.width // 2, im.height // 2), Image.LANCZOS)
                ds_im.save(out_p, "PNG")
            if Path(out).exists() and Path(out).resolve() != out_p.resolve():
                try:
                    Path(out).unlink()
                except Exception:  # noqa: BLE001
                    pass
            out = str(out_p)

        final_p = Path(out)
        if not output_is_valid(final_p, require_alpha=_has_alpha(src_p)):
            if final_p.is_file():
                try:
                    final_p.unlink()
                except Exception:  # noqa: BLE001
                    pass
            raise RuntimeError("超分输出图片异常（文件缺失或损坏）")
        return str(final_p)
    finally:
        tmp_inter = out_p.parent / f"_tmp_{out_p.name}"
        if tmp_inter.exists():
            try:
                tmp_inter.unlink()
            except Exception:  # noqa: BLE001
                pass


def make_upscale_tag(
    algorithm: str, scale: int, denoise: int = 0, tta: bool = False, downsample: bool = False
) -> str:
    """生成唯一的超分版本标识串，例如 waifu2x_2x, realcugan_4x_n1_tta。"""
    parts = [algorithm, f"{scale}x"]
    if denoise != 0:
        parts.append(f"n{denoise}")
    if tta:
        parts.append("tta")
    if downsample and scale == 2:
        parts.append("ds")
    return "_".join(parts)


def format_upscale_label(tag: str) -> str:
    """把超分标记格式化为人类可读的选项名称。"""
    m = UPSCALE_TAG_RE.search(tag)
    if not m:
        return tag
    algo, scale_str, denoise, tta, ds = m.groups()
    algo_name = algo.capitalize()
    if algo == "waifu2x":
        algo_name = "Waifu2x"
    elif algo == "realcugan":
        algo_name = "Real-CUGAN"
    elif algo == "realesr":
        algo_name = "Real-ESRGAN"
    elif algo == "ultrasharp":
        algo_name = "4x-UltraSharp"

    parts = [f"{algo_name} {scale_str}"]
    extras = []
    if denoise:
        extras.append(f"降噪{denoise}")
    if tta:
        extras.append("TTA")
    if ds:
        extras.append("4x超采样")
    if extras:
        parts.append(f"({', '.join(extras)})")
    return " ".join(parts)


def _scale_csv(val: str, scale: int) -> str:
    return ",".join(str(int(n.strip()) * scale) for n in val.split(","))


def _scale_atlas_pages(pages: list[dict], page_tex_names: dict[int, tuple[str, int, int]], scale: int) -> str:
    """按倍率重写 Spine .atlas 中的页文件名、size 及 region 坐标（bounds/offsets/xy/orig）。"""
    out_lines: list[str] = []
    for idx, page in enumerate(pages):
        if idx > 0:
            out_lines.append("")
        new_name, new_w, new_h = page_tex_names[idx]
        new_metas: list[tuple[str, str]] = []
        for k, v in page["meta"]:
            if k == "size":
                new_metas.append(("size", f"{new_w},{new_h}"))
            else:
                new_metas.append((k, v))

        scaled_regs: list[dict] = []
        for reg in page["regions"]:
            new_attrs: list[tuple[str, str]] = []
            for k, v in reg["attrs"]:
                if k in ("bounds", "offsets", "xy", "size", "orig", "offset"):
                    new_attrs.append((k, _scale_csv(v, scale)))
                else:
                    new_attrs.append((k, v))
            scaled_regs.append({**reg, "attrs": new_attrs})
        out_lines.extend(_format_atlas_page(new_name, new_metas, scaled_regs))
    return "\n".join(out_lines) + "\n"


def _find_base_spine_atlas(root_dir: Path) -> Path | None:
    orig = root_dir / "character.orig.atlas"
    if orig.is_file():
        return orig
    main = root_dir / "character.atlas"
    return main if main.is_file() else None


def _upscale_spine_page_png(
    src_tex_path: Path,
    dest_tex_path: Path,
    pma: bool,
    scale: int,
    algorithm: str,
    denoise: int,
    tta: bool,
    downsample: bool,
) -> tuple[int, int]:
    """超分单页 Spine 贴图：直接在原生贴图像素上超分（不预拉大压缩图集），解预乘→超分→重预乘。"""
    prep_path = src_tex_path
    tmp_prep = dest_tex_path.parent / f"_tmp_prep_{dest_tex_path.name}"
    tmp_up = dest_tex_path.parent / f"_tmp_pma_{dest_tex_path.name}"
    try:
        if pma:
            with Image.open(src_tex_path) as im:
                _unpremultiply(im.convert("RGBA")).save(tmp_prep, "PNG")
            prep_path = tmp_prep

        upscale_image(
            prep_path,
            tmp_up if pma else dest_tex_path,
            scale=scale,
            algorithm=algorithm,
            denoise=denoise,
            tta=tta,
            downsample=downsample,
        )
        if pma:
            with Image.open(tmp_up) as up_im:
                _premultiply(up_im).save(dest_tex_path, "PNG")

        with Image.open(dest_tex_path) as out_im:
            return out_im.size
    finally:
        tmp_prep.unlink(missing_ok=True)
        tmp_up.unlink(missing_ok=True)


def _resolve_asset_dir(asset_dir: str | Path, resource_root: str | Path | None = None) -> Path:
    p = Path(asset_dir)
    if p.is_absolute():
        return p
    base = Path(resource_root) if resource_root else (BASE_DIR / "resources")
    return base / p


def upscale_skin_asset(
    skin_type: str,
    asset_dir: str | Path,
    scale: int = 2,
    algorithm: str = "waifu2x",
    denoise: int = 0,
    tta: bool = False,
    downsample: bool = False,
    resource_root: str | Path | None = None,
) -> dict:
    """对已提取的装束资源（Spine 图集或静态立绘）执行超分，生成非覆盖式版本。"""
    root_dir = _resolve_asset_dir(asset_dir, resource_root)
    if not root_dir.is_dir():
        return {"ok": False, "error": f"资源目录不存在: {asset_dir}"}

    if scale not in (2, 4):
        scale = 2
    if algorithm not in ALGORITHMS:
        algorithm = "waifu2x"
    tag = make_upscale_tag(algorithm, scale, denoise=denoise, tta=tta, downsample=downsample)
    label = format_upscale_label(tag)

    if skin_type == "spine":
        base_atlas = _find_base_spine_atlas(root_dir)
        if base_atlas is None:
            return {"ok": False, "error": "未找到原始 character.atlas 文件"}
        pages = parse_atlas(base_atlas)
        if not pages:
            return {"ok": False, "error": "Atlas 文件为空"}

        page_tex_names: dict[int, tuple[str, int, int]] = {}
        texture_details: list[dict] = []
        target_res = ""

        for idx, page in enumerate(pages):
            src_name = Path(str(page.get("name") or "")).name
            src_tex_path = root_dir / src_name
            if not src_tex_path.is_file():
                return {"ok": False, "error": f"贴图文件不存在: {src_name}"}

            dest_tex_name = f"{src_tex_path.stem}_{tag}.png"
            dest_tex_path = root_dir / dest_tex_name
            pma = any(k == "pma" and v == "true" for k, v in page["meta"])
            atlas_size = next((v for k, v in page["meta"] if k == "size"), "")

            if not output_is_valid(dest_tex_path, require_alpha=_has_alpha(src_tex_path)):
                up_w, up_h = _upscale_spine_page_png(
                    src_tex_path, dest_tex_path, pma,
                    scale=scale, algorithm=algorithm, denoise=denoise, tta=tta, downsample=downsample,
                )
            else:
                with Image.open(dest_tex_path) as up_im:
                    up_w, up_h = up_im.size

            # .atlas size 字段须按原标称尺寸同比例缩放（兼容 Unity MaxSize 降采样贴图与 UV 映射）
            if "," in atlas_size:
                aw, ah = (int(x.strip()) for x in atlas_size.split(","))
                meta_w, meta_h = aw * scale, ah * scale
            else:
                meta_w, meta_h = up_w, up_h
            page_tex_names[idx] = (dest_tex_name, meta_w, meta_h)
            res_str = f"{up_w}×{up_h}"
            if not target_res:
                target_res = res_str
            texture_details.append({"name": dest_tex_name, "resolution": res_str})

        variant_atlas_name = f"character_{tag}.atlas"
        variant_atlas_path = root_dir / variant_atlas_name
        variant_atlas_path.write_text(
            _scale_atlas_pages(pages, page_tex_names, scale), encoding="utf-8"
        )

        return {
            "ok": True,
            "version": tag,
            "label": label,
            "atlas": variant_atlas_name,
            "textures": texture_details,
            "resolution": target_res,
            "message": f"超分完成：图集已放大至 {target_res}",
        }

    if skin_type == "static":
        base_img = root_dir / "painting.png"
        if not base_img.is_file():
            return {"ok": False, "error": f"未找到立绘原图: {base_img}"}

        dest_name = f"painting_{tag}.png"
        dest_path = root_dir / dest_name
        if not output_is_valid(dest_path, require_alpha=_has_alpha(base_img)):
            upscale_image(
                base_img,
                dest_path,
                scale=scale,
                algorithm=algorithm,
                denoise=denoise,
                tta=tta,
                downsample=downsample,
            )

        with Image.open(dest_path) as up_im:
            target_res = f"{up_im.width}×{up_im.height}"

        return {
            "ok": True,
            "version": tag,
            "label": label,
            "image": dest_name,
            "resolution": target_res,
            "message": f"超分完成：立绘已放大至 {target_res}",
        }

    return {"ok": False, "error": f"不支持的装束类型: {skin_type}"}


def get_skin_upscale_versions(
    skin_type: str, asset_dir: str | Path, resource_root: str | Path | None = None
) -> dict:
    """查询指定装束已有的超分版本列表与基础分辨率。"""
    root_dir = _resolve_asset_dir(asset_dir, resource_root)
    if not root_dir.is_dir():
        return {"ok": True, "versions": [], "base_resolution": "", "algorithms": ALGORITHMS}

    versions: list[dict] = []
    base_res = ""

    if skin_type == "spine":
        base_tex = root_dir / "character.png"
        if base_tex.is_file():
            try:
                with Image.open(base_tex) as im:
                    base_res = f"{im.width}×{im.height}"
            except Exception:  # noqa: BLE001
                pass

        for a_file in sorted(root_dir.glob("character_*.atlas")):
            match = UPSCALE_TAG_RE.search(a_file.name)
            if not match or a_file.name == "character.orig.atlas":
                continue
            tag = match.group(0)
            pages = parse_atlas(a_file)
            if not pages:
                continue
            first_tex = root_dir / Path(pages[0]["name"]).name
            if not first_tex.is_file():
                continue
            res_str = ""
            try:
                with Image.open(first_tex) as im:
                    res_str = f"{im.width}×{im.height}"
            except Exception:  # noqa: BLE001
                pass
            label = format_upscale_label(tag)
            if res_str:
                label += f" ({res_str})"
            versions.append({
                "id": tag,
                "label": label,
                "atlas": a_file.name,
                "resolution": res_str,
            })

    elif skin_type == "static":
        base_img = root_dir / "painting.png"
        if base_img.is_file():
            try:
                with Image.open(base_img) as im:
                    base_res = f"{im.width}×{im.height}"
            except Exception:  # noqa: BLE001
                pass

        for p_file in sorted(root_dir.glob("painting_*.png")):
            match = UPSCALE_TAG_RE.search(p_file.name)
            if not match:
                continue
            tag = match.group(0)
            res_str = ""
            try:
                with Image.open(p_file) as im:
                    res_str = f"{im.width}×{im.height}"
            except Exception:  # noqa: BLE001
                pass
            label = format_upscale_label(tag)
            if res_str:
                label += f" ({res_str})"
            versions.append({
                "id": tag,
                "label": label,
                "image": p_file.name,
                "resolution": res_str,
            })

    return {
        "ok": True,
        "versions": versions,
        "base_resolution": base_res,
        "algorithms": ALGORITHMS,
    }


def delete_skin_upscale_version(
    skin_type: str, asset_dir: str | Path, version: str, resource_root: str | Path | None = None
) -> dict:
    """清理指定的超分衍生版本。"""
    root_dir = _resolve_asset_dir(asset_dir, resource_root)
    if not root_dir.is_dir():
        return {"ok": False, "error": f"资源目录不存在: {asset_dir}"}
    if not UPSCALE_TAG_RE.fullmatch(str(version or "")):
        return {"ok": False, "error": f"无效的超分版本标识: {version}"}

    deleted_count = 0
    if skin_type == "spine":
        a_file = root_dir / f"character_{version}.atlas"
        if a_file.is_file():
            try:
                for page in parse_atlas(a_file):
                    tex_file = root_dir / Path(page["name"]).name
                    if tex_file.is_file() and f"_{version}" in tex_file.name:
                        tex_file.unlink()
                        deleted_count += 1
            except Exception:  # noqa: BLE001
                pass
            a_file.unlink(missing_ok=True)
            deleted_count += 1
        # 清理任何同 tag 遗留 PNG
        for tex in root_dir.glob(f"*_{version}.png"):
            tex.unlink(missing_ok=True)
            deleted_count += 1
    elif skin_type == "static":
        target = root_dir / f"painting_{version}.png"
        if target.is_file():
            target.unlink()
            deleted_count += 1

    return {"ok": True, "deleted": deleted_count}

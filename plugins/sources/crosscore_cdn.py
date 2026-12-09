"""交错战线 CDN 来源插件。

实测协议（2026-11 / 2026-12）：
    基础地址  https://cdn.megagamelog.com/cross/release/{platform}/{channel}/
    platform  android | ios（默认 android）
    channel   curr_1（海外/未和谐优先通道） | curr（国服主通道）
    Custom 资产  Custom/{key}            立绘/Spine 预制体（UnityFS，带伪文件头）
    语音资产     sounds/cv/...             CriWare ACB（见 core/voice.py，仅 curr 提供）

通道策略：
    1. Custom 资源优先尝试 `curr_1`：大量立绘与新装束在 `curr_1` 保留未和谐完整包；
       但部分老装束在 `curr_1` 只是 ~24KB 的依赖引用壳（deps: ignore_abs_*，缺少
       TextAsset / Texture2D），因此下载后必须用 `_is_complete_bundle` 验包，
       不完整或 404 时自动回退 `curr`。
    2. 官方双通道均不可用时，最后才按需回落 GameKee（带域级串行限速与 429/567 退避）。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from core.registry import SourcePlugin
from core.unityfs import load_bundle

ROOT = Path(__file__).resolve().parents[2]
METADATA = ROOT / "resources" / "metadata"

PLATFORM = os.environ.get("CROSSCORE_CDN_PLATFORM", "android")
CHANNEL = "curr"
CHANNEL_UNCENSORED = "curr_1"
CUSTOM_CHANNELS = (CHANNEL_UNCENSORED, CHANNEL)
CDN_HOST = f"https://cdn.megagamelog.com/cross/release/{PLATFORM}/"
CDN_BASE = f"{CDN_HOST}{CHANNEL}/"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) crosscore-wallpaper"
TIMEOUT = 120
RETRIES = 3

_GK_HEADERS = {"Referer": "https://www.gamekee.com/"}
_GK_MIN_INTERVAL = 0.6
_GK_LOCK = threading.Lock()
_GK_LAST_TS = 0.0


def asset_url(key: str, channel: str = CHANNEL) -> str:
    """CDN key（Custom/... 或 sounds/...）→ 完整 URL。
    官方资源名可能带空格等怪字符（如 `..._zues04 _spine`），必须 URL 编码。"""
    return f"{CDN_HOST}{channel}/{urllib.parse.quote(key.lstrip('/'))}"


def _normalize_url(url: str) -> str:
    text = str(url or "").strip()
    if text.startswith("//"):
        return "https:" + text
    return text


def _throttle_if_gamekee(url: str) -> None:
    """对 GameKee CDN 做域名级串行节流，避免批量请求触发 EdgeOne 限流或消耗过量流量。"""
    global _GK_LAST_TS
    if "gamekee.com" not in url.lower():
        return
    with _GK_LOCK:
        now = time.monotonic()
        wait = _GK_MIN_INTERVAL - (now - _GK_LAST_TS)
        if wait > 0:
            time.sleep(wait)
        _GK_LAST_TS = time.monotonic()


def _download_file(url: str, dest: Path, cancel_event=None, emit=None,
                   expected_min: int = 1024, headers: dict | None = None) -> bool:
    """带重试、限流退避与取消的原子下载；返回是否成功。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    norm_url = _normalize_url(url)
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    max_attempts = RETRIES
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        if cancel_event is not None and cancel_event.is_set():
            tmp.unlink(missing_ok=True)
            return False
        try:
            _throttle_if_gamekee(norm_url)
            req = urllib.request.Request(norm_url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                last_pct = -10
                with open(tmp, "wb") as f:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("cancelled")
                        chunk = resp.read(1 << 16)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if emit and total:
                            pct = done * 100 // total
                            if pct - last_pct >= 10:
                                last_pct = pct
                                emit(f"下载中 {pct}%")
            size = tmp.stat().st_size
            if size < expected_min:
                raise ValueError(f"下载内容过小: {size} B")
            os.replace(tmp, dest)
            return True
        except InterruptedError:
            tmp.unlink(missing_ok=True)
            return False
        except urllib.error.HTTPError as ex:
            tmp.unlink(missing_ok=True)
            if ex.code == 404:
                # CDN 偶发 404 仅快速防抖重试 1 次，避免切换通道时无谓等待
                max_attempts = min(max_attempts, 2)
                delay = 0.3
            elif ex.code in (429, 503, 567):
                delay = 2.0 * attempt
            else:
                delay = 1.5 * attempt
            if emit:
                emit(f"下载失败（{attempt}/{max_attempts}）：{ex}")
            if attempt >= max_attempts:
                return False
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as ex:
            tmp.unlink(missing_ok=True)
            if emit:
                emit(f"下载失败（{attempt}/{max_attempts}）：{ex}")
            if attempt >= max_attempts:
                return False
            time.sleep(1.5 * attempt)
    return False


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists():
        path.unlink(missing_ok=True)


def _is_complete_bundle(bundle_path: Path, kind: str) -> bool:
    """校验官方 AssetBundle 是否包含真实资源载荷，过滤 curr_1 的 ~24KB 依赖空壳。"""
    try:
        env = load_bundle(bundle_path)
    except Exception:  # noqa: BLE001
        return False

    has_tex = False
    has_atlas = False
    has_skel = False
    for obj in env.objects:
        tname = obj.type.name
        if tname == "Texture2D":
            tex = obj.read()
            if int(getattr(tex, "m_Width", 0)) > 0 and int(getattr(tex, "m_Height", 0)) > 0:
                has_tex = True
                if kind == "static":
                    return True
        elif kind == "spine" and tname == "TextAsset":
            data = obj.read()
            name = str(getattr(data, "m_Name", "") or "").lower()
            raw = getattr(data, "m_Script", b"")
            if isinstance(raw, bytes):
                raw_text = raw[:400].decode("utf-8", "replace")
            else:
                raw_text = str(raw)[:400]
            if name.endswith(".atlas"):
                has_atlas = True
            elif raw_text.lstrip().startswith("{") and '"skeleton"' in raw_text:
                has_skel = True
        if kind == "spine" and has_tex and has_atlas and has_skel:
            return True
    return False


def _download_official_bundle(
    key: str,
    dest: Path,
    kind: str,
    cancel_event=None,
    emit=None,
    expected_min: int = 1024,
) -> str | None:
    """按 curr_1 → curr 顺序下载官方 Custom 资源并校验完整性；返回命中的通道名。"""
    for ch in CUSTOM_CHANNELS:
        if cancel_event is not None and cancel_event.is_set():
            return None
        ok = _download_file(
            asset_url(key, channel=ch),
            dest,
            cancel_event=cancel_event,
            emit=emit,
            expected_min=expected_min,
        )
        if not ok:
            continue
        if _is_complete_bundle(dest, kind):
            return ch
        dest.unlink(missing_ok=True)
    return None


class CrossCoreSource(SourcePlugin):
    id = "crosscore"
    name = "交错战线官方 CDN"

    def list_bundles(self):
        path = METADATA / "skins.json"
        if not path.is_file():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("skins", []) if isinstance(data, dict) else []

    def _download_gk_spine(self, gk_spine: dict, bundle_dir: Path, painting: str,
                           cancel_event=None, emit=None) -> bool:
        json_url = gk_spine.get("json") or gk_spine.get("skel")
        atlas_url = gk_spine.get("atlas")
        image_url = gk_spine.get("image")
        if not (json_url and atlas_url and image_url):
            return False
        if emit:
            emit("下载 Spine 模型", painting)
        if not _download_file(json_url, bundle_dir / "character.json",
                              cancel_event=cancel_event, emit=emit, expected_min=64, headers=_GK_HEADERS):
            return False
        if not _download_file(atlas_url, bundle_dir / "character.atlas",
                              cancel_event=cancel_event, emit=None, expected_min=32, headers=_GK_HEADERS):
            return False
        if not _download_file(image_url, bundle_dir / "character.png",
                              cancel_event=cancel_event, emit=emit, expected_min=512, headers=_GK_HEADERS):
            return False
        cover_url = gk_spine.get("cover")
        if cover_url:
            _download_file(cover_url, bundle_dir / "cover.bin",
                           cancel_event=cancel_event, emit=None, expected_min=512, headers=_GK_HEADERS)
        (bundle_dir / "source.json").write_text(
            json.dumps({"origin": "gamekee", "type": "spine", "painting": painting}, ensure_ascii=False),
            encoding="utf-8",
        )
        return True

    def _download_gk_static(self, gk_image: str, bundle_dir: Path, painting: str,
                            cancel_event=None, emit=None) -> bool:
        if not gk_image:
            return False
        if emit:
            emit("下载静态立绘", painting)
        ok = _download_file(gk_image, bundle_dir / "image.bin",
                            cancel_event=cancel_event, emit=emit, expected_min=512, headers=_GK_HEADERS)
        if not ok:
            return False
        (bundle_dir / "source.json").write_text(
            json.dumps({"origin": "gamekee", "type": "static", "painting": painting}, ensure_ascii=False),
            encoding="utf-8",
        )
        return True

    def download(self, skin: dict, out_dir, cancel_event=None, emit=None) -> bool:
        stype = str(skin.get("type") or "")
        painting = str(skin.get("painting") or "").lower()
        if not painting:
            raise ValueError("装束缺少 painting 标识")

        bundle_dir = Path(out_dir) / stype / painting
        _remove(bundle_dir)

        key = skin.get("spine_key") if stype == "spine" else skin.get("draw_key")
        gk_spine = skin.get("gk_spine") if stype == "spine" else None
        gk_image = skin.get("gk_image") if stype == "static" else None

        if key:
            dest = bundle_dir / "asset.bin"
            if emit:
                emit(f"下载 {Path(key).name}", painting)
            channel = _download_official_bundle(key, dest, stype, cancel_event=cancel_event, emit=emit)
            if channel:
                # Spine 装束额外取一张静态立绘作封面/图鉴缩略图（存在才下载）
                if stype == "spine":
                    if skin.get("draw_key"):
                        _download_official_bundle(
                            skin["draw_key"],
                            bundle_dir / "draw.bin",
                            "static",
                            cancel_event=cancel_event,
                            emit=None,
                            expected_min=1024,
                        )
                    elif gk_spine and gk_spine.get("cover"):
                        _download_file(gk_spine["cover"], bundle_dir / "cover.bin",
                                       cancel_event=cancel_event, emit=None, expected_min=512,
                                       headers=_GK_HEADERS)

                # 立绘表情差分：与主图同目录，供静态导出的可选叠加（存在才下载）
                if stype == "static":
                    face_key = f"{key}_face"
                    if face_key in _asset_index():
                        _download_official_bundle(
                            face_key,
                            bundle_dir / "face.bin",
                            "static",
                            cancel_event=cancel_event,
                            emit=None,
                            expected_min=512,
                        )
                (bundle_dir / "source.json").write_text(
                    json.dumps(
                        {"origin": "cdn", "channel": channel, "key": key, "type": stype, "painting": painting},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                return True
            _remove(bundle_dir)

        if gk_spine:
            return self._download_gk_spine(gk_spine, bundle_dir, painting, cancel_event=cancel_event, emit=emit)
        if gk_image:
            return self._download_gk_static(gk_image, bundle_dir, painting, cancel_event=cancel_event, emit=emit)
        raise ValueError(f"该装束没有可用的 {stype} 下载来源")


_INDEX_CACHE: set[str] | None = None


def _asset_index() -> set[str]:
    """asset_list.txt 的 key 集合（懒加载，供可选资源探测）。"""
    global _INDEX_CACHE
    if _INDEX_CACHE is not None:
        return _INDEX_CACHE
    path = METADATA / "asset_list.txt"
    try:
        keys = {line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()}
    except Exception:  # noqa: BLE001
        keys = set()
    _INDEX_CACHE = keys
    return keys

"""同步《交错战线》(CrossCore) 图鉴元数据（GameKee 队员图鉴主源 + 官方资源增量兜底）。

数据来源：
  - 角色列表、中文名、属性与装束：GameKee 交错战线「队员图鉴」
    https://www.gamekee.com/jchx/second/220805
  - 官方资源定位、语音、点击热区（CfgSpineAction）：
    - 游戏 Lua 配置表（GitHub: AXiX-official/CrossCoreLuascripts，仅作资源/语音/热区映射，不再读取其角色/装束命名）
    - 官方 CDN 资源清单 ilist.txt（镜像：R2iCecho/Crosscore_Assets_curr_1）
    - 反和谐清单（AXiX-official/CrossCore-Internationalizer）

产物 resources/metadata/：
  characters.json  角色表（严格收录 GameKee 队员图鉴角色，以及未来游戏更新未进图鉴的新资源角色）
  skins.json       装束表（优先使用 GameKee 中文名；图鉴未命名/泛称/新资源直接以资源名命名）
  voices.json      语音表（voice_id → 台词行：cue/分类/文本）
  asset_list.txt   CDN 清单缓存

用法：
  python tools/sync_crosscore_metadata.py            # 缺缓存文件时才下载
  python tools/sync_crosscore_metadata.py --refresh  # 强制重新拉取 GameKee、配置、清单并探测 CDN
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lua_parse import load as load_lua  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MD = ROOT / "resources" / "metadata"
CFG_DIR = MD / "cfg"
GK_DIR = MD / "gamekee"

# GameKee 队员图鉴 API（jchx/second/220805）
GAMEKEE_ENTRY_ID = 220805
GAMEKEE_ROSTER_PID = 220761
GAMEKEE_GALLERY_CONTENT_ID = 94678
GAMEKEE_TREES_URL = f"https://www.gamekee.com/v1/entry/treesByPidV1?pid={GAMEKEE_ENTRY_ID}"
GAMEKEE_FILTER_URL = f"https://www.gamekee.com/v1/entryFilter/getEntryFilter?entry_id={GAMEKEE_ROSTER_PID}"
GAMEKEE_DETAIL_URL = "https://www.gamekee.com/v1/content/detail/{content_id}"
GAMEKEE_HEADERS = {"User-Agent": "Mozilla/5.0 crosscore-wallpaper", "Game-Alias": "jchx"}
ARTHUB_CATALOG_URL = "https://assets-crosscore.arthub.skin/crosscore-interaction/catalog/catalog.json"

JSDELIVR_CFG = "https://cdn.jsdelivr.net/gh/AXiX-official/CrossCoreLuascripts@main/android/cfg/{name}"
ILIST_URL = "https://cdn.jsdelivr.net/gh/R2iCecho/Crosscore_Assets_curr_1@main/lists/ilist.txt"
INTERNATION_URL = "https://cdn.jsdelivr.net/gh/AXiX-official/CrossCore-Internationalizer@main/ilist.txt"

CFG_FILES = [
    "cfgcharacter.lua",
    "cfgCfgCardRole.lua",
    "cfgSoundLanguage.lua",
    "cfgSound.lua",
    "cfgSound1.lua",
    "cfgSound2.lua",
    "cfgSound3.lua",
    "cfgCfgSpineAction.lua",
    "cfgCfgArchiveMultiPicture.lua",
    "cfgCfgArchiveMultiPicture2.lua",
    "cfgCfgSpineMultiImageAction.lua",
]

RARITY_BY_STAR = {
    "6星": (6, "SSR", "六星"),
    "5星": (5, "SR", "五星"),
    "4星": (4, "R", "四星"),
    "3星": (3, "N", "三星"),
}

# GameKee 与旧 Lua 表仅极少数字符/SP 角色 ID 存在差异，用于回溯官方资源与语音 ID
NAME_ALIAS_FOR_LOOKUP = {
    "岗底斯": "冈底斯",
}

# SP/变体角色在旧 Lua 配置中对应的基础语音 role_id（当角色自身与 CDN 无独立语音时兜底）
VOICE_ROLE_FALLBACKS = {
    78050: 70320,  # 奥西里斯 ↔ Lua 70320 (Osiris, 7032001)
    71023: 71020,  # 总队长·纯白 ↔ 总队长女性语音 (syujinko_f.acb, 710201)
    10330: 60060,  # 天丛云·山脉 ↔ 天丛云 (Kusanagi.acb, 600601)
}

# 连写英文名在 sounds/cv/*.acb 里拆词的补充映射
_COMPOUND_VOICE_STEMS = {
    "crestedplume": ("Crested_Plume", "CrestedPlume"),
}

# GameKee 未填具体名称时的占位泛称
GENERIC_SKIN_TITLES = {"", "时装", "皮肤", "立绘"}
BREAK_TITLES = {"跃变武装", "突破立绘", "跃迁2", "常服与突破", "跃变武装·女", "跃变武装·男"}

SKIN_TYPE_FALLBACK_NAMES = {
    None: "常规武装",
    1: "限定装束",
    2: "跃变武装",
    3: "同调武装",
    4: "异态形态",
}

# 壁纸互动/待机需要的语音分类（Sound.name；另有新版皮肤的 `接触8..N` 由 _is_voice_category_kept 放行）
VOICE_CATEGORIES = {
    "看板", "登录", "获得", "CrossCore", "生日祝福",
    "接触1", "接触2", "接触3", "接触4", "接触5", "接触6", "接触7",
    "友好", "喜欢", "挚爱", "心动接触", "愉悦", "不悦",
    "归来", "远征归来", "进入设施", "设施工作",
    "升级", "跃升", "最终跃升", "语气词（开心）", "语气词（讨厌）",
}


def _is_voice_category_kept(category: str) -> bool:
    """保留互动/待机语音分类（含新版皮肤扩展的 `接触8`..`接触35` 等）。"""
    return category in VOICE_CATEGORIES or bool(re.match(r"^接触\d+$", category))

PROBE_CACHE = MD / "probe_cache.json"
CDN_PROBE_BASE = "https://cdn.megagamelog.com/cross/release/android/curr/"
PROBE_WORKERS = 16
GK_WORKERS = 16


def _normalize_url(url: str) -> str:
    text = str(url or "").strip()
    if text.startswith("//"):
        return "https:" + text
    return text


def _category(text) -> str:
    """皮肤语音的分类名带装束后缀（如「接触1（夜幕幽冥）」），归一化后再做筛选。"""
    return re.sub(r"[（(][^）)]*[）)]\s*$", "", str(text or "")).strip()


def _sound_rows(data) -> list[dict]:
    """兼容两种导出格式：_G["Sound"] 键值表 与 `local conf = {names,data}` 列式表。"""
    rows: list[dict] = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        names = data.get("names") or []
        for item in data["data"]:
            if isinstance(item, dict):
                rows.append(item)
            elif isinstance(item, list) and names:
                rows.append(dict(zip(names, item)))
    elif isinstance(data, dict):
        rows = [v for v in data.values() if isinstance(v, dict)]
    return rows


def _download(url: str, dest: Path, refresh: bool = False) -> None:
    if dest.exists() and dest.stat().st_size > 0 and not refresh:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 crosscore-wallpaper"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as f:
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
    os.replace(tmp, dest)
    print(f"[sync] 下载 {dest.name} ({dest.stat().st_size} B)", flush=True)


def _fetch_json(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or GAMEKEE_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_gamekee_data(refresh: bool = False) -> tuple[list[dict], dict, list[dict]]:
    """拉取 GameKee「队员图鉴」列表、筛选属性及全部队员详情并缓存。"""
    GK_DIR.mkdir(parents=True, exist_ok=True)
    roster_path = GK_DIR / "roster.json"
    filter_path = GK_DIR / "filters.json"
    details_path = GK_DIR / "details.json"

    if not refresh and roster_path.is_file() and filter_path.is_file() and details_path.is_file():
        return (
            json.loads(roster_path.read_text(encoding="utf-8")),
            json.loads(filter_path.read_text(encoding="utf-8")),
            json.loads(details_path.read_text(encoding="utf-8")),
        )

    print("[sync] 拉取 GameKee 队员图鉴列表与属性…", flush=True)
    trees = _fetch_json(GAMEKEE_TREES_URL)["data"]
    roster_node = next(
        (c for c in (trees.get("child") or []) if int(c.get("id") or 0) == GAMEKEE_ROSTER_PID),
        None,
    )
    if not roster_node:
        raise RuntimeError(f"GameKee 未找到队员图鉴节点 {GAMEKEE_ROSTER_PID}")
    roster = roster_node.get("child") or []
    flt = _fetch_json(GAMEKEE_FILTER_URL)["data"]

    print(f"[sync] 拉取 GameKee {len(roster)} 名队员详情（并发 {GK_WORKERS}）…", flush=True)

    def _fetch_detail(item: dict) -> dict:
        cid = item["content_id"]
        for attempt in range(3):
            try:
                d = _fetch_json(GAMEKEE_DETAIL_URL.format(content_id=cid))["data"]
                return {
                    "entry_id": item["id"],
                    "content_id": cid,
                    "name": str(item.get("name") or "").strip(),
                    "icon": _normalize_url(item.get("icon") or ""),
                    "updated_at": d.get("updated_at"),
                    "content_live_2d": d.get("content_live_2d") or "",
                    "content_json": d.get("content_json") or "",
                }
            except Exception:  # noqa: BLE001
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"无法获取 GameKee 详情 {cid}")

    with ThreadPoolExecutor(max_workers=GK_WORKERS) as pool:
        details = list(pool.map(_fetch_detail, roster))

    _write_json(roster_path, roster)
    _write_json(filter_path, flt)
    _write_json(details_path, details)
    return roster, flt, details


def _parse_gamekee_gallery_cards(html: str) -> list[dict]:
    """解析 GameKee「交错画廊」页面 HTML 卡片列表。"""
    pattern = re.compile(
        r'<a\s+href="([^"]+)"[^>]*>.*?<img[^>]+src="([^"]+)"[^>]*data-real="([^"]+)"'
        r'[^>]*alt="([^"]*)"[^>]*>.*?(ILLUST\s*/\s*\d+)?</p>\s*<p[^>]*>([^<]+)</p>',
        re.S,
    )
    out: list[dict] = []
    for href, thumb, real_url, alt, num_label, title in pattern.findall(html or ""):
        clean_title = re.sub(r"\s+", " ", title).strip() or re.sub(r"\s+", " ", alt).strip()
        url = _normalize_url(real_url or href)
        if not clean_title or not url:
            continue
        out.append({
            "num": re.sub(r"\s+", "", num_label or ""),
            "title": clean_title,
            "url": url,
            "thumb": _normalize_url(thumb),
        })
    return out


def _fetch_gamekee_gallery(refresh: bool = False) -> list[dict]:
    """拉取 GameKee「交错画廊（94678）」静态原图条目并缓存。"""
    cache_path = GK_DIR / f"gallery_{GAMEKEE_GALLERY_CONTENT_ID}.json"
    if cache_path.is_file() and not refresh:
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:  # noqa: BLE001
            pass
    try:
        detail = _fetch_json(GAMEKEE_DETAIL_URL.format(content_id=GAMEKEE_GALLERY_CONTENT_ID))["data"]
        cards = _parse_gamekee_gallery_cards(detail.get("content") or "")
        _write_json(cache_path, cards)
        return cards
    except Exception as ex:  # noqa: BLE001
        print(f"[sync] GameKee 画廊拉取失败（回退缓存）: {ex}", flush=True)
        if cache_path.is_file():
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
            except Exception:  # noqa: BLE001
                pass
        return []


def _arthub_norm_key(key: str) -> str:
    bare = str(key or "").split("/")[-1].strip().lower()
    if bare.startswith("prefabs_spine_"):
        bare = bare[len("prefabs_spine_"):]
    return re.sub(r"[^a-z0-9]", "", bare)


def _lookup_arthub_title(titles: dict[str, str], *keys: str) -> str:
    for key in keys:
        norm = _arthub_norm_key(key)
        if not norm:
            continue
        variants = [norm, norm + "spine"]
        if norm.endswith("spine"):
            variants.append(norm[:-5])
        if "skinnew" in norm:
            variants.append(norm.replace("skinnew", "skin", 1))
        elif "skin" in norm:
            variants.append(norm.replace("skin", "skinnew", 1))
        for cand in variants:
            hit = titles.get(cand)
            if hit:
                return hit
    return ""


def _fetch_arthub_catalog_data(refresh: bool = False) -> tuple[list[dict], dict[str, str]]:
    """一次拉取 ArtHub 目录并缓存两份精简索引：多人场景 CG 与「角色皮肤」中文标题。"""
    cg_cache = GK_DIR / "arthub_cg_models.json"
    title_cache = GK_DIR / "arthub_skin_titles.json"
    if cg_cache.is_file() and title_cache.is_file() and not refresh:
        try:
            cgs = json.loads(cg_cache.read_text(encoding="utf-8"))
            titles = json.loads(title_cache.read_text(encoding="utf-8"))
            if isinstance(cgs, list) and isinstance(titles, dict):
                return cgs, titles
        except Exception:  # noqa: BLE001
            pass
    try:
        cat = _fetch_json(ARTHUB_CATALOG_URL, headers={"User-Agent": "Mozilla/5.0 crosscore-wallpaper"})
        compact_cgs: list[dict] = []
        skin_titles: dict[str, str] = {}
        for m in cat.get("models") or []:
            grp = m.get("group")
            if grp == "多人场景":
                compact_cgs.append({
                    "id": m.get("id"),
                    "name": str(m.get("name") or "").strip(),
                    "title": str(m.get("title") or "").strip(),
                    "prefab": str(m.get("prefab") or "").strip(),
                    "variants": list((m.get("variants") or {}).keys()) if isinstance(m.get("variants"), dict) else [],
                    "actions": m.get("actions") or [],
                })
            elif grp == "角色皮肤":
                title = str(m.get("title") or "").strip()
                if not title:
                    continue
                prefabs = [str(m.get("prefab") or "").strip()]
                if isinstance(m.get("variants"), dict):
                    prefabs.extend(str(k).strip() for k in m["variants"].keys())
                for pf in prefabs:
                    norm = _arthub_norm_key(pf)
                    if norm and norm not in skin_titles:
                        skin_titles[norm] = title
        _write_json(cg_cache, compact_cgs)
        _write_json(title_cache, skin_titles)
        return compact_cgs, skin_titles
    except Exception as ex:  # noqa: BLE001
        print(f"[sync] ArtHub 目录拉取失败（回退缓存）: {ex}", flush=True)
        cgs: list[dict] = []
        titles: dict[str, str] = {}
        if cg_cache.is_file():
            try:
                data = json.loads(cg_cache.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    cgs = data
            except Exception:  # noqa: BLE001
                pass
        if title_cache.is_file():
            try:
                data = json.loads(title_cache.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    titles = data
            except Exception:  # noqa: BLE001
                pass
        return cgs, titles


def _fetch_arthub_cg_models(refresh: bool = False) -> list[dict]:
    cgs, _ = _fetch_arthub_catalog_data(refresh=refresh)
    return cgs


def _build_spine_action_payload(raw_items: list, sound_by_id: dict[int, dict]) -> dict | None:
    items: list[dict] = []
    audio: dict[str, dict] = {}
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        item = {
            key: raw[key]
            for key in ("index", "sName", "sType", "gesture", "hideTxt", "areas", "content")
            if key in raw
        }
        ids: list[str] = []
        for aid in raw.get("audioId") or []:
            try:
                key = int(aid)
            except Exception:  # noqa: BLE001
                continue
            row = sound_by_id.get(key)
            if row and row.get("cue"):
                audio[str(key)] = row
            ids.append(str(key))
        if ids:
            item["audioId"] = ids
        items.append(item)
    return {"items": items, "audio": audio} if items else None


def _cg_spine_candidates(prefab_or_l2d: str) -> list[str]:
    text = str(prefab_or_l2d or "").strip()
    if not text:
        return []
    low = _ascii_fold(text).lower()
    if low.startswith("custom/"):
        low = low[7:]
    if not low.startswith("prefabs_spine_"):
        low = f"prefabs_spine_{low}"
    return [f"Custom/{low}"]


def _build_gallery_entries(
    gk_cards: list[dict],
    arthub_cgs: list[dict],
    multi_pic_rows: list[dict],
    multi_actions: dict,
    sound_by_id: dict[int, dict],
    custom_index: dict[str, str],
    consumed_keys: set[str] | None = None,
) -> tuple[dict, list[dict]]:
    """构建虚拟角色「交错画廊」及其全量动态/静态插画 CG 皮肤列表。"""
    GALLERY_CHAR_NAME = "交错画廊"
    GALLERY_BUNDLE = "90000"
    gallery_char = {
        "name": GALLERY_CHAR_NAME,
        "alias": "多人插画 / CG",
        "title_name": "",
        "english_name": "Art Gallery",
        "role_id": 90000,
        "number": 999,
        "faction": "画廊",
        "faction_icon": "",
        "career": "插画CG",
        "quality": 6,
        "rarity": "CG",
        "grade": "插画",
        "voice_id": None,
        "voice_sheet": "",
        "voice_actor_cn": "",
        "desc": "",
    }

    gk_by_title: dict[str, dict] = {}
    for card in gk_cards:
        t = card["title"]
        if t and not t.startswith("原有插画") and t not in gk_by_title:
            gk_by_title[t] = card

    multi_action_by_key: dict[str, dict] = {}
    action_rows = (
        multi_actions
        if isinstance(multi_actions, list)
        else (multi_actions.values() if isinstance(multi_actions, dict) else [])
    )
    for payload in action_rows:
        if isinstance(payload, dict) and payload.get("key"):
            built = _build_spine_action_payload(payload.get("item") or [], sound_by_id)
            if built:
                multi_action_by_key[str(payload["key"]).strip()] = built

    lua_by_prefab: dict[str, dict] = {}
    for rec in multi_pic_rows:
        l2d = str(rec.get("l2dName") or "").strip().lower()
        if l2d:
            lua_by_prefab[l2d] = rec

    skins: list[dict] = []
    used_paintings: set[str] = set()
    used_names: set[str] = set()
    used_cg_keys: set[str] = set() if consumed_keys is None else consumed_keys
    consumed_gk_titles: set[str] = set()

    # 1) 优先收录官方 CDN 确认存在的动态 CG（ArtHub 多人场景目录 + 2026 新 CG）
    for m in arthub_cgs:
        prefab_cands: list[str] = []
        if m.get("prefab"):
            prefab_cands.append(m["prefab"])
        else:
            variants = sorted(m.get("variants") or [])
            # 优先选 a 阶段（或字典序首阶段），避免多阶段同包只漏不收
            prefab_cands.extend(sorted(variants, key=lambda v: (0 if "a_" in v or v.endswith("a_spine") else 1, v)))

        cdn_key = ""
        chosen_prefab = ""
        for pf in prefab_cands:
            for cand in _cg_spine_candidates(pf):
                hit = _find_key(custom_index, cand)
                if hit:
                    cdn_key = hit
                    chosen_prefab = pf.lower()
                    break
            if cdn_key:
                break
        if not cdn_key:
            continue

        nk = _normalize_key(cdn_key)
        if nk in used_cg_keys:
            continue
        used_cg_keys.add(nk)

        title = str(m.get("title") or m.get("name") or "").strip()
        short_name = str(m.get("name") or "").strip()
        lua_rec = lua_by_prefab.get(chosen_prefab) or {}
        display = str(lua_rec.get("sName") or title or short_name or _resource_label(cdn_key)).strip()

        gk_hit = None
        for cand_title in (display, title, short_name):
            if cand_title and cand_title in gk_by_title:
                gk_hit = gk_by_title[cand_title]
                consumed_gk_titles.add(cand_title)
                break

        actions_payload = _build_spine_action_payload(m.get("actions") or [], sound_by_id)
        if not actions_payload:
            actions_payload = multi_action_by_key.get(short_name) or multi_action_by_key.get(display)

        series = "半身特写" if "half" in chosen_prefab else "插画CG"
        painting = _unique_painting(cdn_key.replace("Custom/", ""), used_paintings)
        skin_name = _unique_name(display, _resource_label(cdn_key), used_names)
        entry = {
            "character": GALLERY_CHAR_NAME,
            "bundle": GALLERY_BUNDLE,
            "name": skin_name,
            "painting": painting,
            "type": "spine",
            "series": series,
            "skin_type": 1,
            "skin_id": None,
            "draw_key": "",
            "spine_key": cdn_key,
            "voice_id": None,
            "voice_sheet": "",
            "image": "",
            "actions": actions_payload,
        }
        if gk_hit and gk_hit.get("url"):
            entry["gk_spine"] = {"cover": gk_hit["url"]}
        skins.append(entry)

    # 2) 补充官方 Lua CfgArchiveMultiPicture 中 CDN 可用但未出现在 ArtHub 的条目
    for rec in multi_pic_rows:
        l2d = str(rec.get("l2dName") or "").strip()
        if not l2d:
            continue
        cdn_key = ""
        for cand in _cg_spine_candidates(l2d):
            hit = _find_key(custom_index, cand)
            if hit:
                cdn_key = hit
                break
        if not cdn_key:
            continue
        nk = _normalize_key(cdn_key)
        if nk in used_cg_keys:
            continue
        used_cg_keys.add(nk)
        display = str(rec.get("sName") or _resource_label(cdn_key)).strip()
        gk_hit = gk_by_title.get(display)
        if gk_hit:
            consumed_gk_titles.add(display)
        series = "半身特写" if int(rec.get("nType") or 1) == 2 or l2d.lower().startswith("half") else "插画CG"
        entry = {
            "character": GALLERY_CHAR_NAME,
            "bundle": GALLERY_BUNDLE,
            "name": _unique_name(display, _resource_label(cdn_key), used_names),
            "painting": _unique_painting(cdn_key.replace("Custom/", ""), used_paintings),
            "type": "spine",
            "series": series,
            "skin_type": 1,
            "skin_id": None,
            "draw_key": "",
            "spine_key": cdn_key,
            "voice_id": None,
            "voice_sheet": "",
            "image": "",
            "actions": multi_action_by_key.get(display),
        }
        if gk_hit and gk_hit.get("url"):
            entry["gk_spine"] = {"cover": gk_hit["url"]}
        skins.append(entry)

    # 3) 收录 GameKee「交错画廊（94678）」中尚未覆盖的静态插画（如翠蔓之缚、欢呼跃动、原有插画等）
    for idx, card in enumerate(gk_cards, start=1):
        title = card["title"]
        if title in consumed_gk_titles:
            continue
        num_tag = re.sub(r"[^0-9]", "", card.get("num") or "") or f"{idx:03d}"
        fname = card["url"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
        painting = _unique_painting(f"gk_cg_{num_tag}_{fname}", used_paintings)
        skins.append({
            "character": GALLERY_CHAR_NAME,
            "bundle": GALLERY_BUNDLE,
            "name": _unique_name(title, f"cg_{num_tag}", used_names),
            "painting": painting,
            "type": "static",
            "series": "插画CG",
            "skin_type": None,
            "skin_id": None,
            "draw_key": "",
            "spine_key": "",
            "gk_image": card["url"],
            "voice_id": None,
            "voice_sheet": "",
            "image": "",
            "actions": None,
        })

    return gallery_char, skins


def _parse_gamekee_filters(flt: dict) -> dict[int, dict]:
    """解析 GameKee 筛选属性：{entry_id: {rarity, quality, grade, career, faction}}。"""
    option_map: dict[str, tuple[str, str]] = {}
    for group in flt.get("entry_filter") or []:
        gname = str(group.get("name") or "")
        for child in group.get("children") or []:
            option_map[str(child["id"])] = (gname, str(child.get("name") or ""))

    out: dict[int, dict] = {}
    for eid_str, pairs in (flt.get("entry_filter_attr") or {}).items():
        info = {"quality": 0, "rarity": "", "grade": "", "career": "", "faction": ""}
        for p in pairs or []:
            vals = p.get("value")
            if not isinstance(vals, list):
                continue
            for v in vals:
                gname, label = option_map.get(str(v), ("", ""))
                if gname == "稀有度" and label in RARITY_BY_STAR:
                    q, r, gr = RARITY_BY_STAR[label]
                    info["quality"], info["rarity"], info["grade"] = q, r, gr
                elif gname == "主类型" and label and label != "-":
                    info["career"] = label
                elif gname == "阵营" and label:
                    info["faction"] = label
        out[int(eid_str)] = info
    return out


def _read_ilist(refresh: bool) -> list[str]:
    path = MD / "asset_list.txt"
    _download(ILIST_URL, path, refresh)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _read_internation(refresh: bool) -> set[str]:
    path = MD / "internation_list.txt"
    _download(INTERNATION_URL, path, refresh)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    items = [x.strip() for x in re.split(r"[,\n]", text) if x.strip()]
    return {"Custom/" + x for x in items}


def _normalize_key(key: str) -> str:
    return key.strip().lower()


def _find_key(index: dict[str, str], key: str) -> str | None:
    return index.get(_normalize_key(key))


def _variant_of(key: str, role_id: int) -> tuple[str, int | None] | None:
    """解析 `prefabs_spine_{role}_{variant}_spine` 的变体类型与序号。"""
    prefix = f"Custom/prefabs_spine_{role_id}_"
    if not key.startswith(prefix):
        return None
    tail = key[len(prefix):]
    if tail.endswith("_spine"):
        tail = tail[: -len("_spine")]
    m = re.match(r"skin(\d+)_", tail)
    if m:
        return "skin", int(m.group(1))
    if tail.startswith("skin_"):
        m = re.search(r"(\d+)$", tail)
        return "skin", int(m.group(1)) if m else None
    if tail.startswith("break_"):
        return "break", None
    if tail.startswith("synchro_"):
        return "synchro", None
    return None


def _ascii_fold(text: str) -> str:
    """重音折叠：Marée Rouge → mareerouge（é 必须变成 e，而不是被删掉）。"""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _l2d_spine_key(rec: dict) -> str | None:
    """cfgcharacter.l2dName → 官方 CDN 主候选 key（兼容带空格与不带 _spine 后缀）。"""
    name = str(rec.get("l2dName") or "").strip()
    if not name:
        return None
    if name.lower().startswith("custom/"):
        name = name[7:]
    body = _ascii_fold(name).lower()
    if body.startswith("prefabs_spine_"):
        return "Custom/" + body
    return "Custom/prefabs_spine_" + body


def _is_specific_l2d_name(rec: dict) -> bool:
    """区分明确指向独立装束包的 l2dName 与老角色跃变武装复用的裸英文名（如 Alps）。"""
    name = str(rec.get("l2dName") or "").strip()
    if not name:
        return False
    return "_" in name or bool(rec.get("hadLive2D"))


def _l2d_spine_candidates(rec: dict, role_id: int) -> list[str]:
    """l2dName 衍生的候选 key：prefabs_spine_{l2dName}、换用卡片 role_id 前缀，以及字面量变体。"""
    primary = _l2d_spine_key(rec)
    if not primary:
        return []
    out = [primary]
    bare = primary[len("Custom/"):]
    body = bare[len("prefabs_spine_"):] if bare.startswith("prefabs_spine_") else bare
    if re.match(r"^\d+_", body):
        tail = re.sub(r"^\d+_", "", body)
        alt = f"Custom/prefabs_spine_{role_id}_{tail}"
        if alt not in out:
            out.append(alt)
    literal = f"Custom/{body}"
    if literal not in out:
        out.append(literal)
    return out


def _claim_l2d_candidates(
    records: list[dict],
    role_id: int,
    custom_index: dict[str, str],
    assigned: dict[int, str],
    used_bundles: set[str],
    predicate,
) -> None:
    for rec in sorted(records, key=lambda r: int(r.get("id") or 0)):
        rid = int(rec["id"])
        if rid in assigned or not predicate(rec):
            continue
        for cand in _l2d_spine_candidates(rec, role_id):
            key = _find_key(custom_index, cand)
            if key and key not in used_bundles:
                assigned[rid] = key
                used_bundles.add(key)
                break


def assign_spine_keys(records: list[dict], role_id: int, english: str,
                      custom_index: dict[str, str],
                      used_bundles: set[str] | None = None) -> dict[int, str]:
    """为角色的每个装束分配 CDN 上真实存在的 Spine 包（一个包只归一个装束）。"""
    assigned: dict[int, str] = {}
    if used_bundles is None:
        used_bundles = set()

    _claim_l2d_candidates(records, role_id, custom_index, assigned, used_bundles, _is_specific_l2d_name)

    prefix = f"Custom/prefabs_spine_{role_id}_"
    keys = [k for k in custom_index.values() if k.startswith(prefix)]
    by_ordinal = {index: rec for index, rec in enumerate(records, start=1)}

    for key in keys:
        if key in used_bundles:
            continue
        variant = _variant_of(key, role_id)
        if variant is None:
            continue
        kind, number = variant
        target = None
        if kind in ("break", "synchro"):
            want = 2 if kind == "break" else 3
            hits = [rec for rec in records if rec.get("skinType") == want]
            target = hits[0] if len(hits) == 1 else None
        elif kind == "skin":
            if number and by_ordinal.get(number, {}).get("skinType") == 1:
                target = by_ordinal[number]
            else:
                hits = [rec for rec in records if rec.get("skinType") == 1]
                if len(hits) == 1:
                    target = hits[0]
        if target is None or int(target["id"]) in assigned:
            continue
        assigned[int(target["id"])] = key
        used_bundles.add(key)

    base = next((rec for rec in records if rec.get("skinType") is None), None)
    if base is not None and int(base["id"]) not in assigned:
        sheet = str(base.get("soundLanguageName") or english or "").lower()
        key = _find_key(custom_index, f"Custom/prefabs_spine_{sheet}") if sheet else None
        if key and key not in used_bundles:
            assigned[int(base["id"])] = key
            used_bundles.add(key)

    _claim_l2d_candidates(
        records,
        role_id,
        custom_index,
        assigned,
        used_bundles,
        lambda rec: not _is_specific_l2d_name(rec),
    )
    return assigned


def _load_probe_cache() -> dict[str, bool]:
    try:
        return {str(k): bool(v) for k, v in json.loads(PROBE_CACHE.read_text(encoding="utf-8")).items()}
    except Exception:  # noqa: BLE001
        return {}


def _save_probe_cache(cache: dict[str, bool]) -> None:
    PROBE_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=0), encoding="utf-8")


def _probe_one(key: str) -> bool:
    url = CDN_PROBE_BASE + urllib.parse.quote(key)
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as ex:
            if ex.code in (403, 404):
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                return False
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    return False


def _probe_keys(keys: set[str], refresh: bool = False) -> set[str]:
    cache = _load_probe_cache()
    pending = sorted(k for k in keys if refresh or k not in cache)
    if pending:
        print(f"[sync] 探测 CDN 资源 {len(pending)} 个（并发 {PROBE_WORKERS}）…", flush=True)
        done = 0
        with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
            for key, ok in zip(pending, pool.map(_probe_one, pending)):
                cache[key] = bool(ok)
                done += 1
                if done % 500 == 0:
                    print(f"[sync]   探测 {done}/{len(pending)}", flush=True)
        _save_probe_cache(cache)
    return {k for k in keys if cache.get(k)}


def _draw_variants(key: str) -> list[str]:
    bare = key[len("Custom/"):] if key.startswith("Custom/") else key
    m = re.match(r"^(textures_bigs_character_)(.+?)(_draw)(-half)?$", bare)
    if not m:
        return [key]
    pre, stem, draw, half = m.groups()
    names = [f"Custom/{pre}{stem}{draw}{half or ''}"]
    if stem[-1:].isdigit():
        names.append(f"Custom/{pre}{stem[:-1]}{draw}{half or ''}")
    names.append(f"Custom/{pre}{stem}{draw}1{half or ''}")
    if half:
        names.append(f"Custom/{pre}{stem}{draw}")
    names += ["Custom/" + n[len("Custom/"):].lower() for n in list(names)]
    return names


def _pick_internation_draw(draw_key: str, internation: set[str]) -> str | None:
    for key in _draw_variants(draw_key):
        if key in internation:
            return key
    return None


def _name_tokens(rec: dict, english: str) -> list[str]:
    names: list[str] = []

    def add(value):
        text = re.sub(r"[^a-z0-9]", "", _ascii_fold(value).lower())
        if text and text not in names:
            names.append(text)

    add(english)
    add(rec.get("soundLanguageName"))
    img = str(rec.get("img") or "")
    if img:
        stem = re.sub(r"^[0-9]+_", "", img)
        stem = re.sub(r"_draw(-half)?$", "", stem, flags=re.I)
        add(stem)
        add(re.sub(r"\d+$", "", stem))
    return names


def draw_candidates(rec: dict) -> list[str]:
    img = str(rec.get("img") or "")
    if not img:
        return []
    return _draw_variants(f"Custom/textures_bigs_character_{img}")


def spine_candidates(role_id: int, rec: dict, ordinal: int, english: str) -> list[str]:
    names = _name_tokens(rec, english)
    if not names:
        return []
    skin_type = rec.get("skinType")
    out: list[str] = []
    if skin_type is None:
        for name in names:
            out += [f"prefabs_spine_{name}"]
        return out
    nn = f"{ordinal:02d}"
    for name in names:
        if skin_type == 1:
            out += [
                f"prefabs_spine_{role_id}_skin_{name}{nn}_spine",
                f"prefabs_spine_{role_id}_skin{nn}_{name}_spine",
                f"prefabs_spine_{role_id}_skin_{name}_spine",
            ]
        elif skin_type == 2:
            out += [
                f"prefabs_spine_{role_id}_break_{name}_spine",
                f"prefabs_spine_{role_id}_break{name}_spine",
            ]
        elif skin_type == 3:
            out += [f"prefabs_spine_{role_id}_synchro_{name}_spine"]
        elif skin_type == 4:
            out += [
                f"prefabs_spine_{role_id}_form_{name}_spine",
                f"prefabs_spine_{role_id}_change_{name}_spine",
            ]
    return out


def _resource_label(key: str) -> str:
    """从 CDN key 提取干净的资源名（不含 Custom/ 与通用前缀）。"""
    bare = key.split("/", 1)[-1]
    for prefix in ("prefabs_spine_", "textures_bigs_character_"):
        if bare.lower().startswith(prefix):
            return bare[len(prefix):]
    return bare


def _infer_gk_item_meta(item: dict) -> dict:
    """从 GameKee content_live_2d 条目中提取资源名、role_id、skin_id、官方 CDN 候选及直链信息。"""
    gk_key = str(item.get("key") or "").strip()
    title = str(item.get("title") or "").strip()
    cover = _normalize_url(item.get("cover") or item.get("lh") or "")

    json_url = atlas_url = image_url = ""
    for anim in item.get("live2d") or []:
        for z in anim.get("zindex") or []:
            json_url = _normalize_url(z.get("json") or z.get("skel") or "")
            atlas_url = _normalize_url(z.get("atlas") or "")
            imgs = z.get("image") or []
            image_url = _normalize_url(imgs[0]) if imgs else ""
            if json_url and atlas_url and image_url:
                break
        if json_url and atlas_url and image_url:
            break

    jname = json_url.rsplit("/", 1)[-1]
    jstem = jname.rsplit(".", 1)[0] if "." in jname else jname
    jstem_l = jstem.lower()
    iname = image_url.rsplit("/", 1)[-1]
    istem = iname.rsplit(".", 1)[0] if "." in iname else iname
    istem_l = re.sub(r"_\d{10,}$", "", istem.lower())
    if istem_l.startswith("prefabs_spine_"):
        istem_l = istem_l[len("prefabs_spine_"):]
    k_l = gk_key.lower()
    is_asmr = "asmr" in title.lower() or "asmr" in istem_l or "asmr" in jstem_l

    item_rids: list[str] = []
    skin_id: int | None = None
    for txt in (k_l, jstem_l, istem_l):
        for pat in (r"skin_roster_(\d{7})_", r"skin_crosscore_\d+_(\d{7})"):
            m = re.search(pat, txt)
            if m and skin_id is None:
                skin_id = int(m.group(1))
        for pat in (
            r"j(\d{4,5})s\d+",
            r"skin_roster_(\d{5})\d{2}_",
            r"skin_crosscore_(\d{5})_",
            r"merged\d+_(\d{5})_",
            r"(?:^|_)(\d{5})(?:_|$)",
        ):
            m = re.search(pat, txt)
            if m and m.group(1) not in item_rids:
                item_rids.append(m.group(1))

    if jstem_l.split("_")[0].isdigit() and len(jstem_l.split("_")[0]) >= 7 and skin_id is None:
        skin_id = int(jstem_l.split("_")[0])

    # 计算资源短名（当图鉴没有中文名或泛称重名时用作名称）
    if jstem_l and jstem_l != "scene":
        res_name = jstem
    else:
        res_name = gk_key or f"skin_{item.get('title') or 'unknown'}"

    # 为含真实命名特征的 GameKee 皮肤推导官方 CDN 候选 key（同时参考 JSON 与贴图文件名）
    cdn_cands: list[str] = []
    k_tail = re.sub(r"^skin_\d{8}_", "", k_l)
    stems = [k_tail, jstem_l, istem_l]
    for stem in stems:
        if not stem or stem.startswith(("skin_", "repair", "merged", "scene")) or re.match(r"^j\d+s\d+$", stem):
            continue
        if is_asmr and "asmr" not in stem:
            continue
        for cand in (
            f"Custom/prefabs_spine_{stem}",
            f"Custom/prefabs_spine_{stem}_spine" if not stem.endswith("_spine") else "",
            f"Custom/prefabs_spine_{item_rids[0]}_skin_{stem}_spine" if (item_rids and not stem.startswith(f"{item_rids[0]}_")) else "",
            f"Custom/prefabs_spine_{item_rids[0]}_skin_{stem}" if (item_rids and not stem.startswith(f"{item_rids[0]}_")) else "",
        ):
            if cand and cand not in cdn_cands:
                cdn_cands.append(cand)

    gk_spine = None
    if json_url and atlas_url and image_url:
        gk_spine = {
            "json": json_url,
            "atlas": atlas_url,
            "image": image_url,
            "cover": cover,
        }

    return {
        "gk_key": gk_key,
        "title": title,
        "res_name": res_name,
        "item_rids": item_rids,
        "skin_id": skin_id,
        "jstem": jstem_l,
        "is_asmr": is_asmr,
        "cdn_cands": cdn_cands,
        "gk_spine": gk_spine,
    }


def _collect_gamekee_art_images(details: list[dict]) -> dict[int, list[str]]:
    """提取纯静态 GameKee 角色（无 content_live_2d）的「美术资源」高清立绘 URL。"""
    url_freq: Counter[str] = Counter()
    raw_by_entry: dict[int, list[str]] = {}

    for d in details:
        cj = json.loads(d["content_json"]) if d["content_json"] else {}
        seen_in_doc: set[str] = set()
        candidates: list[str] = []
        for page in cj.get("pages") or []:
            if page.get("title") != "美术资源":
                continue

            def _walk(node):
                if isinstance(node, dict):
                    props = node.get("props") or {}
                    src = props.get("src")
                    if isinstance(src, str) and src.strip():
                        url = _normalize_url(src)
                        w = float(node.get("width") or 0)
                        h = float(node.get("height") or 0)
                        # 只收录尺寸较大的立绘节点，过滤图标/按钮
                        if (w >= 400 or h >= 400) and url not in seen_in_doc:
                            seen_in_doc.add(url)
                            candidates.append(url)
                    for v in node.values():
                        _walk(v)
                elif isinstance(node, list):
                    for item in node:
                        _walk(item)

            _walk(page.get("data"))
        for url in candidates:
            url_freq[url] += 1
        raw_by_entry[int(d["entry_id"])] = candidates

    # 排除跨角色反复出现的全站通用模板图（如角标、分隔横幅、通用底座）
    return {
        eid: [u for u in urls if url_freq[u] <= 2]
        for eid, urls in raw_by_entry.items()
    }


def _extract_role_id_from_cdn_key(key: str) -> str | None:
    bare = key.split("/", 1)[-1].lower()
    m = re.match(r"^prefabs_spine_(\d{4,6})_", bare)
    if m:
        return m.group(1)
    m = re.match(r"^textures_bigs_character_(\d{4,6})_", bare)
    if m:
        digits = m.group(1)
        return digits + "0" if len(digits) == 4 else digits
    return None


def _unique_name(base: str, res_name: str, used_names: set[str]) -> str:
    if base not in used_names:
        used_names.add(base)
        return base
    if res_name and res_name not in used_names:
        used_names.add(res_name)
        return res_name
    idx = 2
    while f"{base}_{idx}" in used_names:
        idx += 1
    out = f"{base}_{idx}"
    used_names.add(out)
    return out


def _unique_painting(base: str, used_paintings: set[str]) -> str:
    clean = re.sub(r"[^a-z0-9_.\-]", "_", base.lower())
    if clean not in used_paintings:
        used_paintings.add(clean)
        return clean
    idx = 2
    while f"{clean}_{idx}" in used_paintings:
        idx += 1
    out = f"{clean}_{idx}"
    used_paintings.add(out)
    return out


def _infer_skin_series(title: str, skin_type: int | None) -> str:
    if skin_type == 1:
        return "商店皮肤"
    if skin_type == 2 or title in BREAK_TITLES:
        return "跃变武装"
    if skin_type == 3 or "同调" in title:
        return "同调皮肤"
    if skin_type == 4:
        return "形态切换"
    return "装束"


def _is_clean_skin_desc(text: str) -> bool:
    """判断 cfgcharacter.desc 是否为简洁可信的中文皮肤名（仅作商店皮无图鉴名时兜底）。"""
    s = str(text or "").strip()
    if not s or len(s) > 14 or not re.search(r"[\u4e00-\u9fff]", s):
        return False
    if any(ch in s for ch in ("。", "，", "！", "？", "\n")):
        return False
    return s not in GENERIC_SKIN_TITLES and "测试" not in s


def _skin_stem_variant(key: str) -> tuple[str, str, str, bool]:
    """从资源 key 提取 (英文名干, 两位皮号, 差分字母a-d, 是否ASMR)。"""
    bare = str(key or "").split("/")[-1].lower()
    is_asmr = "_asmr" in bare
    cleaned = re.sub(r"(_asmr|_spine|_draw|-half)$", "", bare)
    cleaned = re.sub(r"_asmr$", "", cleaned)
    m = re.search(r"(?:skin\d*_|break_|synchro_|character_\d+_)([a-z_]+?)(\d{2})([a-d])?$", cleaned)
    if m:
        return m.group(1).strip("_"), m.group(2), (m.group(3) or ""), is_asmr
    m2 = re.search(r"([a-z_]+?)(\d{2})([a-d])?$", cleaned)
    if m2:
        return m2.group(1).strip("_"), m2.group(2), (m2.group(3) or ""), is_asmr
    return "", "", "", is_asmr


def _voice_sheet_candidates(stems: set[str]) -> list[str]:
    """根据英文词干生成官方 CDN `sounds/cv/*.acb` 探测候选路径。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in sorted(stems):
        s = re.sub(r"[^a-zA-Z0-9_]", "", raw or "").strip("_")
        if not s or len(s) < 2:
            continue
        low = s.lower()
        variants = [s, s.capitalize(), "_".join(p.capitalize() for p in s.split("_") if p)]
        if low in _COMPOUND_VOICE_STEMS:
            variants.extend(_COMPOUND_VOICE_STEMS[low])
        if low.endswith("sp") and len(low) > 3:
            root = low[:-2]
            variants.extend([f"{root.capitalize()}_SP", f"{root.capitalize()}SP", root.capitalize()])
        for var in variants:
            cand = f"sounds/cv/{var}.acb"
            if cand not in seen:
                seen.add(cand)
                out.append(cand)
    return out


def _unique_zh_name(base: str, used_names: set[str], *, suffix: str = "",
                    is_asmr: bool = False, is_static: bool = False,
                    prefer_suffix: bool = False, res_name: str = "") -> str:
    """同角色内去重时尽量保留中文皮肤名并附加差分标识，不退回裸英文资源名。"""
    clean = str(base or "").strip()
    if not clean or not re.search(r"[\u4e00-\u9fff]", clean):
        return _unique_name(clean or res_name, res_name, used_names)

    candidates: list[str] = []
    if is_asmr and "ASMR" not in clean.upper():
        candidates.append(f"{clean}·ASMR")
    if prefer_suffix and suffix:
        candidates.append(f"{clean}（{suffix.upper()}）")
    candidates.append(clean)
    if suffix:
        candidates.append(f"{clean}（{suffix.upper()}）")
    if is_static:
        candidates.append(f"{clean}（立绘）")
        if suffix:
            candidates.append(f"{clean}（立绘·{suffix.upper()}）")

    for cand in candidates:
        if cand not in used_names:
            used_names.add(cand)
            return cand
    idx = 2
    while f"{clean}（{idx}）" in used_names:
        idx += 1
    out = f"{clean}（{idx}）"
    used_names.add(out)
    return out


def _build_voices_map(cfg: dict) -> dict[str, dict]:
    """汇总互动/待机语音表；优先按 Sound.group 索引，缺失时按 Sound.model 兜底（如 6032103）。"""
    by_group: dict[int, list[dict]] = {}
    by_model: dict[int, list[dict]] = {}
    for name in ("cfgSound.lua", "cfgSound1.lua", "cfgSound2.lua", "cfgSound3.lua"):
        for row in _sound_rows(cfg[name]):
            if not isinstance(row, dict):
                continue
            sheet = str(row.get("cue_sheet") or "")
            if not sheet.startswith("cv/"):
                continue
            cat = _category(row.get("name"))
            if not _is_voice_category_kept(cat):
                continue
            cue = str(row.get("cue_name") or row.get("key") or "").strip()
            if not cue:
                continue
            item = {
                "cue": cue,
                "category": cat,
                "type": row.get("type"),
                "text": (row.get("script1") or row.get("script2") or "").strip(),
                "face": row.get("faceIndex"),
                "sheet": sheet,
                "play_time": row.get("playTime"),
            }
            if row.get("group"):
                by_group.setdefault(int(row["group"]), []).append(item)
            if row.get("model"):
                by_model.setdefault(int(row["model"]), []).append(item)

    voices: dict[str, dict] = {}
    merged_ids = list(by_group.items()) + [
        (mid, lines) for mid, lines in by_model.items() if mid not in by_group
    ]
    for gid, lines in merged_ids:
        kept: list[dict] = []
        seen: set[str] = set()
        for line in lines:
            if line["cue"] in seen:
                continue
            seen.add(line["cue"])
            kept.append(line)
        if kept:
            voices[str(gid)] = {
                "sheet": kept[0]["sheet"],
                "lines": sorted(kept, key=lambda line: str(line["cue"])),
            }
    return voices


def build(refresh: bool = False) -> dict:
    # 1) 拉取 GameKee 队员图鉴（主数据源）、交错画廊（94678）、ArtHub 皮肤标题与多人 CG
    roster, flt, details = _fetch_gamekee_data(refresh=refresh)
    filter_by_entry = _parse_gamekee_filters(flt)
    art_by_entry = _collect_gamekee_art_images(details)
    gk_gallery_cards = _fetch_gamekee_gallery(refresh=refresh)
    arthub_cgs, arthub_skin_titles = _fetch_arthub_catalog_data(refresh=refresh)

    # 2) 拉取官方辅助资源/语音/动作配置
    for name in CFG_FILES:
        _download(JSDELIVR_CFG.format(name=name), CFG_DIR / name, refresh)
    ilist = _read_ilist(refresh)

    cfg = {name: load_lua(CFG_DIR / name) for name in CFG_FILES}
    card_roles = cfg["cfgCfgCardRole.lua"]
    characters_raw = cfg["cfgcharacter.lua"]
    multi_pic_rows: list[dict] = []
    for mname in ("cfgCfgArchiveMultiPicture.lua", "cfgCfgArchiveMultiPicture2.lua"):
        raw_mp = cfg.get(mname)
        if isinstance(raw_mp, list):
            for row in raw_mp:
                if isinstance(row, dict):
                    multi_pic_rows.append(row)
        elif isinstance(raw_mp, dict):
            if isinstance(raw_mp.get("data"), list) and isinstance(raw_mp.get("names"), list):
                cols = raw_mp["names"]
                for row in raw_mp["data"]:
                    if isinstance(row, list):
                        multi_pic_rows.append(dict(zip(cols, row)))
            else:
                for row in raw_mp.values():
                    if isinstance(row, dict):
                        multi_pic_rows.append(row)

    # 保留不在旧版 cfgCfgCardRole 中的新 role_id 记录（如 70320 奥西里斯、30450 利兹、40390 裂空）
    by_role: dict[int, list[dict]] = {}
    for rec in characters_raw.values():
        if not isinstance(rec, dict):
            continue
        role = rec.get("role_id")
        if role:
            by_role.setdefault(int(role), []).append(rec)

    voices = _build_voices_map(cfg)

    # 3) 解析 GameKee 条目资源标识并汇总所有需要探测的 CDN key
    gk_items_by_entry: dict[int, list[dict]] = {}
    gk_rids_by_entry: dict[int, list[str]] = {}
    probe_keys: set[str] = set()

    for d in details:
        eid = int(d["entry_id"])
        l2d = json.loads(d["content_live_2d"]) if d["content_live_2d"] else []
        parsed_items = [_infer_gk_item_meta(item) for item in l2d]
        gk_items_by_entry[eid] = parsed_items
        rids: list[str] = []
        for pm in parsed_items:
            for rid in pm["item_rids"]:
                if rid not in rids:
                    rids.append(rid)
            probe_keys.update(pm["cdn_cands"])
        gk_rids_by_entry[eid] = rids

    # 收集官方 cfg 与 ilist 里的所有立绘/Spine 候选 key
    for role_id, records in by_role.items():
        english = str((card_roles.get(role_id) or {}).get("eName") or "")
        for ordinal, rec in enumerate(sorted(records, key=lambda r: int(r.get("id") or 0)), start=1):
            probe_keys.update(draw_candidates(rec))
            probe_keys.update(_l2d_spine_candidates(rec, role_id))
            for key in spine_candidates(role_id, rec, ordinal, english):
                probe_keys.add(f"Custom/{key}")

    for line in ilist:
        if line.startswith(("Custom/prefabs_spine_", "Custom/textures_bigs_character_")) and not line.endswith("_face"):
            rid_from_key = _extract_role_id_from_cdn_key(line)
            # 排除机神/怪物/NPC 等非队员前缀（8xxxx/9xxxx），只探测队员或新未知角色资源
            if rid_from_key and not rid_from_key.startswith(("8", "9")):
                probe_keys.add(line)

    # 收集多人插画 / 动态 CG 候选 CDN key
    for m in arthub_cgs:
        if m.get("prefab"):
            probe_keys.update(_cg_spine_candidates(m["prefab"]))
        else:
            for pf in m.get("variants") or []:
                probe_keys.update(_cg_spine_candidates(pf))
    for rec in multi_pic_rows:
        if rec.get("l2dName"):
            probe_keys.update(_cg_spine_candidates(rec["l2dName"]))

    # 同步探测缺失 Lua 台词表的新角色官方 CDN .acb（与 Custom 资源共用 probe_cache）
    voice_stems: set[str] = set()
    for role_id, card in card_roles.items():
        if isinstance(card, dict) and card.get("eName"):
            voice_stems.add(re.sub(r"[^a-zA-Z0-9_]", "", _ascii_fold(str(card["eName"]))))
    for records in by_role.values():
        for rec in records:
            for fld in (rec.get("img"), rec.get("l2dName"), rec.get("soundLanguageName")):
                stem, _, _, _ = _skin_stem_variant(str(fld or ""))
                if stem:
                    voice_stems.add(stem)
    for items in gk_items_by_entry.values():
        for pm in items:
            for cand in pm.get("cdn_cands") or []:
                stem, _, _, _ = _skin_stem_variant(cand)
                if stem:
                    voice_stems.add(stem)
    probe_keys.update(_voice_sheet_candidates(voice_stems))

    verified_all = _probe_keys(probe_keys, refresh=refresh)
    verified_voice_sheets = {
        k[len("sounds/"):].lower(): k[len("sounds/"):]
        for k in verified_all
        if k.startswith("sounds/")
    }
    verified = {k for k in verified_all if not k.startswith("sounds/")}
    internation_list = _read_internation(refresh)
    internation = {k for k in verified if k in internation_list}
    custom_index = {_normalize_key(k): k for k in verified}
    print(f"[sync] CDN 确认资源 {len(verified)} / 语音包 {len(verified_voice_sheets)} / 候选 {len(probe_keys)}", flush=True)

    # 4) CfgSpineAction（点击热区与语音）
    sound_by_id: dict[int, dict] = {}
    for name in ("cfgSound.lua", "cfgSound1.lua", "cfgSound2.lua", "cfgSound3.lua"):
        for row in _sound_rows(cfg[name]):
            try:
                sound_by_id[int(row.get("id"))] = {
                    "cue": row.get("cue_name") or row.get("key") or "",
                    "category": _category(row.get("name")),
                    "text": (row.get("script1") or row.get("script2") or "").strip(),
                    "sheet": row.get("cue_sheet") or "",
                }
            except Exception:  # noqa: BLE001
                continue

    spine_actions: dict[int, dict] = {}
    for model_id, payload in (cfg["cfgCfgSpineAction.lua"] or {}).items():
        if not isinstance(payload, dict):
            continue
        built = _build_spine_action_payload(payload.get("item") or [], sound_by_id)
        if built:
            spine_actions[int(model_id)] = built

    # 5) 构建纯官方资源索引（按 role_id，彻底不读取 Lua 汉字命名）
    official_by_role: dict[str, list[dict]] = {}
    official_by_skin_id: dict[int, dict] = {}
    official_by_spine_key: dict[str, dict] = {}
    lua_name_to_rids: dict[str, list[int]] = {}
    for role_id, card in card_roles.items():
        for nm in (card.get("sAliasName"), card.get("sName")):
            nm_s = str(nm or "").strip()
            if nm_s:
                lua_name_to_rids.setdefault(nm_s, []).append(int(role_id))

    global_used_bundles: set[str] = set()
    for role_id in sorted(set(card_roles) | set(by_role)):
        card = card_roles.get(role_id) or {}
        records = sorted(by_role.get(role_id, []), key=lambda r: int(r.get("id") or 0))
        english = str(card.get("eName") or "").strip()
        spine_map = assign_spine_keys(records, role_id, english, custom_index, global_used_bundles)
        base_voice_id = int(records[0]["voiceID"]) if records and records[0].get("voiceID") else None
        for rec in records:
            skin_id = int(rec.get("id"))
            draw_key = _find_key(custom_index, f"Custom/textures_bigs_character_{rec.get('img', '')}")
            if not draw_key and rec.get("img"):
                draw_key = _find_key(
                    custom_index, f"Custom/textures_bigs_character_{str(rec['img']).replace('-half', '')}"
                )
            spine_key = spine_map.get(skin_id)
            if draw_key:
                uncensored = _pick_internation_draw(draw_key, internation)
                if uncensored:
                    draw_key = uncensored
            if not draw_key and not spine_key:
                continue
            painting = (draw_key or spine_key).replace("Custom/", "").lower()
            raw_desc = str(rec.get("desc") or "").strip()
            lua_desc = raw_desc if rec.get("skinType") == 1 and _is_clean_skin_desc(raw_desc) else ""
            entry = {
                "role_id": str(role_id),
                "skin_id": skin_id,
                "skin_type": rec.get("skinType"),
                "draw_key": draw_key or "",
                "spine_key": spine_key or "",
                "painting": painting,
                "voice_id": int(rec.get("voiceID") or 0) or base_voice_id,
                "actions": spine_actions.get(skin_id),
                "resource_name": _resource_label(spine_key or draw_key),
                "lua_desc": lua_desc,
            }
            official_by_role.setdefault(str(role_id), []).append(entry)
            official_by_skin_id[skin_id] = entry
            if spine_key:
                official_by_spine_key[_normalize_key(spine_key)] = entry

    # 为每个 GameKee 队员确定主 role_id 与关联 role_ids
    roster_rids_all: set[str] = set()
    entry_rids_resolved: dict[int, list[str]] = {}
    used_lua_rids: set[str] = set()

    for d in details:
        eid = int(d["entry_id"])
        rids = list(gk_rids_by_entry.get(eid) or [])
        if rids:
            entry_rids_resolved[eid] = rids
            roster_rids_all.update(rids)
            used_lua_rids.update(rids)

    for d in details:
        eid = int(d["entry_id"])
        if entry_rids_resolved.get(eid):
            continue
        gk_name = d["name"]
        lookup_name = NAME_ALIAS_FOR_LOOKUP.get(gk_name, gk_name)
        cand_rids = [str(r) for r in lua_name_to_rids.get(lookup_name, []) if str(r) not in used_lua_rids]
        # 只关联有真实官方装束记录的 role_id，避免把旧占位空卡（如旧 10070）误挂上
        valid_rids = [r for r in cand_rids if r in official_by_role]
        chosen = valid_rids or cand_rids[:1]
        if chosen:
            entry_rids_resolved[eid] = chosen
            roster_rids_all.update(chosen)
            used_lua_rids.update(chosen)
        else:
            entry_rids_resolved[eid] = [f"gk_{eid}"]

    # 已知旧版非队员（机神/异变/NPC 等）：在老配置中存在且不在 GameKee 队员图鉴内
    known_non_roster_rids = {
        str(rid) for rid in card_roles.keys() if str(rid) not in roster_rids_all
    }
    # 已知旧版非队员专属资产集合，以及所有已纳入 official_by_role 的 draw_variants（避免和谐版重复冒充新皮肤）
    known_non_roster_keys = {
        _normalize_key(k)
        for rid in known_non_roster_rids
        for entry in official_by_role.get(rid, [])
        for k in (entry.get("draw_key"), entry.get("spine_key"))
        if k
    }
    draw_alias_to_consumed: set[str] = set()
    for role_id, records in by_role.items():
        for rec in records:
            for dv in draw_candidates(rec):
                draw_alias_to_consumed.add(_normalize_key(dv))

    # 6) 生成 GameKee 主图鉴角色与装束
    characters: list[dict] = []
    skins: list[dict] = []
    consumed_paintings: set[str] = set()
    consumed_keys: set[str] = set()

    for d in details:
        eid = int(d["entry_id"])
        gk_name = d["name"]
        if not gk_name:
            continue
        rids = entry_rids_resolved[eid]
        # 主 role_id 优先选末尾为 0 且已存在于官方表的 ID（例如 10330 优于 10331）
        primary_rid = next((r for r in rids if r.endswith("0") and r in official_by_role), None) or rids[0]
        primary_rid_int = int(primary_rid) if primary_rid.isdigit() else eid

        finfo = filter_by_entry.get(eid) or {}
        card = card_roles.get(primary_rid_int) or {}

        # 基础语音组：优先官方 Lua 互动表 + SP 角色映射，缺失时挂载 CDN 确认存在的 cv/*.acb
        cand_rids_voice = list(rids)
        for rid in rids:
            if rid.isdigit() and int(rid) in VOICE_ROLE_FALLBACKS:
                cand_rids_voice.append(str(VOICE_ROLE_FALLBACKS[int(rid)]))

        base_voice_id = None
        fallback_voice_id = None
        for rid in cand_rids_voice:
            recs = by_role.get(int(rid), []) if rid.isdigit() else []
            for rec in recs:
                vid = int(rec.get("voiceID") or 0)
                if not vid:
                    continue
                if fallback_voice_id is None:
                    fallback_voice_id = vid
                if str(vid) in voices:
                    base_voice_id = vid
                    break
            if base_voice_id:
                break
        if base_voice_id is None:
            base_voice_id = fallback_voice_id

        sheet = ""
        if base_voice_id and str(base_voice_id) in voices:
            sheet = voices[str(base_voice_id)]["sheet"]
        if not sheet or str(base_voice_id or "") not in voices:
            # 按官方/GameKee 实装资源英文词干优先（如岁稔 Harvest），缺失时再用 Lua card.eName（可能含旧占位 Ra）
            asset_stems: set[str] = set()
            card_stems: set[str] = set()
            if card.get("eName"):
                card_stems.add(re.sub(r"[^a-zA-Z0-9_]", "", _ascii_fold(str(card["eName"]))))
            for rid in cand_rids_voice:
                for rec in (by_role.get(int(rid), []) if rid.isdigit() else []):
                    for fld in (rec.get("img"), rec.get("l2dName"), rec.get("soundLanguageName")):
                        st, _, _, _ = _skin_stem_variant(str(fld or ""))
                        if st:
                            asset_stems.add(st)
            for pm in gk_items_by_entry.get(eid) or []:
                for cand in pm.get("cdn_cands") or []:
                    st, _, _, _ = _skin_stem_variant(cand)
                    if st:
                        asset_stems.add(st)
            ordered_cands = _voice_sheet_candidates(asset_stems) + _voice_sheet_candidates(card_stems)
            for vc in ordered_cands:
                rel = vc[len("sounds/"):].lower()
                if rel in verified_voice_sheets:
                    sheet = verified_voice_sheets[rel]
                    break
            if sheet and not base_voice_id:
                base_voice_id = int(f"{primary_rid}1") if str(primary_rid).isdigit() else eid

        characters.append({
            "name": gk_name,
            "alias": gk_name,
            "title_name": "",
            "english_name": str(card.get("eName") or "").strip(),
            "role_id": primary_rid_int,
            "number": card.get("number"),
            "faction": finfo.get("faction", ""),
            "faction_icon": "",
            "career": finfo.get("career", ""),
            "quality": finfo.get("quality", 0),
            "rarity": finfo.get("rarity", ""),
            "grade": finfo.get("grade", ""),
            "voice_id": base_voice_id,
            "voice_sheet": sheet,
            "voice_actor_cn": str(card.get("sSounder_cn") or "").strip(),
            "desc": "",
        })

        used_names: set[str] = set()
        used_paintings: set[str] = set()
        gk_items = gk_items_by_entry.get(eid) or []

        # 统计同角色下 GameKee 皮肤标题出现次数，避免重名和占位泛称碰撞
        title_counts = Counter(pm["title"] for pm in gk_items if pm["title"])
        seen_titles: Counter[str] = Counter()

        # 两阶段认领：Pass 1 先按精确 skin_id / 精确 CDN 候选认领，避免顺序靠前的 ASMR/老编号误抢后面的精确皮肤；
        # Pass 2 再用跃变武装/同调与 j{role}s{idx} 启发式兜底（允许合并静态跃变图防止双份）。
        matched_off: list[dict | None] = [None] * len(gk_items)
        matched_cdn: list[str] = [""] * len(gk_items)

        def _claim_off(i: int, off: dict | None, cdn: str = "") -> None:
            if off:
                matched_off[i] = off
                consumed_paintings.add(off["painting"])
                if off["draw_key"]:
                    consumed_keys.add(_normalize_key(off["draw_key"]))
                if off["spine_key"]:
                    consumed_keys.add(_normalize_key(off["spine_key"]))
                    matched_cdn[i] = off["spine_key"]
            elif cdn:
                matched_cdn[i] = cdn
                consumed_keys.add(_normalize_key(cdn))

        for idx, pm in enumerate(gk_items):
            off_hit = None
            if pm["skin_id"] and pm["skin_id"] in official_by_skin_id:
                cand_hit = official_by_skin_id[pm["skin_id"]]
                if cand_hit["painting"] not in consumed_paintings:
                    off_hit = cand_hit
            if not off_hit:
                for cand in pm["cdn_cands"]:
                    real_key = _find_key(custom_index, cand)
                    if real_key and _normalize_key(real_key) in official_by_spine_key:
                        cand_hit = official_by_spine_key[_normalize_key(real_key)]
                        # 跃变武装/突破立绘若因图片共用裸名（如 Poseidon.png）命中了基础装束（skin_type is None），不抢占基础皮
                        if pm["title"] in BREAK_TITLES and cand_hit.get("skin_type") is None:
                            continue
                        if cand_hit["painting"] not in consumed_paintings:
                            off_hit = cand_hit
                            break
            if off_hit:
                _claim_off(idx, off_hit)
                continue
            for cand in pm["cdn_cands"]:
                real_key = _find_key(custom_index, cand)
                if real_key and _normalize_key(real_key) not in consumed_keys:
                    if pm["title"] in BREAK_TITLES and not any(
                        tok in real_key.lower() for tok in ("break", "berak", "captain", "02")
                    ):
                        continue
                    _claim_off(idx, None, real_key)
                    break

        for idx, pm in enumerate(gk_items):
            if matched_off[idx] or matched_cdn[idx] or pm.get("is_asmr"):
                continue
            off_hit = None
            # 跃变武装 / 突破立绘 / 同调外装精确匹配同角色对应的 skin_type（优先动态，无动态时合并静态跃变图）
            if pm["title"] in BREAK_TITLES or "同调" in pm["title"]:
                want_type = 3 if "同调" in pm["title"] else 2
                for require_spine in (True, False):
                    for rid in rids:
                        hits = [
                            e for e in official_by_role.get(rid, [])
                            if e["skin_type"] == want_type
                            and (bool(e["spine_key"]) if require_spine else True)
                            and e["painting"] not in consumed_paintings
                        ]
                        if len(hits) == 1:
                            off_hit = hits[0]
                            break
                    if off_hit:
                        break
            # j{role}s{idx} 格式的老皮肤：按剩余未消费的同角色官方商店皮（skin_type == 1）顺序匹配
            if not off_hit and re.match(r"^j\d+s\d+$", pm["jstem"]):
                m_j = re.match(r"^j(\d+)s(\d+)$", pm["jstem"])
                j_rid = m_j.group(1)
                shop_cands = sorted(
                    [
                        e for e in official_by_role.get(j_rid, [])
                        if e["spine_key"] and e["skin_type"] == 1 and e["painting"] not in consumed_paintings
                    ],
                    key=lambda e: e["skin_id"],
                )
                if shop_cands:
                    off_hit = shop_cands[0]
            if off_hit:
                _claim_off(idx, off_hit)

        char_skins_start = len(skins)
        gk_resolved_meta: list[tuple[dict, dict | None, str, str, str]] = []
        title_by_stem_num: dict[tuple[str, str], str] = {}

        for idx, pm in enumerate(gk_items):
            off_hit = matched_off[idx]
            cdn_spine_key = matched_cdn[idx]

            if not cdn_spine_key and not pm["gk_spine"]:
                continue

            if off_hit:
                painting = _unique_painting(off_hit["painting"], used_paintings)
            elif cdn_spine_key:
                painting = _unique_painting(cdn_spine_key.replace("Custom/", ""), used_paintings)
            else:
                painting = _unique_painting(f"gk_{primary_rid}_{pm['res_name']}", used_paintings)

            res_name = _resource_label(cdn_spine_key) if cdn_spine_key else pm["res_name"]
            skin_type = off_hit["skin_type"] if off_hit else (2 if pm["title"] in BREAK_TITLES else 1)
            raw_title = pm["title"]
            ah_title = _lookup_arthub_title(
                arthub_skin_titles,
                cdn_spine_key,
                off_hit["spine_key"] if off_hit else "",
                *(pm.get("cdn_cands") or []),
            )
            lua_desc = (off_hit.get("lua_desc") or "") if off_hit else ""
            # 修复极少数商店皮被 GameKee 误标成「跃变武装」（如巴德兰兹03/荧03）
            if (skin_type == 1 and raw_title in BREAK_TITLES and (ah_title or lua_desc)):
                base_title = ah_title or lua_desc
            elif raw_title in GENERIC_SKIN_TITLES:
                base_title = ah_title or lua_desc or (
                    "跃变武装" if skin_type == 2 else ("同调武装" if skin_type == 3 else "")
                )
            elif raw_title.strip().upper() == "ASMR":
                base_title = ah_title or "ASMR"
            else:
                base_title = raw_title

            stem, snum, vletter, is_asmr = _skin_stem_variant(
                cdn_spine_key or (off_hit["draw_key"] if off_hit else "") or res_name
            )
            if base_title and base_title.upper() != "ASMR" and stem and snum and not is_asmr:
                title_by_stem_num.setdefault((stem, snum), base_title)
            gk_resolved_meta.append((pm, off_hit, cdn_spine_key, painting, base_title))

        # 收集同角色官方后备皮肤中已知的英文词干+皮号→中文名（含 ArtHub / Lua）
        for rid in rids:
            for off in official_by_role.get(rid, []):
                stem, snum, _, is_asmr = _skin_stem_variant(off["spine_key"] or off["draw_key"])
                if not stem or not snum or is_asmr:
                    continue
                ah = _lookup_arthub_title(arthub_skin_titles, off["spine_key"], off["draw_key"])
                cand_t = ah or off.get("lua_desc") or ""
                if cand_t:
                    title_by_stem_num.setdefault((stem, snum), cand_t)

        # 统计同角色内最终基础中文名碰撞次数，保留中文并在第 2 个起附加差分标记
        cand_counts = Counter(bt for _, _, _, _, bt in gk_resolved_meta if bt)
        seen_cands: Counter[str] = Counter()

        for pm, off_hit, cdn_spine_key, painting, base_title in gk_resolved_meta:
            res_name = _resource_label(cdn_spine_key) if cdn_spine_key else pm["res_name"]
            skin_type = off_hit["skin_type"] if off_hit else (2 if pm["title"] in BREAK_TITLES else 1)
            stem, snum, vletter, is_asmr = _skin_stem_variant(
                cdn_spine_key or (off_hit["draw_key"] if off_hit else "") or res_name
            )
            if base_title.upper() == "ASMR":
                parent = title_by_stem_num.get((stem, snum), "") if (stem and snum) else ""
                base_title = f"{parent}·ASMR" if parent else "ASMR"
            elif not base_title:
                parent = title_by_stem_num.get((stem, snum), "") if (stem and snum) else ""
                base_title = parent or SKIN_TYPE_FALLBACK_NAMES.get(skin_type, "装束")

            seen_cands[base_title] += 1
            prefer_suffix = bool(vletter and cand_counts[base_title] > 1 and seen_cands[base_title] > 1)
            skin_name = _unique_zh_name(
                base_title,
                used_names,
                suffix=vletter,
                is_asmr=is_asmr,
                is_static=False,
                prefer_suffix=prefer_suffix,
                res_name=res_name,
            )

            raw_vid = (off_hit["voice_id"] if off_hit else None)
            skin_vid = raw_vid if (raw_vid and str(raw_vid) in voices) else base_voice_id
            skin_vs = (
                voices[str(skin_vid)]["sheet"]
                if (skin_vid and str(skin_vid) in voices)
                else sheet
            )
            entry = {
                "character": gk_name,
                "bundle": str(primary_rid),
                "name": skin_name,
                "painting": painting,
                "type": "spine",
                "series": _infer_skin_series(base_title, skin_type),
                "skin_type": skin_type,
                "skin_id": off_hit["skin_id"] if off_hit else pm["skin_id"],
                "draw_key": off_hit["draw_key"] if off_hit else "",
                "spine_key": cdn_spine_key,
                "voice_id": skin_vid,
                "voice_sheet": skin_vs,
                "image": "",
                "actions": off_hit["actions"] if off_hit else None,
            }
            if pm["gk_spine"]:
                entry["gk_spine"] = pm["gk_spine"]
            skins.append(entry)

        # 保留该角色在官方配置中尚未被 GameKee 消费的资源（如常规武装、静态跃变图、未匹配商店皮等）
        for rid in rids:
            for off in official_by_role.get(rid, []):
                if off["painting"] in consumed_paintings:
                    continue
                if off["spine_key"] and _normalize_key(off["spine_key"]) in consumed_keys:
                    continue
                consumed_paintings.add(off["painting"])
                if off["draw_key"]:
                    consumed_keys.add(_normalize_key(off["draw_key"]))
                if off["spine_key"]:
                    consumed_keys.add(_normalize_key(off["spine_key"]))
                res_name = off["resource_name"]
                is_spine = bool(off["spine_key"])
                stem, snum, vletter, is_asmr = _skin_stem_variant(off["spine_key"] or off["draw_key"])
                ah_title = _lookup_arthub_title(arthub_skin_titles, off["spine_key"], off["draw_key"])
                parent = title_by_stem_num.get((stem, snum), "") if (stem and snum) else ""
                base_title = (
                    ah_title
                    or off.get("lua_desc")
                    or parent
                    or SKIN_TYPE_FALLBACK_NAMES.get(off["skin_type"], "装束")
                )
                skin_name = _unique_zh_name(
                    base_title,
                    used_names,
                    suffix=vletter,
                    is_asmr=is_asmr,
                    is_static=not is_spine,
                    res_name=res_name,
                )
                raw_vid = off["voice_id"]
                skin_vid = raw_vid if (raw_vid and str(raw_vid) in voices) else base_voice_id
                skin_vs = (
                    voices[str(skin_vid)]["sheet"]
                    if (skin_vid and str(skin_vid) in voices)
                    else sheet
                )
                skins.append({
                    "character": gk_name,
                    "bundle": str(primary_rid),
                    "name": skin_name,
                    "painting": _unique_painting(off["painting"], used_paintings),
                    "type": "spine" if is_spine else "static",
                    "series": _infer_skin_series(base_title, off["skin_type"]),
                    "skin_type": off["skin_type"],
                    "skin_id": off["skin_id"],
                    "draw_key": off["draw_key"],
                    "spine_key": off["spine_key"],
                    "voice_id": skin_vid,
                    "voice_sheet": skin_vs,
                    "image": "",
                    "actions": off["actions"],
                })

        # 若该队员既无动态 Spine 也无官方资源（如绯瞳、万华），从 GameKee 美术资源页取高清静态立绘
        if not any(s["character"] == gk_name for s in skins):
            for idx, img_url in enumerate(art_by_entry.get(eid) or []):
                fname = img_url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                res_name = fname or f"art_{idx + 1}"
                skins.append({
                    "character": gk_name,
                    "bundle": str(primary_rid),
                    "name": _unique_name(res_name, res_name, used_names),
                    "painting": _unique_painting(f"gk_{primary_rid}_{res_name}", used_paintings),
                    "type": "static",
                    "series": "装束",
                    "skin_type": None,
                    "skin_id": None,
                    "draw_key": "",
                    "spine_key": "",
                    "gk_image": img_url,
                    "voice_id": base_voice_id,
                    "voice_sheet": "",
                    "image": "",
                    "actions": None,
                })

    # 6.5) 交错画廊（多人插画 / 动态与静态 CG，优先消费掉 CG Spine key 避免被 Step 7 误判为未知角色）
    gallery_char, gallery_skins = _build_gallery_entries(
        gk_gallery_cards,
        arthub_cgs,
        multi_pic_rows,
        cfg.get("cfgCfgSpineMultiImageAction.lua") or {},
        sound_by_id,
        custom_index,
        consumed_keys=consumed_keys,
    )
    if gallery_skins:
        characters.append(gallery_char)
        skins.extend(gallery_skins)

    # 7) 增量兜底：未来游戏更新后在官方清单/CDN 出现、但 GameKee 尚无中文名的全新角色或新皮肤
    char_by_rid: dict[str, dict] = {}
    used_paintings_by_char: dict[str, set[str]] = {}
    used_names_by_char: dict[str, set[str]] = {}
    stem_titles_by_char: dict[str, dict[tuple[str, str], str]] = {}
    skin_code_titles_by_char: dict[str, dict[str, str]] = {}
    for d, c in zip(details, characters):
        rids_for_char = entry_rids_resolved.get(int(d["entry_id"]), [])
        for rid in rids_for_char:
            char_by_rid[rid] = c
            for rec in (by_role.get(int(rid), []) if rid.isdigit() else []):
                raw_desc = str(rec.get("desc") or "").strip()
                if rec.get("skinType") == 1 and _is_clean_skin_desc(raw_desc):
                    img_l = str(rec.get("img") or "").lower()
                    st, nm, _, _ = _skin_stem_variant(img_l)
                    if st and nm:
                        stem_titles_by_char.setdefault(c["name"], {}).setdefault((st, nm), raw_desc)
                    mc = re.search(r"_(skin\d+)_", img_l)
                    if mc:
                        skin_code_titles_by_char.setdefault(c["name"], {}).setdefault(mc.group(1), raw_desc)
        used_paintings_by_char[c["name"]] = {s["painting"] for s in skins if s["character"] == c["name"]}
        used_names_by_char[c["name"]] = {s["name"] for s in skins if s["character"] == c["name"]}

    pending_unknown_by_rid: dict[str, list[str]] = {}
    for key in sorted(verified):
        nk = _normalize_key(key)
        if nk in consumed_keys or nk in known_non_roster_keys or nk in draw_alias_to_consumed:
            continue
        rid = _extract_role_id_from_cdn_key(key)
        if not rid or rid in known_non_roster_rids or rid.startswith(("8", "9")):
            continue
        if rid in char_by_rid:
            ch = char_by_rid[rid]
            cname = ch["name"]
            res_name = _resource_label(key)
            stype = "spine" if "prefabs_spine_" in nk else "static"
            stem, snum, vletter, is_asmr = _skin_stem_variant(key)
            ah_title = _lookup_arthub_title(arthub_skin_titles, key)
            nk_bare = nk.split("/")[-1]
            inferred_st = (
                2 if "_break_" in nk_bare
                else (3 if "_synchro_" in nk_bare
                      else (1 if "_skin" in nk_bare else None))
            )
            sib_title = stem_titles_by_char.get(cname, {}).get((stem, snum), "") if (stem and snum) else ""
            if not sib_title:
                mc = re.search(r"_(skin\d+)_", nk_bare)
                if mc:
                    sib_title = skin_code_titles_by_char.get(cname, {}).get(mc.group(1), "")
            base_title = ah_title or sib_title or SKIN_TYPE_FALLBACK_NAMES.get(inferred_st, "")
            if base_title:
                skin_name = _unique_zh_name(
                    base_title,
                    used_names_by_char.setdefault(cname, set()),
                    suffix=vletter,
                    is_asmr=is_asmr,
                    is_static=(stype == "static"),
                    res_name=res_name,
                )
            else:
                skin_name = _unique_name(res_name, res_name, used_names_by_char.setdefault(cname, set()))
            skins.append({
                "character": cname,
                "bundle": str(ch["role_id"]),
                "name": skin_name,
                "painting": _unique_painting(key.replace("Custom/", ""), used_paintings_by_char.setdefault(cname, set())),
                "type": stype,
                "series": _infer_skin_series(base_title, inferred_st),
                "skin_type": inferred_st,
                "skin_id": None,
                "draw_key": key if stype == "static" else "",
                "spine_key": key if stype == "spine" else "",
                "voice_id": ch.get("voice_id"),
                "voice_sheet": ch.get("voice_sheet", ""),
                "image": "",
                "actions": None,
            })
            consumed_keys.add(nk)
        elif key.startswith(("Custom/prefabs_spine_", "Custom/textures_bigs_character_")):
            pending_unknown_by_rid.setdefault(rid, []).append(key)

    for rid, keys in sorted(pending_unknown_by_rid.items()):
        # 未入 GameKee 图鉴的全新角色：用资源名作为角色名与装束名
        first_label = _resource_label(keys[0])
        cname = first_label or rid
        if any(c["name"] == cname for c in characters):
            cname = f"{cname}_{rid}"
        characters.append({
            "name": cname,
            "alias": cname,
            "title_name": "",
            "english_name": "",
            "role_id": int(rid) if rid.isdigit() else rid,
            "number": None,
            "faction": "",
            "faction_icon": "",
            "career": "",
            "quality": 0,
            "rarity": "",
            "grade": "",
            "voice_id": None,
            "voice_sheet": "",
            "voice_actor_cn": "",
            "desc": "",
        })
        used_p: set[str] = set()
        used_n: set[str] = set()
        for key in keys:
            nk = _normalize_key(key)
            stype = "spine" if "prefabs_spine_" in nk else "static"
            res_name = _resource_label(key)
            skins.append({
                "character": cname,
                "bundle": str(rid),
                "name": _unique_name(res_name, res_name, used_n),
                "painting": _unique_painting(key.replace("Custom/", ""), used_p),
                "type": stype,
                "series": "装束",
                "skin_type": None,
                "skin_id": None,
                "draw_key": key if stype == "static" else "",
                "spine_key": key if stype == "spine" else "",
                "voice_id": None,
                "voice_sheet": "",
                "image": "",
                "actions": None,
            })

    _write_json(MD / "characters.json", characters)
    _write_json(MD / "skins.json", skins)
    _write_json(MD / "voices.json", {"voices": voices})
    print(
        f"[sync] 角色 {len(characters)} / 装束 {len(skins)} "
        f"（动态 {sum(1 for s in skins if s['type'] == 'spine')}） / 语音组 {len(voices)}",
        flush=True,
    )
    return {"characters": len(characters), "skins": len(skins), "voices": len(voices)}


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="强制重新下载 GameKee 图鉴、配置与清单")
    args = parser.parse_args(argv)
    started = time.time()
    result = build(refresh=args.refresh)
    print(f"[sync] 完成 用时 {time.time() - started:.1f}s", flush=True)
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""离线单测：Lua 表解析、伪文件头剥离、元数据产物一致性。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from lua_parse import LuaTableParser  # noqa: E402
from sync_crosscore_metadata import (  # noqa: E402
    _infer_gk_item_meta,
    _l2d_spine_candidates,
    assign_spine_keys,
)

from core.bg_upscaler import (  # noqa: E402
    ALGORITHMS as BG_ALGOS,
    _pack_into_pages,
    atlas_page_files,
    detect_bg_regions,
    find_realesr_exe,
)
from core.palette import _is_original_texture  # noqa: E402
from core.unityfs import strip_fake_header  # noqa: E402


class LuaParserTest(unittest.TestCase):
    def test_keyed_table_with_array_and_long_string(self):
        text = (
            '\ufeff_G["X"]={[1001]={["name"]="阿尔卑斯",["tags"]={"a","b"},'
            '["desc"]=[[第一行\n第二行]],["open"]=true,["lv"]=1}}'
        )
        data = LuaTableParser(text).parse()
        self.assertEqual(data[1001]["name"], "阿尔卑斯")
        self.assertEqual(data[1001]["tags"], ["a", "b"])
        self.assertIn("第二行", data[1001]["desc"])
        self.assertTrue(data[1001]["open"])

    def test_local_conf_column_table(self):
        text = (
            "local conf = {\n['names']={'id','key','name'},\n['data']={\n"
            "{'1','alps_1','登录'},\n{'2','alps_2','看板'}\n}\n}"
        )
        data = LuaTableParser(text).parse()
        self.assertEqual(data["data"][0], ["1", "alps_1", "登录"])


class BundleHeaderTest(unittest.TestCase):
    def test_strip_fake_header_uses_second_magic(self):
        fake = b"UnityFS\x00\x00\x00\x00\x08" + b"5.x.x\x00" + b"garbage"
        real = b"UnityFS\x00\x00\x00\x00\x08" + b"2022.3.62f2c1\x00" + b"payload"
        self.assertEqual(strip_fake_header(fake + real), real)

    def test_no_double_header_keeps_full_payload(self):
        bundle = b"UnityFS\x00\x00\x00\x00\x08payload"
        self.assertEqual(strip_fake_header(bundle), bundle)


class MetadataTest(unittest.TestCase):
    def setUp(self):
        self.characters = json.loads(
            (ROOT / "resources/metadata/characters.json").read_text(encoding="utf-8")
        )
        self.skins = json.loads(
            (ROOT / "resources/metadata/skins.json").read_text(encoding="utf-8")
        )
        self.voices = json.loads(
            (ROOT / "resources/metadata/voices.json").read_text(encoding="utf-8")
        )

    def test_characters_is_bare_list(self):
        self.assertIsInstance(self.characters, list)
        self.assertGreater(len(self.characters), 100)
        first = self.characters[0]
        for key in ("name", "role_id", "career", "rarity", "faction"):
            self.assertIn(key, first)

    def test_skin_types_and_unique_spine_keys(self):
        self.assertIsInstance(self.skins, list)
        types = {skin["type"] for skin in self.skins}
        self.assertLessEqual(types, {"spine", "static"})
        keys = [skin["spine_key"] for skin in self.skins if skin.get("spine_key")]
        self.assertEqual(len(keys), len(set(keys)), "同一个 Spine 包不能挂到多个装束上")

    def test_multi_skin_roster(self):
        """商店皮/多装束必须存在：每个角色至少 1 套，且存在 4 套以上的角色。"""
        from collections import Counter

        counts = Counter(skin["character"] for skin in self.skins)
        self.assertGreaterEqual(max(counts.values()), 4)
        self.assertGreater(len(self.skins), len(counts))

    def test_spine_skins_have_draw_or_spine(self):
        for skin in self.skins:
            if skin["type"] == "spine":
                has_cdn = str(skin.get("spine_key") or "").startswith("Custom/prefabs_spine_")
                has_gk = bool((skin.get("gk_spine") or {}).get("json"))
                self.assertTrue(has_cdn or has_gk, f"Spine 装束缺少下载源: {skin.get('character')}/{skin.get('name')}")
            elif skin["type"] == "static":
                self.assertTrue(bool(skin.get("draw_key") or skin.get("gk_image")))

    def test_voice_catalog_categories(self):
        voices = self.voices.get("voices", {})
        self.assertGreater(len(voices), 50)
        categories = {line["category"] for entry in voices.values() for line in entry["lines"]}
        self.assertIn("登录", categories)
        self.assertIn("接触1", categories)
        # 皮肤语音的装束后缀必须已被归一化
        self.assertFalse(any("（" in c or "(" in c for c in categories))

    def test_l2d_name_without_spine_suffix_is_matched(self):
        """不带 _spine 后缀的 l2dName（如品味浓醇）应能直配，且不抢占基础装束。"""
        cands = _l2d_spine_candidates({"l2dName": "70410_skin_BuzzingBlade03", "hadLive2D": 2}, 70410)
        self.assertEqual(cands[0], "Custom/prefabs_spine_70410_skin_buzzingblade03")

        custom_index = {
            "custom/prefabs_spine_alps": "Custom/prefabs_spine_alps",
            "custom/prefabs_spine_70410_skin_buzzingblade03": "Custom/prefabs_spine_70410_skin_buzzingblade03",
            "custom/prefabs_spine_thunderstorm": "Custom/prefabs_spine_thunderstorm",
        }
        alps_records = [
            {"id": 1001001, "skinType": None},
            {"id": 1001002, "skinType": 2, "l2dName": "Alps"},
        ]
        alps_map = assign_spine_keys(alps_records, 10010, "Alps", custom_index)
        self.assertEqual(alps_map.get(1001001), "Custom/prefabs_spine_alps")
        self.assertNotIn(1001002, alps_map)

        blade_records = [
            {"id": 7041003, "skinType": 1, "hadLive2D": 2, "l2dName": "70410_skin_BuzzingBlade03"},
        ]
        blade_map = assign_spine_keys(blade_records, 70410, "Buzzing Blade", custom_index)
        self.assertEqual(blade_map.get(7041003), "Custom/prefabs_spine_70410_skin_buzzingblade03")

        thunder_records = [
            {"id": 4007001, "skinType": None},
            {"id": 4007002, "skinType": 2, "l2dName": "ThunderStorm"},
        ]
        thunder_map = assign_spine_keys(thunder_records, 40070, "Thunder", custom_index)
        self.assertEqual(thunder_map.get(4007002), "Custom/prefabs_spine_thunderstorm")

        target = next((s for s in self.skins if s.get("skin_id") == 7041003), None)
        self.assertIsNotNone(target)
        self.assertEqual(target["type"], "spine")
        self.assertEqual(target["name"], "品味浓醇")
        self.assertEqual(target["spine_key"], "Custom/prefabs_spine_70410_skin_buzzingblade03")

    def test_gamekee_roster_and_resource_fallback(self):
        """图鉴严格对齐 GameKee 队员列表（隐藏机神/异变），未命名条目用资源名兜底。"""
        char_names = {c["name"] for c in self.characters}
        self.assertIn("天丛云·山脉", char_names)
        self.assertIn("奥西里斯", char_names)
        self.assertIn("岗底斯", char_names)
        for hidden in ("阿米特", "宙斯「异变」", "放逐者", "高加索"):
            self.assertNotIn(hidden, char_names)

        # 同角色下装束名与 painting 均不可重复
        pairs = [(s["character"], s["bundle"], s["name"]) for s in self.skins]
        self.assertEqual(len(pairs), len(set(pairs)))
        paintings = [(s["character"], s["bundle"], s["painting"]) for s in self.skins]
        self.assertEqual(len(paintings), len(set(paintings)))

        # 同系列差分皮肤保留中文名并附带差分标记，不再回落成英文资源名
        piluoke_names = {s["name"] for s in self.skins if s["character"] == "皮洛可"}
        self.assertIn("沉鱼落雁", piluoke_names)
        self.assertIn("沉鱼落雁（B）", piluoke_names)
        self.assertIn("沉鱼落雁（C）", piluoke_names)
        self.assertNotIn("时装", piluoke_names)
        self.assertFalse(any(n.startswith("20030_skin_") for n in piluoke_names))

        meta = _infer_gk_item_meta({
            "key": "skin_20261125_10330_skin_kusanagisp03",
            "title": "魔法演练",
            "live2d": [{"zindex": [{"json": "//example.com/10330_skin_KusanagiSP03.json", "atlas": "//example.com/a.atlas", "image": ["//example.com/a.png"]}]}],
        })
        self.assertEqual(meta["item_rids"], ["10330"])
        self.assertIn("Custom/prefabs_spine_10330_skin_kusanagisp03", meta["cdn_cands"])

        # 波塞冬/龙弦不再出现贴图名未匹配导致的中英文重复条目
        poseidon_names = {s["name"] for s in self.skins if s["character"] == "波塞冬"}
        self.assertIn("厨房蜜语", poseidon_names)
        self.assertIn("危机天平", poseidon_names)
        self.assertNotIn("70030_skin_poseidon03_spine", poseidon_names)
        self.assertNotIn("70030_skin_poseidon04_spine", poseidon_names)
        self.assertNotIn("7003_poseidon02_draw", poseidon_names)

        # 交错画廊 / 多人插画 CG 作为皮肤纳入图鉴（含私人会诊等动态 CG 与静态插画）
        self.assertIn("交错画廊", char_names)
        gallery_skins = {s["name"]: s for s in self.skins if s["character"] == "交错画廊"}
        self.assertIn("私人会诊", gallery_skins)
        self.assertEqual(gallery_skins["私人会诊"]["type"], "spine")
        self.assertEqual(
            gallery_skins["私人会诊"]["spine_key"],
            "Custom/prefabs_spine_cg0070_privateconsultation_spine",
        )
        self.assertIn("翠蔓之缚", gallery_skins)
        self.assertEqual(gallery_skins["翠蔓之缚"]["type"], "static")

    def test_parse_gamekee_gallery_cards(self):
        from sync_crosscore_metadata import _parse_gamekee_gallery_cards

        sample_html = (
            '<a href="//cdnimg-v2.gamekee.com/a/93.png"><img src="//cdnimg-v2.gamekee.com/t/90.jpg" '
            'data-real="//cdnimg-v2.gamekee.com/a/93.png" alt="私人会诊"><p>ILLUST / 091</p><p>私人会诊</p></a>'
        )
        cards = _parse_gamekee_gallery_cards(sample_html)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["num"], "ILLUST/091")
        self.assertEqual(cards[0]["title"], "私人会诊")
        self.assertEqual(cards[0]["url"], "https://cdnimg-v2.gamekee.com/a/93.png")


class BgUpscalerTest(unittest.TestCase):
    def test_engine_and_models_available(self):
        exe, models_dir = find_realesr_exe()
        self.assertTrue(exe.is_file())
        for info in BG_ALGOS.values():
            model = info["model"]
            self.assertTrue((models_dir / f"{model}.param").is_file())
            self.assertTrue((models_dir / f"{model}.bin").is_file())

    def test_detect_bg_regions_and_packing(self):
        skel_with_bg = {
            "bones": [
                {"name": "root"},
                {"name": "bg", "parent": "root"},
                {"name": "role", "parent": "root"},
            ],
            "slots": [
                {"name": "sky", "bone": "bg"},
                {"name": "cloud", "bone": "bg"},
                {"name": "body", "bone": "role"},
            ],
            "skins": {
                "default": {
                    "sky": {"sky_img": {"type": "region"}},
                    "cloud": {"cloud_img": {"type": "mesh"}},
                    "body": {"body_img": {"type": "region"}},
                }
            },
        }
        self.assertEqual(detect_bg_regions(skel_with_bg), {"sky_img", "cloud_img"})

        skel_no_bg = {
            "bones": [{"name": "root"}, {"name": "arm", "parent": "root"}],
            "slots": [{"name": "shield_B", "bone": "arm"}],
            "skins": {"default": {"shield_B": {"shield": {"type": "region"}}}},
        }
        self.assertEqual(detect_bg_regions(skel_no_bg), set())

        # 验证 4x 装箱自动分页不超过 4096
        regs = [
            {"name": f"bg_{i}", "bounds": [0, 0, 600, 600], "rotate": 0, "attrs": []}
            for i in range(6)
        ]
        pages = _pack_into_pages(regs, scale=4)
        self.assertGreater(len(pages), 1)
        for p in pages:
            self.assertLessEqual(p["width"] * 4, 4096)
            self.assertLessEqual(p["height"] * 4, 4096)

    def test_palette_ignores_bg_pages_and_atlas_page_files(self):
        self.assertFalse(_is_original_texture(Path("character_bg_ultrasharp_2x_1.png")))
        self.assertTrue(_is_original_texture(Path("character.png")))

        tmp_atlas = ROOT / "tests" / "_tmp_test.atlas"
        try:
            tmp_atlas.write_text(
                "character.png\nsize:4096,4096\na\nbounds:0,0,10,10\n\n"
                "character_bg_ultrasharp_2x_1.png\nsize:2048,2048\nb\nbounds:0,0,20,20\n",
                encoding="utf-8",
            )
            self.assertEqual(
                atlas_page_files(tmp_atlas),
                ["character.png", "character_bg_ultrasharp_2x_1.png"],
            )
        finally:
            tmp_atlas.unlink(missing_ok=True)

    def test_spine_multipage_atlas_rewrite_and_local_index_guard(self):
        from plugins.extractors.crosscore_spine import _rewrite_atlas_pages
        from tools.build_local_index import _atlas_pages

        rebuilt, orig = _rewrite_atlas_pages(
            "Burtgang.png\nsize:1876,2040\nfilter:Linear,Linear\nbody\nbounds:0,0,10,10\n\n"
            "Burtgang_2.png\nsize:256,512\nfilter:Linear,Linear\nfx\nbounds:0,0,10,10\n"
        )
        self.assertEqual(orig, ["Burtgang.png", "Burtgang_2.png"])
        self.assertTrue(rebuilt.startswith("character.png\n"))
        self.assertIn("Burtgang_2.png", rebuilt)

        tmp_atlas = ROOT / "tests" / "_tmp_pages.atlas"
        try:
            tmp_atlas.write_text(rebuilt, encoding="utf-8")
            self.assertEqual(_atlas_pages(tmp_atlas), ["character.png", "Burtgang_2.png"])
        finally:
            tmp_atlas.unlink(missing_ok=True)

    def test_voice_categories_zh_names_and_censor_slot_rules(self):
        from sync_crosscore_metadata import (
            _is_clean_skin_desc,
            _is_voice_category_kept,
            _lookup_arthub_title,
            _arthub_norm_key,
            _unique_zh_name,
        )

        self.assertTrue(_is_voice_category_kept("接触1"))
        self.assertTrue(_is_voice_category_kept("接触29"))
        self.assertTrue(_is_voice_category_kept("看板"))
        self.assertFalse(_is_voice_category_kept("技能2"))

        used: set[str] = set()
        self.assertEqual(
            _unique_zh_name("沉鱼落雁", used, suffix="a", res_name="pyrock03a"),
            "沉鱼落雁",
        )
        self.assertEqual(
            _unique_zh_name("沉鱼落雁", used, suffix="b", prefer_suffix=True, res_name="pyrock03b"),
            "沉鱼落雁（B）",
        )
        self.assertEqual(
            _unique_zh_name("雨夜游戏", used, is_asmr=True, res_name="leeds03_asmr"),
            "雨夜游戏·ASMR",
        )
        used2: set[str] = {"跃变武装"}
        self.assertEqual(
            _unique_zh_name("跃变武装", used2, is_static=True, res_name="1001_alps02_draw"),
            "跃变武装（立绘）",
        )

        titles = {
            _arthub_norm_key("70010_skin_zues04_spine"): "棋外绮念",
            _arthub_norm_key("20140_skin_newcapriccio04a_spine"): "危机束缚",
        }
        self.assertEqual(_lookup_arthub_title(titles, "Custom/prefabs_spine_70010_skin_zues04 _spine"), "棋外绮念")
        self.assertEqual(_lookup_arthub_title(titles, "Custom/prefabs_spine_20140_skin_capriccio04a_spine"), "危机束缚")

        self.assertTrue(_is_clean_skin_desc("碧波来客"))
        self.assertFalse(_is_clean_skin_desc("时装"))
        self.assertFalse(_is_clean_skin_desc("这是一段超长的测试皮肤描述文案！"))

        spine_app = (ROOT / "frontend" / "public" / "vendor" / "spine-app.js").read_text(encoding="utf-8")
        self.assertIn("/^tape\\d+$/.test(sname)", spine_app)
        self.assertIn("sname === 'mosaic'", spine_app)
        self.assertNotIn("focusSeen", spine_app)
        self.assertIn("document.hasFocus()", spine_app)
        self.assertIn("canvas.addEventListener('click'", spine_app)
        self.assertIn("pendingDrag", spine_app)
        self.assertIn("suppressClickUntil", spine_app)
        self.assertIn("el.onended = function () { finish(0); }", spine_app)
        self.assertIn("if (typeof opts.onSubtitle === 'function') opts.onSubtitle('');", spine_app)
        self.assertIn("function hasAnim(name)", spine_app)
        self.assertIn("if (hasAnim(item.name))", spine_app)
        tpl = (ROOT / "templates" / "wallpaper_spine.html").read_text(encoding="utf-8")
        self.assertIn("setPaused", tpl)
        self.assertIn("state.setAnimation(0, introAnim, false)", spine_app)
        self.assertIn("state.addAnimation(0, idleAnim, true, 0)", spine_app)
        self.assertIn("skeleton.setToSetupPose()", spine_app)

    def test_cdn_prefers_curr1_and_falls_back_on_stub_or_404(self):
        import tempfile
        from unittest.mock import patch
        from plugins.sources import crosscore_cdn as cdn

        self.assertEqual(
            cdn.asset_url("Custom/prefabs_spine_70010_skin_zues04 _spine"),
            "https://cdn.megagamelog.com/cross/release/android/curr/Custom/prefabs_spine_70010_skin_zues04%20_spine",
        )
        self.assertEqual(
            cdn.asset_url("Custom/prefabs_spine_70440_skin_sunrise04_spine", channel="curr_1"),
            "https://cdn.megagamelog.com/cross/release/android/curr_1/Custom/prefabs_spine_70440_skin_sunrise04_spine",
        )

        skin = {
            "type": "spine",
            "painting": "test_skin",
            "spine_key": "Custom/prefabs_spine_test_spine",
            "gk_spine": {
                "json": "https://cdnimg-v2.gamekee.com/a/c.json",
                "atlas": "https://cdnimg-v2.gamekee.com/a/c.atlas",
                "image": "https://cdnimg-v2.gamekee.com/a/c.png",
            },
        }
        src = cdn.CrossCoreSource()

        # 1) curr_1 为完整包时直接命中 curr_1，不请求 curr
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def fake_dl(url, dest, **kw):
                calls.append(url)
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"ok" * 600)
                return True

            with patch.object(cdn, "_download_file", side_effect=fake_dl), \
                 patch.object(cdn, "_is_complete_bundle", return_value=True):
                self.assertTrue(src.download(skin, td))
            self.assertEqual(len(calls), 1)
            self.assertIn("/curr_1/", calls[0])
            meta = json.loads((Path(td) / "spine" / "test_skin" / "source.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["channel"], "curr_1")

        # 2) curr_1 返回 24KB 依赖空壳时自动回退到 curr
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def fake_dl(url, dest, **kw):
                calls.append(url)
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"curr1" if "/curr_1/" in url else b"curr")
                return True

            def fake_complete(path, kind):
                return Path(path).read_bytes() == b"curr"

            with patch.object(cdn, "_download_file", side_effect=fake_dl), \
                 patch.object(cdn, "_is_complete_bundle", side_effect=fake_complete):
                self.assertTrue(src.download(skin, td))
            self.assertEqual(len(calls), 2)
            self.assertIn("/curr_1/", calls[0])
            self.assertIn("/curr/", calls[1])
            meta = json.loads((Path(td) / "spine" / "test_skin" / "source.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["channel"], "curr")

        # 3) 官方双通道均失败时回退到 GameKee
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def fake_dl(url, dest, **kw):
                calls.append((url, kw.get("headers")))
                if "gamekee.com" in url:
                    Path(dest).parent.mkdir(parents=True, exist_ok=True)
                    Path(dest).write_bytes(b"gk" * 400)
                    return True
                return False

            with patch.object(cdn, "_download_file", side_effect=fake_dl):
                self.assertTrue(src.download(skin, td))
            self.assertTrue(any("gamekee.com" in u for u, _ in calls))
            meta = json.loads((Path(td) / "spine" / "test_skin" / "source.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["origin"], "gamekee")

    def test_upscaler_engines_and_spine_static_variants(self):
        import shutil
        import tempfile
        from unittest.mock import patch
        from PIL import Image
        from core import upscaler as up
        from plugins.exporters.wallpaper_spine import WallpaperSpineExporter
        from plugins.exporters.wallpaper_static import WallpaperStaticExporter

        for eng in ("waifu2x", "realcugan", "realesrgan"):
            self.assertTrue(Path(up.find_engine_exe(eng)).is_file(), f"missing engine {eng}")

        tag = up.make_upscale_tag("waifu2x", 2, denoise=1, tta=True, downsample=True)
        self.assertEqual(tag, "waifu2x_2x_n1_tta_ds")
        lbl = up.format_upscale_label(tag)
        self.assertIn("Waifu2x 2x", lbl)
        self.assertIn("降噪1", lbl)
        self.assertIn("TTA", lbl)
        self.assertIn("4x超采样", lbl)
        self.assertEqual(up.format_upscale_label("ultrasharp_2x_ds"), "4x-UltraSharp 2x (4x超采样)")
        self.assertFalse(_is_original_texture(Path("character_ultrasharp_2x_ds.png")))

        with tempfile.TemporaryDirectory() as td:
            res_root = Path(td)
            root_res = res_root / "resources"
            sp_dir = root_res / "extracted" / "spine" / "demo_spine"
            sp_dir.mkdir(parents=True)
            Image.new("RGBA", (64, 64), (100, 150, 200, 255)).save(sp_dir / "character.png")
            (sp_dir / "character.json").write_text('{"skeleton":{"spine":"4.2.20"}}', encoding="utf-8")
            (sp_dir / "character.atlas").write_text(
                "character.png\nsize:64,64\nfilter:Linear,Linear\npma:true\nbody\nbounds:2,4,20,30\noffsets:1,2,22,34\n",
                encoding="utf-8",
            )

            st_dir = root_res / "extracted" / "static" / "demo_static"
            st_dir.mkdir(parents=True)
            Image.new("RGBA", (80, 60), (120, 180, 220, 255)).save(st_dir / "painting.png")

            def fake_upscale_img(src, dst, **kw):
                sc = kw.get("scale", 2)
                with Image.open(src) as im:
                    im.resize((im.width * sc, im.height * sc), Image.NEAREST).save(dst, "PNG")
                return str(dst)

            with patch.object(up, "upscale_image", side_effect=fake_upscale_img):
                res = up.upscale_skin_asset(
                    "spine", "extracted/spine/demo_spine", scale=2, algorithm="waifu2x", resource_root=root_res
                )
                res_st = up.upscale_skin_asset(
                    "static", "extracted/static/demo_static", scale=2, algorithm="realcugan", resource_root=root_res
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["atlas"], "character_waifu2x_2x.atlas")
            self.assertEqual(res["resolution"], "128×128")
            atlas_txt = (sp_dir / "character_waifu2x_2x.atlas").read_text(encoding="utf-8")
            self.assertIn("character_waifu2x_2x.png", atlas_txt)
            self.assertIn("size:128,128", atlas_txt)
            self.assertIn("bounds:4,8,40,60", atlas_txt)
            self.assertIn("offsets:2,4,44,68", atlas_txt)

            self.assertEqual(res_st["image"], "painting_realcugan_2x.png")
            self.assertEqual(res_st["resolution"], "160×120")

            # 验证 4x-UltraSharp 目标 2x 自动走 4x->2x 降采样链路
            seen_scales = []
            def fake_us(src, dst, timeout=600, tta=False):
                seen_scales.append(4)
                with Image.open(src) as im:
                    im.resize((im.width * 4, im.height * 4), Image.NEAREST).save(dst, "PNG")
                return str(dst)

            with patch.object(up, "upscale_ultrasharp", side_effect=fake_us):
                res_us = up.upscale_skin_asset(
                    "static", "extracted/static/demo_static", scale=2, algorithm="ultrasharp", downsample=True, resource_root=root_res
                )
            self.assertTrue(res_us["ok"])
            self.assertEqual(seen_scales, [4])
            self.assertEqual(res_us["image"], "painting_ultrasharp_2x_ds.png")
            self.assertEqual(res_us["resolution"], "160×120")

            vers = up.get_skin_upscale_versions("spine", "extracted/spine/demo_spine", resource_root=root_res)
            self.assertEqual(vers["base_resolution"], "64×64")
            self.assertEqual(len(vers["versions"]), 1)
            self.assertEqual(vers["versions"][0]["id"], "waifu2x_2x")

            out_wp = res_root / "wallpapers"
            out_wp.mkdir()
            spine_skin = {
                "character": "Test",
                "name": "Demo",
                "painting": "demo_spine",
                "type": "spine",
                "asset": {
                    "dir": "extracted/spine/demo_spine",
                    "model": "character.json",
                    "atlas": "character.atlas",
                    "image": "character.png",
                },
            }
            proj_dir = Path(
                WallpaperSpineExporter().export(
                    spine_skin, {"root": str(res_root), "upscaleVersion": "waifu2x_2x"}, str(out_wp)
                )
            )
            self.assertTrue((proj_dir / "assets" / "character_waifu2x_2x.png").is_file())
            self.assertIn("character_waifu2x_2x.png", (proj_dir / "assets" / "character.atlas").read_text(encoding="utf-8"))

            static_skin = {
                "character": "Test",
                "name": "DemoStatic",
                "painting": "demo_static",
                "type": "static",
                "asset": {
                    "dir": "extracted/static/demo_static",
                    "image": "painting.png",
                },
            }
            st_proj = Path(
                WallpaperStaticExporter().export(
                    static_skin, {"root": str(res_root), "upscaleVersion": "realcugan_2x"}, str(out_wp)
                )
            )
            self.assertTrue((st_proj / "assets" / "painting_realcugan_2x.png").is_file())

            del_res = up.delete_skin_upscale_version("spine", "extracted/spine/demo_spine", "waifu2x_2x", resource_root=root_res)
            self.assertTrue(del_res["ok"])
            self.assertFalse((sp_dir / "character_waifu2x_2x.atlas").exists())
            self.assertFalse((sp_dir / "character_waifu2x_2x.png").exists())

    def test_handler_query_decodes_utf8_and_plus(self):
        import backend_server

        h = backend_server.Handler.__new__(backend_server.Handler)
        h.path = "/api/upscale/versions?character=%E4%BA%A4%E9%94%99%E7%94%BB%E5%BB%8A&bundle=90000&name=%E7%86%A0%E6%98%9F%E4%B9%8B%E5%A4%9C+SP"
        self.assertEqual(h._query("character"), "交错画廊")
        self.assertEqual(h._query("bundle"), "90000")
        self.assertEqual(h._query("name"), "熠星之夜 SP")
        self.assertEqual(h._query("missing", "fallback"), "fallback")

    def test_gallery_actions_voice_resolution_and_export(self):
        import tempfile
        from unittest.mock import patch
        from core import voice as vc
        from plugins.exporters.wallpaper_spine import WallpaperSpineExporter

        gallery_skin = {
            "character": "交错画廊",
            "bundle": "90000",
            "name": "熠星之夜",
            "painting": "prefabs_spine_cg00011_starrynight_spine",
            "type": "spine",
            "voice_id": None,
            "actions": {
                "items": [{"index": 2, "sName": "click1", "sType": 2, "areas": [[0, 0, 100, 100, 0]], "audioId": ["6101601"]}],
                "audio": {"6101601": {"cue": "starry_01", "category": "熠星之夜-荧", "text": "新裙子", "sheet": "picture/starry.acb"}},
            },
        }
        silent_skin = {"character": "交错画廊", "bundle": "90000", "name": "街头法则", "painting": "cg_silent", "type": "spine", "voice_id": None}
        self.assertEqual(vc.resolve_voice_id(gallery_skin), "prefabs_spine_cg00011_starrynight_spine")
        self.assertEqual(vc.resolve_voice_id(silent_skin), "")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vroot = root / "voice"
            broot = root / "bvoice"
            sp_dir = root / "resources" / "extracted" / "spine" / "cg_demo"
            sp_dir.mkdir(parents=True)
            (sp_dir / "character.json").write_text('{"skeleton":{"spine":"4.2.20"}}', encoding="utf-8")
            (sp_dir / "character.atlas").write_text("character.png\nsize:8,8\nbody\nbounds:0,0,8,8\n", encoding="utf-8")
            (sp_dir / "character.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            skin_full = {**gallery_skin, "asset": {"dir": "extracted/spine/cg_demo", "model": "character.json", "atlas": "character.atlas", "image": "character.png"}}

            def fake_acb(sheet, **kw):
                p = broot / sheet.replace("/", "_")
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"ACB")
                return p

            def fake_decode(acb, idx, dest):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"RIFF" + b"\x00" * 2048)
                return True

            with patch.object(vc, "VOICE_ROOT", vroot), \
                 patch.object(vc, "BUNDLE_ROOT", broot), \
                 patch.object(vc, "load_catalog", return_value={}), \
                 patch.object(vc, "_sheet_acb", side_effect=fake_acb), \
                 patch.object(vc, "_cue_map", return_value={"starry_01": 1}), \
                 patch.object(vc, "_decode", side_effect=fake_decode):
                out_wp = root / "wp"
                out_wp.mkdir()
                proj = Path(WallpaperSpineExporter().export(skin_full, {"root": str(root)}, str(out_wp)))
                self.assertTrue((proj / "assets" / "voice" / "starry_01.wav").is_file())
                acts = json.loads((proj / "assets" / "actions.json").read_text(encoding="utf-8"))
                self.assertEqual(acts["items"][0]["audio"], [{"file": "starry_01.wav", "text": "新裙子"}])


if __name__ == "__main__":
    unittest.main()

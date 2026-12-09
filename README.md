# 交错战线动态壁纸工坊（crosscore-dynamic-wallpaper）

《交错战线》（CrossCore）立绘提取与 Wallpaper Engine 动态壁纸工具。从官方 CDN 拉取 Spine 动态立绘、静态立绘与中文语音，在本地图鉴中预览互动，并导出为 Wallpaper Engine 网页壁纸。

## 基本功能

- **图鉴管理**：已随库预置基础图鉴清单，支持职业/稀有度/星级/系列筛选与角色/装束视图切换；可在设置页联网刷新最新资源清单。
- **双通道资源获取**：优先从 `curr_1` 通道获取完整未和谐资产包并校验完整性，不完整时自动回退主通道 `curr`；支持静态高清立绘与 CriWare 语音下载。
- **Spine 4.2 动态预览与互动**：双轨道动画播放（待机循环 + 点击动作），按游戏配置还原多部位点击热区（含多段状态切换、拖拽动作、台词字幕与语音），支持热区范围可视化显示。
- **背景与超分**：内置四套界面主题与自动取色背景，集成 Waifu2x / Real-CUGAN / Real-ESRGAN 本地 GPU 超分工具放大立绘与背景。
- **壁纸导出**：自动生成封面图与 `project.json` 原生控制面板（缩放、偏移、对齐、语音、互动、字幕、音量、帧率、开场动画），支持一键应用到 Wallpaper Engine。

## 快速开始

### 环境要求

- Windows 10 / 11（需要 WebView2 运行时，Win11 通常自带）
- Python 3.10+
- Node.js 18+

### 启动（源码版）

```bat
:: 1. 安装 Python 依赖
pip install -r requirements.txt

:: 2. 安装前端依赖（start_dev.bat 也会在缺失时自动执行）
cd frontend && npm install && cd ..

:: 3. 一键启动（默认后端 8862 / 前端 5181 / 桌面窗口）
start_dev.bat
```

- 关闭应用窗口后启动器会自动清理后端与 Vite 进程；也可执行 `start_dev.bat --stop` 手动关闭。
- 语音解码需要自备 [vgmstream](https://github.com/vgmstream/vgmstream) 放入 `tools/vgmstream/`（缺失时仅显示台词文本）。
- 打包桌面版可执行 `python scripts/build_pack.py`（产物位于 `dist/crosscore-wallpaper/`，内置后端 8873 / 静态前端 5191）。

## 第三方开源代码与协议

### 参考项目与集成工具

| 项目 / 工具 | 用途 | 开源协议 |
|---|---|---|
| [AXiX-official/CrossCoreLuascripts](https://github.com/AXiX-official/CrossCoreLuascripts) | 角色/装束/语音台词与互动热区配置数据参考 | 以对应上游仓库为准 |
| [AXiX-official/CrossCore-Internationalizer](https://github.com/AXiX-official/CrossCore-Internationalizer) | 反和谐/国际服变体清单参考 | 以对应上游仓库为准 |
| [R2iCecho/Crosscore_Assets_curr_1](https://github.com/R2iCecho/Crosscore_Assets_curr_1) | CDN 资源清单缓存参考 | 以对应上游仓库为准 |
| [mos9527/UnityPyLive2DExtractor](https://github.com/mos9527/UnityPyLive2DExtractor) | 资源解包参考实现（`references/UnityPyLive2DExtractor`） | Apache-2.0 |
| [Guan/simple-live2d-wallpaper](https://github.com/Guan/simple-live2d-wallpaper) | Wallpaper Engine 壁纸模板参考 | MIT |
| [vgmstream](https://github.com/vgmstream/vgmstream) | CriWare ACB 语音解码（需自备放入 `tools/vgmstream/`） | 宽松自定义开源协议（Permissive，ISC-like） |
| [nihui/realcugan-ncnn-vulkan](https://github.com/nihui/realcugan-ncnn-vulkan) | 本地 Real-CUGAN Vulkan 超分引擎 | MIT |
| [nihui/waifu2x-ncnn-vulkan](https://github.com/nihui/waifu2x-ncnn-vulkan) | 本地 Waifu2x Vulkan 超分引擎 | MIT |
| [xinntao/Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) | 本地 Real-ESRGAN 超分引擎与模型 | BSD-3-Clause |
| [EsotericSoftware/spine-runtimes](https://github.com/EsotericSoftware/spine-runtimes) | Spine 4.2 WebGL 渲染运行时（`spine-webgl`） | Spine Runtimes License Agreement |
| Live2D Cubism SDK Core | 兼容模板内嵌运行时（`live2dcubismcore.min.js`） | Live2D Proprietary License |

### 核心依赖库

- **Python**：`pywebview`（BSD-3-Clause）、`UnityPy`（MIT）、`Pillow`（MIT-CMU）、`requests`（Apache-2.0）
- **前端**：`Vue` / `Vue Router` / `Naive UI`（MIT）

## 免责声明

- 本工具仅作为个人学习、桌面预览与 Wallpaper Engine 壁纸制作用途，仓库不内置、不传播任何游戏版权素材。
- 所有提取的立绘、骨骼动画与语音版权均归《交错战线》官方开发商与发行商所有，请遵守游戏服务条款，勿用于商业用途。

<div align="center">

<img src="web/icon.png" width="96" height="96" alt="Miraa 助手图标" />

# Miraa 助手

**给 Miraa App 用的本地字幕制作 & 局域网无线投送小工具**

<p>
  <img src="https://img.shields.io/badge/系统-Windows%2010%2F11%20x64-4b673b?style=flat-square" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/Python-3.11-4b673b?style=flat-square" alt="Python 3.11" />
  <img src="https://img.shields.io/badge/推理模式-CPU%20%7C%20CUDA%20%7C%20Intel%20XPU-6b7c59?style=flat-square" alt="CPU、CUDA、Intel XPU" />
</p>

把电脑上的日语视频与字幕对齐成**逐词时间轴**，或者直接把电脑上的视频和现成字幕通过局域网传给手机端 Miraa。

[![下载 Windows x64 便携版](https://img.shields.io/badge/下载最新版-Windows%20x64-4b673b?style=for-the-badge&logo=windows)](https://github.com/MaYeah233/Miraa-Assistant/releases/latest/download/Miraa-Assistant-win-x64.zip)

[更新日志与历史版本](https://github.com/MaYeah233/Miraa-Assistant/releases) ｜ [如何升级](#updates) ｜ [功能介绍](#features) ｜ [界面预览](#screenshots) ｜ [快速开始](#quickstart) ｜ [字幕格式](#subtitles) ｜ [常见问题](#faq) ｜ [声明与协议](#disclaimer)

</div>

> [!IMPORTANT]
> **使用前说明（开始前必看）**
> - **素材自备（版权说明）**：为规避版权问题，本工具不提供也不内置任何视频、音频或歌词字幕文件，音视频与歌词素材均需自行准备。
> - **占用约 3 GB**：如果你要制作日语逐词字幕，初始化补全全套依赖与大模型后，程序文件夹本身大概会占用 **3 GB 左右**（Whisper `medium` 约 1.43 GB + HTDemucs 约 80 MB + PyTorch 等运行库 + FFmpeg）；算上解码音频缓存和输出目录里的视频副本，建议所在分区提前预留 **5 GB 以上**可用空间。
> - **只投送不占大空间**：如果电脑上已经有现成的 `日语逐词.json`，只用来“往手机投送”，初始化时选 **仅装投送必需项**，只需几 MB 基础通信库和 FFmpeg，不用下载大模型。
> - **默认 CPU 推理**。当前源码可选 [CUDA 或 Intel XPU 加速](#acceleration)，需要额外磁盘空间。已发布的 v0.4.1 便携包只提供 CPU 模式。
> - **开发与非官方声明**：本项目为借助 **Codex** 辅助开发编写的第三方工具，与 Miraa 官方无关；仅供个人学习交流，请在下载后 **24 小时内** 删除。

---

<a id="features"></a>

## ✨ 能做什么

- **制作日语逐词字幕 + 中文同步**：拖入视频/音频和双语或单语字幕，自动完成音频解码、人声分离（可选）、日语逐词对齐，并把中文字幕时间同步成逐句对应。
- **可选的字幕校对与试听**。处理完成就能投送。需要调整时，在已完成任务或投送列表中点击「校对与试听」，直接修改词语、中文译文和时间轴。
- **局域网直传手机端 Miraa**：兼容 Miraa 1.15.2 投送协议，同一 Wi-Fi 下手机打开「＋ → Miraa 投送」就能选中电脑并下载视频、逐词 JSON、中文字幕和封面，不用插数据线。
- **轻量联网便携版**。程序和模型分开更新，支持在「高级」中按需检查新版。首次双击 `.bat` 自动拉取约 10 MB 的最小 Python 3.11 环境，再通过图形向导按需从国内镜像下载模型与运行库。

```mermaid
flowchart LR
    A["视频 / 音频 + 字幕"] --> B["人声分离 · HTDemucs (可选)"]
    B --> C["日语逐词对齐 · Faster-Whisper 或 Whisper"]
    C --> D["结果包 (output/)"]
    D -.按需打开.-> R["内置校对与试听"]
    R -.保存.-> D
    D --> E["局域网投送 (mDNS + 分块传输)"]
    F["已有视频 + 日语 JSON + 中文 SRT"] --> E
    E --> G["手机端 Miraa App 接收"]
```

---

<a id="screenshots"></a>

## 📸 界面预览

<div align="center">
<table>
  <tr>
    <td align="center" width="50%">
      <img src="assets/ui-process.png" alt="字幕处理界面" /><br />
      <sub><b>字幕处理</b>：拖入同组视频和字幕，支持批量队列</sub>
    </td>
    <td align="center" width="50%">
      <img src="assets/ui-transfer.png" alt="局域网投送界面" /><br />
      <sub><b>局域网投送</b>：勾选已完成素材，手机同 Wi-Fi 直接下载</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="assets/ui-advanced.png" alt="高级与环境管理界面" /><br />
      <sub><b>高级设置</b>：组件状态收起概览、网卡切换与手动配对</sub>
    </td>
    <td align="center" width="50%">
      <img src="assets/ui-preview.png" alt="逐词试听与微调页面" /><br />
      <sub><b>校对与试听</b> · 点击词语试听，在波形上拖动边界</sub>
    </td>
  </tr>
</table>
</div>

---

<a id="quickstart"></a>

## 🚀 快速开始

### 方式 A · 下载 Windows 便携版（推荐）

1. 下载 [Miraa-Assistant-win-x64.zip](https://github.com/MaYeah233/Miraa-Assistant/releases/latest/download/Miraa-Assistant-win-x64.zip)，完整解压到可写且空间充足的文件夹，例如 `D:\MiraaAssistant`。
2. 双击运行 **`启动Miraa助手.bat`**。
   - 第一次打开时如果目录里没有 `runtime\`，会自动从国内镜像下载约 **10 MB** 的 Python 3.11.9 嵌入式环境并装好 `pip`（遇到杀软/防火墙提示请放行）。
3. 浏览器会自动打开 `http://127.0.0.1:18765`。当前源码的 **初始化设置** 会自动查找 FFmpeg，直接列出缺失组件。
   - 点「安装缺失项」，在原页面查看进度。完整安装约占 3 GB。准备好后点「完成初始化」。
   - 只投送现有视频和字幕时，展开「更多选项与检测详情」，点「仅装投送必需项」。这里也可以切换下载源、指定 FFmpeg 目录、查看检测结果或单独修复组件。
   - 使用原版 v0.4.1 便携包时，依次点两次「下一步」，在第三步点「一键安装缺失项」。
4. 之后把同组视频和字幕拖进网页（每次 1 组；多首歌请先各自点「加入批量队列」），点 **开始处理**；完成后切到 **投送** 页勾选并开传，手机 Miraa 点右上角 **＋ → Miraa 投送** 下载即可。

**注意：视频文件和歌词文件需要自备**

### 方式 B：用自己电脑上已有的 Python 3.11

如果你平时自己写 Python、不想单独再下一套嵌入式环境，可以直接在你现有的 Python 3.11 或虚拟环境里装依赖运行：

```bash
# 完整安装（含投送 + 字幕对齐 + 人声分离；总计约占 3 GB 空间）
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple "pycryptodome>=3.19,<5" "zeroconf>=0.130,<1" "ifaddr>=0.2,<1" "torch>=2.1,<3" "torchaudio>=2.1,<3" "numpy>=1.24,<3" "soundfile>=0.12,<1" "scipy>=1.10,<2" "numba>=0.58,<1" "ctranslate2>=4.0,<5" "faster-whisper>=1.0,<2" "stable-ts>=2.16,<3" "demucs>=4.0,<5"

# 启动 WebUI
python -X utf8 webui.py
```

> 小提示：如果只用局域网投送功能，`pip install` 只需要装前 3 个库（`pycryptodome zeroconf ifaddr`）就行；非虚拟环境下用 `--user` 安装也可正常调用字幕处理子进程。

<a id="acceleration"></a>

### 可选硬件加速（源码测试版）

保持默认设置就能沿用原来的 CPU 流程。打开网页后，助手会在独立进程里检查基础依赖。启动时不加载模型，也不检测加速设备。使用显卡时，每批任务开始前会先检测运行库，同一批任务复用加载好的模型。

| 计算设备 | 自动匹配时的逐词对齐模型 | 歌曲模式人声分离 |
| --- | --- | --- |
| CPU（默认） | 优先使用 Faster-Whisper INT8，也能用通用模型 | HTDemucs CPU |
| NVIDIA CUDA，例如 RTX 3070 | 优先使用 Faster-Whisper FP16，也能用通用模型 | HTDemucs CUDA |
| Intel XPU，例如 358H 的核显 | 需要通用模型。仅有 Faster-Whisper 时用 CPU 对齐 | HTDemucs XPU |

1. 在 Windows x64 上安装适配显卡的驱动，打开「高级 → 硬件加速」。已有运行环境可先点「检测加速环境」。按需展开「可选运行库与通用模型」，分别安装需要的运行库。助手会从 PyTorch 官方源下载匹配的 torch 和 torchaudio 2.11.0，分别放入 `runtime/accelerators/cuda` 和 `runtime/accelerators/xpu`。两套可以共存，每套请额外预留数 GB。参阅 [Intel GPU 驱动和 XPU 环境说明](https://docs.pytorch.org/docs/main/notes/get_start_xpu.html) 和 [Faster-Whisper 的 CUDA 要求](https://github.com/SYSTRAN/faster-whisper#gpu)。
2. **想让三种设备共用一份对齐模型**，在初始化设置的「更多选项与检测详情」中先下载通用模型，完成后再点「安装缺失项」。已完成初始化也可在「高级」下载或导入 [OpenAI Whisper](https://github.com/openai/whisper) 多语言版 `medium.pt`（约 1.42 GiB）。助手会校验文件并保存至 `models/whisper/medium.pt`。它与 Faster-Whisper 的 `model.bin` 格式不同。仅有 `medium.pt` 时，助手会跳过另一份对齐权重，仍会安装基础 Python 运行库。歌曲模式另需 HTDemucs 权重。
3. 点「检测加速环境」，检查设备名称和 PyTorch 计算结果。选择计算设备并保存。选择「自动选择」时优先满足对齐需求，歌曲模式下再考虑人声分离，条件相同时优先 CUDA。两个模型都已安装时，选「优先使用通用模型」可以固定用同一份权重对比设备。通用模型在 CPU 上可能明显更慢、占用更多内存。
4. **实测显卡**时，先选对话模式，用同一段素材分别指定 CPU、CUDA、XPU。再切到歌曲模式，每次比较前勾选「下一批重新分离人声」。成功后会更新缓存。检测失败或运行时出错时，助手会尝试用 CPU 接着处理受影响的步骤。

任务列表和结果目录的 `处理报告.json` 会显示实际设备。报告中的 `inference` 记录对齐设备 `alignment`、后端 `backend`、人声分离设备 `separation` 和回退原因 `fallbacks`。`cached` 表示复用了缓存，`skipped` 表示没有执行该步。`audio_seconds` 包含解码和可选的人声分离，`alignment_seconds` 是逐词对齐耗时，首次加载相应模型也计入其中。批次开始前的设备检测单独进行。

<a id="updates"></a>

### 如何升级

- **便携版 v0.4.1 起**，在「高级 → 软件更新」点击「检查更新」，有正式新版时可查看日志和包大小。请先保存校对与设置、处理完队列并停止投送，然后确认「下载并重启」。更新过程中请保持启动窗口和网页打开。
- **启动时自动检查**默认关闭，可随时开关，立即保存。开启后会在启动时请求 GitHub 的最新正式版信息。检查不会发送素材、自动安装或阻塞正常使用。
- 安装前会校验 GitHub 提供的 SHA-256、包大小、文件路径与版本。只替换程序文件，在新版服务启动成功前保留旧文件备份。替换或启动失败会尝试回滚。网络不可用时，可稍后重试或手动更新。
- **v0.4.0 及旧版手动升级**，点击「退出助手」并备份重要数据。将新版 ZIP 解压到临时目录，把新版启动脚本所在文件夹里的**全部内容**复制到旧版启动脚本所在目录，合并文件夹并替换同名文件。保留 `settings.json`、`advanced_queue.json`、`runtime/`、`bin/`、`models/`、`cache/`、`logs/` 和 `output/`。重新启动后按需补齐缺失组件。
- 通过 Git 克隆的工作区请使用 Git 更新，内置更新器会避免覆盖本地代码。

### 按需校对和试听

处理结束后可以**直接投送**，无需打开校对面板或逐句确认。每组成功入队后，输入框会自动清空。同一组请同时拖入音视频与字幕，或把文件放到各自的输入框。

1. 在「字幕处理」页的已完成任务，或「投送」页的助手结果包旁点击 **校对与试听**。面板会在当前页面展开。以前生成的标准结果包也可以打开。手动配对的外部文件保持原样。
2. 搜索日语或中文，或点「下一处待校对」查看对齐器建议试听的句子。选择词语后可试听单词或整句、慢放和循环。歌曲模式保留人声缓存时可在分离人声与原声间切换。
3. 拖动波形上的两条标线，或输入以秒为单位的起止时间。时间不能与相邻词重叠。可修改选中词的文字和对应中文，撤销改动，或勾选「已校对」。校对标记不影响投送。
4. 点击 **保存校对** 会更新结果目录中的 `日语逐词.json`、`日语.srt`、已有的 `中文.srt` 和 `material.json`。首次保存会创建相应的 `.bak` 备份，保留输入文件和原始 SRT。正在投送时请先停止投送再保存。未保存的修改不会发送到手机。

从 0.4.0 开始，新任务不再生成单独的试听 HTML。历史 HTML 文件仍保留打开时所用的旧数据，继续编辑请从软件的结果列表进入。

长音频会通过 FFmpeg 分块解码到本地缓存。歌曲模式每次处理 30 秒，两侧最多各带 2 秒上下文。对齐时只读取当前句需要的音频区间。首次准备和重装模型时需要足够的临时空间，验证通过后再替换旧文件。

---

<a id="subtitles"></a>

## 📝 常见字幕格式示例

<details>
<summary>点击展开：单语 SRT、双语 LRC（成对时间戳）、双语 SRT 两种写法示例</summary>

1. **单语 SRT**（选“日语 / 中文分开”分别拖入，或只对齐日语）：
   ```srt
   1
   00:00:01,200 --> 00:00:04,500
   君と見た景色を覚えている
   ```

2. **双语 LRC(推荐)**（要求每句原文与中文用**完全相同的时间戳**成对出现，原文在前、中文在后）：
   ```lrc
   [00:01.20] 君と見た景色を覚えている
   [00:01.20] 我还记得和你一起看过的风景
   ```
   **可以寻找一下github中其他仓库，有下载成这个格式的项目**

3. **双语 SRT**（支持以下两种常见格式，均须原文在前、中文在后）：
   - **单条两行**：
     ```srt
     1
     00:00:01,200 --> 00:00:04,500
     君と見た景色を覚えている
     我还记得和你一起看过的风景
     ```
   - **同时间两条**：
     ```srt
     1
     00:00:01,200 --> 00:00:04,500
     君と見た景色を覚えている

     2
     00:00:01,200 --> 00:00:04,500
     我还记得和你一起看过的风景
     ```

</details>

---

<a id="faq"></a>

## ❓ 常见问题

**Q：手机端搜不到电脑上的“Miraa助手”？**
> 1. 确认手机和电脑在同一个局域网 Wi-Fi 下（不要开路由器访客/AP 隔离）。
> 2. 到 **高级 → 投送网络** 看一下选中的 IP：如果默认选中了 `198.18.x.x`（Clash 等代理的虚拟网卡）或虚拟机网卡，请切换成 `192.168.x.x` 这类真实 Wi-Fi 地址。
> 3. 首次开投送时，Windows 防火墙弹窗请允许在“专用网络”放行。

**Q：提示 DLL 加载失败或依赖自检未通过？**
> 程序会在目标 Python 里实际执行 `import` 自检。如果 `torch` 或 `ctranslate2` 报缺少 DLL，通常是因为当前系统缺少微软 **VC++ 运行库（Visual C++ Redistributable x64）**，装完后在 **高级 → 初始化与环境检查** 点一次 **重新检测** 或重装对应运行库即可。

**Q：安装 PyTorch 等依赖时，为什么有时只显示正在下载的文件？**
> 修复版安装器使用 pip 一次完成解析、下载和安装。依赖总量尚未确定时，界面显示当前包名和可取得的传输数据。已知总量的模型下载仍显示百分比。
>
> 普通 Python 依赖安装期间，只要 pip 仍有新进度或本次下载的临时文件仍在增长，就不会因累计时长而被中断。连续 10 分钟没有进展，或 pip 返回失败时，助手会按下载源配置尝试下一个镜像。单次网络请求仍有独立的超时和重试机制。手动取消会停止安装。重试时会重新检查缺失项，并允许 pip 复用有效缓存。

**Q：自动对齐完了，但有几句歌词的词时间还是飘了一点？**
> 在已完成的任务或“投送”列表里点「校对与试听」，选中词语，拖动波形标线后试听，确认后点「保存校对」。下次投送会自动读取保存的结果。



---

## 开发与回归测试

在仓库根目录使用 Python 3.11 运行 `python -m unittest discover -v`。核心测试使用临时目录、模拟下载和模拟对齐，无需权重。音频测试需要 NumPy、SoundFile 和 PATH 中的 FFmpeg。浏览器测试使用无头 Chromium，默认跳过。要启用全部测试，在独立的测试环境中运行以下 PowerShell 命令。

```powershell
python -m pip install numpy soundfile playwright
python -m playwright install chromium
$env:MIRAA_BROWSER_TESTS = "1"
python -m unittest discover -v
```

如已安装 Chromium，可用环境变量 `MIRAA_CHROMIUM` 指向可执行文件并省略浏览器安装步骤。

### 发布新版本

1. 修改 `engine/__init__.py` 中的三段式 `VERSION`，例如 `0.4.2`。可选写入 `releases/v0.4.2.md` 作为发行说明。新增程序文件时同步维护 `app_update.py` 的 `PROGRAM_FILES`。
2. 本地执行 `python -m scripts.build_release --tag v0.4.2`，在 `dist/` 中检查便携包和 SHA-256 校验文件。标签与程序版本不匹配时构建会中止。
3. 将修改提交并合入 `main`，在对应的提交上运行 `git tag v0.4.2` 和 `git push origin v0.4.2`。
4. [GitHub Actions](https://github.com/MaYeah233/Miraa-Assistant/actions/workflows/release.yml) 在 Windows 和 Linux 上测试，通过后自动创建带 ZIP 和校验文件的 Release 草稿。没有手写说明时，使用 GitHub 自动生成的说明。
5. 在 [Releases](https://github.com/MaYeah233/Miraa-Assistant/releases) 核对附件与说明，发布正式版并设为 Latest。保持附件名 `Miraa-Assistant-win-x64.zip` 不变，顶部按钮和软件内更新会跟随正式版。

---

<a id="disclaimer"></a>

## 🙏 致谢与协议

感谢以下开源项目与国内公共镜像站让纯本地运行成为可能：
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) · [CTranslate2](https://github.com/OpenNMT/CTranslate2) · [stable-ts](https://github.com/jianfch/stable-ts) · [Demucs](https://github.com/facebookresearch/demucs) · [PyTorch](https://pytorch.org/) · [TorchAudio](https://pytorch.org/audio/) · [FFmpeg](https://ffmpeg.org/) · [PyCryptodome](https://www.pycryptodome.org/) · [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) · [ifaddr](https://github.com/pydron/ifaddr) · 清华大学 TUNA · 中科大 USTC · 阿里云开源镜像 · 魔搭 ModelScope · HF-Mirror。

- 本项目自身源码基于 **[MIT License](LICENSE)** 开源；所用第三方运行库与模型权重分别遵循其各自原开源协议。
- 再次提醒：本工具为非官方第三方辅助项目，与 Miraa 官方无任何关联，仅限个人学习与合法自有素材管理使用，下载后请在 24 小时内删除。

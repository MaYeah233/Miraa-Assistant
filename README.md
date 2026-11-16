<div align="center">

<img src="web/icon.png" width="96" height="96" alt="Miraa 助手图标" />

# Miraa 助手

**给 Miraa App 用的本地字幕制作 & 局域网无线投送小工具**

<p>
  <img src="https://img.shields.io/badge/系统-Windows%2010%2F11%20x64-4b673b?style=flat-square" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/Python-3.11-4b673b?style=flat-square" alt="Python 3.11" />
  <img src="https://img.shields.io/badge/推理模式-CPU-6b7c59?style=flat-square" alt="CPU 推理" />
</p>

把电脑上的日语视频与字幕对齐成**逐词时间轴**，或者直接把电脑上的视频和现成字幕通过局域网传给手机端 Miraa。

[功能介绍](#features) ｜ [界面预览](#screenshots) ｜ [快速开始](#quickstart) ｜ [字幕格式](#subtitles) ｜ [常见问题](#faq) ｜ [声明与协议](#disclaimer)

</div>

> [!IMPORTANT]
> **使用前说明（开始前必看）**
> - **素材自备（版权说明）**：为规避版权问题，本工具不提供也不内置任何视频、音频或歌词字幕文件，音视频与歌词素材均需自行准备。
> - **占用约 3 GB**：如果你要制作日语逐词字幕，初始化补全全套依赖与大模型后，程序文件夹本身大概会占用 **3 GB 左右**（Whisper `medium` 约 1.43 GB + HTDemucs 约 80 MB + PyTorch 等运行库 + FFmpeg）；算上解码音频缓存和输出目录里的视频副本，建议所在分区提前预留 **5 GB 以上**可用空间。
> - **只投送不占大空间**：如果电脑上已经有现成的 `日语逐词.json`，只用来“往手机投送”，初始化时选 **仅装投送必需项**，只需几 MB 基础通信库和 FFmpeg，不用下载大模型。
> - **纯 CPU 推理**：目前所有语音对齐和人声分离都跑在 **CPU** 上（不包含独显/核显 GPU 加速），建议使用 16 GB 及以上内存。
> - **开发与非官方声明**：本项目为借助 **Codex** 辅助开发编写的第三方工具，与 Miraa 官方无关；仅供个人学习交流，请在下载后 **24 小时内** 删除。

---

<a id="features"></a>

## ✨ 能做什么

- **制作日语逐词字幕 + 中文同步**：拖入视频/音频和双语或单语字幕，自动完成音频解码、人声分离（可选）、日语逐词对齐，并把中文字幕时间同步成逐句对应。
- **浏览网页试听微调**：每次处理都会顺手在结果目录里生成一个 `试听微调.html`，点开就能对照音视频一个词一个词改起止时间，改完导出新 JSON，下次也能再导回继续改。
- **局域网直传手机端 Miraa**：兼容 Miraa 1.15.2 投送协议，同一 Wi-Fi 下手机打开「＋ → Miraa 投送」就能选中电脑并下载视频、逐词 JSON、中文字幕和封面，不用插数据线。
- **源码包轻量、国内可直连安装**：仓库源码只有几百 KB，不塞大体积运行库。首次双击 `.bat` 自动拉取约 10 MB 的最小 Python 3.11 环境，再通过图形向导按需从国内镜像下载模型与运行库。

```mermaid
flowchart LR
    A["视频 / 音频 + 字幕"] --> B["人声分离 · HTDemucs (可选)"]
    B --> C["日语逐词对齐 · Faster-Whisper"]
    C --> D["结果包 (output/) + 试听微调.html"]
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
      <sub><b>试听微调.html</b>：离线点击每个词微调边界，支持导入已有 JSON</sub>
    </td>
  </tr>
</table>
</div>

---

<a id="quickstart"></a>

## 🚀 快速开始

### 方式 A：下载源码直接双击启动（推荐）

1. 下载本仓库（右上角 `Code → Download ZIP` 解压，或 `git clone` 到磁盘剩余空间充足的目录，例如 `D:\MiraaAssistant`）。
2. 双击运行 **`启动Miraa助手.bat`**。
   - 第一次打开时如果目录里没有 `runtime\`，会自动从国内镜像下载约 **10 MB** 的 Python 3.11.9 嵌入式环境并装好 `pip`（遇到杀软/防火墙提示请放行）。
3. 浏览器会自动打开 `http://127.0.0.1:18765`，弹出 **初始化向导** ：
   - **第 1 步**：看一眼当前缺什么（此时只是检查报告）。
   - **第 2 步**：确认 FFmpeg（电脑上原本装过的话一般会自动找到；没有也没关系，下一步可一起下载）。
   - **第 3 步**：选国内下载源——
     - 只用来传现成视频给手机：**点「仅装投送必需项」**；
     - 要把新视频和新字幕做成逐词包：**点「一键安装缺失项」**（完整大约需下载并占用 **3 GB** 空间）。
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

**Q：自动对齐完了，但有几句歌词的词时间还是飘了一点？**
> 打开对应结果文件夹里的 `试听微调.html`，点选中不准的词、按播放位置微调起止时间后点「下载修正版 JSON」，覆盖结果目录里的 `日语逐词.json` 后去「投送」页重传就行。如果之后还想接着上次的修订继续改，记得先点试听页右上角的 **导入已有 JSON**。



---

<a id="disclaimer"></a>

## 🙏 致谢与协议

感谢以下开源项目与国内公共镜像站让纯本地运行成为可能：
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) · [CTranslate2](https://github.com/OpenNMT/CTranslate2) · [stable-ts](https://github.com/jianfch/stable-ts) · [Demucs](https://github.com/facebookresearch/demucs) · [PyTorch](https://pytorch.org/) · [TorchAudio](https://pytorch.org/audio/) · [FFmpeg](https://ffmpeg.org/) · [PyCryptodome](https://www.pycryptodome.org/) · [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) · [ifaddr](https://github.com/pydron/ifaddr) · 清华大学 TUNA · 中科大 USTC · 阿里云开源镜像 · 魔搭 ModelScope · HF-Mirror。

- 本项目自身源码基于 **[MIT License](LICENSE)** 开源；所用第三方运行库与模型权重分别遵循其各自原开源协议。
- 再次提醒：本工具为非官方第三方辅助项目，与 Miraa 官方无任何关联，仅限个人学习与合法自有素材管理使用，下载后请在 24 小时内删除。
<div align="center">

<img src="web/icon.png" width="84" height="84" alt="Miraa 助手图标" />

# Miraa 助手

把日语音视频和字幕对齐到每个词，同步中文译文，再通过局域网投送到手机上的 Miraa。

[![下载 Windows x64 便携版](https://img.shields.io/badge/下载最新版-Windows%20x64-4b673b?style=for-the-badge&logo=windows)](https://github.com/MaYeah233/Miraa-Assistant/releases/latest/download/Miraa-Assistant-win-x64.zip)

[历史版本](https://github.com/MaYeah233/Miraa-Assistant/releases) · [快速开始](#quickstart) · [字幕格式](#subtitles) · [更新](#updates) · [常见问题](#faq)

</div>

<a id="quickstart"></a>

## 快速开始

适用于 **Windows 10 / 11 x64**。完整安装约占 **3 GB**，建议至少预留 **5 GB**，另为音视频副本和缓存留出空间。日语逐词对齐使用本地 **faster-whisper medium**，在 CPU 上运行。

1. **安装**　解压 [Windows 便携包](https://github.com/MaYeah233/Miraa-Assistant/releases/latest/download/Miraa-Assistant-win-x64.zip)，双击 `启动Miraa助手.bat`。包内已含 Python 和 pip，可离线打开初始化页面。联网后点击「安装缺失项」。
2. **字幕处理**　拖入音视频和对应字幕，点击「开始处理」。多组素材可逐组加入批量队列。歌曲可分离人声，对话直接使用原声。结果保存在 `output/`。
3. **投送**　电脑和手机连到同一局域网。在「投送」勾选素材，点击「投送勾选的素材」，再在手机 Miraa 打开「＋ → Miraa 投送」接收。

<p align="center">
  <a href="assets/ui-setup.png"><img src="assets/ui-setup.png" width="32%" alt="初始化设置列出缺失组件，右下角可安装缺失项" /></a>
  <a href="assets/ui-process.png"><img src="assets/ui-process.png" width="32%" alt="字幕处理示例，分别选择音频、日语字幕和中文字幕" /></a>
  <a href="assets/ui-transfer.png"><img src="assets/ui-transfer.png" width="32%" alt="投送示例，勾选处理好的素材后点击投送勾选的素材" /></a>
</p>

### 试听与校对（可选）

在「试听」页选择处理好的素材，也可以从已完成任务或投送列表点击「试听」。

[![Miraa 助手试听与校对界面，日语字幕逐词高亮，下方显示中文译文，右侧可拖动波形标线](assets/ui-listen.png)](assets/ui-listen.png)

- **跟读**　播放视频或音频时，逐词字幕随进度高亮。点击一句从该句播放，可切换倍速、单句循环。左上角「返回」回到素材列表。
- **校对**　点右上角「校对」，选词或整句试听。拖动波形标线调整起止时间，或修改日语词语和中文译文。点击「保存校对」后，投送会使用新字幕。首次保存会备份原结果。

<a id="subtitles"></a>

## 字幕格式

| 素材 | 要求 |
| --- | --- |
| 日语字幕 | 支持 SRT 或 LRC。另有中文字幕时，两份文件的句数和顺序要一致 |
| 双语 SRT | 每条日语在上、中文在下，或两条字幕使用相同的起止时间 |
| 双语 LRC | 日语在前、中文在后，每对使用相同的时间戳 |

<a id="updates"></a>

## 更新

在「高级 → 软件更新」检查版本。保存修改、等待处理结束并停止投送后，点「下载并重启」。更新期间请保持启动窗口和网页打开。

**手动更新**（含从 v0.4.1、v0.4.2 升级）时，退出助手并备份数据。下载 `Miraa-Assistant-update-win-x64.zip`，解压后覆盖同名程序文件。更新包只含程序文件，保留已有的 `runtime/`、设置、模型和处理结果。源码用户请用 Git 更新。

<a id="faq"></a>

## 常见问题

- **手机搜不到电脑**　检查设备是否处于同一局域网，在「高级 → 投送网络」选择实际联网的网卡，确认 Windows 防火墙允许助手访问专用网络。
- **依赖安装失败**　在「高级 → 初始化与环境检查」重新检测，按提示补装缺失组件或切换下载源。若提示缺少 DLL，检查 Microsoft Visual C++ x64 运行库。

## 致谢与协议

[faster-whisper](https://github.com/SYSTRAN/faster-whisper) · [CTranslate2](https://github.com/OpenNMT/CTranslate2) · [stable-ts](https://github.com/jianfch/stable-ts) · [Demucs](https://github.com/facebookresearch/demucs) · [PyTorch](https://pytorch.org/) · [TorchAudio](https://pytorch.org/audio/) · [FFmpeg](https://ffmpeg.org/) · [PyCryptodome](https://www.pycryptodome.org/) · [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) · [ifaddr](https://github.com/pydron/ifaddr) · 清华大学 TUNA · 中科大 USTC · 阿里云开源镜像 · 魔搭 ModelScope · HF-Mirror。

本项目采用 [MIT 许可](LICENSE)，第三方运行库和模型遵循各自许可。Miraa 助手与 Miraa 官方无关，仅供个人学习交流。请自备有权使用的素材，下载后请在 24 小时内删除本工具。

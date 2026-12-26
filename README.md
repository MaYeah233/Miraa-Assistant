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

1. **安装**　完整解压便携包，双击 `启动Miraa助手.bat`。首次启动需要联网。网页打开后，按提示安装全部缺失组件。v0.4.1 便携版需先点两次「下一步」。
2. **处理**　在「字幕处理」拖入音视频和对应字幕。歌曲可分离人声，对话直接使用原声。多组素材分别加入队列后，点击「开始处理」。结果保存在 `output/`。
3. **投送**　电脑和手机连到同一局域网。在「投送」勾选已处理的素材，点击「投送勾选的素材」，再在手机 Miraa 打开「＋ → Miraa 投送」接收。

### 试听与校对（可选）

当前源码的「试听」页与投送共用结果目录。点素材旁的「试听」进入播放器，也可以从已完成任务或投送列表直接打开。v0.4.1 便携版仍使用原来的「校对与试听」面板。

- **跟读**　播放视频或音频时，逐词字幕随进度高亮。点击一句从该句播放，可切换倍速、单句循环。左上角「返回」回到素材列表。
- **校对**　点右上角「校对」，选词或整句试听，拖动波形标线调整起止时间，也可修改日语词语和中文译文。点「保存校对」后，投送会使用新字幕。首次保存会备份原结果。

<a id="subtitles"></a>

## 字幕格式

| 素材 | 要求 |
| --- | --- |
| 日语字幕 | 支持 SRT 或 LRC。另有中文字幕时，两份文件的句数和顺序要一致 |
| 双语 SRT | 每条日语在上、中文在下，或两条字幕使用相同的起止时间 |
| 双语 LRC | 日语在前、中文在后，每对使用相同的时间戳 |

<a id="updates"></a>

## 更新

v0.4.1 及以上便携版可在「高级 → 软件更新」检查版本。保存修改、等待处理结束并停止投送后，点「下载并重启」。更新期间请保持启动窗口和网页打开。

手动更新时，退出助手并备份数据，将新版解压后覆盖同名程序文件。保留 `settings.json`、`advanced_queue.json` 和 `runtime/`、`bin/`、`models/`、`cache/`、`logs/`、`output/`。源码用户请用 Git 更新。

<a id="faq"></a>

## 常见问题

- **手机搜不到电脑**　检查设备是否处于同一局域网，在「高级 → 投送网络」选择实际联网的网卡，确认 Windows 防火墙允许助手访问专用网络。
- **依赖安装失败**　在「高级 → 初始化与环境检查」重新检测，按提示补装缺失组件或切换下载源。若提示缺少 DLL，检查 Microsoft Visual C++ x64 运行库。

## 致谢与协议

[faster-whisper](https://github.com/SYSTRAN/faster-whisper) · [CTranslate2](https://github.com/OpenNMT/CTranslate2) · [stable-ts](https://github.com/jianfch/stable-ts) · [Demucs](https://github.com/facebookresearch/demucs) · [PyTorch](https://pytorch.org/) · [TorchAudio](https://pytorch.org/audio/) · [FFmpeg](https://ffmpeg.org/) · [PyCryptodome](https://www.pycryptodome.org/) · [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) · [ifaddr](https://github.com/pydron/ifaddr) · 清华大学 TUNA · 中科大 USTC · 阿里云开源镜像 · 魔搭 ModelScope · HF-Mirror。

本项目采用 [MIT 许可](LICENSE)，第三方运行库和模型遵循各自许可。Miraa 助手与 Miraa 官方无关，仅供个人学习交流。请自备有权使用的素材，下载后请在 24 小时内删除本工具。

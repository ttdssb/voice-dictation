# Voice Dictation — Windows 本地 GPU 极速 AI 语音输入

专为 Windows 10/11 打造的本地高精度 AI 语音输入工具，融合 **Apple / Linear 哑光黑曜石（Matte-Obsidian）极简 UI**、NVIDIA CUDA 亚秒级本地语音识别、**手动按住说话 / 自感应连续输入** 双模式，以及 **Windows UI Automation 输入框焦点保护**。

---

## 核心特性

- **多引擎本地 GPU 高精度识别**：
  - **`Fun-ASR-Nano-2512`（默认推荐）**：CUDA `bfloat16` + `StaticCache` / `CUDAGraph` 加速，中英混合编程与日常对话实测亚秒级（~350 ms）响应，同音字纠错与标点表现极佳。
  - **`Qwen3-ASR-1.7B`（旗舰精度）**：更高准确度，适合长句和复杂专业表达。
  - **`Whisper large-v3-turbo`（轻量极速）**：基于 `faster-whisper` / `CTranslate2` 的轻量备选引擎。
- **中文标点、简体规范与术语优化**：内置 `OpenCC (t2s)` 强制输出简体中文、温和句首口语词清洗、常见编程/AI 英文术语大小写与误听纠错（支持自定义 `custom_terms`），并可选接 OpenAI 兼容 LLM API 做轻量润色。
- **双模式随时切换**：
  - **手动触发模式（默认）**：按住 `Right Alt` 说话、松开自动粘贴上屏，按 `Esc` 立即取消；平时完全静默不占用麦克风。
  - **自感应模式（Auto-Sense）**：基于 Silero VAD ONNX 低功耗人声检测（忽略键盘敲击与环境底噪，保留 350 ms 开头防吞字），开口即录、停顿后自动识别上屏；按 `F9`、单击托盘图标或在控制面板一键开关。
- **输入框焦点保护（默认开启）**：结合 Win32 光标检测与纯 `ctypes` Windows UI Automation（~1.5 ms，零焦点干扰），默认仅在光标确实位于输入框/编辑器/聊天框/终端内时才触发识别与输入，停留在桌面、视频播放器或普通按钮上时绝不误触。
- **极简哑光黑曜石 UI（绝不抢焦点）**：
  - **Dynamic-Island 悬浮胶囊 HUD**：`WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_TOPMOST` 双重保护，60fps 阻尼音量波形，完全不打断 VS Code、微信、浏览器或终端的当前焦点。
  - **紧凑控制面板 + 系统托盘**：原生 Win11 暗色标题栏，一站式切换自感应/焦点保护/模型/麦克风/热键，实时显示麦克风音量条与最近识别结果（含延迟毫秒与一键复制）；关闭窗口自动最小化到托盘继续运行。
- **剪贴板无痕恢复**：通过 Win32 `CF_UNICODETEXT` + 原子 `SendInput Ctrl+V` 极速上屏，随后在剪贴板未被外部改动的前提下自动还原原有剪贴板文本。

---

## 环境要求

- **操作系统**：Windows 10 / 11 (64-bit)
- **显卡**：NVIDIA GPU（推荐支持 CUDA 的 RTX 系列显卡，8 GB 显存可流畅运行默认模型）
- **工具链**：Python `3.12` 与 [`uv`](https://docs.astral.sh/uv/) 包管理器

---

## 快速安装与启动

### 1. 克隆项目并安装依赖

```powershell
git clone https://github.com/ttdssb/voice-dictation.git
cd voice-dictation
uv sync --python 3.12
```

### 2. 初始化配置（可选）

程序首次启动时会自动生成 `config.json`；您也可以先复制模板再按需修改：

```powershell
Copy-Item config.example.json config.json
```

> **模型缓存目录**：如需自定义模型缓存位置（避免占用系统盘），可设置环境变量 `HF_HOME`、`MODELSCOPE_CACHE`、`TORCH_HOME` 与 `HF_ENDPOINT`（国内网络可使用 `https://hf-mirror.com`）；未设置时程序会自动回退到项目内的 `.cache/` 目录。

### 3. 启动程序

- **日常静默启动（推荐，无命令行黑框）**：
  直接双击 [`start_voice_dictation.vbs`](start_voice_dictation.vbs)，或运行：
  ```powershell
  .\.venv\Scripts\pythonw.exe -m voice_dictation
  ```
- **调试模式启动（显示控制台日志，报错时暂停）**：
  双击或在终端运行 [`start_voice_dictation.bat`](start_voice_dictation.bat)。

首次启动会自动下载默认识别模型到本地缓存并完成 GPU 预热；之后启动只需数秒即可就绪。

---

## 使用方式

### 手动按住说话（Push-to-Talk）

| 操作 | 说明 |
| --- | --- |
| **按住 `Right Alt`（右 Alt）** | 开始录音，屏幕底部显示无焦点悬浮胶囊与实时音量条 |
| **松开 `Right Alt`** | 立即本地 GPU 识别并自动粘贴到当前光标处 |
| **录音时按 `Esc`** | 取消本次录音，松开快捷键后不触发识别 |

> 底层 `WH_KEYBOARD_LL` 钩子精准区分左右修饰键（仅拦截 `VK_RMENU`），绝不影响 `Left Alt`、`Left Ctrl` 等正常快捷键，也不会误触发软件菜单栏。

### 自感应模式（Auto-Sense）

通过以下任意方式即可实时开启或关闭自感应模式：
- 按全局快捷键 **`F9`**（可在 `config.json` 中修改或禁用）
- **单击**系统托盘图标
- 在**控制面板**或托盘右键菜单中切换 **「自感应模式」**

> **双击**系统托盘图标或点击右键菜单 **「打开控制面板」** 可随时呼出主控制窗口；点击窗口关闭按钮会隐藏至托盘继续后台运行。

---

## 自定义配置（`config.json`）

常用配置项请参考 [`config.example.json`](config.example.json)：

```json
{
  "hotkey": "right_alt",
  "auto_sense_enabled": false,
  "auto_sense_toggle_hotkey": "f9",
  "require_input_focus": true,
  "vad_silence_s": 1.0,
  "mic_device": null,
  "model_name": "fun-asr-nano",
  "compute_type": "bfloat16",
  "language": "zh",
  "enable_local_clean": true,
  "enable_llm_polish": false,
  "llm_base_url": "",
  "llm_api_key": "",
  "llm_model": "gpt-4o-mini",
  "llm_timeout": 5.0,
  "restore_clipboard": true,
  "custom_terms": [
    "Python",
    "PyTorch",
    "CUDA",
    "VS Code",
    "GitHub",
    "FastAPI",
    "Docker"
  ]
}
```

- **`custom_terms`**：添加个人高频项目名、框架名或英文缩写，提升中英混输与大小写纠错准确率。
- **`auto_sense_toggle_hotkey`**：默认为 `"f9"`；如果 IDE 调试需保留 `F9` 打断点，可改为 `"f10"`、`"f12"`、`"scroll_lock"`、`"pause"`，或设为 `""` 禁用。
- **`vad_silence_s`**：自感应模式下停顿多久触发上屏（默认 `1.0` 秒）。
- **可选 LLM API 润色**：填入任意 OpenAI 兼容接口的 `llm_base_url`、`llm_api_key`、`llm_model` 并开启 `enable_llm_polish`；网络超时或异常时会自动回退至本地识别文本，绝不丢字。

---

## 隐私与安全

- **默认 100% 本地离线推理**：麦克风采集、Silero VAD 语音检测、GPU 语音识别与本地文本后处理均在本机完成，音频数据不会上传到任何第三方服务器。
- **可选云端润色显式关闭**：`enable_llm_polish` 默认为 `false`，仅在您主动填写接口地址与密钥并手动开启后，才会向指定端点发送识别后的纯文本。
- **本地敏感文件隔离**：`config.json`（可能包含您的 `llm_api_key` 与本机设备编号）与 `logs/` 运行日志均已加入 `.gitignore`，不会进入版本控制。

---

## 常见问题

1. **提示「请先点击输入框」或自感应不触发？**
   这是「输入框焦点保护」在避免非输入区误触。请先点击目标编辑器/聊天框；若个别自绘软件未暴露标准 UI Automation 文本控件，可在控制面板或托盘菜单临时关闭「仅在输入框内触发」。
2. **无法向“以管理员身份运行”的窗口自动粘贴？**
   受 Windows UIPI 安全机制限制，普通权限进程无法向管理员窗口发送 `SendInput` 按键；如需在管理员终端/编辑器内使用，请以管理员权限启动本程序。
3. **说话无反应或识别异常？**
   请检查控制面板中的「麦克风」选择与 Windows 麦克风隐私权限，并运行 `start_voice_dictation.bat` 或查看 `logs/app.log` 排查日志。

---

## License

本项目基于 [MIT License](LICENSE) 开源。

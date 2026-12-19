# Neo TTS

> 基于 GPT-SoVITS 的段级可编辑语音合成工作站

**长篇配音生成后，改一句话，无需重新生成整篇音频。**

Neo TTS 将原稿中的每一段文字与对应的音频关联起来。试听时，你可以直接在正文中改词、增删句子，或单独调整某一段的音色、语速和前后停顿。

点击「重新生成」后，Neo TTS 会自动判断哪些语音段受到影响，只重新生成这些段落，保留其余音频原有的声音和语气。系统还会处理新旧音频之间的衔接，无需手动剪辑和拼接。

<a href="https://www.bilibili.com/video/BV13Pd6BMEWh"><img src="https://img.shields.io/static/v1?label=%20&message=%E6%BC%94%E7%A4%BA%E8%A7%86%E9%A2%91&color=F37697&style=flat&logo=bilibili&logoColor=white&logoWidth=20" height="36" alt="演示视频"></a>

![Version](https://img.shields.io/badge/version-v0.2.5-2563EB)
![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)
![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![Vue](https://img.shields.io/badge/Vue-3.5+-4FC08D?logo=vue.js&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![GPT-SoVITS](https://img.shields.io/badge/GPT--SoVITS-v2%20%2F%20v2Pro%20%2F%20v2ProPlus-8A2BE2)

<p align="center">
  <img src="assets/main1.png" width="100%" alt="Neo TTS 工作区" />
</p>

## 核心功能

### 工程与编辑

- **工程管理**：从启动台新建、打开或继续最近的工程，支持保存为 `.neo` 文件和从检查点恢复工作区。
- **段级编辑**：直接修改正文，插入、删除或重排语音段，支持撤销本地编辑。
- **局部重新生成**：集中修改多处文本和参数，再一次生成受影响的部分。工作区会标出待重新生成的段落。
- **播放与导出**：按正文定位试听，跟随播放进度高亮当前段，导出音频时可同时生成 SRT 字幕。

### 音色与合成

- **模型库与预设**：导入 GPT 和 SoVITS 权重，为同一模型保存多组参考音频、参考文本和生成参数。
- **多音色混合**：先为整个工程选择默认模型和预设，再为角色对白单独指定音色或调整语速、采样参数。
- **段间衔接**：逐处调整停顿时长，支持零停顿。相邻段模型兼容时可使用 Latent Overlap 改善衔接。
- **多语言处理**：支持中文、日文、英文及混合文本。
- **推理加速**：支持后台预加载模型、复用参考音频特征，并在适用的设备和配置下使用半精度推理与静态 KV 缓存。
- **偏好设置**：在设置中心调整启动加载行为、工程目录与命名、文本切分规则和导出文件名。

## 系统要求

| 使用方式 | 环境要求 |
| --- | --- |
| Windows 整合包 | Windows 10 / 11，使用包内运行环境，无需另装 Python 或 Node.js |
| 源码运行 | Python 3.11、[uv](https://docs.astral.sh/uv/)、Node.js（建议 22 LTS）和 npm |
| GPU 加速 | NVIDIA 显卡及兼容的驱动；源码默认安装 PyTorch 2.7.1 的 CUDA 12.8 版本 |

没有可用的 NVIDIA 显卡时，可切换为 CPU 推理。CPU 推理通常较慢，建议先用短文本试音。

## 快速开始

### 启动整合包

将整合包完整解压到可写目录，保留包内目录结构，双击 `NeoTTS.exe`。首次使用时，如果模型库中已有可用模型和预设，可以直接新建工程。

### 导入自己的音色

1. 打开「模型库」，点击「导入模型」。
2. 选择配套的 GPT 权重（`.ckpt`）和 SoVITS 权重（`.pth`）。
3. 选择参考音频，填写与录音一致的参考文本并确认语言。导入后，应用会为模型创建默认预设。

同一套权重可以搭配不同的参考录音。例如，为同一个角色分别建立平静和激动两组预设，编辑对白时切换预设即可，无需重复导入权重。

### 从文本到音频

1. **准备工程**：新建工程，在「文本输入」页粘贴或导入稿件。已有工程可从最近工程列表或 `.neo` 文件打开。
2. **检查切分**：选择文本语言，对照切分预览检查句子边界。选择默认模型和预设，按需调整全局参数。
3. **首次生成**：点击「开始生成」，应用会进入工作区并启动生成。可在工作区查看各阶段进度。
4. **试听与修改**：点击正文定位试听，修改读错的句子，或选中语音段调整音色、语速和段间停顿。提交修改后，点击「重新生成」。
5. **保存与导出**：保存 `.neo` 工程以便继续编辑。确认没有未提交的修改或待生成的语音段后，打开「导出」，选择输出目录，按需勾选「导出 SRT 字幕」。

>**保存工程与导出音频是两件事。** 工程记录编辑状态、模型绑定和预设快照。迁移到另一台电脑时，请同时保留对应的模型权重和参考素材。如果打开工程时提示资源缺失或进入只读状态，请先恢复所需资源，或按提示重新指定模型。

## 本地开发部署

以下命令在 Windows PowerShell 中执行，起始目录为仓库根目录。这里只启动后端和 Web 前端，无需构建 Electron 桌面应用。

### 1. 安装依赖

```powershell
uv sync --group dev
npm ci --prefix frontend
```

### 2. 准备推理资源

源码模式默认从仓库根目录下的 `pretrained_models` 读取公共资源。请按以下结构放置模型文件，模型目录内保留原有的配置、词表及权重。

```text
pretrained_models/
├── chinese-hubert-base/
├── chinese-roberta-wwm-ext-large/
├── fast_langdetect/
│   └── lid.176.bin
├── sv/
│   └── pretrained_eres2netv2w24s4ep4.ckpt
└── g2pw/
    └── G2PWModel/
```

`fast_langdetect` 用于语言检测，`sv` 提供说话人特征模型。G2PW 不可用时，中文注音可回退到 pypinyin。公共资源与音色权重分开管理，启动后再通过[模型库导入音色](#导入自己的音色)。

### 3. 启动服务

选择以下一种方式运行，不要同时启动多个入口。

```powershell
# 默认设备配置
.\start_dev.bat

# 或强制使用 CPU 和 float32
.\start.bat
```

如需通过 Go 启动器管理开发服务，请安装 Go 1.25.7 或更高版本，在仓库根目录执行：

```powershell
Set-Location launcher
go run ./cmd/launcher --runtime-mode dev --frontend-mode web
```

启动器的项目配置可参考 [config/launch.json.example](config/launch.json.example)，本地配置保存为 `config/launch.json`。

### 4. 访问页面

- Web 前端：<http://localhost:5175>
- 后端 API 文档：<http://127.0.0.1:18600/docs>

## 技术架构

![Neo TTS 技术架构示意图](assets/pic2.jpeg)

### 工作流程

工程启动台（`/projects`）负责新建和打开工程。文本输入页（`/text-input`）展示后端返回的切分预览，模型库（`/models`）提供可选的音色与预设。开始生成后，工作区（`/workspace`）负责编辑、试听和导出。

### 局部重新生成如何工作

1. **记录编辑**：工作区用语音段表示正文，用相邻段之间的边记录停顿和衔接策略。编辑器先在本地记录修改，支持撤销，再将一组变更一起提交。
2. **确定影响范围**：后端对比文档快照，检查文本、模型、参考音频、参数和相邻关系。修改一句话时，除了这句话本身，还可能需要重算相邻边界。
3. **生成语音**：独立的 GSV Runtime 预处理文本，复用已加载的模型与参考特征，完成语义生成和音频解码。后端按阶段向前端推送作业进度。
4. **组装时间线**：后端将新生成的音频与可复用的片段组装成音频块（Block），计算每段在时间线上的起止采样点。播放定位、正文高亮和字幕导出共用这份时间信息。

工程保存模型身份和预设快照，使已生成内容可以追溯到当时的配置。重新打开工程时，应用会检查资源是否仍然可用，避免直接用同名但内容不同的权重继续生成。

## 技术栈

| 层 | 技术 |
| --- | --- |
| 桌面应用与启动器 | Electron、Go |
| 前端 | TypeScript、Vue 3、Vite、Element Plus、Nuxt UI |
| 后端 | Python 3.11、FastAPI、Pydantic、Uvicorn、SSE |
| 语音推理 | GPT-SoVITS、PyTorch、CNHubert、BERT |
| 语言处理 | fast_langdetect、G2PW（PyTorch）、pypinyin、pyopenjtalk、g2p_en |

## 开源协议

本项目采用 [Apache-2.0](LICENSE) 协议。版权署名见 [NOTICE](NOTICE)：`Copyright 2026 CommentOut64`。

## 致谢

Neo TTS 的语音合成能力基于 [GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS)。感谢项目作者和社区贡献者。

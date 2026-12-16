# Audio Service (`audio_service`)

`audio_service` 是 Terry Flow 的本地语音生成与编辑子服务（默认监听 `127.0.0.1:8875`），支持由主服务按需自动拉起，并在空闲 5 分钟后自动卸载显存模型。

## 开源推理引擎引用（audio.cpp）

本地 TTS 推理基于开源 C++ 音频推理引擎 **`audio.cpp`**（`audiocpp_server`）：

- **上游仓库**：https://github.com/0xShug0/audio.cpp
- **版权所有**：Copyright 2026 ShugoAI LLC
- **开源协议**：Apache License, Version 2.0（详见根目录 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)）

二进制运行时与模型文件默认不纳入 Git 仓库跟踪（见 `.gitignore`）。

## 安装与目录配置

1. **下载 `audio.cpp` 运行时**：
   从 [0xShug0/audio.cpp Releases](https://github.com/0xShug0/audio.cpp/releases) 下载对应平台发行包（如 Windows CUDA / CPU），将以下内容解压至 `audio_service/engine/`：
   - `audiocpp_server.exe`（或 Linux/macOS 下的 `audiocpp_server`）
   - 运行时动态库（`*.dll`）
   - `LICENSE`
   - `model_specs/`
2. **准备 GGUF 模型**：
   将支持的模型文件（`breeze-tts-2-q8*.gguf`、`qwen3-tts*voicedesign*q8*.gguf`）放入 `audio_service/models/`。
3. **可选自定义路径**：
   - 在 `config.json` 的 `audio_service` 中配置 `models_dir` 或 `engine_bin`（也可在 Terry Flow 控制台「设置 → 子服务」中修改「语音模型目录」）。
   - 或通过环境变量 `AUDIO_MODELS_DIR`、`AUDIOCPP_SERVER_PATH` 覆盖。

## 行为特性

- **按需拉起与空闲卸载**：由主服务自动启动，空闲超过 `idle_unload_minutes`（默认 5 分钟）后自动卸载显存。
- **长文本音色锁定**：长文本自动分段时，首段完成即缓存参考音频与文本作为声纹锚点，确保长音频跨段音色一致。
- **内置剪辑器**：支持对生成音频进行 PR 风格波形修剪、变速与变调处理。

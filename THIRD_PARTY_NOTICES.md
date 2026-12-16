# Third-Party Notices

This repository incorporates or integrates with the following open-source third-party software. Prebuilt runtime binaries and model weights are excluded from Git via `.gitignore` and must be obtained from their respective upstream releases.

## audio.cpp (`audiocpp_server`)

- **Project**: `audio.cpp`
- **Repository**: https://github.com/0xShug0/audio.cpp
- **Copyright**: Copyright 2026 ShugoAI LLC
- **License**: Apache License, Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0)
- **Usage in Terry Flow**: `audio_service/` launches the `audiocpp_server` executable (and its runtime shared libraries and `model_specs/`) as a local subprocess to run GGUF text-to-speech inference (including `Breeze TTS 2` and `Qwen3-TTS 1.7B VoiceDesign`).

```text
Copyright 2026 ShugoAI LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
```

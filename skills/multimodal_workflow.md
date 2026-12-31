---
name: multimodal_workflow
description: Orchestrate multiple local AI services (image generation, video generation, TTS audio, STT transcription, translation, custom AI) with the text model as the central brain.
---

# Multimodal Local AI Workflow Orchestration

Use this skill when the user asks you (the text AI brain) to coordinate multiple local AI modalities — such as generating illustrations, videos, voiceover audio (TTS), transcribing audio (STT), translating content, or combining them into a finished deliverable.

## 1. Discover Available Services First
- Call `list_ai_services()` before running a multi-step pipeline so you know exact service IDs, types (`image`, `video`, `tts`, `stt`, `translate`, `custom`), and defaults.
- If a required modality is not configured, tell the user clearly which service type to add in **AI Studio → Services** (`~/.ollama_agent/config.json` -> `ai_services`).

## 2. Standard Brain-Orchestrated Pipeline Pattern
1. **Plan with `todo`**: Break the workflow into concrete artifact steps (e.g., script -> translation -> storyboard images -> voiceover audio -> final assembly).
2. **Generate specialized assets into `outputs/`**:
   - **Image**: `generate_image(prompt="...", output_path="outputs/scene1.png")` — write rich visual prompts in the language the target diffusion model prefers (usually concise English for FLUX/SDXL/Wan).
   - **Video**: `generate_video(prompt="...", output_path="outputs/clip1.mp4", image_path="outputs/scene1.png")` — pass `image_path` for image-to-video consistency.
   - **TTS Audio**: `text_to_speech(text="...", output_path="outputs/narration.mp3")` — split long scripts into clean paragraphs and save numbered clips if needed.
   - **STT**: `speech_to_text(audio_path="input.wav")` — transcribe recordings before summarizing or translating.
   - **Translation**: `translate_text(text="...", target_lang="en")` — translate scripts/subtitles before passing them to downstream generators.
   - **Explicit service switching / custom AI**: `call_ai_service(service="<id>", prompt="...", output_path="...")`.
3. **Post-process & Assemble**:
   - Use `run_python` (PIL/numpy/python-docx) or `run_bash` (ffmpeg if installed) to combine images, audio tracks, subtitles (`.srt`), HTML storyboards, or videos into the final deliverable.
4. **Verify before `finish`**:
   - Confirm every generated file exists on disk with non-zero size (use `read_file` on generated images to visually inspect them if your brain model supports vision!).

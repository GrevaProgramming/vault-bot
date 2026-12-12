#!/usr/bin/env python3
"""
Standalone local transcription CLI for the vault stack.
Uses faster-whisper base.en via the vault's Python interpreter.
"""
import sys
import os

_VAULT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _VAULT_ROOT not in sys.path:
    sys.path.insert(0, _VAULT_ROOT)

from vault_runtime import apply_zero_impact_isolation, set_thread_cap_env


def apply_stealth_priority():
    set_thread_cap_env(2)
    apply_zero_impact_isolation()

def main():
    if len(sys.argv) < 2:
        print("Usage: transcribe_cli.py <audio_path>", file=sys.stderr)
        sys.exit(1)
    if sys.argv[1] in ("-h", "--help"):
        print("Usage: transcribe_cli.py <audio_path>")
        sys.exit(0)
    audio_path = sys.argv[1]
    if not os.path.exists(audio_path):
        print(f"File not found: {audio_path}", file=sys.stderr)
        sys.exit(1)

    # Use faster-whisper base.en (CPU, int8) — same as ingest_preprocessor.py
    import av
    orig_open = av.open
    def safe_open(*args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return orig_open(*args, **kwargs)
    av.open = safe_open
    from faster_whisper import WhisperModel

    # Duration-based VAD: short commands (< 2.0s) get permissive VAD to avoid clipping
    vad_filter = True
    vad_parameters = None
    try:
        with av.open(audio_path) as container:
            stream = container.streams.audio[0]
            duration = float(stream.duration * stream.time_base) if stream.duration else None
            if duration is None and container.duration:
                duration = float(container.duration) / 1_000_000.0
            if duration is not None and duration < 2.0:
                vad_filter = True
                vad_parameters = {"min_silence_duration_ms": 500, "speech_pad_ms": 300}
    except Exception:
        # Fallback: keep default VAD if duration probe fails
        pass

    # Quality-first settings: beam_size=5 (default), VAD filter, no condition-on-previous to reduce hallucinations
    transcribe_kwargs = {
        "beam_size": 5,
        "condition_on_previous_text": False,
    }
    if vad_filter:
        transcribe_kwargs["vad_filter"] = True
        if vad_parameters:
            transcribe_kwargs["vad_parameters"] = vad_parameters

    model = WhisperModel("base.en", device="cpu", compute_type="int8", cpu_threads=2, local_files_only=True)
    segments, info = model.transcribe(audio_path, **transcribe_kwargs)
    transcript = " ".join(seg.text.strip() for seg in segments).strip()

    # Output clean transcript text to stdout
    print(transcript)

if __name__ == "__main__":
    apply_stealth_priority()
    main()

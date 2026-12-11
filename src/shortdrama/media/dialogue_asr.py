"""Optional offline faster-whisper worker; invoked using the local ASR interpreter."""
import json
import sys
import wave


def main():
    from faster_whisper import WhisperModel
    import numpy as np
    audio, model, output = sys.argv[1:]
    recognizer = WhisperModel(model, device="cpu", compute_type="int8", local_files_only=True)
    with wave.open(audio, "rb") as src:
        samples = np.frombuffer(src.readframes(src.getnframes()), dtype="<i2").astype(np.float32) / 32768
    segments, _ = recognizer.transcribe(samples, language="zh", word_timestamps=True, vad_filter=True,
                                        condition_on_previous_text=False, temperature=0)
    result = []
    for s in segments:
        result.append({"text": s.text, "start": s.start, "end": s.end,
                       "words": [{"text": w.word, "start": w.start, "end": w.end} for w in (s.words or [])]})
    with open(output, "w", encoding="utf-8") as f:
        json.dump({"segments": result}, f, ensure_ascii=False)


if __name__ == "__main__":
    main()

"""Transcrit un enregistrement d'appel en texte, en local (faster-whisper, CPU).

Usage :
    python tools/transcribe.py calls/appel.m4a
    python tools/transcribe.py calls/appel.m4a --model turbo     # plus précis, plus lent
    python tools/transcribe.py calls/appel.m4a --language en     # forcer la langue

Écrit calls/appel.txt à côté du fichier audio : un paragraphe par prise de parole
probable (coupure sur les silences), horodaté [mm:ss]. L'audio ne quitte pas le PC ;
seul le modèle est téléchargé une fois au premier lancement.

Vitesse : sur ce PC (Snapdragon X, ARM64), lancer avec le Python x64 habituel (`python`), qui gère
l'int8 : environ 1,7 fois la durée de l'appel avec le modèle small. Le Python ARM64 natif est plus
lent (float32 seulement, environ 2,6 fois la durée).
"""
import argparse
import sys
import time
from pathlib import Path

import av
import ctranslate2
import numpy as np
from faster_whisper import WhisperModel

PAUSE_NEW_PARAGRAPH = 1.2  # secondes de silence = probable changement d'interlocuteur
SAMPLE_RATE = 16000


def load_audio(path: Path) -> np.ndarray:
    """Décode l'audio en mono 16 kHz float32.

    Fait ici plutôt que par faster-whisper, dont le décodeur appelle av.open() avec un
    argument retiré des versions récentes de PyAV (les seules publiées pour Windows ARM64).
    """
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks = []
    with av.open(str(path)) as container:
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def fmt(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m:02d}:{s:02d}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Transcrire un appel en texte.")
    parser.add_argument("audio", type=Path, help="Fichier audio (m4a, mp3, wav, ogg…)")
    parser.add_argument("--model", default="small",
                        help="tiny / base / small (défaut) / medium / turbo")
    parser.add_argument("--language", default=None,
                        help="Code langue (en, fr…). Défaut : détection automatique")
    args = parser.parse_args()

    if not args.audio.exists():
        sys.exit(f"Fichier introuvable : {args.audio}")

    out = args.audio.with_suffix(".txt")
    print(f"Modèle {args.model} (premier lancement : téléchargement)…")
    # int8 si le moteur le gère (x64), sinon float32 (seul type de la version ARM64)
    supported = ctranslate2.get_supported_compute_types("cpu")
    compute_type = "int8" if "int8" in supported else "float32"
    model = WhisperModel(args.model, device="cpu", compute_type=compute_type)

    start = time.time()
    segments, info = model.transcribe(
        load_audio(args.audio), language=args.language, vad_filter=True, beam_size=5
    )
    print(f"Langue : {info.language} ({info.language_probability:.0%}), "
          f"durée : {fmt(info.duration)}")

    paragraphs: list[str] = []
    current: list[str] = []
    para_start = 0.0
    last_end = None
    for seg in segments:
        if last_end is not None and seg.start - last_end > PAUSE_NEW_PARAGRAPH and current:
            paragraphs.append(f"[{fmt(para_start)}] " + " ".join(current))
            current = []
        if not current:
            para_start = seg.start
        current.append(seg.text.strip())
        last_end = seg.end
        print(f"\r  {fmt(seg.end)} / {fmt(info.duration)}", end="", flush=True)
    if current:
        paragraphs.append(f"[{fmt(para_start)}] " + " ".join(current))

    out.write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")
    print(f"\nTerminé en {fmt(time.time() - start)} → {out}")


if __name__ == "__main__":
    main()

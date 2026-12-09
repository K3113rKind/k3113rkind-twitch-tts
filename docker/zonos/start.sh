#!/usr/bin/env bash
# Modelle beim ersten Start laden (Hugging Face, öffentlich), dann Server starten.
set -euo pipefail
DIR=/models/gguf
BASE=https://huggingface.co/Zyphra/ZONOS3-Mini/resolve/main/gguf
mkdir -p "$DIR"
# backbone + Decoder: Pflicht; spk-encoder: Stimm-Fingerabdruck;
# zac-encoder + ssl-teacher: Klonen aus der Vorlage selbst (bessere Ähnlichkeit)
for f in backbone-ptq.gguf zac-keep2.gguf spk-encoder.gguf zac-encoder.gguf ssl-teacher.gguf; do
  if [ ! -s "$DIR/$f" ]; then
    echo "ZONOS3: lade $f …"
    curl -fL --retry 3 -o "$DIR/$f.part" "$BASE/$f"
    mv "$DIR/$f.part" "$DIR/$f"
  fi
done
# Decoder-Threads (Standard: alle Kerne); das Sprachmodell selbst nutzt 4
[ -n "${ZONOS_THREADS:-}" ] && export ZAC_THREADS="$ZONOS_THREADS" SPK_THREADS="$ZONOS_THREADS"
exec /opt/zonos/zonos3-server "$DIR/backbone-ptq.gguf" \
  --cpu --host 0.0.0.0 --port 1919 \
  --batch "${ZONOS_BATCH:-2}" \
  --tts-default-voices-dir /opt/zonos/voices

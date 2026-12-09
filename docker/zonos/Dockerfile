# ZONOS3-Mini (Zyphra, Apache 2.0) als eigener Dienst – Test-Engine.
# Baut den nativen ggml-Server (CPU, ohne Python/Torch) und lädt die Modelle
# beim ersten Start nach /models (Volume). Entfernen: Dienst "zonos" aus
# docker-compose.yml, diesen Ordner und ZONOS_* aus .env löschen.

# Fester Stand, damit ein Neubau nicht unbemerkt eine andere Version holt
ARG ZONOS_REPO=https://github.com/Zyphra/ZONOS3-Mini.git
ARG ZONOS_COMMIT=77a3bafdeb2eb2b99d1c15d2bf3339b6062bfc74

FROM rust:1-slim-trixie AS build
ARG ZONOS_REPO
ARG ZONOS_COMMIT
RUN apt-get update \
    && apt-get install -y --no-install-recommends git cmake g++ make pkg-config ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git init -q zonos && cd zonos \
    && git remote add origin "$ZONOS_REPO" \
    && git fetch -q --depth 1 origin "$ZONOS_COMMIT" && git checkout -q FETCH_HEAD \
    && git submodule update -q --init --depth 1 servers/ggml/ggml third_party/zyphra-textnorm
# -march=native: das Image wird auf dem Rechner gebaut, auf dem es läuft
RUN cd zonos/servers/ggml \
    && cmake -B build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build -j"$(nproc)" --target zonos3-server \
    && mkdir -p /out/lib \
    && cp build/zonos3-server /out/ \
    && find build -name '*.so*' -exec cp -P {} /out/lib/ \; \
    && cp -r /src/zonos/assets/default_voices /out/voices

FROM debian:trixie-slim
# ffmpeg: Referenz-Audio der eigenen Stimmen dekodieren; libgomp1: ggml-Threads;
# libespeak-ng1: Aussprache unbekannter Wörter; curl: Modelle laden
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libgomp1 libespeak-ng1 curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /out/zonos3-server /opt/zonos/zonos3-server
COPY --from=build /out/lib /opt/zonos/lib
COPY --from=build /out/voices /opt/zonos/voices
COPY start.sh /opt/zonos/start.sh
ENV LD_LIBRARY_PATH=/opt/zonos/lib
EXPOSE 1919
CMD ["bash", "/opt/zonos/start.sh"]

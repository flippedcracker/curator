# whisper.cpp for the word filter. Built without AVX/F16C/FMA so it runs on older CPUs too
# (sdg's Xeon L5640 has SSE4.2 only); DTW word timing needs no special CPU features.
FROM debian:bookworm-slim AS whisper
ARG WHISPER_VERSION=v1.9.6
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential cmake git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch ${WHISPER_VERSION} https://github.com/ggml-org/whisper.cpp /src \
 && cmake -S /src -B /build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF \
      -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_AVX512=OFF -DGGML_FMA=OFF -DGGML_F16C=OFF -DGGML_BMI2=OFF \
      -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_SDL2=OFF -DWHISPER_CURL=OFF \
 && cmake --build /build -j"$(nproc)" --target whisper-cli \
 && strip /build/bin/whisper-cli

FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=whisper /build/bin/whisper-cli /usr/local/bin/whisper-cli

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/

RUN mkdir -p /cache /data
ENV MOVIES_DIR=/movies \
    TV_DIR=/tv \
    MUSIC_DIR=/music \
    CACHE_DIR=/cache \
    DATA_DIR=/data \
    PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]

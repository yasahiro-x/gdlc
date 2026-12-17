# Debian's ffmpeg ships an old SVT-AV1 (1.4 on bookworm); newer releases give smaller
# files at the same quality. Build the latest stable SVT-AV1 and an FFmpeg that supports
# it (4.x needs FFmpeg 8.1+). Bump both tags together.
FROM debian:bookworm-slim AS ffmpeg
ARG SVTAV1_TAG=v4.3.0
ARG FFMPEG_TAG=n9.1
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake nasm pkg-config git ca-certificates libopus-dev libdav1d-dev \
    zlib1g-dev \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "$SVTAV1_TAG" https://github.com/AOMediaCodec/SVT-AV1.git /src/svtav1 \
 && cmake -S /src/svtav1 -B /src/svtav1/build -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_SHARED_LIBS=ON -DBUILD_APPS=OFF -DCMAKE_INSTALL_PREFIX=/opt/ffmpeg \
 && cmake --build /src/svtav1/build -j"$(nproc)" \
 && cmake --install /src/svtav1/build
# dav1d decodes AV1 inputs (FFmpeg has no native software AV1 decoder); the rest of the
# decoders, the scale filter and the WebM muxer are built in by default. zlib is
# autodetected and needed for PNG, which script.py uses to decode BMP.
RUN git clone --depth 1 --branch "$FFMPEG_TAG" https://github.com/FFmpeg/FFmpeg.git /src/ffmpeg \
 && cd /src/ffmpeg \
 && PKG_CONFIG_PATH=/opt/ffmpeg/lib/pkgconfig ./configure --prefix=/opt/ffmpeg \
    --enable-libsvtav1 --enable-libopus --enable-libdav1d \
    --disable-doc --disable-ffplay --extra-ldflags=-Wl,-rpath,/opt/ffmpeg/lib \
 && make -j"$(nproc)" && make install

# Use an official Python runtime as a parent image
# 3.12, not newer: cutlet's dependency mojimoji has no prebuilt wheel for 3.13, and this
# slim image has no compiler to build it.
FROM python:3.12-slim-bookworm

# Without this, Python fully buffers stdout when it isn't a TTY (the normal case under
# `docker logs`), so print() output can sit in a buffer instead of appearing in real
# time - making a slow-but-running script indistinguishable from a hung one.
ENV PYTHONUNBUFFERED=1

# Install system dependencies
# - 7zip: provides the `7zz` binary (not `7z` - the bookworm package installs it under
#   this name, no `7z` symlink is provided); p7zip-full is deprecated (transitional
#   package on newer Debian releases), 7zip is the actively maintained upstream package.
# - libopus0, libdav1d6: shared libraries the FFmpeg built above links against.
# - libvips is NOT installed here: requirements.txt pulls pyvips[binary] instead, which
#   bundles a current libvips build with AVIF (AV1) output - no system package,
#   no version mismatch.
RUN apt-get update && apt-get install -y \
    7zip \
    libopus0 \
    libdav1d6 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /opt/ffmpeg/bin/
# FFmpeg's own libraries are linked into the binaries; only SVT-AV1 is shared.
COPY --from=ffmpeg /opt/ffmpeg/lib/libSvtAv1Enc.so* /opt/ffmpeg/lib/
ENV PATH="/opt/ffmpeg/bin:$PATH"

# Set the working directory in the container
WORKDIR /app

# Copy the requirements file and install dependencies
COPY requirements.txt .
# pyvips[binary] is unpinned to always resolve the latest libvips - pass a fresh
# --build-arg CACHEBUST=$(date +%s) on each build to bypass Docker's layer cache,
# otherwise this layer (and its resolved versions) is reused unchanged.
ARG CACHEBUST=1
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application code into the container
COPY script.py .

# The script always processes /data - mount the media folder there.
CMD ["python", "script.py"]
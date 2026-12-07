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
# - ffmpeg on bookworm links libsvtav1enc1 into libavcodec59, so the apt package already
#   provides the SVT-AV1 encoder (libsvtav1) used for WebM output - no extra repo needed.
# - libvips is NOT installed here: requirements.txt pulls pyvips[binary] instead, which
#   bundles a current libvips build with AVIF (AV1) output - no system package,
#   no version mismatch.
RUN apt-get update && apt-get install -y \
    ffmpeg \
    7zip \
 && rm -rf /var/lib/apt/lists/*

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
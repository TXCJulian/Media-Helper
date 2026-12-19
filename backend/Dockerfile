# uv is only used in the build stage; its image is a stage so Dependabot can bump it.
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv

# Deno is the JavaScript runtime yt-dlp enables by default for YouTube's
# challenges (via yt-dlp-ejs); the image holds just the static binary.
FROM denoland/deno:bin-2.9.9 AS deno

# 1. Build stage: compilers and uv stay here, only /opt/venv is carried over.
# Same base as the runtime stage, so the venv's interpreter path and ABI match.
FROM python:3.15-slim-trixie AS builder

RUN set -e; \
    apt-get update; \
    apt-get install -y --no-install-recommends build-essential; \
    rm -rf /var/lib/apt/lists/*

# Install exactly the versions (and hashes) in uv.lock into /opt/venv, using the
# base image's interpreter. Bytecode is compiled here, as pip used to do.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# 2. Runtime stage
FROM python:3.15-slim-trixie

LABEL org.opencontainers.image.source="https://github.com/TXCJulian/Media-Helper" \
      org.opencontainers.image.documentation="https://github.com/TXCJulian/Media-Helper/blob/master/backend/THIRD_PARTY_NOTICES.md"

WORKDIR /backend

# Debian's FFmpeg on every architecture. It already includes the NVENC, QSV
# and VAAPI encoders; the GPU user-space drivers are separate packages:
# mesa-va-drivers (AMD and other Mesa GPUs via VAAPI) everywhere, plus on amd64
# Intel's iHD (Broadwell and newer, incl. Arc) and i965 (older) VAAPI drivers
# and the oneVPL runtime that QSV needs. NVENC loads the NVIDIA driver
# libraries that the NVIDIA container toolkit mounts at runtime.
# QSV therefore needs Intel Gen12+ (Tiger Lake, Alder Lake and newer, Arc):
# Debian ships no legacy Media SDK runtime for Gen8-Gen11 (Broadwell to
# Ice/Rocket Lake), and its iHD driver is built without the non-free kernels.
# Those older iGPUs are detected as VAAPI instead and still encode on the GPU.
RUN set -e; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update; \
    gpu_packages="mesa-va-drivers"; \
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      gpu_packages="$gpu_packages intel-media-va-driver i965-va-driver libmfx-gen1.2"; \
    fi; \
    apt-get upgrade -y; \
    apt-get install -y --no-install-recommends ca-certificates ffmpeg $gpu_packages; \
    rm -rf /var/lib/apt/lists/*

# The base image's pip is never used at runtime (the venv is built by uv), and
# its vendored SBOM gets the image flagged for components pip itself bundles.
RUN python -m pip uninstall -y pip

COPY --from=builder /opt/venv /opt/venv
COPY --from=deno /deno /usr/local/bin/deno
ENV PATH="/opt/venv/bin:$PATH"

# set -e makes a missing ffmpeg or copyright copy fail the build instead of
# shipping an incomplete inventory. The Python inventory covers the venv and the
# base image's own site-packages; the script is bind-mounted, not left in a layer.
# Copyright files are looked up per installed package and copied with -L,
# because many lib* packages symlink their /usr/share/doc/<pkg> directory (or
# the copyright file) to another package's.
RUN --mount=type=bind,source=collect_licenses.py,target=/tmp/collect_licenses.py \
    set -e; \
    licenses=/usr/share/licenses/media-helper; \
    venv_site=$(/opt/venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))'); \
    PYTHONPATH="$venv_site" /usr/local/bin/python /tmp/collect_licenses.py "$licenses/python"; \
    mkdir -p "$licenses/system"; \
    dpkg-query -W -f='${binary:Package}\n' | while read -r package; do \
      name=${package%%:*}; \
      if [ -e "/usr/share/doc/$name/copyright" ]; then \
        mkdir -p "$licenses/system/$name"; \
        cp -L "/usr/share/doc/$name/copyright" "$licenses/system/$name/copyright"; \
      fi; \
    done; \
    dpkg-query -W -f='${binary:Package} ${Version}\n' > "$licenses/system/PACKAGES.txt"; \
    { \
      echo "FFmpeg version:"; ffmpeg -version; \
      echo; echo "FFmpeg build configuration:"; ffmpeg -buildconf; \
      echo; echo "Installed FFmpeg and GPU driver packages:"; \
      dpkg-query -W -f='${db:Status-Status} ${binary:Package} ${Version}\n' \
        '*ffmpeg*' 'libav*' 'libsw*' 'libpostproc*' \
        '*-va-driver*' 'mesa-va-drivers' 'libmfx*' 'libvpl*' 'libva*' 2>/dev/null \
        | awk '$1 == "installed" { print $2, $3 }'; \
    } > "$licenses/ffmpeg-build.txt"

COPY app/ app/
COPY dependencies/.env.example dependencies/.env.example
COPY entrypoint.sh /entrypoint.sh
COPY LICENSE /usr/share/licenses/media-helper/LICENSE
COPY THIRD_PARTY_NOTICES.md /usr/share/licenses/media-helper/THIRD_PARTY_NOTICES.md

# Create non-root user and required directories
RUN groupadd -g 1000 appgroup && \
    useradd -u 1000 -g appgroup -M -s /bin/false appuser && \
    mkdir -p /data/cutter-jobs /data/downloader /data/encoder/originals /downloads /var/lib/media-renamer && \
    chown appuser:appgroup /data/cutter-jobs /data/downloader /data/encoder /data/encoder/originals /downloads /var/lib/media-renamer && \
    chmod +x /entrypoint.sh

EXPOSE 3332

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3332"]

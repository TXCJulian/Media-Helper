FROM python:3.14-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/TXCJulian/Media-Helper" \
      org.opencontainers.image.documentation="https://github.com/TXCJulian/Media-Helper/blob/master/backend/THIRD_PARTY_NOTICES.md"

WORKDIR /backend

RUN set -e; \
    apt-get update; \
    apt-get install -y --no-install-recommends build-essential ca-certificates curl gnupg nodejs; \
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      curl -fsSL https://repo.jellyfin.org/jellyfin_team.gpg.key \
        | gpg --dearmor -o /usr/share/keyrings/jellyfin.gpg; \
      echo "deb [signed-by=/usr/share/keyrings/jellyfin.gpg] https://repo.jellyfin.org/debian bookworm main" \
        > /etc/apt/sources.list.d/jellyfin.list; \
      apt-get update; \
      apt-get install -y --no-install-recommends jellyfin-ffmpeg7; \
      ln -s /usr/lib/jellyfin-ffmpeg/ffmpeg /usr/local/bin/ffmpeg; \
      ln -s /usr/lib/jellyfin-ffmpeg/ffprobe /usr/local/bin/ffprobe; \
    else \
      apt-get install -y --no-install-recommends ffmpeg; \
    fi; \
    rm -rf /var/lib/apt/lists/*

COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY collect_licenses.py /usr/local/bin/collect_licenses.py
RUN python /usr/local/bin/collect_licenses.py /usr/share/licenses/media-helper/python \
    && mkdir -p /usr/share/licenses/media-helper/system \
    && find /usr/share/doc -mindepth 2 -maxdepth 2 -type f -name copyright \
       -exec sh -c 'for file do package=$${file#/usr/share/doc/}; package=$${package%/copyright}; mkdir -p "/usr/share/licenses/media-helper/system/$$package"; cp "$$file" "/usr/share/licenses/media-helper/system/$$package/copyright"; done' sh {} + \
    && dpkg-query -W -f='$${binary:Package} $${Version}\n' > /usr/share/licenses/media-helper/system/PACKAGES.txt \
    && { \
         echo "FFmpeg version:"; ffmpeg -version; \
         echo; echo "FFmpeg build configuration:"; ffmpeg -buildconf; \
         echo; echo "Installed FFmpeg packages:"; dpkg-query -W -f='$${binary:Package} $${Version}\n' '*ffmpeg*' 2>/dev/null || true; \
       } > /usr/share/licenses/media-helper/ffmpeg-build.txt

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

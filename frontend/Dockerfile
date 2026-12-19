# 1. Build Stage
FROM node:26-alpine AS builder

WORKDIR /app

# Kopiere Package-Manifeste und installiere Dependencies
COPY package*.json ./
RUN npm ci

# Quellcode kopieren und Production-Build erzeugen
COPY . .
RUN npm run build
RUN node scripts/collect-licenses.mjs /app/dist/third-party-licenses

# 2. Runtime Stage
FROM nginx:1.31-alpine-slim
RUN apk upgrade --no-cache

LABEL org.opencontainers.image.source="https://github.com/TXCJulian/Media-Helper" \
      org.opencontainers.image.documentation="https://github.com/TXCJulian/Media-Helper/blob/master/frontend/THIRD_PARTY_NOTICES.md"

# Inventory of the Alpine runtime packages plus the license texts they declare
# (bind-mounted, so the script and vendored texts are not left in a layer).
RUN --mount=type=bind,source=scripts/collect-system-licenses.sh,target=/tmp/collect-system-licenses.sh \
    --mount=type=bind,source=licenses/spdx,target=/tmp/spdx \
    sh /tmp/collect-system-licenses.sh /tmp/spdx /usr/share/licenses/media-helper/system

# Statische Dateien aus dem Builder-Image übernehmen
COPY --from=builder /app/dist /usr/share/nginx/html
COPY LICENSE /usr/share/nginx/html/LICENSE
COPY THIRD_PARTY_NOTICES.md /usr/share/nginx/html/THIRD_PARTY_NOTICES.md

# Eigene Nginx-Konfiguration, die auf Port 3000 lauscht
COPY nginx-app.conf /etc/nginx/conf.d/default.conf

# Entrypoint setzt den Backend-Hostnamen/-Port zur Laufzeit ein (Default: Docker-Compose-Netzwerkalias)
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

# Container-intern benutzt Nginx Port 3000
EXPOSE 3000

ENTRYPOINT ["/docker-entrypoint.sh"]

#!/bin/sh
set -e

BACKEND_HOST=${BACKEND_HOST:-helper-backend}
BACKEND_PORT=${BACKEND_PORT:-3332}

sed -i \
    -e "s/__BACKEND_HOST__/${BACKEND_HOST}/g" \
    -e "s/__BACKEND_PORT__/${BACKEND_PORT}/g" \
    /etc/nginx/conf.d/default.conf

# Runtime UI settings for the browser (see README "Frontend Environment Variables").
case "$(printf '%s' "${ENCODER_SOURCE_COLORS:-false}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) ENCODER_SOURCE_COLORS_JS=true ;;
    *) ENCODER_SOURCE_COLORS_JS=false ;;
esac
cat > /usr/share/nginx/html/runtime-config.js <<EOF
window.__MEDIA_HELPER_CONFIG__ = { encoderSourceColors: ${ENCODER_SOURCE_COLORS_JS} }
EOF

exec nginx -g 'daemon off;'

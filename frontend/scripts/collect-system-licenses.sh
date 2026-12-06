#!/bin/sh
# Record the runtime image's Alpine packages with their declared licenses and
# copy the license texts they need into OUTPUT.
#
# Alpine's -doc packages do not ship license texts, so the texts come from
# SPDX_DIR (vendored SPDX texts, licenses/spdx/<ID>.txt). A package whose own
# license directory exists under /usr/share/licenses (nginx) is covered by it.
# The build fails if an installed package declares a license with no text.
#
# usage: collect-system-licenses.sh SPDX_DIR OUTPUT
set -eu

spdx_dir=$1
output=$2
tab=$(printf '\t')

mkdir -p "$output/spdx"
find /usr/share/licenses -mindepth 1 -maxdepth 1 ! -name media-helper -exec cp -a {} "$output/" \;
# name-version arch {origin} (license expression) [installed]
apk list -I > "$output/apk-packages.txt"

sed -nE 's/.*\{([^}]*)\} \((.*)\) \[installed\]$/\1\t\2/p' "$output/apk-packages.txt" \
  | awk -F '\t' '{ gsub(/[()]/, "", $2); n = split($2, ids, / (AND|OR|WITH) /); for (i = 1; i <= n; i++) print $1 "\t" ids[i] }' \
  | sort -u \
  | while IFS="$tab" read -r origin license; do
      if [ -f "$spdx_dir/$license.txt" ]; then
        cp "$spdx_dir/$license.txt" "$output/spdx/$license.txt"
      elif [ "$license" = "Public-Domain" ] || [ -d "/usr/share/licenses/$origin" ]; then
        :
      else
        echo "No license text for '$license' (package origin $origin): add licenses/spdx/$license.txt" >&2
        exit 1
      fi
    done

cat > "$output/README.md" <<'EOF'
# Runtime image packages

`apk-packages.txt` lists every installed Alpine package with its declared
license expression. The texts for those licenses are in `spdx/`; packages that
ship their own license directory (such as `nginx/`) are covered by it.
Corresponding source for each package is in Alpine's aports repository
(<https://gitlab.alpinelinux.org/alpine/aports>) at the matching release
branch and package version.
EOF

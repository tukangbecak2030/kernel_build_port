#!/bin/bash
set -euo pipefail

if [ -z "${APT_PACKAGES:-}" ]; then
  echo "Error: APT_PACKAGES environment variable is not set" >&2
  exit 1
fi
read -ra PACKAGES <<< "$APT_PACKAGES"

CACHE_DIR="${1:-$HOME/.apt-pkg-cache}"
REQUEST_MANIFEST="$CACHE_DIR/request-manifest.txt"
FULL_MANIFEST="$CACHE_DIR/full-manifest.txt"
EXPECTED_REQUEST="$(printf '%s\n' "${PACKAGES[@]}" | sort)"

mkdir -p "$CACHE_DIR"

cache_hit=false
if [ -f "$REQUEST_MANIFEST" ] && [ "$(cat "$REQUEST_MANIFEST")" = "$EXPECTED_REQUEST" ] && [ -f "$FULL_MANIFEST" ]; then
  missing=0
  while IFS= read -r pkg; do
    [ -z "$pkg" ] && continue
    [ -f "$CACHE_DIR/${pkg}.tar" ] || { missing=1; break; }
  done < "$FULL_MANIFEST"
  [ "$missing" -eq 0 ] && cache_hit=true
fi

if [ "$cache_hit" = true ]; then
  n=0
  while IFS= read -r pkg; do
    [ -z "$pkg" ] && continue
    sudo tar -xf "$CACHE_DIR/${pkg}.tar" -C /
    n=$((n+1))
  done < "$FULL_MANIFEST"
  sudo ldconfig || true
  echo "APT cache hit: restored $n packages (including dependencies)"
  exit 0
fi

echo "APT cache miss (or package list changed): installing packages and building dependency cache"
echo "Packages: ${PACKAGES[*]}"


BEFORE="$(dpkg-query -W -f='${Package}\n' 2>/dev/null | sort)"
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${PACKAGES[@]}"

AFTER="$(dpkg-query -W -f='${Package}\n' 2>/dev/null | sort)"
NEW_PKGS="$(comm -13 <(echo "$BEFORE") <(echo "$AFTER"))"
FULL_SET="$(printf '%s\n%s\n' "$NEW_PKGS" "$(printf '%s\n' "${PACKAGES[@]}")" | sort -u)"

n=0
while IFS= read -r pkg; do
  [ -z "$pkg" ] && continue
  dpkg -s "$pkg" >/dev/null 2>&1 || continue
  tar_path="$CACHE_DIR/${pkg}.tar"
  tar -cf "$tar_path" -C / -T <(
    dpkg -L "$pkg" | while IFS= read -r f; do
      [ -f "$f" ] && echo "${f#/}"
    done
  )
  n=$((n+1))
done <<< "$FULL_SET"

printf '%s\n' "${PACKAGES[@]}" | sort > "$REQUEST_MANIFEST"
echo "$FULL_SET" | sed '/^$/d' | sort -u > "$FULL_MANIFEST"
echo "APT cache saved ($n packages)"

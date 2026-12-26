#!/usr/bin/env bash
# Assemble the SuperBridge add-on into a directory the Supervisor can build:
# ha-addon/superbridge plus the shared Dockerfile and the code it copies.
# The store add-on pulls prebuilt images; this is for building on the HA host
# from a checkout (testing unreleased code). It drops config.yaml's image: line,
# which would otherwise make the Supervisor pull instead of build.
#
#   ha-addon/build.sh DEST     e.g. DEST=/addons/superbridge on the HA host
set -Eeuo pipefail
dest=${1:?usage: $0 DEST}
root=$(cd "$(dirname "$0")/.." && pwd)
version=$(cat "$root/VERSION")
rm -rf "$dest"
mkdir -p "$dest/deploy/container"
dest=$(cd "$dest" && pwd)
cp -R "$root/ha-addon/superbridge/." "$dest/"
cp "$root/Dockerfile" "$root/VERSION" "$dest/"
# Tracked files only: never pick up Protect-derived JS (src/kdf/mod*.js etc.).
(cd "$root" && git ls-files -z src | xargs -0 -I{} sh -c 'mkdir -p "$1/$(dirname "$2")" && cp "$2" "$1/$2"' _ "$dest" {})
cp "$root/deploy/install.sh" "$root/deploy/extract_protect_js.js" "$dest/deploy/"
cp "$root/deploy/container/entrypoint.sh" "$dest/deploy/container/"
sed -i.bak -e "s/^version: .*/version: \"$version\"/" -e '/^image: /d' -e '/^# Prebuilt by /d' "$dest/config.yaml" && rm "$dest/config.yaml.bak"
echo "add-on $version assembled in $dest"

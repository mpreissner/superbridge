#!/usr/bin/env bash
# Assemble the SuperBridge add-on into a directory the Supervisor can build:
# ha-addon/superbridge plus the shared Dockerfile and the code it copies.
# Until images are published, the add-on is built on the HA host from this.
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
sed -i.bak "s/^version: .*/version: \"$version\"/" "$dest/config.yaml" && rm "$dest/config.yaml.bak"
echo "add-on $version assembled in $dest"

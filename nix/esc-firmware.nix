# The ESC firmware bundle, in the layout that esc_bundle.py reads: a manifest and the
# image of every board. Releases of esc-firmware before v3 only have the AM60 image, so
# it is wrapped here. From v3 on, use the release's bundle archive as the flake input
# and link to it directly instead.
{
  pkgs,
  image,
  version,
}:
pkgs.runCommand "esc-firmware-bundle-${version}" {nativeBuildInputs = [pkgs.jq];} ''
  board=SKYSTARS_AM60_V2_F421
  file="images/am32/$board.bin"
  install -Dm444 ${image} "$out/$file"
  jq --null-input \
    --arg version ${pkgs.lib.removePrefix "v" version} \
    --arg board "$board" \
    --arg file "$file" \
    --arg sha256 "$(sha256sum ${image} | cut -d ' ' -f 1)" \
    --argjson size "$(stat -c %s ${image})" \
    '{schemaVersion: 1, version: $version, images: [{
      board: $board, name: "Skystars AM60 V2", engine: "am32", mcu: "F421", tested: true,
      file: $file, address: "0x08001000", size: $size, sha256: $sha256
    }]}' > "$out/manifest.json"
''

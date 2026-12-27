{
  pkgs,
  inputs,
  mcuFirmwareVersion,
  escFirmwareVersion,
  ...
}: let
  username = "pi";
  homeDir = "/home/${username}";
  firmwareSource = ./..;
  # The unpacked release bundle: a manifest and the image of every board.
  escFirmwareBundle = let
    manifest = builtins.fromJSON (builtins.readFile "${inputs.esc-firmware}/manifest.json");
  in
    assert "v${manifest.version}" == escFirmwareVersion; inputs.esc-firmware;
in {
  # The SD image uses ext4 and vfat. The base profile's unused ZFS support
  # can force a full kernel rebuild when its module is missing from caches.
  boot.supportedFilesystems.zfs = false;

  nixpkgs.overlays = [
    (_: prev: {
      libadwaita = prev.libadwaita.overrideAttrs (_: {
        doCheck = false;
      });
    })
  ];

  users.users.${username} = {
    isNormalUser = true;
    # Hardware access for the firmware and custom actions: `spi` opens
    # /dev/spidev*, `dialout` opens USB-serial adapters (/dev/ttyUSB*, /dev/ttyACM*).
    extraGroups = ["wheel" "networkmanager" "video" "i2c" "gpio" "plugdev" "spi" "dialout"];
    # No password: whoever reaches the ROV can already control it and run custom
    # actions, so access is protected by the tether or the Wi-Fi password.
    hashedPassword = "";
    home = homeDir;
  };

  security = {
    pam.services.sshd.allowNullPassword = true;
    sudo.wheelNeedsPassword = false;
  };

  environment.systemPackages = with pkgs; [
    neovim
    nano
    helix
  ];

  # Deploy firmware files and MCU firmware to the user's home directory
  systemd.services.manafish-setup = {
    wantedBy = ["multi-user.target"];
    before = ["manafish-firmware.service"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      User = username;
    };
    script = ''
      FIRMWARE_DIR="${homeDir}/firmware"
      MCU_DIR="${homeDir}/mcu-firmware"
      ESC_FIRMWARE_DIR="${homeDir}/esc-firmware"
      CONFIG="$FIRMWARE_DIR/src/rov_firmware/config.json"
      MARKER="$FIRMWARE_DIR/.nix-source"
      CURRENT_SOURCE="${firmwareSource}"

      if [ ! -f "$MARKER" ] || [ "$(cat "$MARKER")" != "$CURRENT_SOURCE" ]; then
        CONFIG_BACKUP="${homeDir}/.config-backup.json"
        [ -f "$CONFIG" ] && cp "$CONFIG" "$CONFIG_BACKUP"
        rm -rf "$FIRMWARE_DIR"
        cp -r "$CURRENT_SOURCE" "$FIRMWARE_DIR"
        chmod -R u+w "$FIRMWARE_DIR"
        echo "$CURRENT_SOURCE" > "$MARKER"
        [ -f "$CONFIG_BACKUP" ] && mv "$CONFIG_BACKUP" "$CONFIG"
      fi

      mkdir -p "$MCU_DIR"
      for board in pico pico2; do
        TARGET="$MCU_DIR/$board-${mcuFirmwareVersion}.uf2"
        find "$MCU_DIR" -maxdepth 1 -type f -name "$board-v*.uf2" ! -name "$(basename "$TARGET")" -delete
        [ -f "$TARGET" ] && continue
        case "$board" in
          pico)  cp ${inputs.mcu-firmware-pico} "$TARGET" ;;
          pico2) cp ${inputs.mcu-firmware-pico2} "$TARGET" ;;
        esac
        chmod u+w "$TARGET"
      done

      mkdir -p "$ESC_FIRMWARE_DIR"
      # Single images from before the ROV used bundles.
      find "$ESC_FIRMWARE_DIR" -maxdepth 1 -type f \( -name "esc-v*.hex" -o -name "esc-v*.bin" \) -delete
      ln -sfn ${escFirmwareBundle} "$ESC_FIRMWARE_DIR/bundle"
    '';
  };
}

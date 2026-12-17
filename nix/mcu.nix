{pkgs, ...}: let
  pico-sdk-with-submodules = pkgs.pico-sdk.override {
    withSubmodules = true;
  };
in {
  # Expose the Pico's USB CDC serial interface as /dev/ttyACM*.
  boot.kernelModules = ["cdc_acm"];

  # Grant pi user access to the MCU and RP-series BOOTSEL devices.
  services.udev.extraRules = ''
    ATTRS{manufacturer}=="Raspberry Pi", MODE="660", GROUP="plugdev", TAG+="uaccess"
  '';

  # The Pi 3B switches all external USB power through hub port 2. Only
  # the firmware service needs this attribute for a stalled Pico. Older
  # kernels and other boards keep the manual BOOTSEL recovery path.
  users.groups.manafish-pico = {};
  systemd.services.manafish-firmware.serviceConfig = {
    SupplementaryGroups = ["manafish-pico"];
    ExecStartPre = [
      "+${pkgs.writeShellScript "prepare-pico-recovery" ''
        switch=/sys/bus/usb/devices/1-1:1.0/1-1-port2/disable
        if [ -e "$switch" ] && ${pkgs.gnugrep}/bin/grep -zqx 'raspberrypi,3-model-b' /proc/device-tree/compatible; then
          ${pkgs.coreutils}/bin/chgrp manafish-pico "$switch" && ${pkgs.coreutils}/bin/chmod 0660 "$switch" || echo 'Pico USB power control unavailable'
        fi
      ''}"
    ];
  };

  environment = {
    systemPackages = with pkgs; [
      cmake
      gnumake
      gcc-arm-embedded
      clang
      clang-tools
      picotool
      pico-sdk-with-submodules
    ];
    sessionVariables = {
      PICO_SDK_PATH = "${pico-sdk-with-submodules}/lib/pico-sdk";
    };
  };
}

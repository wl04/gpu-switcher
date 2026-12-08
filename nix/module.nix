{ config, lib, pkgs, ... }:
let
  package = pkgs.callPackage ./package.nix { moduleIntegration = true; };
  python = "${package}/libexec/python -I -B";
  sandbox = {
    NoNewPrivileges = true;
    PrivateTmp = true;
    ProtectHome = true;
    ProtectSystem = "strict";
  };
  ruleSandbox = sandbox // {
    ProtectKernelTunables = true;
    ReadWritePaths = [ "/run/udev/rules.d" "/var/lib/gpu-switcher" ];
  };
in {
  options.services.gpu-switcher.enable = lib.mkEnableOption "persistent Mutter GPU selection";

  config = lib.mkIf config.services.gpu-switcher.enable {
    environment.systemPackages = [ package ];
    services.dbus.packages = [ package ];
    security.polkit.enable = true;
    systemd.tmpfiles.rules = [ "d /run/udev/rules.d/.gpu-switcher 0755 root root -" ];

    # Only this fixed operation needs writable DRM uevent attributes in sysfs.
    systemd.services.gpu-switcher-drm-trigger.serviceConfig = sandbox // {
      Type = "oneshot";
      ExecStart = "${pkgs.systemd}/bin/udevadm trigger --subsystem-match=drm --settle";
      TimeoutStartSec = 30;
    };

    systemd.services.gpu-switcher-preference = {
      wantedBy = [ "multi-user.target" ];
      before = [ "display-manager.service" ];
      after = [ "systemd-tmpfiles-setup.service" "systemd-udev-settle.service" ];
      wants = [ "systemd-udev-settle.service" ];
      restartTriggers = [ config.environment.etc."udev/rules.d".source ];
      serviceConfig = ruleSandbox // {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = "gpu-switcher";
        ExecStart = "${python} -m gpu_switcher.helper.lifecycle restore";
        ExecStop = "${python} -m gpu_switcher.helper.lifecycle withdraw";
      };
    };

    systemd.services.gpu-switcher-helper = {
      requires = [ "gpu-switcher-preference.service" ];
      after = [ "gpu-switcher-preference.service" ];
      partOf = [ "gpu-switcher-preference.service" ];
      serviceConfig = ruleSandbox // {
        Type = "dbus";
        BusName = "com.github.wl04.gpu_switcher.Helper";
        ExecStart = "${python} -m gpu_switcher.helper";
      };
    };
  };
}

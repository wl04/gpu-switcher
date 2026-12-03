# NixOS module for gpu-switcher.
#
# This module is not imported directly; the flake wraps it with closures that
# resolve the package and its private Python runtime for the target system.
# That lets `programs.gpu-switcher.package` stay optional while still defaulting
# to the package this flake builds.
{
  # system -> the gpu-switcher package (launcher, desktop, D-Bus, Polkit, data).
  getPackage ? null,
  # system -> the private Python runtime carrying the modules and GI typelibs.
  getRuntime ? null,
}:

{
  config,
  lib,
  pkgs,
  ...
}:

with lib;

let
  cfg = config.programs.gpu-switcher;

  system = pkgs.stdenv.hostPlatform.system;

  # Resolve the package and its private runtime. `package` is optional; when it
  # is unset both are taken from the flake that ships this module.
  package =
    if cfg.package != null then
      cfg.package
    else
      (
        assert getPackage != null;
        getPackage system
      );
  runtime =
    assert getRuntime != null;
    getRuntime system;

  # Fixed runtime paths. The state directory is persistent and survives module
  # disable; the rule directory is the volatile udev rules tree on NixOS, which
  # this module never owns or generates.
  stateDir = "/var/lib/gpu-switcher";
  ruleDir = "/run/udev/rules.d";
  managedRule = "${ruleDir}/61-mutter-primary-gpu.rules";

  udevadm = "${pkgs.systemd}/bin/udevadm";
  mkdir = "${pkgs.coreutils}/bin/mkdir";

  # NixOS wraps gnome-shell, so the running image is the hidden runwrapper
  # rather than the clean command name; match that basename via /proc/<pid>/exe.
  shellExe = ".gnome-shell-wrapped";

  # The application's trusted system configuration, generated declaratively.
  # The helper treats a broken file as fatal, so keep it complete and valid.
  configFile = pkgs.writeText "gpu-switcher.toml" ''
    state_dir = "${stateDir}"
    rule_dir = "${ruleDir}"
    udevadm = "${udevadm}"
    locale_dir = "${package}/share/gpu-switcher/locale"
    shell_exe = "${shellExe}"
  '';

in
{
  options.programs.gpu-switcher = {
    enable = mkEnableOption "NVIDIA/AMD GPU switching for Wayland desktops";

    package = mkOption {
      type = types.nullOr types.package;
      default = null;
      defaultText = literalExpression "getPackage pkgs.stdenv.hostPlatform.system";
      description = ''
        The gpu-switcher package to install. When unset, the package built by
        the flake that provides this module is used.
      '';
    };
  };

  # mkMerge (not `//`) is required: `mkIf` returns a tagged set, so
  # `mkIf cond {...} // {...}` merges the second set into the tag and the
  # module system drops it. mkMerge keeps the two branches separate.
  config = mkMerge [
    (mkIf cfg.enable {
      # The package carries the launcher, desktop entry, icons, man page, the
      # D-Bus activation files and the Polkit action, all under its share/ tree.
      environment.systemPackages = [ package ];

      # D-Bus activation (system-services) and the system-bus policy
      # (system.d) are picked up from the package by the dbus module; the
      # Polkit action is picked up by the polkit module from the same package.
      services.dbus.enable = true;
      services.dbus.packages = [ package ];
      security.polkit.enable = true;

      environment.etc."gpu-switcher/gpu-switcher.toml".source = configFile;

      # Persistent state directory; created at boot and preserved on disable.
      systemd.tmpfiles.rules = [
        "d ${stateDir} 0755 root root -"
      ];

      # The privileged helper, D-Bus activated on demand. It is not wanted by any
      # target: dbus-daemon starts it when the name is requested, using the
      # SystemdService= name that exactly matches this unit.
      systemd.services."gpu-switcher-helper" = {
        description = "gpu-switcher helper (root D-Bus service for polkit-gated GPU switching)";
        after = [ "dbus.socket" ];
        serviceConfig = {
          Type = "simple";
          User = "root";
          ExecStart = "${runtime}/bin/python3 -I -B -m gpu_switcher.helper";
          NoNewPrivileges = true;
          PrivateTmp = true;
          ProtectHome = true;
          ProtectKernelTunables = true;
          # Strict: the whole hierarchy is read-only except /dev, /proc, /sys.
          # The helper only writes its two managed locations, re-opened below.
          # D-Bus and udevd are reached over existing AF_UNIX sockets, which the
          # sandbox does not block.
          ProtectSystem = "strict";
          ReadWritePaths = [
            stateDir
            ruleDir
          ];
        };
      };

      # Boot-time restoration: recreate the active rule from the saved
      # preference and reload udev rules. It runs after the initial coldplug
      # (systemd-udev-trigger.service), before the display manager, not before
      # the coldplug: ahead of it the service, the trigger unit and
      # sysinit.target formed a boot dependency cycle. The coldplug therefore
      # did not apply the restored rule, so the ExecStartPost re-triggers the
      # DRM devices to recompute their current tags (restore only reloads the
      # rules, it does not trigger them).
      systemd.services."gpu-switcher-restore" = {
        description = "gpu-switcher boot-time GPU preference restoration";

        wantedBy = [ "graphical.target" ];
        after = [
          "systemd-udevd.service"
          "systemd-udev-trigger.service"
        ];
        before = [ "display-manager.service" ];

        serviceConfig = {
          Type = "oneshot";
          User = "root";
          # Ensure the volatile rule directory exists. udevd creates /run/udev,
          # but not necessarily rules.d; this runs as root with /run writable
          # (ProtectSystem=full), so the mkdir does not need a strict-sandbox
          # carve-out.
          ExecStartPre = [ "${mkdir} -p ${ruleDir}" ];
          ExecStart = "${package}/bin/gpu-switcher restore";
          ExecStartPost = [ "${udevadm} trigger --subsystem-match=drm --settle" ];
          NoNewPrivileges = true;
          PrivateTmp = true;
          ProtectHome = true;
          ProtectKernelTunables = true;
          # Full: /usr, /boot, /efi and /etc are read-only, but /run and /var
          # stay writable, which is all the restore needs.
          ProtectSystem = "full";
        };
      };
    })
    (mkIf (!cfg.enable) {
      # Disabling the module removes only the active runtime rule and reloads/
      # retriggers the DRM devices; the persistent preference under /var/lib is
      # preserved so a re-enable restores the user's choice. The mkIf gates the
      # whole set (not the value) so the key is absent when enabled.
      system.activationScripts."gpu-switcher-cleanup" = {
        text = ''
          if [ -e ${managedRule} ]; then
            rm -f ${managedRule}
            ${udevadm} control --reload-rules || true
            ${udevadm} trigger --subsystem-match=drm --settle || true
          fi
        '';
      };
    })
  ];
}

{ testers, gpuSwitcherModule }:

testers.runNixOSTest {
  name = "gpu-switcher-nixos";

  nodes.machine = { lib, pkgs, ... }: {
    imports = [ gpuSwitcherModule ];
    services.gpu-switcher.enable = true;
    virtualisation.qemu.options = [ "-vga none" "-device VGA,addr=12.0" "-device VGA,addr=13.0" ];
    boot.blacklistedKernelModules = [ "bochs" ];
    systemd.services.load-bochs = {
      wantedBy = [ "multi-user.target" ];
      path = [ pkgs.kmod pkgs.systemd ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        TimeoutStartSec = 20;
      };
      script = ''
        if test -f /var/lib/gpu-switcher/61-mutter-primary-gpu.rules; then
          # Release the driver only after restore has looked for the absent card.
          until journalctl -b -u gpu-switcher-preference.service --no-pager -o cat \
              | grep -Fx 'Waiting for saved GPU 0000:00:12.0 to become ready.' >/dev/null; do
            sleep 0.05
          done
          test ! -e /sys/bus/pci/devices/0000:00:12.0/driver
        fi
        modprobe bochs
      '';
    };
    systemd.services.display-manager = {
      wantedBy = [ "multi-user.target" ];
      path = [ pkgs.systemd ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        if test -f /var/lib/gpu-switcher/61-mutter-primary-gpu.rules; then
          # Observe the real udev tag at display-manager startup, not later in the test.
          udevadm info -q property /sys/bus/pci/devices/0000:00:12.0/drm/card[0-9]* \
            | grep '^CURRENT_TAGS=' | grep -F ':mutter-device-preferred-primary:'
        fi
      '';
    };
    users.users.requester.isNormalUser = true;
    users.users.denied.isNormalUser = true;
    security.polkit.extraConfig = ''
      polkit.addRule(function(action, subject) {
        if (action.id == "com.github.wl04.gpu_switcher.set-primary") {
          if (subject.user == "requester") return polkit.Result.YES;
          if (subject.user == "denied") return polkit.Result.NO;
        }
      });
    '';
    specialisation.disabled.configuration.services.gpu-switcher.enable = lib.mkForce false;
    specialisation.masked.configuration.services.udev.packages = [
      (pkgs.writeTextDir "lib/udev/rules.d/61-mutter-primary-gpu.rules" "# administrator mask\n")
    ];
  };

  testScript = ''
    machine.start(allow_reboot=True)
    machine.wait_for_unit("multi-user.target")
    pci = "0000:00:12.0"
    live = "/run/udev/rules.d/61-mutter-primary-gpu.rules"
    other_pci = "0000:00:13.0"

    def tagged(address: str) -> bool:
        drm = f"/sys/bus/pci/devices/{address}/drm/card[0-9]*"
        properties = machine.succeed(f"udevadm info -q property {drm}").splitlines()
        assert "DEVTYPE=drm_minor" in properties, (address, properties)
        tags = next((p.removeprefix("CURRENT_TAGS=") for p in properties if p.startswith("CURRENT_TAGS=")), "")
        return "mutter-device-preferred-primary" in tags.split(":")

    bus = "com.github.wl04.gpu_switcher.Helper"
    obj = "/com/github/wl04/gpu_switcher/Helper"

    def call(user: str, method: str, args: str) -> str:
        return machine.succeed(f"runuser -u {user} -- busctl --system call {bus} {obj} {bus} {method} {args}")

    def reboot() -> None:
        boot_id = machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()
        machine.reboot()
        machine.wait_until_succeeds(f"test $(cat /proc/sys/kernel/random/boot_id) != {boot_id}")
        machine.wait_for_unit("multi-user.target")

    machine.succeed(f"gpu-switcher list | grep -F '{pci}'")
    machine.succeed(f"gpu-switcher list | grep -F '{other_pci}'")
    machine.fail("systemctl is-active gpu-switcher-helper.service")
    denied = call("denied", "SetPrimary", f"ss {pci} en")
    assert 'false "Authorization was denied' in denied, denied
    machine.succeed(f"test ! -e {live}")
    assert not tagged(pci)
    dropin = "/run/systemd/system/gpu-switcher-drm-trigger.service.d"
    machine.succeed(f"mkdir -p {dropin}; printf '[Service]\\nExecStart=\\nExecStart=/run/current-system/sw/bin/false\\n' > {dropin}/fail.conf; systemctl daemon-reload")
    partial = call("requester", "SetPrimary", f"ss {pci} en")
    assert partial.startswith('bssb true ') and partial.strip().endswith(' false'), partial
    machine.succeed(f"rm {dropin}/fail.conf; systemctl daemon-reload")
    applied = call("requester", "SetPrimary", f"ss {pci} en")
    assert applied.startswith('bssb true ') and applied.strip().endswith(' true'), applied
    assert tagged(pci) and not tagged(other_pci)
    moved = call("requester", "SetPrimary", f"ss {other_pci} en")
    assert moved.startswith('bssb true ') and moved.strip().endswith(' true'), moved
    assert tagged(other_pci) and not tagged(pci)
    restored = call("requester", "SetPrimary", f"ss {pci} en")
    assert restored.startswith('bssb true ') and restored.strip().endswith(' true'), restored
    assert tagged(pci) and not tagged(other_pci)
    reboot()
    machine.wait_for_unit("load-bochs.service")
    machine.wait_for_unit("display-manager.service")
    assert tagged(pci) and not tagged(other_pci)

    base = machine.succeed("readlink -f /run/current-system").strip()
    def switch(path: str) -> None:
        machine.succeed(f"{path}/bin/switch-to-configuration test")

    switch(base + "/specialisation/masked")
    masked = call("requester", "SetPrimary", f"ss {pci} en")
    assert masked.startswith('bssb false '), masked
    assert not tagged(pci)
    machine.succeed("gpu-switcher status | grep -F 'is inactive'")
    switch(base)
    applied = call("requester", "SetPrimary", f"ss {pci} en")
    assert applied.strip().endswith(' true'), applied
    assert tagged(pci)
    switch(base + "/specialisation/disabled")
    machine.succeed(f"test ! -e {live}")
    assert not tagged(pci)
    switch(base)
    assert tagged(pci)
    reset = call("requester", "SetAuto", "s en")
    assert reset.startswith('bsb true ') and reset.strip().endswith(' true'), reset
    reboot()
    machine.succeed(f"test ! -e {live}")
    assert not tagged(pci) and not tagged(other_pci)
    machine.succeed(f"echo '# owned by the administrator' > {live}")
    switch(base + "/specialisation/disabled")
    machine.succeed(f"grep -Fx '# owned by the administrator' {live}")
  '';
}

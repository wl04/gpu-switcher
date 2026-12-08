{ testers, gpuSwitcherModule }:

testers.runNixOSTest {
  name = "gpu-switcher-nixos";

  nodes.machine = { lib, pkgs, ... }: {
    imports = [ gpuSwitcherModule ];
    services.gpu-switcher.enable = true;
    virtualisation.qemu.options = [ "-vga none" "-device VGA,addr=12.0" "-device VGA,addr=13.0" ];
    boot.kernelModules = [ "bochs" ];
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

    def tagged(address: str) -> str:
        drm = f"/sys/bus/pci/devices/{address}/drm/card[0-9]*"
        return f"udevadm info -q property {drm} | grep '^CURRENT_TAGS=.*:mutter-device-preferred-primary:'"

    current = tagged(pci)
    other = tagged(other_pci)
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
    machine.fail(current)
    dropin = "/run/systemd/system/gpu-switcher-drm-trigger.service.d"
    machine.succeed(f"mkdir -p {dropin}; printf '[Service]\\nExecStart=\\nExecStart=/run/current-system/sw/bin/false\\n' > {dropin}/fail.conf; systemctl daemon-reload")
    partial = call("requester", "SetPrimary", f"ss {pci} en")
    assert partial.startswith('bssb true ') and partial.strip().endswith(' false'), partial
    machine.succeed(f"rm {dropin}/fail.conf; systemctl daemon-reload")
    applied = call("requester", "SetPrimary", f"ss {pci} en")
    assert applied.startswith('bssb true ') and applied.strip().endswith(' true'), applied
    machine.succeed(current)
    machine.fail(other)
    moved = call("requester", "SetPrimary", f"ss {other_pci} en")
    assert moved.startswith('bssb true ') and moved.strip().endswith(' true'), moved
    machine.succeed(other)
    machine.fail(current)
    restored = call("requester", "SetPrimary", f"ss {pci} en")
    assert restored.startswith('bssb true ') and restored.strip().endswith(' true'), restored
    machine.fail(other)
    reboot()
    machine.succeed(current)

    base = machine.succeed("readlink -f /run/current-system").strip()
    def switch(path: str) -> None:
        machine.succeed(f"{path}/bin/switch-to-configuration test")

    switch(base + "/specialisation/masked")
    masked = call("requester", "SetPrimary", f"ss {pci} en")
    assert masked.startswith('bssb false '), masked
    machine.fail(current)
    machine.succeed("gpu-switcher status | grep -F 'is inactive'")
    switch(base)
    applied = call("requester", "SetPrimary", f"ss {pci} en")
    assert applied.strip().endswith(' true'), applied
    machine.succeed(current)
    switch(base + "/specialisation/disabled")
    machine.succeed(f"test ! -e {live}")
    machine.fail(current)
    switch(base)
    machine.succeed(current)
    reset = call("requester", "SetAuto", "s en")
    assert reset.startswith('bsb true ') and reset.strip().endswith(' true'), reset
    reboot()
    machine.succeed(f"test ! -e {live}")
    machine.fail(current)
    machine.fail(other)
    machine.succeed(f"echo '# owned by the administrator' > {live}")
    switch(base + "/specialisation/disabled")
    machine.succeed(f"grep -Fx '# owned by the administrator' {live}")
  '';
}

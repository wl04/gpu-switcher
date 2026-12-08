# Try GPU selection on NixOS

The question for this test is: **after logging back in, did GNOME actually choose the requested GPU, and did the display stay usable?** A successful Apply or udev tag alone cannot answer it. Use a local GNOME Wayland session, save your work, and keep the cable in a configuration you already know works. There is no need to reproduce a crash.

### 1. Enable it for this boot

Keep a known-good NixOS generation **without GPU-switcher** available in the boot menu. If you tried the prototype from PR #1, boot that known-good generation and leave the prototype's `programs.gpu-switcher` configuration out of the trial. Don't enable both modules or delete custom udev rules. If you can't start from a known-good setup, skip the switch.

For a flake-based system, make these edits to your existing host flake:

1. Add `inputs.gpu-switcher.url = "github:wl04/gpu-switcher";`. To test a specific revision, append `/COMMIT` to that URL, using the commit from the invitation.
2. Include `gpu-switcher` in your `outputs` arguments, e.g. `outputs = { self, nixpkgs, gpu-switcher, ... }: ...`.
3. Add these two entries to the host's existing `nixosSystem` `modules` list:

   ```nix
   gpu-switcher.nixosModules.default
   { services.gpu-switcher.enable = true; }
   ```

From your system flake directory, run `sudo nixos-rebuild test --flake .#HOST` (replace `HOST` with your existing configuration name). Use **`test`**, not `switch` or `boot`: this activates the module now without changing the boot default. Use the module-installed app below, not `nix run`. If you don't use a flake or the build fails, stop here and tell us; no need to convert your system.

### 2. Try one switch

```sh
/run/current-system/sw/bin/gpu-switcher list
/run/current-system/sw/bin/gpu-switcher status
```

Note the two GPUs' PCI addresses, the current **Running primary**, and your saved preference (usually automatic). If the session says **read-only**, a rule conflicts, or the target GPU isn't listed, stop and report that output.

Open `/run/current-system/sw/bin/gpu-switcher` as your normal user. Choose the other GPU **only if it is safe with your current display wiring**, click **Apply**, and authenticate. If the app reports a verified refresh and suggests logging out, log out and back in on GNOME Wayland. Run the same `status` command and compare **Running primary** to the target PCI address. Report `unknown` as unknown. If Apply fails or the app says a reboot is required, report the message rather than making this trial permanent.

### 3. Finish or recover

If the session works, select your original preference (**System default (auto)** if you started on auto), click **Apply**, and log back in if prompted. Remove the trial edits from your system configuration before your next normal rebuild. A reboot ends the temporary system activation.

If the graphical session is unusable, don't repeat the switch. Reboot from a text console if available and select the known-good generation without the module. That generation won't publish the saved rule. **Disabling isn't Reset**: the choice is retained, so don't re-enable the module just to gather logs.

### What to report

Reply on [#5](https://github.com/wl04/gpu-switcher/issues/5) with:

- NixOS/GNOME versions, GPU models/drivers, and which GPU the monitor cable was connected to.
- Target PCI, `status` before and after the new login, whether the display worked, and whether restoring your original preference worked.
- If something failed: the exact message and whether it happened on **Apply** or **next login**. Relevant existing excerpts from `journalctl -b -u gpu-switcher-helper.service -u gpu-switcher-preference.service` are helpful, not required. Use `-b -1` for the previous boot if available; redact personal details. For the cable-dependent crash, [#6](https://github.com/wl04/gpu-switcher/issues/6) is already open.

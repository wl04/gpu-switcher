{
  description = "NVIDIA/AMD GPU switching for Wayland desktops";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs =
    { self, nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];

      # Build the gpu-switcher package (and its private Python runtime) for a
      # single system, returning the components the package and the NixOS
      # module need.
      builtFor =
        system:
        let
          pkgs = import nixpkgs { inherit system; };
          python3 = pkgs.python3;
          pythonPackages = pkgs.python3Packages;
          sitePackages = "${python3.sitePackages}";

          # Mirrors the top entry of debian/changelog, the single source of
          # truth for the version.
          version = "0.5.0";

          # Packages that ship the GObject-introspection typelibs needed at
          # runtime to import Gtk4, plus the transitive typelibs its
          # introspection data references. The runtime's sitecustomize points
          # GI_TYPELIB_PATH at exactly these directories so `gi` finds every
          # typelib it loads.
          giPackages = [
            pkgs.glib.out # GLib, GObject, Gio
            pkgs.gobject-introspection # cairo and the base typelibs
            pkgs.graphene # Graphene
            pkgs.pango.out # Pango
            pkgs.harfbuzz # HarfBuzz
            pkgs.gtk4 # Gtk, Gdk, Gsk, GdkWayland, GdkX11
            pkgs.gdk-pixbuf # gdk-pixbuf-2.0
            pkgs.librsvg # Rsvg
            pkgs.at-spi2-core # Atspi
          ];
          giTypeLibPath = pkgs.lib.concatStringsSep ":" (
            pkgs.lib.map (p: "${p}/lib/girepository-1.0") giPackages
          );

          # A minimal Python "virtualenv": a symlinked interpreter, pyvenv.cfg,
          # and a site-packages that carries the application modules, PyGObject,
          # and a sitecustomize that sets GI_TYPELIB_PATH. bin/python3 is a
          # symlink (not a wrapper script) so CPython's venv detection (an
          # argv[0]-based pyvenv.cfg lookup) works, and site-packages holds real
          # files (not .pth stubs) so the modules import under both normal and -I
          # execution.
          python3Gpu = pkgs.stdenv.mkDerivation {
            pname = "python3-gpu-switcher";
            inherit version;
            src = self;
            unpackPhase = "true";
            nativeBuildInputs = [
              python3
              pythonPackages.pygobject3
            ]
            ++ giPackages;
            buildPhase = "true";
            dontConfigure = true;
            dontFixup = true;
            installPhase = ''
              mkdir -p $out/bin $out/${sitePackages}
              ln -s ${python3}/bin/python3 $out/bin/python3
              cat > $out/pyvenv.cfg <<CFG
              home = ${python3}/bin
              include-system-site-packages = false
              version = ${python3.version}
              CFG
              cat > $out/${sitePackages}/sitecustomize.py <<PYC
              import os
              os.environ["GI_TYPELIB_PATH"] = "${giTypeLibPath}"
              PYC
              cp -a ${pythonPackages.pygobject3}/${sitePackages}/. $out/${sitePackages}/
              chmod -R u+w $out/${sitePackages}
              cp -a $src/src/gpu_switcher $out/${sitePackages}/
            '';
          };

          # The user-facing package: the launcher plus the desktop and data
          # files, installed through the project's own Makefile. The Python
          # modules live in python3Gpu, so PYDIR points at a scratch directory
          # that is dropped once the Makefile's guard has validated the install.
          gpuSwitcher = pkgs.stdenv.mkDerivation {
            pname = "gpu-switcher";
            inherit version;
            src = self;
            unpackPhase = "true";
            nativeBuildInputs = [
              pkgs.gnumake
              pkgs.gettext
              pkgs.bash
            ];
            buildInputs = [ python3Gpu ];
            # The Makefile pins SHELL to /bin/bash, which is not a valid path
            # inside the Nix sandbox; steer make at the packaged bash instead.
            MAKEFLAGS = "SHELL=${pkgs.bash}/bin/bash";
            buildPhase = "true";
            dontConfigure = true;
            dontFixup = true;
            installPhase = ''
              # The Makefile writes compiled .mo catalogs back into the source
              # tree, so work on a writable copy of the (read-only) source.
              cp -a $src/. .
              chmod -R u+w .
              # render-man.sh is invoked via #!/usr/bin/env, which is not a
              # valid interpreter path inside the sandbox.
              sed -i '1s|^#!/usr/bin/env bash|#!${pkgs.bash}/bin/bash|' tools/render-man.sh
              make install DESTDIR=$out PREFIX=/ UNITDIR= PYDIR=_scratch/pydist
              rm -rf $out/_scratch
              # Point the launcher at the runtime that carries the modules,
              # PyGObject and the GI typelib path.
              sed -i '1s|^#!/usr/bin/env python3|#!${python3Gpu}/bin/python3|' $out/bin/gpu-switcher
              # `make install` renders the man page but does not install it.
              make man
              install -Dm 0644 build/man/gpu-switcher.1 $out/share/man/man1/gpu-switcher.1
            '';
          };
        in
        {
          inherit pkgs python3Gpu gpuSwitcher;
        };
    in
    {
      packages = nixpkgs.lib.genAttrs systems (
        system:
        let
          built = builtFor system;
        in
        {
          gpu-switcher = built.gpuSwitcher;
          default = built.gpuSwitcher;
        }
      );

      # The module resolves its package and runtime for the target system via
      # the closures below, so users can enable it without naming the package.
      nixosModules.default = (import ./nixos/module.nix) {
        getPackage = system: (builtFor system).gpuSwitcher;
        getRuntime = system: (builtFor system).python3Gpu;
      };

      devShells = nixpkgs.lib.genAttrs systems (
        system:
        let
          pkgs = import nixpkgs { inherit system; };
          pythonPackages = pkgs.python3Packages;
        in
        {
          default = pkgs.mkShell {
            nativeBuildInputs = [
              pkgs.gobject-introspection
            ];

            buildInputs = [
              pythonPackages.python
              pythonPackages.pygobject3
              pkgs.gtk4
            ];

            packages = with pkgs; [
              gettext
              gnumake
              uv
              xvfb
              systemd
              pciutils
              bash
            ];

            venvDir = ".venv";

            MAKEFLAGS = "SHELL=${pkgs.bash}/bin/bash";

            shellHook = ''
              if [ ! -d "$venvDir" ]; then
                ${pkgs.python3}/bin/python -m venv --system-site-packages "$venvDir"
              fi

              export PATH="$PWD/$venvDir/bin:$PATH"

              ${pkgs.uv}/bin/uv pip install \
                --python "$PWD/$venvDir/bin/python" \
                -r requirements-dev.txt
            '';
          };
        }
      );
    };
}

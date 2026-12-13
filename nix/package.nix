{
  lib,
  stdenvNoCC,
  bash,
  gettext,
  python3,
  gobject-introspection,
  gtk4,
  wrapGAppsHook4,
  pciutils,
  systemd,
  moduleIntegration ? false,
}:

stdenvNoCC.mkDerivation {
  pname = "gpu-switcher";
  version = (builtins.fromTOML (builtins.readFile ../pyproject.toml)).project.version;
  src = ../.;

  nativeBuildInputs = [ gettext gobject-introspection wrapGAppsHook4 ];
  buildInputs = [ gtk4 ];
  dontWrapGApps = true;
  makeFlags = [ "SHELL=${bash}/bin/bash" ];
  buildFlags = [ "man" ];
  preBuild = ''
    patchShebangs --build tools/render-man.sh
  '';

  installPhase = ''
    runHook preInstall
    runtime="$out/libexec/runtime"
    site="$runtime/${python3.sitePackages}"
    ${python3.interpreter} -m venv --without-pip "$runtime"
    # Isolated Python still consults its own site-packages, not PYTHONPATH.
    tr ':' '\n' <<< '${python3.pkgs.makePythonPath [ python3.pkgs.pygobject3 ]}' > "$site/gi.pth"
    make "''${makeFlags[@]}" install DESTDIR="$out" PREFIX= \
      PYTHON_SITE="/libexec/runtime/${python3.sitePackages}" HELPER_PYTHON="$out/libexec/python"
    install -Dm644 build/man/gpu-switcher.1 "$out/share/man/man1/gpu-switcher.1"

    cat > "$site/gpu_switcher/_install_config.py" <<EOF
    INSTALLED_LOCALE_DIR = "$out/share/gpu-switcher/locale"
    SYSTEMD_BIN_DIR = "${systemd}/bin"
    NIXOS_MODULE = ${if moduleIntegration then "True" else "False"}
    EOF
    makeWrapper "$runtime/bin/python3" "$out/libexec/python" \
      --set GI_TYPELIB_PATH "$GI_TYPELIB_PATH"
    mv "$out/bin/gpu-switcher" "$out/libexec/launcher.py"
    runHook postInstall
  '';

  postFixup = ''
    makeWrapper "$out/libexec/python" "$out/bin/gpu-switcher" \
      --add-flags "-I $out/libexec/launcher.py" \
      --prefix PATH : ${lib.makeBinPath [ pciutils systemd ]} \
      "''${gappsWrapperArgs[@]}"
  '';

  meta = {
    description = "GPU preference utility for GNOME on Wayland";
    mainProgram = "gpu-switcher";
    platforms = lib.platforms.linux;
  };
}

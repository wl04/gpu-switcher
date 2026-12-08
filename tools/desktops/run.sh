#!/usr/bin/env bash
set -euo pipefail

# Container entry point; never start a compositor on the caller's seat.
if [[ ! -f /.dockerenv || -e /dev/dri || -S /run/dbus/system_bus_socket || $EUID == 0 \
    || -n ${DISPLAY:-}${WAYLAND_DISPLAY:-}${WAYLAND_SOCKET:-}${DBUS_SESSION_BUS_ADDRESS:-} ]]; then
    echo 'Expected a non-root Docker container without display, bus or DRM passthrough.' >&2
    exit 2
fi
case "${1:-}" in
    gnome) export XDG_CURRENT_DESKTOP=GNOME ;;
    plasma) export XDG_CURRENT_DESKTOP=KDE ;;
    *) echo 'Expected gnome or plasma.' >&2; exit 2 ;;
esac

umask 077
HOME="$(mktemp -d)"
export HOME XDG_RUNTIME_DIR="$HOME/runtime" XDG_SESSION_TYPE=wayland
mkdir -m 700 "$XDG_RUNTIME_DIR"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/session-bus"
export DBUS_SYSTEM_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/system-bus"
export WAYLAND_DISPLAY=wayland-test GDK_BACKEND=wayland GSK_RENDERER=cairo
export GTK_A11Y=none NO_AT_BRIDGE=1
export QT_QUICK_BACKEND=software LIBGL_ALWAYS_SOFTWARE=1 GSETTINGS_BACKEND=memory
export LC_ALL=C.UTF-8 LANGUAGE=en PYTHONDONTWRITEBYTECODE=1

pids=()
cleanup() {
    local status=$?
    if (( status != 0 )); then
        for log in "$HOME"/*.log; do
            [[ ! -f "$log" ]] || { printf '\n--- %s ---\n' "${log##*/}"; tail -n 50 "$log"; } >&2
        done
    fi
    for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
    # Docker removes the private home, buses and remaining processes on exit.
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# The desktops expect a system bus. This private bus has no host services.
dbus-daemon --session --fork --address="$DBUS_SYSTEM_BUS_ADDRESS"
dbus-daemon --session --fork --address="$DBUS_SESSION_BUS_ADDRESS"

wait_for() {
    local description="$1" deadline=$((SECONDS + 30)) pid
    shift
    while (( SECONDS < deadline )); do
        for pid in "${pids[@]}"; do
            if ! kill -0 "$pid" 2>/dev/null; then
                echo "$XDG_CURRENT_DESKTOP exited while waiting for $description" >&2
                return 1
            fi
        done
        if "$@"; then return 0; fi
        sleep 0.1
    done
    echo "Timed out waiting for $description" >&2
    return 1
}

wayland_ready() {
    timeout -k 1s 2s wayland-info > "$HOME/wayland.log" 2>&1 && grep -q "'wl_output'" "$HOME/wayland.log"
}

shell_ready() {
    gdbus call --session --timeout 2 --dest "$1" --object-path "$2" \
        --method org.freedesktop.DBus.Properties.Get "$3" "$4" > "$HOME/shell-api.log" 2>&1 \
        && grep -Eq -- "$5" "$HOME/shell-api.log"
}

printf '\n=== %s software desktop ===\n' "$XDG_CURRENT_DESKTOP"
dpkg-query -W gpu-switcher gnome-shell kwin-wayland plasma-workspace
if [[ $1 == gnome ]]; then
    env -u WAYLAND_DISPLAY gnome-shell --wayland --headless --no-x11 --wayland-display="$WAYLAND_DISPLAY" \
        --virtual-monitor=1280x720@60 > "$HOME/gnome-shell.log" 2>&1 &
else
    env -u WAYLAND_DISPLAY kwin_wayland --virtual --width 1280 --height 720 --socket "$WAYLAND_DISPLAY" > "$HOME/kwin.log" 2>&1 &
fi
pids+=("$!")
wait_for 'a Wayland output' wayland_ready
if [[ $1 == gnome ]]; then
    wait_for 'GNOME Shell' shell_ready org.gnome.Shell /org/gnome/Shell org.gnome.Shell ShellVersion "<'[0-9]"
else
    QT_QPA_PLATFORM=wayland plasmashell --shell-plugin org.kde.plasma.desktop > "$HOME/plasmashell.log" 2>&1 &
    pids+=("$!")
    wait_for 'Plasma Shell' shell_ready org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell shell "<'org[.]kde[.]plasma[.]desktop'>"
fi

# These checks use the installed .deb, not PYTHONPATH=src.
python3 check_window.py
printf '%s: running simulated GPU choices (not physical switching)\n' "$XDG_CURRENT_DESKTOP"
GPU_SWITCHER_GUI_TESTS=1 python3 -m unittest -v test_selection test_gpu_state \
    test_main.WindowBuildTest.test_select_gpu_changes_draft_without_moving_runtime_or_display \
    test_main.WindowBuildTest.test_window_offers_matching_action_when_switch_is_pending \
    test_main.WindowBuildTest.test_apply_of_an_undetected_configured_gpu_is_explained_and_never_sent \
    test_helper.SetPrimaryTransaction.test_set_primary_writes_rule_backs_up_and_refreshes_udev \
    test_helper.SetAutoTransaction.test_set_auto_removes_rule_backs_up_and_refreshes
for pid in "${pids[@]}"; do kill -0 "$pid"; done
printf '%s: desktop preflight passed; physical GPU switching NOT TESTED\n' "$XDG_CURRENT_DESKTOP"

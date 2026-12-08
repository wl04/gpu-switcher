FROM ubuntu:26.04 AS package
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        gettext make python3 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY . .
RUN bash tools/build-deb.sh /gpu-switcher.deb

FROM ubuntu:26.04
COPY --from=package /gpu-switcher.deb /tmp/gpu-switcher.deb
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        /tmp/gpu-switcher.deb dbus-daemon dbus-bin libglib2.0-bin libcap2-bin wayland-utils \
        libegl-mesa0 libgl1-mesa-dri gnome-shell kwin-wayland plasma-workspace plasma-desktop qt6-wayland \
    && rm /tmp/gpu-switcher.deb && rm -rf /var/lib/apt/lists/* \
    && dbus-uuidgen > /etc/machine-id \
    && useradd --no-create-home --uid 11001 desktop-test
# The virtual backend needs no real-time scheduling. Keep the container's empty capability set.
RUN caps="$(getcap /usr/bin/kwin_wayland)" && { [ -z "$caps" ] || setcap -r /usr/bin/kwin_wayland; }
WORKDIR /opt/desktop-tests
COPY tools/desktops/run.sh tools/desktops/check_window.py ./
COPY tests/test_selection.py tests/test_gpu_state.py tests/test_main.py tests/test_helper.py ./
USER desktop-test
ENTRYPOINT ["timeout", "--kill-after=5s", "150s", "bash", "/opt/desktop-tests/run.sh"]

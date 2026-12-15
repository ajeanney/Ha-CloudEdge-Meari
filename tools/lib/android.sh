# shellcheck shell=bash
# adb helpers shared by the tools/*.sh entry points. Sourced after lib/common.sh.

: "${REDROID_NAME:=cloudplus-redroid}"
: "${REDROID_ADB:=127.0.0.1:5555}"

redroid_running() {
    command -v docker >/dev/null &&
        [ "$(docker inspect -f '{{.State.Running}}' "$REDROID_NAME" 2>/dev/null)" = true ]
}

# Use ANDROID_SERIAL if set, else the redroid guest when it runs, else adb's only device.
pick_device() {
    need adb
    if [ -z "${ANDROID_SERIAL:-}" ] && redroid_running; then
        export ANDROID_SERIAL=$REDROID_ADB
        adb connect "$ANDROID_SERIAL" >/dev/null 2>&1 || true
    fi
    adb get-state >/dev/null 2>&1 ||
        die "no single Android device: run 'tools/app_capture.sh redroid-up', start an emulator or plug in a phone (set ANDROID_SERIAL if several are connected)"
    ANDROID_SERIAL=$(adb get-serialno | tr -d '\r')
    export ANDROID_SERIAL
}

# ROOT is a prefix that runs one quoted command line as root: root adbd
# (redroid, emulators), AOSP `su`, or Magisk `su -c`.
find_root() {
    for ROOT in "sh -c" "su 0 sh -c" "su -c"; do
        [ "$(adb shell "$ROOT 'id -u'" 2>/dev/null | tr -d '\r')" = 0 ] && return 0
    done
    die "no root shell on $ANDROID_SERIAL; use redroid, an emulator image without Google Play, a rooted phone, or the no-root option in docs/app-capture.md"
}
as_root() { adb shell "$ROOT \"$1\""; }

# Copies an installed app's APK files (base + splits) into folder $2.
pull_package() {  # package dest
    local paths path
    paths=$(adb shell pm path "$1" | tr -d '\r' | sed -n 's/^package://p')
    [ -n "$paths" ] || die "$1 is not installed on $ANDROID_SERIAL"
    mkdir -p "$2"
    for path in $paths; do adb pull "$path" "$2/" >/dev/null 2>&1 || die "could not pull $path"; done
}

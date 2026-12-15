#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Record what an official Meari-family app (CloudEdge, CloudHome, Arenti, ...)
# sends and receives while you watch a camera, so it can be compared with this
# integration. Works with any rooted Android reachable over adb: the redroid
# container started by `redroid-up` (Linux), an Android Studio emulator, or a
# rooted phone. Guide: docs/app-capture.md
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/common.sh
. "$HERE/lib/common.sh"
# shellcheck source=lib/android.sh
. "$HERE/lib/android.sh"

: "${CAPTURE_DIR:=$REPO/tools/captures}"
: "${APK_DIR:=$REPO/tools/apks}"
: "${MITM_PORT:=18080}"
# Hosts the apps pin to their own certificate (CloudEdge 6.4+, some calls on
# mearicloud too): tunnelled, not decoded, so the app behaves as usual; their
# traffic stays encrypted in full.pcap.
: "${MITM_PASSTHROUGH:=cloudedge360\.com|mearicloud\.com}"
# Android 14; the digest Redroid-Lab validated with ARM-only vendor apps.
: "${REDROID_IMAGE:=redroid/redroid@sha256:11d58a64bfbde2253d1cce81bff409ff58174980222d1bada232d9ef59181191}"
# Intel's ARM translator (libhoudini, proprietary, from a third-party mirror, as
# redroid-script uses) plus the linker-config patch it needs on Android 14.
: "${HOUDINI_URL:=https://github.com/rote66/vendor_intel_proprietary_houdini/archive/0c149b1e14d7bfd4b2af261afc6f2e80517dbd98.zip}"
: "${HOUDINI_SHA256:=41dd445b489549692a2b874b31f0c6b7c5c94547d7c9eca467b8f5794a78706e}"
: "${HOUDINI_HACK_URL:=https://github.com/rote66/redroid_libhoudini_hack/archive/a2194c5e294cbbfdfe87e51eb9eddb4c3621d8c3.zip}"
: "${HOUDINI_HACK_SHA256:=5c904d6db5e15adc37ffadde5f21437ccabf86c1e94a3a0e4f77371a90776983}"
: "${HOUDINI_IMAGE:=cloudplus-redroid-houdini:14}"
DEV_DIR=/data/local/tmp/cloudplus-capture
CURRENT=$CAPTURE_DIR/.current

launch_app() {
    local activity
    activity=$(adb shell cmd package resolve-activity --brief "$1" | tail -1 | tr -d '\r')
    case $activity in
        */*) adb shell am start -n "$activity" >/dev/null ;;
        *) warn "could not find $1's launcher activity; open the app yourself" ;;
    esac
}

install_mitm_ca() {
    local ca=$HOME/.mitmproxy/mitmproxy-ca-cert.pem hash dir installed=0
    if [ ! -r "$ca" ] || ! command -v openssl >/dev/null; then
        warn "mitmproxy CA or openssl missing; HTTPS will stay encrypted"
        return 0
    fi
    hash=$(openssl x509 -inform PEM -subject_hash_old -noout -in "$ca")
    adb push "$ca" "/data/local/tmp/$hash.0" >/dev/null 2>&1 || { warn "could not copy the mitmproxy CA"; return 0; }
    # Android 14+ reads trust anchors from the conscrypt APEX, older releases from /system.
    for dir in /apex/com.android.conscrypt/cacerts /system/etc/security/cacerts; do
        as_root "cp /data/local/tmp/$hash.0 $dir/ && chmod 644 $dir/$hash.0" >/dev/null 2>&1 &&
            installed=1
    done
    adb shell rm -f "/data/local/tmp/$hash.0"
    [ "$installed" = 1 ] ||
        warn "system CA store is read-only here; HTTPS will stay encrypted (the camera UDP traffic is still recorded)"
}

cmd_start() {
    local pkg=${1:-} label=${2:-} sess
    [ ! -e "$CURRENT" ] || die "a capture is already running ($(cat "$CURRENT")); run '$0 stop'"
    pick_device
    find_root
    as_root "command -v tcpdump" >/dev/null || die "no tcpdump on $ANDROID_SERIAL"
    # The optional label (camera, LAN/WAN, quality...) is kept in the folder name.
    sess=$CAPTURE_DIR/$(date -u +%Y%m%d-%H%M%SZ)${label:+_$(printf '%s' "$label" | tr -c 'A-Za-z0-9._+-' '-')}
    mkdir -p "$sess"
    printf 'SERIAL=%q\nROOT=%q\nPKG=%q\n' "$ANDROID_SERIAL" "$ROOT" "$pkg" >"$sess/session.env"
    printf '%s\n' "$sess" >"$CURRENT"
    trap 'warn "start failed; undoing"; cmd_stop' EXIT

    note "recording every packet on $ANDROID_SERIAL"
    # \\\$! reaches the device shell as $!, the PID of the backgrounded tcpdump;
    # its stdio is detached so adb returns instead of waiting for it.
    as_root "rm -rf $DEV_DIR; mkdir -p $DEV_DIR; nohup tcpdump -i any -U -s 0 -w $DEV_DIR/full.pcap not port 5555 </dev/null >$DEV_DIR/tcpdump.log 2>&1 & echo \\\$! >$DEV_DIR/tcpdump.pid"
    sleep 1
    as_root "kill -0 \\\$(cat $DEV_DIR/tcpdump.pid)" ||
        die "tcpdump did not start: $(as_root "cat $DEV_DIR/tcpdump.log")"

    if command -v mitmdump >/dev/null; then
        note "decoding HTTPS through mitmproxy on 127.0.0.1:$MITM_PORT"
        SSLKEYLOGFILE=$sess/sslkeylog.txt nohup mitmdump --listen-host 127.0.0.1 \
            --listen-port "$MITM_PORT" --ignore-hosts "$MITM_PASSTHROUGH" \
            -w "$sess/flows.mitm" >"$sess/mitm.log" 2>&1 &
        echo $! >"$sess/mitm.pid"
        sleep 2
        kill -0 "$(cat "$sess/mitm.pid")" 2>/dev/null ||
            die "mitmproxy failed (port busy? set MITM_PORT); see $sess/mitm.log"
        install_mitm_ca
        adb reverse "tcp:$MITM_PORT" "tcp:$MITM_PORT" >/dev/null
        adb shell settings put global http_proxy "127.0.0.1:$MITM_PORT"
    else
        warn "mitmdump not found; HTTPS stays encrypted (the camera UDP traffic is still recorded)"
    fi

    if [ -n "$pkg" ]; then
        # A fresh start makes the app pick up the proxy and refetch its device list.
        note "restarting $pkg"
        adb shell am force-stop "$pkg"
        launch_app "$pkg"
    else
        warn "no package given: the app keeps running, so its startup calls (device list...) are not recorded"
    fi
    trap - EXIT
    note "capturing: open the camera's live view in the app for ~30 s, then run '$0 stop'"
}

cmd_stop() {
    local sess version=""
    [ -r "$CURRENT" ] || die "no capture is running"
    sess=$(cat "$CURRENT")
    # shellcheck source=/dev/null
    . "$sess/session.env"
    export ANDROID_SERIAL=$SERIAL
    case $SERIAL in *:*) adb connect "$SERIAL" >/dev/null 2>&1 || true ;; esac

    if [ -r "$sess/mitm.pid" ]; then
        adb shell settings put global http_proxy :0 || warn "could not clear the device proxy: adb shell settings put global http_proxy :0"
        adb reverse --remove "tcp:$MITM_PORT" >/dev/null 2>&1 || true
        kill "$(cat "$sess/mitm.pid")" 2>/dev/null || true
        rm -f "$sess/mitm.pid"
    fi
    as_root "kill \\\$(cat $DEV_DIR/tcpdump.pid)" >/dev/null 2>&1 || true
    sleep 1
    adb exec-out "$ROOT 'cat $DEV_DIR/full.pcap'" >"$sess/full.pcap" || warn "could not copy the packet capture"
    as_root "rm -rf $DEV_DIR" || true

    [ -z "$PKG" ] || version=$(adb shell dumpsys package "$PKG" | awk -F'versionName=' 'NF > 1 && !v { v = $2 } END { print v }' | tr -d '\r')
    {
        echo "captured_utc=$(basename "$sess")"
        echo "package=$PKG"
        echo "app_version=$version"
        echo "android=$(adb shell getprop ro.build.version.release | tr -d '\r')"
    } >"$sess/info.env"
    rm -f "$sess/session.env" "$CURRENT"

    tar -czf "$sess.tar.gz" -C "$(dirname "$sess")" "$(basename "$sess")"
    note "done: $sess"
    ls -lh "$sess"
    note "share $sess.tar.gz PRIVATELY (it contains your account token, see docs/app-capture.md)"
}

# shortcut: the local tag does not track REDROID_IMAGE/HOUDINI_*; after changing
# them, run `docker rmi $HOUDINI_IMAGE` to rebuild.
build_houdini_image() {
    local ctx
    docker image inspect "$HOUDINI_IMAGE" >/dev/null 2>&1 && return 0
    need unzip
    scratch_dir
    ctx=$SCRATCH/houdini
    mkdir "$ctx"
    note "adding Intel's ARM translator (libhoudini) to Android (one-time, ~75 MB download)"
    fetch_verified "$HOUDINI_URL" "$HOUDINI_SHA256" "$ctx/houdini.zip"
    fetch_verified "$HOUDINI_HACK_URL" "$HOUDINI_HACK_SHA256" "$ctx/hack.zip"
    unzip -q "$ctx/houdini.zip" '*/prebuilts/*' -d "$ctx/x"
    unzip -q "$ctx/hack.zip" '*/14.0.0/*' -d "$ctx/x"
    mkdir "$ctx/system"
    cp -R "$ctx"/x/*/prebuilts/. "$ctx"/x/*/14.0.0/. "$ctx/system/"
    chmod -R a+rX "$ctx/system"
    chmod 755 "$ctx"/system/bin/*
    printf 'FROM %s\nCOPY system /system\n' "$REDROID_IMAGE" >"$ctx/Dockerfile"
    docker build -q -t "$HOUDINI_IMAGE" "$ctx" >/dev/null
}

cmd_redroid_up() {
    local i
    [ "$(uname -s)" = Linux ] || die "redroid needs a Linux host; use an Android emulator or a rooted phone (docs/app-capture.md)"
    need docker adb timeout
    grep -qw binder /proc/filesystems ||
        die "this kernel has no binder; on Debian/Ubuntu: sudo apt install linux-modules-extra-\$(uname -r) && sudo modprobe binder_linux devices=binder,hwbinder,vndbinder"
    if ! redroid_running; then
        docker rm -f "$REDROID_NAME" >/dev/null 2>&1 || true
        build_houdini_image
        note "starting Android in Docker ($REDROID_NAME); the first run downloads ~1 GB"
        # ADB stays on loopback: this guest is rooted. No ro.enable.native.bridge.exec:
        # registering ARM binfmt handlers from a privileged container changes the host kernel.
        docker run -d --privileged --name "$REDROID_NAME" \
            -v "$REDROID_NAME-data:/data" -p "$REDROID_ADB:5555" "$HOUDINI_IMAGE" \
            androidboot.redroid_width=720 androidboot.redroid_height=1280 \
            androidboot.redroid_dpi=320 androidboot.redroid_gpu_mode=guest \
            androidboot.use_memfd=1 \
            ro.product.cpu.abilist=x86_64,x86,arm64-v8a,armeabi-v7a,armeabi \
            ro.product.cpu.abilist64=x86_64,arm64-v8a ro.product.cpu.abilist32=x86,armeabi-v7a,armeabi \
            ro.dalvik.vm.isa.arm=x86 ro.dalvik.vm.isa.arm64=x86_64 \
            ro.dalvik.vm.native.bridge=libhoudini.so >/dev/null
    fi
    # A transport left over from an old container can hang probes, so bound each one.
    adb disconnect "$REDROID_ADB" >/dev/null 2>&1 || true
    for i in $(seq 90); do
        timeout 5 adb connect "$REDROID_ADB" >/dev/null 2>&1 || true
        if [ "$(timeout 5 adb -s "$REDROID_ADB" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ]; then
            note "Android is ready on $REDROID_ADB; next: $0 install <apk>, then $0 screen"
            return 0
        fi
        [ $((i % 10)) -ne 0 ] || note "still booting..."
        sleep 2
    done
    die "Android did not boot within 3 minutes (see: docker logs $REDROID_NAME)"
}

cmd_redroid_down() {
    [ ! -e "$CURRENT" ] || die "a capture is running; run '$0 stop' first"
    need docker
    docker rm -f "$REDROID_NAME" >/dev/null 2>&1 || true
    adb disconnect "$REDROID_ADB" >/dev/null 2>&1 || true
    if [ "${1:-}" = --purge ]; then
        docker volume rm "$REDROID_NAME-data" >/dev/null 2>&1 || true
        note "removed the container and its data (installed apps, logins)"
    else
        note "stopped; apps and logins are kept for the next redroid-up (--purge deletes them)"
    fi
}

cmd_pull_apk() {
    local pkg=${1:?usage: $0 pull-apk <package>}
    need adb
    ANDROID_SERIAL=$(adb -d get-serialno 2>/dev/null | tr -d '\r') || die "no USB-connected phone"
    export ANDROID_SERIAL
    pull_package "$pkg" "$APK_DIR/$pkg"
    note "saved to $APK_DIR/$pkg; next: $0 install $APK_DIR/$pkg"
}

cmd_install() {
    [ $# -gt 0 ] || die "usage: $0 install <app.apk | folder of split APKs | bundle.xapk/.apks/.apkm>..."
    pick_device
    collect_apks "$@"
    note "installing ${#APKS[@]} APK file(s) on $ANDROID_SERIAL"
    adb install-multiple -r -g "${APKS[@]}"
    warn_if_translated
    extract_arm_libs
}

# Apps that keep their native libraries inside the APK (extractNativeLibs=false,
# e.g. DEKCO) crash on x86 Android with an ARM translator: React Native's SoLoader
# only looks for them at the APK's lib/x86_64 path. Copying the arm64 libraries
# into the app's own lib folder, where SoLoader looks first, fixes that.
extract_arm_libs() {
    case $(adb shell getprop ro.product.cpu.abi | tr -d '\r'):$(adb shell getprop ro.dalvik.vm.native.bridge | tr -d '\r') in
        x86*:lib*) ;;
        *) return 0 ;;
    esac
    find_root
    local fixed
    # The app just installed is the newest folder; leave the other apps alone.
    # shellcheck disable=SC2016  # expanded by the device's shell
    fixed=$(as_root "sh -s" <<'EOF'
d=$(ls -dt /data/app/*/*/ | head -1)
ls "${d}lib/arm64/"*.so >/dev/null 2>&1 && exit 0
for apk in "$d"*.apk; do
    unzip -l "$apk" | grep -q 'lib/arm64-v8a/.*\.so$' || continue
    mkdir -p "${d}lib/arm64" && unzip -o -q -j "$apk" 'lib/arm64-v8a/*.so' -d "${d}lib/arm64"
done
ls "${d}lib/arm64/"*.so >/dev/null 2>&1 || exit 0
chown -R system:system "${d}lib" && chmod 755 "${d}lib" "${d}lib/arm64" && chmod 644 "${d}lib/arm64/"*.so
basename "$d" | cut -d- -f1
EOF
    )
    [ -z "$fixed" ] || note "extracted arm64 native libraries for: $(echo "$fixed" | tr -d '\r' | tr '\n' ' ')"
}

# Recent Meari apps (CloudEdge 6.3.7+, seen 2026-12) crash under Google's ARM
# translator: its packer and native player fail there. Intel's (libhoudini) runs them.
warn_if_translated() {
    case $(adb shell getprop ro.product.cpu.abi | tr -d '\r'):$(adb shell getprop ro.dalvik.vm.native.bridge | tr -d '\r') in
        x86*:libhoudini.so) ;;
        x86*) warn "recent Meari apps close right after start on this x86 Android (Google's ARM translator)"
              warn "use '$0 redroid-up' or an ARM device; see 'App closes at once' in docs/app-capture.md" ;;
    esac
}

cmd_screen() {
    need scrcpy
    pick_device
    # redroid has no Opus encoder; scrcpy < 2.0 has no audio (nor the flag).
    # Not `| grep -q`: with pipefail, scrcpy's SIGPIPE would fail the test.
    case $(scrcpy --help 2>&1) in
        *--no-audio*) exec scrcpy -s "$ANDROID_SERIAL" --no-audio ;;
        *) exec scrcpy -s "$ANDROID_SERIAL" ;;
    esac
}

usage() {
    cat <<EOF
Usage: $0 <command>

  redroid-up              Linux only: start a rooted Android 14 in Docker (runs ARM apps)
  redroid-down [--purge]  stop it (--purge also deletes its apps and logins)
  pull-apk <package>      copy an installed app off a USB-connected phone
  install <apk|dir|apkm>  install an app on the capture device
  screen                  show and control the capture device (scrcpy)
  start [package [label]] start recording (restarts <package>; label names the folder)
  stop                    stop recording and write a shareable .tar.gz

Packages: com.cloudedge.smarteye (CloudEdge), com.langshixing.cloudhome
(CloudHome), com.arenti.smartlife (Arenti), com.anran.arcloud (ANRAN).
Guide: docs/app-capture.md
EOF
}

case ${1:-} in
    redroid-up) cmd_redroid_up ;;
    redroid-down) shift; cmd_redroid_down "$@" ;;
    pull-apk) shift; cmd_pull_apk "$@" ;;
    install) shift; cmd_install "$@" ;;
    screen) cmd_screen ;;
    start) shift; cmd_start "$@" ;;
    stop) cmd_stop ;;
    *) usage; exit 2 ;;
esac

#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Decompile an official Meari-family app (CloudEdge, CloudHome, Arenti, ...) so
# developers and agents can read how it talks to the cloud and the cameras:
# Java/Kotlin and resources with jadx, native libraries (--native) with Ghidra.
# Guide: docs/app-decompile.md
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/common.sh
. "$HERE/lib/common.sh"
# shellcheck source=lib/android.sh
. "$HERE/lib/android.sh"

: "${DECOMPILE_DIR:=$REPO/tools/decompiled}"
: "${JADX_URL:=https://github.com/skylot/jadx/releases/download/v1.5.7/jadx-1.5.7.zip}"
: "${JADX_SHA256:=1755e4242ade71a077438723689f404079592ec7764a3a0572f98fef94ebcbf3}"
: "${GHIDRA_URL:=https://github.com/NationalSecurityAgency/ghidra/releases/download/Ghidra_12.2_build/ghidra_12.2_PUBLIC_20261016.zip}"
: "${GHIDRA_SHA256:=2c2cd776db3c1f6a097ba418922378ac3649cadd5e844a6f5f088ae628a7be67}"
: "${GHIDRA_TIMEOUT:=3600}"  # analysis seconds per library
: "${GHIDRA_MAX_CPU:=$(getconf _NPROCESSORS_ONLN)}"

usage() {
    cat <<EOF
Usage: $0 [--native[=PATTERN]] [--unpack] <app.apk | folder of split APKs | bundle.apkm/.xapk/.apks | package>

  A package name (e.g. com.cloudedge.smarteye) is pulled from the connected
  device (the redroid guest, or adb's only device).
  --native            also decompile the arm64 native libraries with Ghidra (slow)
  --native=PATTERN    only the libraries matching a shell pattern, e.g. 'libPPCS*'
  --unpack            dump a packed app's real DEX files and loaded native
                      libraries from the running app (takes a package name;
                      needs root on the device; see docs/app-decompile.md)

Output: tools/decompiled/<package>-<version>/ (see its INDEX.md).
Guide: docs/app-decompile.md
EOF
}

# The system jadx when installed (it needs Java 11+), else a pinned release.
run_jadx() {
    local jadx
    jadx=$(command -v jadx || echo "$(cached_zip jadx-1.5.7 "$JADX_URL" "$JADX_SHA256")/bin/jadx")
    chmod +x "$jadx"
    JAVA_HOME=$(find_java_home 11) "$jadx" "$@"
}

ghidra_headless() {
    local found
    for found in "${GHIDRA_HEADLESS:-}" "$(command -v ghidra-analyzeHeadless || true)" \
        "$(command -v analyzeHeadless || true)" /opt/ghidra/support/analyzeHeadless; do
        [ -n "$found" ] && [ -x "$found" ] && { echo "$found"; return 0; }
    done
    found=$(cached_zip ghidra-12.2 "$GHIDRA_URL" "$GHIDRA_SHA256")
    chmod +x "$found"/ghidra_*/support/* "$found"/ghidra_*/Ghidra/Features/Decompiler/os/*/*
    echo "$found"/ghidra_*/support/analyzeHeadless
}

# Pseudo-C for each arm64 library matching $2, written to $1/native/<lib>/.
decompile_native() {  # work pattern
    local work=$1 headless java so name
    headless=$(ghidra_headless)
    java=$(find_java_home 21)
    mkdir -p "$work/ghidra-project"
    for so in "$work"/jadx/resources/lib/arm64-v8a/*.so; do
        name=$(basename "$so" .so)
        # shellcheck disable=SC2254  # $2 is a pattern on purpose
        case $name.so in $2) ;; *) continue ;; esac
        note "Ghidra: $name (up to $GHIDRA_TIMEOUT s of analysis)"
        JAVA_HOME=$java "$headless" "$work/ghidra-project" "$name" -import "$so" -overwrite -deleteProject \
            -analysisTimeoutPerFile "$GHIDRA_TIMEOUT" -max-cpu "$GHIDRA_MAX_CPU" \
            -scriptPath "$HERE/lib/ghidra" -postScript ExportDecompiled.java "$work/native/$name" \
            >"$work/logs/ghidra-$name.log" 2>&1 ||
            warn "Ghidra failed on $name; see logs/ghidra-$name.log"
    done
    rm -rf "$work/ghidra-project"
}

attr() {  # file attribute -> first value of attribute="value"
    grep -o -m1 "$2=\"[^\"]*\"" "$1" | head -1 | cut -d'"' -f2
}

# shellcheck disable=SC2016  # backticks are Markdown, not command substitution
write_index() {  # work package version packed
    local work=$1 lib
    {
        echo "# $2 $3, decompiled"
        echo
        echo "Generated $(date -u +%F) by \`tools/app_decompile.sh\`. jadx output is close to"
        echo "the original Java/Kotlin; Ghidra output is C-like pseudocode, not source."
        case $4 in
            no) ;;
            unpacked)
                printf '\n**Unpacked from memory (ijiami):** the real DEX files and loaded native\nlibraries were dumped from the running app. Classes that had not been loaded\nbefore the dump may still contain stubs, and VMP `native` methods are not in the\nDEX. See `logs/unpack.log` and docs/app-decompile.md.\n'
                ;;
            *)
                printf '\n**Packed (ijiami):** the real code is encrypted in this APK, so\n`jadx/sources` only holds the loader. Run `tools/app_decompile.sh --unpack <package>`\nwhile the app runs on a rooted device (docs/app-decompile.md), or decompile the\nlast unpacked version (CloudEdge 6.3.7).\n'
                ;;
        esac
        echo
        echo "## Layout"
        echo
        echo "- \`jadx/sources/\`: Java/Kotlin sources (obfuscated names are renamed)"
        echo "- \`jadx/resources/\`: \`AndroidManifest.xml\`, \`res/\`, \`assets/\`, \`lib/<abi>/*.so\`"
        echo "- \`native/<lib>/\`: Ghidra pseudo-C (\`all_functions.c\`, \`functions.tsv\`, \`functions/\`)"
        echo "- \`logs/\`: tool output"
        echo
        echo "## Where to start"
        echo
        (cd "$work/jadx/sources" && find . -maxdepth 3 -type d \( -name meari -o -name ppstrong \) | sort | sed 's#^\./#- `jadx/sources/#; s#$#/`: Meari SDK and app code#')
        (cd "$work/jadx/sources" && find . -name 'ServerUrl.java' | sort | sed 's#^\./#- `jadx/sources/#; s#$#`: cloud API endpoints#')
        echo
        echo "## Native libraries (arm64-v8a)"
        echo
        for lib in "$work"/jadx/resources/lib/arm64-v8a/*.so; do
            [ -e "$lib" ] || continue
            printf -- '- `%s`' "$(basename "$lib")"
            [ ! -d "$work/native/$(basename "$lib" .so)" ] || printf ' (decompiled in `native/%s/`)' "$(basename "$lib" .so)"
            echo
        done
    } >"$work/INDEX.md"
}

main() {
    local native="" target work packed=no apk pkg version dest unpack=no
    while [ $# -gt 0 ]; do
        case $1 in
            --native) native='*' ;;
            --native=*) native=${1#--native=} ;;
            --unpack) unpack=yes ;;
            -h | --help) usage; exit 0 ;;
            -*) usage; exit 2 ;;
            *) [ -z "${target:-}" ] || { usage; exit 2; }; target=$1 ;;
        esac
        shift
    done
    [ -n "${target:-}" ] || { usage; exit 2; }

    if [ "$unpack" = yes ]; then
        case $target in
            */* | *.apk | *.apkm | *.xapk | *.apks)
                die "--unpack takes an installed package name (the app must be running on a rooted device)" ;;
        esac
        need python3
        pick_device
        scratch_dir
        note "dumping $target from the running app on $ANDROID_SERIAL"
        if ! python3 "$HERE/app_unpack.py" --package "$target" --output "$SCRATCH/rebuilt.apk" \
            >"$SCRATCH/unpack.log" 2>&1; then
            cat "$SCRATCH/unpack.log" >&2
            die "could not unpack $target (see the message above and docs/app-decompile.md)"
        fi
        cat "$SCRATCH/unpack.log" >&2
        APKS=("$SCRATCH/rebuilt.apk")
        packed=unpacked
    else
        if [ -e "$target" ]; then
            collect_apks "$target"
        else
            pick_device
            scratch_dir
            note "pulling $target from $ANDROID_SERIAL"
            pull_package "$target" "$SCRATCH/pulled"
            collect_apks "$SCRATCH/pulled"
        fi
        for apk in "${APKS[@]}"; do
            unzip -Z1 "$apk" 'assets/ijm_lib/*' >/dev/null 2>&1 && packed=yes
        done
        [ "$packed" = no ] ||
            warn "this version is packed (ijiami): its Java code is encrypted; run '$0 --unpack <package>' while the app runs on a rooted device (see docs/app-decompile.md), or decompile an unpacked version"
    fi

    # Built next to the final folder so the move is instant; left over only if a
    # run fails. No leading dot: Ghidra rejects project paths that contain one.
    work=$DECOMPILE_DIR/in-progress
    rm -rf "$work"
    mkdir -p "$work/logs"
    [ "$unpack" = no ] || cp "$SCRATCH/unpack.log" "$work/logs/unpack.log"
    note "jadx: decompiling ${#APKS[@]} APK file(s), a few minutes"
    run_jadx --show-bad-code --deobf --deobf-cfg-file-mode overwrite \
        --use-kotlin-methods-for-var-names apply-and-hide --comments-level info \
        -d "$work/jadx" "${APKS[@]}" >"$work/logs/jadx.log" 2>&1 ||
        warn "jadx reported errors (usual for a few classes); see logs/jadx.log"
    [ -f "$work/jadx/resources/AndroidManifest.xml" ] || die "jadx produced no output; see $work/logs/jadx.log"
    pkg=$(attr "$work/jadx/resources/AndroidManifest.xml" package)
    version=$(attr "$work/jadx/resources/AndroidManifest.xml" android:versionName)

    [ -z "$native" ] || decompile_native "$work" "$native"
    write_index "$work" "$pkg" "$version" "$packed"
    dest=$DECOMPILE_DIR/$pkg-$version
    rm -rf "$dest"
    mv "$work" "$dest"
    note "done: $dest (start with its INDEX.md)"
}

main "$@"

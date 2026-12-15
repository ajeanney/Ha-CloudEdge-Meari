# shellcheck shell=bash
# Helpers shared by the tools/*.sh entry points. Sourced, never run.

# shellcheck disable=SC2034  # used by the scripts that source this file
REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
: "${TOOLS_CACHE:=$HOME/.cache/cloudplus-tools}"

die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
note() { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
need() { for tool; do command -v "$tool" >/dev/null || die "missing tool: $tool"; done; }

# Sets SCRATCH to a per-run temporary folder, removed when the script exits.
scratch_dir() {
    [ -z "${SCRATCH:-}" ] || return 0
    SCRATCH=$(mktemp -d)
    trap 'rm -rf "$SCRATCH"' EXIT
}

sha256() {
    if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1
}

fetch_verified() {  # url sha256 dest
    need curl
    curl -fL --progress-bar -o "$3" "$1"
    [ "$(sha256 "$3")" = "$2" ] || { rm -f "$3"; die "checksum mismatch for $1; try again"; }
}

# Downloads a pinned zip once into TOOLS_CACHE/<name> and prints that folder.
cached_zip() {  # name url sha256
    local dir=$TOOLS_CACHE/$1
    if [ ! -d "$dir" ]; then
        need unzip
        mkdir -p "$TOOLS_CACHE"
        note "downloading $1 (one-time, into $TOOLS_CACHE)" >&2
        fetch_verified "$2" "$3" "$dir.zip"
        unzip -q "$dir.zip" -d "$dir.partial" && mv "$dir.partial" "$dir"
        rm -f "$dir.zip"
    fi
    echo "$dir"
}

# Prints a JDK home whose java is version $1 or newer: JAVA_HOME, the java on
# PATH, then the usual install folders (Linux, macOS).
find_java_home() {
    local home path_home="" v
    command -v java >/dev/null &&
        path_home=$(cd "$(dirname "$(readlink -f "$(command -v java)")")/.." && pwd)
    for home in "${JAVA_HOME:-}" "$path_home" /usr/lib/jvm/* /Library/Java/JavaVirtualMachines/*/Contents/Home; do
        [ -x "$home/bin/java" ] || continue
        v=$("$home/bin/java" -version 2>&1 | awk -F'"' '/version/ { print $2; exit }')
        v=${v#1.}
        v=${v%%[._+-]*}
        if [ "${v:-0}" -ge "$1" ] 2>/dev/null; then echo "$home"; return 0; fi
    done
    die "no Java $1 or newer found; install a JDK $1+ (or set JAVA_HOME to one)"
}

# Fills APKS with the APK files of each argument: an .apk, a folder of split
# APKs, or a bundle (.apkm from APKMirror, .xapk, .apks, .zip).
collect_apks() {
    local arg dir
    APKS=()
    for arg; do
        case $arg in
            *.apk) APKS+=("$arg") ;;
            *.xapk | *.apks | *.apkm | *.zip)
                need unzip
                scratch_dir
                dir=$(mktemp -d "$SCRATCH/bundle.XXXX")
                unzip -q -o "$arg" '*.apk' -d "$dir"
                APKS+=("$dir"/*.apk) ;;
            *) [ -d "$arg" ] || die "not an APK, bundle or folder: $arg"
               APKS+=("$arg"/*.apk) ;;
        esac
    done
    [ -e "${APKS[0]:-}" ] || die "no APK files in: $*"
}

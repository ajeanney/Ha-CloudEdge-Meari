# Decompiling the official apps

To learn how an official Meari-family app (CloudEdge, CloudHome, Arenti, ...)
talks to the cloud and to the cameras, decompile it and read the code. One
command produces Java/Kotlin sources and, optionally, pseudo-C for the native
libraries that hold the P2P and video code.

> **Keep agent docs in sync:** when
> [`tools/app_decompile.sh`](../tools/app_decompile.sh) or
> [`tools/lib/`](../tools/lib/) change commands, defaults or output layout,
> update this page in the same change.

## Usage

```bash
./tools/app_decompile.sh ~/Downloads/cloudedge.apkm          # .apk, folder of split APKs, .apkm/.xapk/.apks
./tools/app_decompile.sh com.cloudedge.smarteye             # pull it from the redroid guest or adb's only device
./tools/app_decompile.sh --native com.cloudedge.smarteye    # also decompile all arm64 native libraries (slow)
./tools/app_decompile.sh --native='libmr*' cloudedge.apkm   # only the native libraries matching a pattern
```

Output goes to `tools/decompiled/<package>-<version>/` (gitignored). Running
again for the same version replaces it. **Start with its `INDEX.md`**: it lists
where the Meari SDK code, the cloud API endpoints (`ServerUrl.java`) and the
native libraries are.

| Folder | Contents |
|---|---|
| `jadx/sources/` | Java/Kotlin sources, with obfuscated names renamed |
| `jadx/resources/` | `AndroidManifest.xml`, `res/`, `assets/`, `lib/<abi>/*.so` |
| `native/<lib>/` | Ghidra pseudo-C: `all_functions.c`, `functions.tsv` (index), `functions/` (one file per function) |
| `logs/` | jadx and Ghidra output |

Getting the app: copy it from a phone with
`./tools/app_capture.sh pull-apk <package>`, download an `.apkm` from
APKMirror, or install it on redroid and pass the package name (see
[app-capture.md](app-capture.md)).

## Requirements

Bash, `unzip`, `curl`, and a JDK: 11+ for jadx, 21+ for `--native`. The script
finds one in `JAVA_HOME`, on `PATH` or in the usual install folders, so an
older default `java` is fine. jadx and Ghidra are used when installed;
otherwise pinned, checksum-verified releases are downloaded once into
`~/.cache/cloudplus-tools/` (jadx ~80 MB, Ghidra ~900 MB unpacked).

Timing on a laptop: jadx takes about 2 minutes. Ghidra takes minutes to an
hour per native library; `--native` on all of them can take hours, so prefer a
pattern.

## Packed apps

Recent versions (CloudEdge 6.4.0+) are packed with ijiami: their Java code is
encrypted inside the APK and only decrypted in memory at runtime. jadx then
shows only the 5-class loader; the script warns and says so in `INDEX.md`.
Their native libraries are protected too (6.4.0 strips them to 8 sections and
2 exported symbols, against ~29 and hundreds in 6.3.7), so Ghidra has far less
to work with. Decompile the last unpacked version instead (CloudEdge 6.3.7):
the cloud and camera protocols are what the integration needs, and they move
slowly.

## Settings

Environment variables: `DECOMPILE_DIR` (default `tools/decompiled/`),
`TOOLS_CACHE` (default `~/.cache/cloudplus-tools`), `JAVA_HOME`,
`GHIDRA_HEADLESS` (path to an `analyzeHeadless` to use), `GHIDRA_TIMEOUT`
(analysis seconds per library, default `3600`), `GHIDRA_MAX_CPU` (default: all
cores), `JADX_URL`/`JADX_SHA256` and `GHIDRA_URL`/`GHIDRA_SHA256` (pinned
releases).

## For agents

Read `INDEX.md` first, then grep `jadx/sources/` rather than opening files at
random: `ServerUrl.java` for endpoints, `com/meari/sdk/` for the SDK (request
signing, device beans, P2P setup), `com/ppstrong/` for the app UI. Native
function names are mostly Ghidra's (`FUN_<address>`); search `all_functions.c`
for string constants and exported JNI names (`Java_...`). Cite file paths when
you report findings; the decompiled tree is local and never committed.

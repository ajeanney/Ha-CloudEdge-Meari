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
./tools/app_decompile.sh --unpack com.cloudedge.smarteye    # packed app: dump DEX/libs from the running app (root)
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

Bash, `unzip`, `curl`, and a JDK: 11+ for jadx, 21+ for `--native`. `--unpack`
also needs `python3` (3.12+) and a rooted device with `adb` (the redroid guest
works). The script finds a JDK in `JAVA_HOME`, on `PATH` or in the usual install
folders, so an older default `java` is fine. jadx and Ghidra are used when installed;
otherwise pinned, checksum-verified releases are downloaded once into
`~/.cache/cloudplus-tools/` (jadx ~80 MB, Ghidra ~900 MB unpacked).

Timing on a laptop: jadx takes about 2 minutes. Ghidra takes minutes to an
hour per native library; `--native` on all of them can take hours, so prefer a
pattern.

## Packed apps

CloudEdge 6.4.0+ is packed with ijiami. The APK only contains a small loader
(`s.h.e.l.l`, `assets/ijm_lib/`, `assets/ijiami.*`, `assets/IJMDal.Data`): the
real DEX files are decrypted into `[anon:dalvik-DEX data]` mappings at runtime,
and protected native libraries (`libmrav`, `libmrble`, `libmrplayer`,
`libppsaudio`) have their code encrypted at rest and decrypted when loaded.

Run `--unpack` while the app is running on a rooted device (redroid works):

```bash
./tools/app_capture.sh redroid-up
./tools/app_capture.sh install ~/Downloads/cloudedge-6.4.0.apkm
./tools/app_capture.sh screen          # log in, open the camera/live view if you need those classes
./tools/app_decompile.sh --unpack --native='libmr*' com.cloudedge.smarteye
```

The unpacker ([`tools/app_unpack.py`](../tools/app_unpack.py)) reads
`/proc/<pid>/maps` and `/proc/<pid>/mem` through the root adb shell (Frida
injection is blocked by this packer, so it is not used). It dumps the
decrypted DEX files, recomputes their stale checksums, reconstructs loaded
native libraries from memory, restores the real `.dynsym` table (6.4.0 keeps it
in the file but fakes its section header, which hides every symbol from
Ghidra), rebuilds a temporary APK with the device's base resources, and hands
that to the normal jadx/Ghidra pipeline. The dump details are in
`logs/unpack.log` and `INDEX.md` marks the tree as unpacked.

Limits to know when reading the output:

- **Java methods are decrypted lazily, per class.** Loading a class decrypts
  its methods in the DEX in place, so a snapshot contains real code for classes
  loaded since the process started and stubs for classes not loaded yet. Use
  the app (log in, open the screens/camera you care about) before running the
  unpacker, without restarting it; rerun to replace the tree with a fuller one.
  `ServerUrl` and the data beans are normally already complete at the login
  screen.
- **Some methods are VMP `native` methods.** `static { C.i(id); }` classes and
  `public native` Java methods are executed by the native VM; their Dalvik code
  is not in the DEX. They need native analysis or runtime tracing.
- **Native libraries are only decrypted once loaded.** `libmrav`, `libmrble`,
  `libmrplayer` and `libppsaudio` are loaded early; `--unpack` warns about any
  protected split library that was not loaded. Open the matching app feature
  and rerun to include it.

The last unpacked version (CloudEdge 6.3.7) remains a useful baseline for the
cloud and camera protocols, which move slowly; diff it against the 6.4.0 tree
to see what changed.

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

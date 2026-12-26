# Streaming Behaviour

How the integration starts, sustains and recovers a live session on top of
the [low-level protocol](protocol.md).

> 🛠 **Agents: keep this file in sync with the code.** Any change to
> live-start ordering, wake retry, source-idle recovery, the idle stream,
> MPEG-TS fan-out, or muxer timing rules must be reflected here in the
> same change. See [AGENTS.md](../AGENTS.md) for the full doc-maintenance
> policy.

## Live-start: send immediately after handshake

Direct evidence from the official CloudEdge app pcaps: the IVA handshake
sits in KCP push `sn=0` and `START_LIVE` in KCP push `sn=1` **back-to-back**,
with no delay between them and no wait for any camera-side echo or peer
confirmation.

- In the captured KCP stream: `sn=0` carries the IVA handshake `0x7012` and
  `sn=1` carries VVP `START_LIVE` (cmd `0x11FF`), back-to-back. Reproduce with
  your local capture tooling (see [`AGENTS.local.md`](../AGENTS.local.md)).

Earlier we gated `START_LIVE` on the camera echoing its IVA handshake (or a
short grace after media-peer confirmation). Both turn out to be wrong: on
some post-dormancy starts the camera ACKs our KCP push but **never echoes
the handshake AND ignores a `START_LIVE` sent later**, so the stream
silently stalls until a full reconnect. Sending `START_LIVE` in the same
burst as the handshake — the way the official app does — fixes that class
of stalls.

The engine therefore sends `kcp.send_handshake()` and a `START_LIVE` (reason
`startup`) back-to-back at session start, before entering the main loop.
`live_started = True` is set immediately so the keepalive and idle-retry
paths take over from there.

### Experimental read-only SD enumeration

Normal live sessions are unchanged. A diagnostic caller may explicitly
construct a **separate** `P2PStreamer(sd_query=SdQuery(...))` using an already
authenticated API client, with a verified HTTP camera credential and VVP
signer. The caller must prevent parallel use of the same camera and must
not log in again just for enumeration (that can revoke the app/HA token).
The existing discovery, wake, ICE/TURN and KCP transport is reused; legacy
PPCS devices are rejected.

In this mode, the IVA handshake is followed by a `0x8000` query instead of
`START_LIVE`. Only the corresponding `0x8001` response is handled; media is
discarded. The opt-in month-first mode sends seq 0 for month, then seq 1
for day after a valid month response. No day request is sent on month error. Live starts, live reissue/recovery, snap keepalive ticks and
E2EE fallback are disabled. The response deadline defaults to 10 seconds
and is capped at 15 seconds **after each send**; discovery/wake still follow
their existing budgets. A matching malformed/rejected response or timeout
ends the session without another application-level request. KCP's normal
transport retransmissions and acknowledgements remain active. The caller
must use the existing worker/executor, not block the HA event loop.

For modern COOAU battery cameras, the manual **SD Recording Test** button
queues a month-first read-only search on the existing coordinator watch thread.
The diagnostic selects today if listed, otherwise the most recent listed day
not later than today. If no such day exists it sends no day command. Explicit
non-diagnostic day selection must not silently change the requested date.
It rejects active viewers/live streams and charging mode; a request expires
after five seconds if the camera cannot be idle. While the test runs, the
normal camera worker cannot start another P2P session. No additional login,
automatic timer or recording settings change is introduced. Close live
views before testing. Success logs the number of recording intervals;
a valid empty list counts as success. Diagnostic logs contain only status
codes, counts, flags and fixed error categories, never credentials, dates,
contents, addresses or recording times. The HA local date is used provisionally.

The C5/B411B authentication was independently checked against nine captured
requests. Actual hardware returned HTTP 200 for both month and a previously
listed day; a query for an unlisted day returned HTTP 500. The full live regression suite and timezone remain to be validated.
See [protocol.md](protocol.md).

The optional **SD Playback Test** queues the same isolated month/day search.
If a recorded interval exists, the worker sends native playback start for
the latest reported interval on the selected day. It routes only playback
media to the existing parser, waits for a recovery keyframe, and counts
accepted video frames/bytes without keeping video or exposing it to clients.
It sends the native playback stop once after a keyframe and ten accepted
frames, or after ten seconds, then allows up to 750 ms for the stop echo.
On cancellation/exception the worker attempts stop before transport teardown;
actual delivery is best-effort. The start/stop echoes are reported separately
from media counters; they are not proof of video decoding or playback.
No live START/STOP or additional login is used. C5 hardware returned ten
accepted video frames and one recovery keyframe; the KCP stop was acknowledged,
but no separate stop echo arrived. Camera-clock alignment and the full live
regression remain unverified.

The separate experimental HA media source now browses eligible cameras,
the most recent twelve calendar months, recorded days and recording intervals.
Listing a month uses one month request; listing a day uses month then exact
day, refusing unavailable days instead of selecting another day. Results
are cached for 120 seconds (32 lists maximum); opening the source or a camera
folder does not wake the camera. It never creates a second camera session
alongside a live stream. Cache misses are serialized; simultaneous requests
reuse a fresh cached result. The browser waits up to 25 seconds for the idle
worker and retries one transient enumeration failure after a two-second
cooldown (including a malformed HTTP 200 response). Each retry uses a fresh
P2P session only after normal worker cleanup. Authentication rejections,
unsupported cameras, and playback failures are not retried. Live viewers
and charging mode retain priority; the browser never forces a live stop.
A persistent busy camera gets a specific busy error instead of a generic
SD list error. There is no background polling or recording settings change.

Resolving a recording revalidates the exact interval on the camera and collects
accepted Annex-B frames starting at a recovery keyframe. The 30-second preview
cap is removed: use the selected interval, and reject incomplete recordings
instead of claiming that a short clip is complete. Native playback stops at
the interval boundary, on cancellation, after a media stall, or on storage
exhaustion. The raw spool is bounded to 512 MiB with a free-space reserve;
no recording is silently cut to meet these limits. Actual longer camera
sessions remain to be tested.

Video is copied, not transcoded. Camera G.711 µ-law audio (8 kHz) is aligned
against the first video timestamp, padded with silence for missing time ranges,
and encoded as AAC-LC (16 kHz) if audio packets are present. FFmpeg muxes to
fragmented MP4 with estimated constant video frame rate. A C5 hardware
test played 13.13 s of 2304 × 1296 H.264 video with 13.06 s of AAC audio
and a non-silent signal. Longer real recordings, A/V sync by listening and
duration accuracy over extended sessions remain to be validated.

Video, audio and MP4 are anonymous temporary files under the HA config
storage directory, not publicly served, and closed after use/expiry; only
one completed clip is cached. The authenticated media source returns a signed
URL and serves byte ranges in 256 KiB chunks, so the complete recording need
not reside in RAM. The camera transfer and remux still finish before playback
starts; direct playback while the camera is transferring is future work.

### The TURN relay probe must not block live-start

Before media starts, the native SDK sends a short TCP probe to the TURN host
(port 9371, see `relay_probe.py`). Its result never gates the media path:
permissions, channel binds and `START_LIVE` proceed whether it succeeds or
not. Some relays accept the TCP connection but never answer; a synchronous
probe then waits out all four receive timeouts on each probed host (the relay
IP and its hostname, usually the same server), stalling the first video frame
by ~10 s even though media then flows through that same relay within
milliseconds. The engine therefore sends the identical probe frames from a
background thread (`start_relay_probe`) and continues immediately; the
`TURN relay probe ok|failed` log line is emitted when the probe finishes.
If the probe thread cannot start, the engine logs the failure and continues
without the optional probe rather than aborting media startup.

Legacy `deviceP2P=ppcs` cameras have no KCP/IVA handshake. Once PPCS confirms
the direct peer, the engine sends the same VVP `START_LIVE` immediately on
reliable channel 0. Its authentication omits the modern licence component;
waiting for a control echo or adding one makes older cameras ignore the live
request.

## Dormancy wake supports both native sequences

A dormant snap (battery / solar) camera can follow either of two sequences in
official-app captures. Newer cameras provide coturn while dormant and wake from
the **SDP offer / live request**; their `status=online` push can lag 40–57 s,
so gating that path on status makes startup needlessly slow. Some older cameras
withhold coturn while dormant: the app sends its signaling + HTTP wake first,
waits for the pushed `online` status on the same MsgSvr connection, and only
then requests coturn.

The engine supports both without model-specific guesses:

- On `status=dormancy` it first requests coturn. If credentials arrive, it
  allocates the relay and enters `_negotiate_dormant_offer`: re-issue the SDP
  offer and re-fire `send_wake_connect` + HTTP `wake_device` every few seconds
  while polling for the camera's delayed SDP answer and trickle candidates.
  The answer is the wake confirmation for this fast path.
- If the dormant coturn request times out or returns no credentials, the engine
  keeps the same MsgSvr session, sends the signaling + HTTP wake immediately,
  and waits in short intervals for that camera's pushed `online` status. It
  retries coturn throughout the same wake budget and continues with the fresh
  online NAT/contact data once credentials become available.
- Signaling wake uses the status keepalive endpoint as a route only. Its two
  connect frames address `node=dev`, `domain=<device UUID>` and carry separate
  outer SIDs; forwarding the status response's `natsvr` identity verbatim is
  tolerated by some cameras but ignored by others.
- `DORMANCY_WAKE_TIMEOUT_S` (≈75 s) bounds each dormant wake phase before
  giving up to the next signaling candidate / a fresh session.
- If neither dormant-offer nor pre-relay wake produces coturn credentials
  within that budget, move to the next signaling candidate instead of spending
  TURN allocation retries on an empty address.

This brought cold-start latency from ~70 s (status-polling) down to ~14 s,
matching the app.

**The watchdogs must not restart underneath an active wake.** A deep-dormancy
wake routinely takes 30–45 s, but the no-first-video restart fires at
`LIVE_STARTUP_STALL_RESTART_S` (25 s) and the debug harness stall restart at
~30 s. Left unguarded they tear the session down *mid-wake*, lose all wake
progress, and — because the camera often only comes online around 40 s — the
stream never starts (observed as a session that sends `START_LIVE` then dies
immediately, 0 frames). The engine therefore exposes `awaiting_wake` while the
offer-driven wake is in progress (set on `dormancy`, cleared once the camera's
SDP answer yields candidates); the HA coordinator (`_stream_video_stale`) and
the debug stall watchdog both **skip the restart while it is set**, and the
coordinator starts its first-video clock from when the wake *completes*, not
from session start. A truly stuck wake still ends on its own when the engine's
`DORMANCY_WAKE_TIMEOUT_S` budget expires, after which the session restarts
normally.

The debug harness `--wake-timeout` default is 90 s to account for worst-case
deep-dormancy wakes (a 25–45 s wake plus first-keyframe time can exceed the
old 45 s window).

## Source-idle recovery (sustaining the stream)

The `0x888E` VVP heartbeat keeps the **P2P session** alive. Native QHD HEVC
captures send one startup `START_LIVE`, then VVP heartbeats, then `STOP_LIVE`;
they do not proactively send `START_LIVE` while video is flowing. Re-sending it
mid-flow can make WAN relay sessions go silent on this camera.

The integration therefore:

- Uses VVP heartbeats while video is flowing.
- Late client joins use the cached PAT/PMT + keyframe seed; they do **not**
  proactively send another `START_LIVE` while video is current. A join-triggered
  `START_LIVE` is only used if the source is already stale enough to be in the
  reactive recovery path.
- **Reactively** re-issues `START_LIVE` when video stalls with no
  recoverable KCP gap (~5 s, `idle_start_live_retry_s`), repeating every few
  seconds. This fires whether the camera went fully silent or is still
  sending only audio — **do not** gate it on total UDP silence, the camera
  often keeps audio going after video stops. It also covers the "camera
  ACKed our handshake/live request but never pushed video" case where
  `_video_wait_s` falls back to `now - live_started_at` so the retry path
  still arms.

The idle retry path does **not** short-circuit the reconnect check: if a
session has stayed without video past `source_idle_reconnect_s` it still
gives up, even though several retry pings were issued. Without this,
retries would loop forever on a truly stuck camera.

QHD/HEVC uses a longer reconnect budget than H.264. WAN relay captures show
that the official app tolerates short HEVC pauses and keeps the existing
session alive; reconnecting too quickly can push a snap camera back through
dormancy/offline signaling, which is much slower than waiting out a temporary
source pause.

This resumes far faster than a full reconnect and avoids re-waking a
battery camera, which is itself flaky right after a dormancy transition.
A full reconnect remains the final escalation if the camera still doesn't
resume.

**Live-session cap.** Some firmwares (ieGeek BM5, ZY-C2) end every live
session ~118 s after `START_LIVE`, direct or relayed, without a close message.
Neither `START_LIVE` nor heartbeats revive it. A silence that starts 110–130 s
into the session is treated as that cap and reconnects after 1.5 s
(`LIVE_SESSION_CAP_*`), with or without a pending KCP gap (the cap can leave
one that gap skipping never fills). A silence outside that window keeps the
normal budget, so cameras without a cap don't reconnect on brief radio pauses.
The camera accepts a second concurrent session with a different client UUID;
the official app doesn't use one, and neither does the engine.

**Silent from the start.** A session can get no KCP payload at all after
`START_LIVE`, on a first wake as well as right after the cap. In those
sessions the camera sent no UDP from START_LIVE on, the `START_LIVE`
re-issues never revived it, and a fresh session got video within seconds.
Healthy sessions get their first frame 0.6–2.1 s after `START_LIVE`. So a
session with no payload yet reconnects after
`LIVE_FIRST_PAYLOAD_RECONNECT_S` (8 s, one re-issue) instead of the idle
budget. Once any payload has arrived, pauses keep the normal budget above.

## Direct-LAN media

On the camera's LAN, TURN is still allocated and advertised as fallback, but the
native app moves QHD media to the direct host pair once ICE nominates it. The
engine mirrors that: it gives startup a short direct-ICE grace before KCP, keeps
rapid ICE checks going while seeking a direct peer, stops candidate fanout once
direct KCP is confirmed, and gives confirmed direct sessions a longer
source-idle window before reconnecting. The IVA handshake carries the P2P
connect mode once a direct ICE peer answers, otherwise RELAY; some cameras
pick their media path from it (see [protocol.md](protocol.md#kcp--iva)).

Legacy PPCS is direct by design. The engine obtains the camera's LAN/public
endpoints from its device-provided PPCS roots, punches both, and keeps the
confirmed endpoint for the session. Peer discovery gets the full dormancy-wake
budget because an older battery camera may register late. After connection,
heartbeats sustain the session; `START_LIVE` is reissued for wake retries,
stale client joins, and source-idle recovery, but not while video is current.

## Timing rules

- Camera timestamps can be unstable across stalls, especially with HEVC and
  AUTO. The muxer **generates stable video PTS** with a fixed step and
  caps audio lead so audio cannot run seconds ahead while video is stalled.
  The step is the camera's mean frame interval over the current unbroken
  timestamp run (`CameraFrameInterval`, 15 fps until 30 frames are seen):
  a hardcoded 15 fps made 20 fps cameras drift behind in MSE/HLS players.
- **Video PTS stays monotonic across reconnects.** A single muxer feeds one
  unbroken TS stream for the whole live session, but a reconnect restarts the
  ffmpeg child. The muxer carries the PTS base forward instead of resuming at
  0, otherwise consumers see a backward jump — HA's `stream_worker` wrap-
  corrects it by +2³³ and aborts with a "Timestamp discontinuity" (ffplay
  tolerates it, so the debug harness never reproduces this).
- **Do not inject old video frames** to hide loss. It creates visible time
  travel.
- The one exception is the **still bridge**. A snap camera that is awake
  with no live video for `LIVE_STILL_BRIDGE_S` (3 s), during a wake, a stall
  or a reconnect, gets the idle still (the latest keyframe) at the idle rate
  in whatever muxer is running, so consumers like Frigate (offline after
  20 s without frames) never see the stream die. It shows a freeze, not a
  replay: live resumes only from its own next keyframe, with its PTS steps
  restarted.
- When the source stops sending frames, the integration can only recover
  KCP, request keyframes, reconnect, or wait. It cannot make missing
  high-bitrate camera frames appear without transcoding or fabricating
  video.
- AUTO startup should not publish a tiny stale seed immediately. It should
  wait briefly for the adaptive stream to settle so players open on current
  media.

## MPEG-TS fan-out

- Maintain one P2P session per camera stream and fan out the same MPEG-TS
  TCP stream to all consumers.
- One port, two forms. `stream_source` is
  `http://<host>:<port>/stream.ts?token=<token>`: the server answers a GET
  with a `200` and `Content-Type: video/mp2t`, then streams. The token is
  random per `StreamServer` (so per entry load); a missing or wrong token gets
  a `403`, another path a `404`. Every consumer resolves `stream_source` on
  open (the port is random anyway), so none of them needs to know the token.
  A client that sends nothing for 0.3 s is a raw TCP reader
  (`tcp://127.0.0.1:<port>`) and gets the bare stream, but only from a
  loopback address: it can't carry the token. HA needs
  the HTTP form: go2rtc reports no `url` for a raw TCP producer, and HA's
  go2rtc client (`Producer.url` is required) then fails every WebRTC offer
  with `unknown_error` while that producer runs, so the frontend falls back
  to HLS. Seen with HA 2026.3 and its bundled go2rtc 1.9.14.
- The local TCP listener is health-checked whenever HA requests a stream
  source. If its accept thread stopped unexpectedly, it is recreated and HA
  receives the new port instead of repeatedly opening a dead endpoint.
  Entity updates only read the current port (`current_stream_port`) to
  decide whether HA should re-pick its WebRTC provider; they never run the
  health check, which takes a lock and may rebind on the event loop.
- New clients need **PAT/PMT plus a current keyframe seed** before live
  packets.
- Idle streams reuse the latest keyframe/still with the same advertised
  stream properties and low refresh cost; they should **not** push still
  frames at high FPS.
- Video is copied. Audio-only encoding (G.711 µ-law → AAC) is expected.
  **Avoid video transcoding** so low-power Home Assistant hosts remain
  usable.

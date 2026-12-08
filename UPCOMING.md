# Upcoming features

Ten proposed features, ordered to build the playback foundation before richer viewing experiences. Features 1–3 are implemented; features 4–10 remain planned.

## 1. Connection-aware playback engine — implemented

- **Outcome:** Switch channels, seek movies, and record without competing for a provider's limited connections.
- **Approach:** Extend the existing upstream queue into a session manager with cancellation, explicit playback ownership, and configurable provider connection limits. Add a bounded On Demand disk cache that serves overlapping browser ranges locally; retain shared-stream recording for live playback.
- **Acceptance:** Browser range requests do not produce duplicate-connection 409s; canceled requests never open stale streams; active upstream connections stay within the configured limit; cache eviction respects disk limits and active readers.
- **Dependencies:** None; this extends the existing queue rather than adding a second connection controller.

## 2. Adaptive playback and recovery — implemented

- **Outcome:** Reduce stuttering and recover from transient failures without unnecessary channel changes.
- **Approach:** Use existing transfer and buffer diagnostics to tune buffering within limits. Add bounded reconnects with backoff, distinguish network failures from codec failures, and show actionable playback status. Integrate the existing random-channel retry flow with session cancellation.
- **Acceptance:** Simulated jitter and outages produce bounded recovery attempts; manual channel selection cancels recovery; unsupported codecs do not cause endless reconnects; recording remains attached or reports a clear failure.
- **Dependencies:** Feature 1.

## 3. Live pause and rewind — implemented

- **Outcome:** Pause Live TV, replay recent moments, and return to the live edge.
- **Approach:** Feed the existing shared MPEG-TS connection through a bounded rolling disk buffer. Playback and recording continue to share that provider connection; local buffer playback can seek without reopening it. Expose the available rewind window and configure its 64 MB–1 GB budget in playback settings.
- **Acceptance:** Pause, rewind, and Go Live reuse the active playback session; circular writes expire old bytes within the configured budget; channel changes and shutdown release the owner-only buffer; recording remains attached to the upstream feed during local seeks.
- **Dependencies:** Features 1 and 2.

## 4. Electronic program guide

- **Outcome:** Browse what is on now and next, search programs, and select a channel directly from a schedule.
- **Approach:** Import a configured XMLTV source, match guide identifiers to playlist entries, and provide a virtualized schedule with timezone-aware timestamps. Support manual mapping where identifiers are missing or ambiguous.
- **Acceptance:** Guide navigation selects the correct channel and category; timezone and daylight-saving transitions display correctly; stale or missing guide data does not block playback; guide refreshes respect the provider's connection policy.
- **Dependencies:** Feature 1; requires a provider-supplied or user-configured guide source.

## 5. Scheduled DVR and recording library

- **Outcome:** Schedule programs or recurring recordings and manage playable recordings in the app.
- **Approach:** Build a persistent scheduler and recording library around the existing recording controls. Support manual time slots, guide-based scheduling, start/end padding, retention rules, and explicit connection-conflict handling. Finalize recordings safely after interruptions.
- **Acceptance:** Schedules survive app restarts; overlapping jobs never silently exceed provider limits; completed files pass media validation; failed jobs explain why; expired jobs are marked missed rather than recorded late. Explain that the app must run and the computer must remain awake.
- **Dependencies:** Features 1 and 4 for guide scheduling; manual scheduling does not require guide data.

## 6. On Demand library and discovery

- **Outcome:** Browse movies and series as a library rather than a flat channel list.
- **Approach:** Normalize titles, release years, seasons, and episodes while retaining original playlist names. Group episodes into series and add optional provider metadata or an explicitly configured external metadata source for artwork, descriptions, genres, and richer filters.
- **Acceptance:** Series episodes appear in numeric order; ambiguous titles remain browsable without incorrect merges; missing metadata has a useful fallback; Live TV keeps its channel-focused interface; external metadata requests are opt-in.
- **Dependencies:** Feature 1; enriched details depend on metadata availability and source licensing.

## 7. Continue watching and episode playback

- **Outcome:** Resume a movie where it stopped and continue a series in episode order.
- **Approach:** Persist playback position, duration, completion state, and stable content identity locally. Offer resume/restart controls and an optional next-episode countdown that hands over the existing playback session.
- **Acceptance:** Progress survives restarts and playlist reordering; completed items leave Continue Watching; countdown cancellation works; stale entries are identified rather than opening another title; Live TV never resumes to a saved movie timestamp.
- **Dependencies:** Features 1 and 6.

## 8. Offline download manager

- **Outcome:** Download On Demand titles for playback without the provider connection.
- **Approach:** Add a persistent download queue with pause, resume where byte-range support permits, progress, storage limits, and integrity checks. Yield the provider slot to interactive playback and keep incomplete files separate from finished downloads.
- **Acceptance:** Downloads resume safely after restart when supported; changed upstream files trigger a clean restart rather than corrupt concatenation; disk exhaustion fails clearly; completed files play offline; Live TV remains a recording workflow.
- **Dependencies:** Features 1 and 6; resumability depends on upstream range and validator support.

## 9. Codec compatibility and track controls

- **Outcome:** Play more containers and codecs while choosing audio languages and subtitles.
- **Approach:** Probe media once per content version and select direct playback, remuxing, audio conversion, or opt-in video transcoding based on browser capabilities. Expose available audio/subtitle tracks and prefer hardware acceleration only when supported, with a software fallback.
- **Acceptance:** A codec fixture matrix verifies each playback path; supported streams avoid unnecessary re-encoding; language changes and seeks preserve sync; unsupported subtitle formats receive a clear message; canceled playback stops FFmpeg and releases temporary files.
- **Dependencies:** Feature 1; requires FFmpeg and platform-specific capability checks.

## 10. Private household profiles

- **Outcome:** Keep separate favorites, watch progress, and viewing restrictions on the same computer without exposing provider credentials.
- **Approach:** Introduce local profiles with independent history and preferences, optional PIN-protected profile switching, and explicit category restrictions. Add an OS-backed credential-store integration where available, with a clearly disclosed local-file fallback and migration from the current config.
- **Acceptance:** Profile switching never leaks another profile's history or progress; restricted content is blocked by the API as well as hidden in the UI; shared credentials never reach browser responses or exports; migrations preserve existing favorites. Profile PINs are not presented as protection from someone with access to the OS account.
- **Dependencies:** Feature 7 for profile-specific resume state; credential-store support varies by platform.

## Delivery guardrails

- Preserve loopback-only access; none of these features implicitly enables LAN or public access.
- Keep credentials, provider URLs, playlist caches, viewing history, downloads, and recordings out of Git and diagnostic exports.
- Reuse existing playback, recording, search, sorting, favorites, and recent-history controls rather than creating parallel flows.
- Add deterministic tests for lifecycle cleanup, cancellation, connection limits, persistence, and failure paths before shipping each feature.
- Use synthetic media for automated tests; validate real provider/browser behavior separately without publishing personal data.

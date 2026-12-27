# Changelog

All notable changes to Butler are documented here. Format loosely follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Added
- **Index an existing music library in place** (`LIBRARY_DIR`). Mount a Lidarr/beets/NAS library read-only and Butler streams straight from it: no copy into Butler's own storage, your folder structure and filenames untouched, nothing under it ever modified or deleted. Reads embedded title/artist/album/album artist/track/disc tags and cover art (embedded or `cover.jpg`/`folder.jpg`), rescans incrementally for new, changed and removed files, and keeps Butler's database, cover cache and downloads separate in `/data`. Renamed/upgraded files are matched back to their old track so likes and playlists survive. The copy-based `uploads/` workflow is unchanged. See README, "Existing Music Library".
- **Pre-built Docker images on GitHub Container Registry** (`ghcr.io/dguckert/butler`), multi-arch (amd64 + arm64), published automatically by a GitHub Action whenever a `vX.Y.Z` release tag is pushed. Pull requests that touch the Docker build also get a build-only check. `desktop/` is now excluded from the Docker build context.
- Subsonic: `track`, `discNumber`, `albumArtist`, `path`, `size` on library songs; albums group under album artist and list tracks in disc/track order.

### Fixed
- Subsonic: `created` dates are now ISO-8601 (`T` separator) instead of SQLite's space-separated format, which strict clients such as Ultrasonic reject.
- Subsonic: `coverArt` is omitted when an album, artist or song has no cover, instead of being sent as `null` (non-nullable fields in some clients fail to deserialize it).
- Subsonic: `getArtists` reports a real `albumCount` instead of `null`.

## [1.1.0] - 2026-08-03

### Added
- **Single sign-on (SSO) login** via Google or any self-hosted OIDC provider (Authelia, Authentik, Keycloak, and similar) -- alongside the existing username/password accounts, not a replacement. Enable as many providers at once as you want (`OIDC_PROVIDERS` in `.env`); each shows as its own button on the login screen. New identities need an invite code the first time, exactly like normal registration, except the very first SSO login ever on a fresh server bootstraps the admin account.
- **Apple Sign In support** -- written and logic-verified (ES256 client-secret signing, `response_mode=form_post` handling), but shipped commented out pending real Apple Developer Program credentials. Straightforward to re-enable later.
- **API keys** -- generate a personal key from account settings (or `POST /auth/api-keys`) and use it in place of a password. Solves the gap SSO otherwise creates: SSO-only accounts have no real password, so without this they'd have no way to authenticate third-party Subsonic clients (DSub, Substreamer, Symfonium, etc.) or anything else that only understands username/password. No client-side changes needed -- a key just works as a password.
- **Android SSO support** -- server-select and login are now two separate screens (server address chosen once, remembered after), matching the flow most self-hosted mobile apps use. SSO opens in a Chrome Custom Tab (your browser's real session/password manager, not an in-app WebView) and hands control back to the app via a deep link once the provider redirects back.
- **Admin setting: automatic downloads toggle** -- turn off yt-dlp auto-fetching on play/search to freeze the library to what's already downloaded or manually uploaded. Existing songs keep playing either way; this only affects fetching new ones. Search also now honors this: with it off, `/search` stays local-only instead of still reaching out to YouTube live.
- **Expanded Subsonic API compatibility**: `getAlbumList2` (random/newest/frequent/recent/starred/alphabetical browsing -- previously missing entirely, which broke the primary "Albums" tab in most Subsonic clients), `getRandomSongs`, real playlist management (`createPlaylist`/`updatePlaylist`/`deletePlaylist`, not just read-only), `getLyricsBySongId` exposing Butler's real synced lyrics to any OpenSubsonic-aware client, a `setRating` shim onto the existing like/star system, `getOpenSubsonicExtensions` and the mandatory `openSubsonic: true` response flag (capability-detecting clients like Substreamer gate features -- including playlists -- on this being present), and valid-empty responses for `getGenres`/`getNowPlaying`/`getPodcasts`/`getInternetRadioStations`/`getBookmarks`/`getShares` so clients that probe them on connect don't treat an unimplemented feature as a broken server.
- **`CLIENT_API.md`** -- a full reference for anyone building their own client, covering the Subsonic-compatible layer, the complete native API (verified against the live schema and real request/response pairs), and a minimal end-to-end walkthrough for each.

### Fixed
- API key display had no way to actually copy it on mobile (plain text, no selectable field). Now a proper input with a Copy button.
- README incorrectly documented `lossless_downloads` as an env var (`ADMIN_LOSSLESS_DOWNLOAD`); it's actually a runtime admin-panel setting. Corrected, and documented alongside the automatic-downloads toggle.

## [1.0.0-beta] - 2026-07-29

Initial public beta release. Real album art and artist bios, live synced lyrics (web + Android), ListenBrainz scrobbling, Subsonic API compatibility (read-only), manual upload folder, cross-device playback sync, near-1:1 native Android app with offline downloads and Android Auto.

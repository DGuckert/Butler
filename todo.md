# Butler Feature Roadmap (`feat/exclusive-dac-lossless`)

## Phase 1: Audiophile Audio Engine & Lossless Pipeline
- [ ] **Lossless Sourcing (`downloader.py`)**
  - [ ] Refactor `downloader.py` into a modular provider interface (`ytdlp`, `tidal`, `local`)
  - [ ] Add Tidal / lossless FLAC downloading with automatic metadata, cover art, and `.lrc` lyric embedding
  - [ ] Fallback automatically to high-bitrate `yt-dlp` when a lossless source isn't available
  - [ ] Display real-time audio quality badges in the player bar (`24-BIT / 96kHz FLAC`, `16-BIT / 44.1kHz`, `OPUS`)
- [ ] **Exclusive DAC Mode (`desktop/` & `android/`)**
  - [ ] Integrate a native hardware audio backend in the Electron desktop app (`mpv --audio-exclusive=yes` or `cpal`/`rodio` sidecar)
  - [ ] Support WASAPI Exclusive (Windows), CoreAudio Hog Mode (macOS), and ALSA direct output (Linux)
  - [ ] Add sample-rate auto-switching to match the source FLAC natively without OS resampling
  - [ ] Add an **Exclusive Mode** toggle and output device selector to the player bar
- [ ] **Gapless Playback, Crossfade & DSP**
  - [ ] Implement dual pre-buffered audio decks for true zero-gap album playback
  - [ ] Add adjustable equal-power crossfade (1–12 seconds)
  - [ ] Add ReplayGain / LUFS loudness scanning on import for consistent volume normalization
  - [ ] Build a 10-band / parametric EQ with saved presets

## Phase 2: Offline Mode & Cross-Device Ecosystem
- [ ] **Offline Downloads (`desktop/` & `static/`)**
  - [ ] **Desktop (Electron):** Save downloaded FLACs, cover art, and synced lyrics to local disk (`%APPDATA%\Butler\offline\`) with a local SQLite/JSON index
  - [ ] **Web (PWA):** Add a Service Worker (`sw.js`) + Cache API / IndexedDB support for offline browser playback
  - [ ] Add one-click **Download** buttons on playlists, albums, and Liked Songs with green downloaded indicators (`↓`)
  - [ ] Queue offline plays, likes, and playlist edits to sync automatically when reconnected
  - [ ] Add an offline storage manager in Settings (view cache size, clear unused downloads)
- [ ] **Spotify Connect–Style Device Handoff**
  - [ ] Add a **Connect to a Device** picker in the bottom-right player bar
  - [ ] Allow real-time playback transfer, queue sync, and remote volume control between Desktop Exclusive DAC, Android, and Web tabs

## Phase 3: Theme Engine, Dedicated Settings & Spotify UI Overhaul (`static/`)
- [ ] **Theme Engine & Custom Colors**
  - [ ] Add built-in visual themes: **iOS Liquid Glass** (frosted blur + specular rim catchlights), **Spotify Classic Dark**, **AMOLED Pure Black**, and **Custom CSS**
  - [ ] Add a **Custom Accent Color** picker + **Chameleon Dynamic Mode** (automatically tints UI accents and ambient gradients to match the current album cover)
- [ ] **Dedicated User Settings Page (`/settings`)**
  - [ ] Create a full, dedicated Settings page (separate from `/admin`) accessible from the user profile menu
  - [ ] Organize into clean sections: **Appearance & Themes**, **Audio & Exclusive DAC**, **Offline Storage & Cache**, **Playback (Crossfade / Gapless / Normalization)**, and **Integrations / Stream Overlay Webhook**
- [ ] **Three-Column Spotify Layout & Dynamic Visuals**
  - [ ] Redesign main view into a 3-column layout: Library sidebar (with playlist folders & pins), dynamic center feed, and collapsible **Now Playing** right sidebar
  - [ ] Build a **Now Playing** right sidebar showing big cover art, artist bio (`artist_info.py`), credits, and **Next in Queue**
  - [ ] Upgrade synced lyrics to full-screen karaoke view with smooth auto-scroll and click-to-seek
  - [ ] Add a full-screen TV / Couch display mode (using the iOS Liquid Glass aesthetic)
  - [ ] Add a native webhook/SSE bridge for the `spotify-now-playing` OBS stream overlay
- [ ] **Shortcuts & Native OS Integration**
  - [ ] Add full keyboard shortcuts (`Space` play/pause, `Ctrl+K` quick search, `Shift+Left/Right` skip, `L` like, `M` mute)
  - [ ] Wire up native OS media controls (Windows SMTC, macOS Now Playing, Linux MPRIS) in the desktop app

## Phase 4: Zero-API Playlist Importer, Smart Discovery & Social
- [ ] **No-API Spotify Playlist Importer (`spotify.py`)**
  - [ ] Scrape/parse public `://spotify.com...` pages directly via HTTP/HTML/embed metadata—no Spotify Developer account, Client ID, or OAuth setup required
  - [ ] Extract playlist title, cover image, track names, artists, and durations
  - [ ] Show a match preview modal highlighting which songs are already in your Butler library vs. missing, with one-click batch downloading for missing tracks
  - [ ] Support public YouTube / YouTube Music playlist URLs using the same zero-API flow
- [ ] **Algorithmic Mixes & Endless Radio**
  - [ ] Add **Autoplay / Endless Radio** to automatically queue similar tracks when a playlist or album finishes
  - [ ] Upgrade `daily_mix.py` into mood/genre-clustered mixes (*Chill Mix*, *Rock Mix*, *Late Night Mix*)
  - [ ] Add auto-generated **On Repeat** (top tracks last 30 days) and **Discover Weekly** playlists
  - [ ] Add **Release Radar** notifications for new releases from followed/library artists via MusicBrainz
- [ ] **Social & Stats**
  - [ ] Add **Collaborative Playlists** and live **Jam Sessions** (shared real-time queue over WebSockets)
  - [ ] Build a **Listening Stats / Wrapped** page (top artists, top songs, total minutes, peak hours)

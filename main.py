import re
import sqlite3
import os
import asyncio
import secrets
import log_filter
from fastapi import FastAPI, HTTPException, Depends, Query, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
from database import init_db, get_db
from auth import hash_password, verify_password, create_token, get_current_user, require_admin
from downloader import search_youtube, ensure_downloaded, is_downloading, get_download_progress, pick_best_match, local_file_path, is_library_song, get_quality, get_download_error, clear_download_error
from songs_db import search_local, add_track
from recommend import get_recommendations, get_discovery, get_artist_tracks
from config import MUSIC_DIR, LIBRARY_DIR, LIBRARY_SCAN_INTERVAL_SECONDS
import library as library_index  # (main.py already has a /library route function named `library`)
from album_art import find_album_art
from artist_info import fetch_artist_info
import scrobbling
import settings
from subsonic import router as subsonic_router
from manual_uploads import scan_uploads

app = FastAPI(title="Butler")
log_filter.install()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
init_db()

_UPLOAD_SCAN_INTERVAL_SECONDS = 300  # 5 minutes -- frequent enough that a manual drop shows up promptly, without constantly hammering the filesystem

@app.on_event("startup")
async def _periodic_upload_scan():
    async def _loop():
        while True:
            try:
                result = scan_uploads()
                if result["added"]:
                    print(f"[manual_uploads] indexed {result['added']} new file(s) from the uploads folder")
            except Exception as e:
                print(f"[manual_uploads] scan failed: {e}")
            await asyncio.sleep(_UPLOAD_SCAN_INTERVAL_SECONDS)
    asyncio.create_task(_loop())

@app.on_event("startup")
async def _periodic_library_scan():
    """Incremental scan of the optional read-only LIBRARY_DIR (see library.py).
    Runs in a worker thread: walking a big NAS share can take minutes and
    must never block the event loop that's serving streams."""
    if not library_index.enabled():
        return
    async def _loop():
        while True:
            try:
                result = await asyncio.to_thread(library_index.scan_library)
                if any(result.get(k) for k in ("added", "updated", "missing", "restored", "pruned", "failed")):
                    print(f"[library] scan: {result}")
            except Exception as e:
                print(f"[library] scan failed: {e}")
            await asyncio.sleep(LIBRARY_SCAN_INTERVAL_SECONDS)
    asyncio.create_task(_loop())

class RegisterRequest(BaseModel):
    username: str
    password: str
    invite_code: str

class LoginRequest(BaseModel):
    username: str
    password: str

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

class CreatePlaylistRequest(BaseModel):
    name: str
    shared: bool = False

class UpdatePlaylistRequest(BaseModel):
    name: Optional[str] = None
    shared: Optional[bool] = None

# ── Auth ──────────────────────────────────────────────────────────────────────

@app.post("/auth/register")
def register(req: RegisterRequest):
    db = get_db()
    is_first_user = db.execute("SELECT COUNT(*) as c FROM users").fetchone()["c"] == 0

    invite = None
    if not is_first_user:
        # Every account after the first (the admin) needs an invite code.
        # The first user has nobody to get one from, so they bootstrap the
        # server instead of being locked out of their own fresh install.
        invite = db.execute(
            "SELECT * FROM invite_codes WHERE code=? AND used_by IS NULL",
            (req.invite_code.strip(),)
        ).fetchone()
        if not invite:
            db.close(); raise HTTPException(400, "Invalid or already-used invite code")

    if db.execute("SELECT id FROM users WHERE username=?", (req.username,)).fetchone():
        db.close(); raise HTTPException(400, "Username taken")
    db.execute("INSERT INTO users (username, password_hash) VALUES (?,?)",
               (req.username, hash_password(req.password)))
    db.commit()
    user = db.execute("SELECT * FROM users WHERE username=?", (req.username,)).fetchone()
    if invite:
        db.execute("UPDATE invite_codes SET used_by=?, used_at=CURRENT_TIMESTAMP WHERE id=?",
                   (user["id"], invite["id"]))
        db.commit()
    db.close()
    return {"token": create_token(user["id"]), "username": user["username"]}

@app.post("/auth/login")
def login(req: LoginRequest):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username=?", (req.username,)).fetchone()
    db.close()
    if user and verify_password(req.password, user["password_hash"]):
        return {"token": create_token(user["id"]), "username": user["username"]}

    # Same API-key fallback as the Subsonic layer (see subsonic.py's
    # _authenticate) -- lets a generated key stand in for a real password
    # here too, not just for third-party Subsonic clients.
    import api_keys
    key_user = api_keys.find_user_by_key(req.password)
    if key_user and key_user["username"] == req.username:
        return {"token": create_token(key_user["id"]), "username": key_user["username"]}

    raise HTTPException(401, "Invalid credentials")

@app.get("/auth/me")
def me(user=Depends(get_current_user)):
    return {"id": user["id"], "username": user["username"], "created_at": user["created_at"]}

@app.post("/auth/change-password")
def change_password(req: ChangePasswordRequest, user=Depends(get_current_user)):
    if not verify_password(req.current_password, user["password_hash"]):
        raise HTTPException(400, "Current password is wrong")
    if len(req.new_password) < 6:
        raise HTTPException(400, "New password must be at least 6 characters")
    db = get_db()
    db.execute("UPDATE users SET password_hash=? WHERE id=?",
               (hash_password(req.new_password), user["id"]))
    db.commit(); db.close()
    return {"updated": True}

# ── API keys ────────────────────────────────────────────────────────────
# Self-service, per-user -- not admin-only. Anyone (SSO-only or not) can
# generate one for use with a third-party Subsonic client or script. See
# api_keys.py for why these exist and why they're hashed differently from
# real passwords.

@app.get("/auth/api-keys")
def list_api_keys(user=Depends(get_current_user)):
    import api_keys
    return {"keys": api_keys.list_keys(user["id"])}

@app.post("/auth/api-keys")
def create_api_key(body: dict, user=Depends(get_current_user)):
    import api_keys
    label = (body or {}).get("label", "")
    key = api_keys.generate_key(user["id"], label)
    # The only response that will ever contain the plaintext key -- the
    # frontend needs to show it once and make that unmistakable.
    return {"key": key}

@app.delete("/auth/api-keys/{key_id}")
def delete_api_key(key_id: int, user=Depends(get_current_user)):
    import api_keys
    if not api_keys.revoke_key(user["id"], key_id):
        raise HTTPException(404, "API key not found")
    return {"deleted": True}

# ── OIDC / SSO login ─────────────────────────────────────────────────────

@app.get("/auth/oidc/status")
def oidc_status():
    import oidc as oidc_mod
    return {"enabled": oidc_mod.OIDC_ENABLED, "providers": oidc_mod.list_providers()}


@app.get("/auth/oidc/login")
async def oidc_login(provider: str, invite: Optional[str] = None, client: str = "web"):
    """Redirect the browser to the given provider's authorize URL.
    `provider` is one of the keys returned by /auth/oidc/status. `invite`
    is only required the first time a given SSO identity logs in (see
    oidc.find_or_create_user) -- pass it as ?invite=CODE, otherwise omit.
    `client` is "web" (default) or "android" -- the Android app passes
    client=android so the callback below knows to hand the token back via
    its deep link instead of a URL fragment."""
    import oidc as oidc_mod
    if client not in ("web", "android"):
        raise HTTPException(400, "client must be 'web' or 'android'")
    try:
        url = await oidc_mod.start_login(provider, invite or "", client)
    except Exception as e:
        raise HTTPException(400, str(e))
    return RedirectResponse(url)


# Custom scheme the Android app registers an intent-filter for (see
# android/app/src/main/AndroidManifest.xml) -- matches its applicationId
# so it can't collide with another app's deep link.
ANDROID_OIDC_REDIRECT = "com.butler.music://oidc-callback"


async def _handle_oidc_callback(code, state, error, extra=None) -> RedirectResponse:
    """Shared by both the GET and POST callback routes below -- which
    provider a callback belongs to (and whether it was the web app or the
    Android app that started it) is looked up from the state value, not
    the URL, so only one redirect URI needs registering with each
    provider's console regardless of how many are enabled or which client
    started the flow. No auth dependency -- this is an unauthenticated
    browser redirect. On success, hands the Butler JWT back either via a
    URL fragment (web -- `#oidc_token=...`, never sent to the server or
    logged) or the Android app's deep link (`?token=...` there instead,
    since a custom-scheme intent has no separate browser history to leak
    into)."""
    import oidc as oidc_mod
    from urllib.parse import quote

    def fail(msg: str, client: str = "web") -> RedirectResponse:
        if client == "android":
            return RedirectResponse(f"{ANDROID_OIDC_REDIRECT}?error={quote(msg)}", status_code=302)
        return RedirectResponse(f"/?oidc_error={quote(msg)}", status_code=302)

    if error:
        return fail(f"Provider returned: {error}")
    if not code or not state:
        return fail("Missing code from provider")

    consumed = oidc_mod.consume_state(state)
    if not consumed:
        return fail("Login link expired -- please try again")
    provider_key, code_verifier, invite_code, client = consumed

    try:
        claims = await oidc_mod.exchange_and_verify(provider_key, code, code_verifier, extra)
        user = oidc_mod.find_or_create_user(claims, invite_code)
    except Exception as e:
        return fail(str(e), client)

    butler_token = create_token(user["id"])
    if client == "android":
        return RedirectResponse(f"{ANDROID_OIDC_REDIRECT}?token={quote(butler_token)}", status_code=302)
    return RedirectResponse(f"/#oidc_token={quote(butler_token)}", status_code=302)


@app.get("/auth/oidc/callback")
async def oidc_callback_get(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """Where Google/Authelia/any generic OIDC provider redirects back
    (standard query-string GET redirect)."""
    return await _handle_oidc_callback(code, state, error)


@app.post("/auth/oidc/callback")
async def oidc_callback_post(request: Request):
    """Apple specifically requires response_mode=form_post whenever the
    name/email scopes are requested, so its callback arrives as a POST
    with a form body instead of GET query params -- same handling,
    different place to read code/state/error from. Apple also includes
    a one-time-only `user` field here (JSON string with the person's
    real name) on the very first authorization ever for a given account;
    every login after that omits it, so it's opportunistic, not relied on."""
    import json
    form = await request.form()
    code = form.get("code")
    state = form.get("state")
    error = form.get("error")
    extra = {}
    user_json = form.get("user")
    if user_json:
        try:
            user_obj = json.loads(user_json)
            name_obj = user_obj.get("name") or {}
            full_name = " ".join(filter(None, [name_obj.get("firstName"), name_obj.get("lastName")]))
            if full_name:
                extra["name"] = full_name
        except Exception:
            pass
    return await _handle_oidc_callback(code, state, error, extra)


# ── Invite codes (admin only) ─────────────────────────────────────────────────

@app.post("/admin/invites")
def create_invite(user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    code = secrets.token_urlsafe(12)
    db = get_db()
    db.execute("INSERT INTO invite_codes (code, created_by) VALUES (?,?)", (code, user["id"]))
    db.commit(); db.close()
    return {"code": code}

@app.get("/admin/invites")
def list_invites(user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    db = get_db()
    rows = db.execute("""
        SELECT ic.*, u.username as used_by_name FROM invite_codes ic
        LEFT JOIN users u ON u.id = ic.used_by
        ORDER BY ic.created_at DESC
    """).fetchall()
    db.close()
    return {"invites": [dict(r) for r in rows]}

@app.delete("/admin/invites/{code}")
def delete_invite(code: str, user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    db = get_db()
    db.execute("DELETE FROM invite_codes WHERE code=? AND used_by IS NULL", (code,))
    db.commit(); db.close()
    return {"deleted": True}

# ── Server settings (admin only) ──────────────────────────────────
@app.get("/admin/settings")
def get_admin_settings(user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    return {
        "lossless_downloads": settings.get_bool_setting("lossless_downloads"),
        "ytdlp_downloads_enabled": settings.get_bool_setting("ytdlp_downloads_enabled"),
        "download_provider_order": settings.get_setting("download_provider_order"),
    }

@app.post("/admin/settings")
def update_admin_settings(body: dict, user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    if "lossless_downloads" in body:
        settings.set_setting("lossless_downloads", "1" if body["lossless_downloads"] else "0")
    if "ytdlp_downloads_enabled" in body:
        settings.set_setting("ytdlp_downloads_enabled", "1" if body["ytdlp_downloads_enabled"] else "0")
    if "download_provider_order" in body:
        from providers import _PROVIDERS
        names = [n.strip().lower() for n in str(body["download_provider_order"]).split(",") if n.strip()]
        bad = [n for n in names if n not in _PROVIDERS]
        if bad: raise HTTPException(400, f"Unknown provider(s): {', '.join(bad)}")
        if not names: raise HTTPException(400, "Pick at least one download source")
        settings.set_setting("download_provider_order", ",".join(names))
    return {"ok": True}

# ── Tidal (lossless provider) linking, admin only ─────────────────
_TIDAL_LOGIN: dict = {}

@app.get("/admin/tidal/status")
def tidal_status(user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    from providers import get_provider
    try:
        import tidalapi  # noqa: F401
        installed = True
    except ImportError:
        installed = False
    return {"installed": installed, "linked": get_provider("tidal").available()}

@app.post("/admin/tidal/login")
def tidal_login(user=Depends(get_current_user)):
    """Start Tidal's OAuth device flow. Returns a URL for the admin to open;
    the session is saved automatically once they approve it there."""
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    try:
        import tidalapi
    except ImportError:
        raise HTTPException(400, "Install tidalapi on the server (pip install tidalapi) to enable Tidal")
    import threading
    from providers.tidal import save_session
    session = tidalapi.Session()
    login, future = session.login_oauth()
    def _finish():
        try:
            future.result()
            if session.check_login(): save_session(session)
        except Exception:
            pass
    threading.Thread(target=_finish, daemon=True).start()
    url = login.verification_uri_complete
    return {"url": url if url.startswith("http") else f"https://{url}", "expires_in": login.expires_in}

@app.post("/admin/scan-uploads")
def trigger_upload_scan(user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    result = scan_uploads()
    if library_index.enabled():
        lib = library_index.scan_library()
        result = {**result, "library": lib}
        # Keep the {added, ...} shape the Scan Now button reads: fold library
        # additions into the headline number as well.
        result["added"] = result.get("added", 0) + lib.get("added", 0)
    return result
    return {"deleted": True}

# ── Search ────────────────────────────────────────────────────────────────────

@app.get("/search")
def search(q: str, user=Depends(get_current_user)):
    if not q or len(q.strip()) < 2: raise HTTPException(400, "Query too short")
    db = get_db()
    downloaded = [dict(r) for r in db.execute(
        "SELECT * FROM songs WHERE title LIKE ? OR artist LIKE ? LIMIT 5",
        (f"%{q}%", f"%{q}%")
    ).fetchall()]
    downloaded_titles = {r["title"].lower() for r in downloaded}
    db.close()
    local_meta = [r for r in search_local(q, 10) if r["title"].lower() not in downloaded_titles]
    yt_results = []
    # Reaching out to YouTube here is what surfaces songs that aren't in
    # the library yet -- when automatic downloads are off, showing those
    # is actively misleading (they'd 503 the moment you tried to play
    # one), so search stays local-only: what's already downloaded plus
    # anything in the local metadata catalog, nothing fetched live.
    if len(downloaded) + len(local_meta) < 5 and settings.get_bool_setting("ytdlp_downloads_enabled"):
        yt_raw = search_youtube(q, max_results=8)
        known = downloaded_titles | {r["title"].lower() for r in local_meta}
        for r in yt_raw:
            if r["title"].lower() not in known:
                yt_results.append(r); add_track(r["title"], r["artist"], r["duration"])
    return {"results": [r for r in _resolve_song_rows(downloaded + local_meta + yt_results) if r.get("youtube_id")][:10]}

# ── Recommendations ───────────────────────────────────────────────────────────


# ── Helpers for resolving recommended/discovery rows ─────────────────
_RESOLVE_FETCH_CAP = 12  # max fresh YouTube searches per request, kept small so the page stays snappy

def _resolve_song_rows(rows):
    """Fill youtube_id/duration/thumbnail/downloaded from the songs table.

    Recommendation/discovery rows come from a local metadata catalog and
    usually aren't attached to a YouTube video yet. Rather than silently
    dropping every row that isn't already in the songs table (which made
    Recommended/Discovery come back empty for anyone without a big existing
    library), resolve a capped batch of them in parallel and cache the
    result in the songs table so future requests are instant.
    """
    if not rows:
        return rows
    db = get_db()
    resolved, unresolved = [], []
    for r in rows:
        if r.get("youtube_id"):
            resolved.append(r)
            continue
        title = (r.get("title") or "").strip()
        artist = (r.get("artist") or "").strip()
        if not title:
            continue
        key = f"{title.lower()}|{artist.lower()}"
        row = db.execute(
            "SELECT youtube_id, title, artist, duration, thumbnail, downloaded "
            "FROM songs WHERE title_key=? OR (LOWER(title)=? AND LOWER(artist)=?) "
            "LIMIT 1",
            (key, title.lower(), artist.lower()),
        ).fetchone()
        if row and row["youtube_id"]:
            merged = dict(r)
            merged["youtube_id"] = row["youtube_id"]
            merged["duration"] = row["duration"] or merged.get("duration") or 0
            merged["thumbnail"] = row["thumbnail"] or (
                f"https://img.youtube.com/vi/{row['youtube_id']}/mqdefault.jpg"
            )
            merged["downloaded"] = row["downloaded"]
            resolved.append(merged)
        else:
            unresolved.append(r)

    to_fetch = unresolved[:_RESOLVE_FETCH_CAP]
    if to_fetch:
        import concurrent.futures

        def _fetch(r):
            title = (r.get("title") or "").strip()
            artist = (r.get("artist") or "").strip()
            expected_dur = r.get("duration") or None
            try:
                hits = search_youtube(f"{title} {artist}".strip(), max_results=5 if expected_dur else 1)
            except Exception:
                hits = None
            if not hits:
                return r, None
            best, _matched = pick_best_match(hits, expected_dur)
            return r, best

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(to_fetch)) as pool:
            for r, hit in pool.map(_fetch, to_fetch):
                if not hit:
                    continue
                title = (r.get("title") or "").strip()
                artist = (r.get("artist") or "").strip()
                yid = hit["youtube_id"]
                title_key = f"{title.lower()}|{artist.lower()}"
                thumbnail = find_album_art(title, artist, yid)
                db.execute(
                    "INSERT OR IGNORE INTO songs (title,artist,duration,youtube_id,downloaded,title_key,thumbnail) "
                    "VALUES (?,?,?,?,0,?,?)",
                    (title, artist, hit.get("duration") or r.get("duration") or 0, yid, title_key, thumbnail),
                )
                merged = dict(r)
                merged["youtube_id"] = yid
                merged["duration"] = hit.get("duration") or merged.get("duration") or 0
                merged["thumbnail"] = thumbnail
                merged["downloaded"] = 0
                resolved.append(merged)
        db.commit()

    db.close()
    return resolved

@app.get("/recommendations")
def recommendations(user=Depends(get_current_user)):
    return {"songs": _resolve_song_rows(get_recommendations(user["id"], limit=40))[:20]}

@app.get("/discovery")
def discovery(user=Depends(get_current_user)):
    return {"songs": _resolve_song_rows(get_discovery(user["id"], limit=40))[:20]}

@app.get("/artists/{artist_name}")
def artist_page(artist_name: str, user=Depends(get_current_user)):
    artist_lower = artist_name.strip().lower()
    db = get_db()
    cached = db.execute(
        "SELECT display_name, bio, image, source_url FROM artist_info WHERE artist_lower=?",
        (artist_lower,),
    ).fetchone()
    if cached:
        info = {"bio": cached["bio"], "image": cached["image"], "source_url": cached["source_url"]}
        display_name = cached["display_name"] or artist_name
    else:
        info = fetch_artist_info(artist_name)
        display_name = artist_name
        db.execute(
            "INSERT OR REPLACE INTO artist_info (artist_lower, display_name, bio, image, source_url) "
            "VALUES (?,?,?,?,?)",
            (artist_lower, display_name, info["bio"], info["image"], info["source_url"]),
        )
        db.commit()
    db.close()

    tracks = _resolve_song_rows(get_artist_tracks(artist_name, limit=30))[:20]
    return {"artist": display_name, "info": info, "songs": tracks}

# ── Play / Stream ─────────────────────────────────────────────────────────────

@app.post("/songs/play/{youtube_id}")
async def play(youtube_id: str, user=Depends(get_current_user)):
    db = get_db()
    song = db.execute("SELECT * FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    if not song:
        results = search_youtube(youtube_id, max_results=1)
        if not results: db.close(); raise HTTPException(404, "Song not found")
        r = results[0]
        title_key = f"{r['title'].lower()}|{(r['artist'] or '').lower()}"
        thumbnail = find_album_art(r["title"], r["artist"], youtube_id)
        db.execute("INSERT OR IGNORE INTO songs (title,artist,duration,youtube_id,downloaded,title_key,thumbnail) VALUES (?,?,?,?,0,?,?)",
                   (r["title"], r["artist"], r["duration"], youtube_id, title_key, thumbnail))
        db.commit(); add_track(r["title"], r["artist"], r["duration"])
        song = db.execute("SELECT * FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    song = dict(song)
    db.execute("INSERT INTO play_history (user_id,song_id) VALUES (?,?)", (user["id"], song["id"]))
    db.commit(); db.close()
    file_path = local_file_path(youtube_id)
    if os.path.exists(file_path):
        return {"status": "ready", "stream_url": f"/songs/stream/{youtube_id}", "song": song,
                "quality": get_quality(youtube_id)}
    if is_library_song(youtube_id):
        raise HTTPException(404, "This track's file is missing from the library")
    if not is_downloading(youtube_id):
        clear_download_error(youtube_id)  # a fresh play retries; don't report the last failure
        asyncio.create_task(ensure_downloaded(youtube_id))
    return {"status": "downloading", "stream_url": f"/songs/stream/{youtube_id}", "song": song}

@app.post("/songs/resolve")
async def resolve_song(body: dict, user=Depends(get_current_user)):
    q = f"{body.get('title','')} {body.get('artist','')}".strip()
    expected_dur = body.get("duration") or None
    results = search_youtube(q, max_results=5 if expected_dur else 3)
    if not results: raise HTTPException(404, "Could not find on YouTube")
    best, _matched = pick_best_match(results, expected_dur)
    return best

@app.get("/songs/status/{youtube_id}")
def song_status(youtube_id: str, user=Depends(get_current_user)):
    file_path = local_file_path(youtube_id)
    if os.path.exists(file_path): return {"status": "ready", "progress": 100, "quality": get_quality(youtube_id)}
    if is_library_song(youtube_id): return {"status": "missing", "progress": 0}
    if is_downloading(youtube_id): return {"status": "downloading", "progress": get_download_progress(youtube_id)}
    err = get_download_error(youtube_id)
    if err: return {"status": "failed", "progress": 0, "error": err}
    return {"status": "not_downloaded", "progress": 0}

_AUDIO_CONTENT_TYPES = {
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "opus": "audio/opus",
    "webm": "audio/webm", "ogg": "audio/ogg", "flac": "audio/flac", "wav": "audio/wav",
    "aac": "audio/aac", "wma": "audio/x-ms-wma",
}

@app.get("/songs/art/{youtube_id}")
def song_art(youtube_id: str):
    """Cover art for a library track (embedded picture, or cover.jpg/folder.jpg
    beside it). Deliberately unauthenticated like an image URL must be for an
    <img> tag; the id is an unguessable hash of the file's path, and it only
    ever serves cover images."""
    db = get_db()
    row = db.execute("SELECT library_path, album FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    db.close()
    if not row or not row["library_path"]:
        raise HTTPException(404, "No cover art")
    cover = library_index.cover_for(row["library_path"], row["album"])
    if not cover:
        raise HTTPException(404, "No cover art")
    return FileResponse(cover[0], media_type=cover[1], headers={"Cache-Control": "public, max-age=604800"})

@app.get("/songs/stream/{youtube_id}")
async def stream(youtube_id: str, user=Depends(get_current_user)):
    if is_library_song(youtube_id) and not os.path.exists(local_file_path(youtube_id)):
        # Nothing to wait for: library files are never downloaded.
        raise HTTPException(404, "This track's file is missing from the library")
    for _ in range(240):
        file_path = local_file_path(youtube_id)
        if os.path.exists(file_path):
            ext = file_path.rsplit(".", 1)[-1].lower()
            return FileResponse(
                file_path, media_type=_AUDIO_CONTENT_TYPES.get(ext, "application/octet-stream"),
                headers={"Cache-Control": "private, max-age=86400", "Accept-Ranges": "bytes"}
            )
        err = get_download_error(youtube_id)
        if err and not is_downloading(youtube_id):
            raise HTTPException(502, err)
        await asyncio.sleep(0.5)
    raise HTTPException(503, "Download timed out")

@app.delete("/songs/{youtube_id}")
def delete_song(youtube_id: str, user=Depends(require_admin)):
    # Songs are a shared library, not per-user data — deleting one
    # removes the file and every user's likes/history/playlist entries
    # for it. Previously any authenticated user could do this; now
    # restricted to admin, same as other destructive library actions.
    db = get_db()
    song = db.execute("SELECT * FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    if not song: db.close(); raise HTTPException(404, "Not found")
    song = dict(song)
    if song.get("library_path"):
        # Tracks indexed from LIBRARY_DIR belong to the source library, which
        # Butler treats as strictly read-only. Remove the file at the source
        # and the next scan drops it from Butler automatically.
        db.close()
        raise HTTPException(409, "This track lives in your read-only library. Remove it from the source library; Butler will drop it on the next scan.")
    path = local_file_path(youtube_id)
    if os.path.exists(path): os.remove(path)
    for tbl in ["liked_songs","play_history","playlist_songs"]:
        col = "song_id"
        db.execute(f"DELETE FROM {tbl} WHERE {col}=?", (song["id"],))
    db.execute("DELETE FROM songs WHERE id=?", (song["id"],))
    db.commit(); db.close()
    return {"deleted": True}

@app.get("/library")
def library(user=Depends(get_current_user),
            sort: str = Query("date", enum=["date","title","artist"]),
            downloaded_only: bool = False):
    db = get_db()
    order = {"date":"added_at DESC","title":"title ASC","artist":"artist ASC"}[sort]
    # Library tracks whose file vanished are hidden, not deleted (see library.py).
    where = "WHERE downloaded=1" if downloaded_only else "WHERE library_missing_since IS NULL"
    songs = db.execute(f"SELECT * FROM songs {where} ORDER BY {order}").fetchall()
    db.close()
    return {"songs": [dict(s) for s in songs]}

@app.get("/history")
def history(user=Depends(get_current_user),
            limit: int = Query(50, le=200)):
    db = get_db()
    rows = db.execute("""
        SELECT s.*, ph.played_at FROM play_history ph
        JOIN songs s ON s.id=ph.song_id
        WHERE ph.user_id=? ORDER BY ph.played_at DESC LIMIT ?
    """, (user["id"], limit)).fetchall()
    db.close()
    return {"history": [dict(r) for r in rows]}

# ── Liked ─────────────────────────────────────────────────────────────────────

@app.post("/songs/{youtube_id}/like")
def like_song(youtube_id: str, user=Depends(get_current_user)):
    db = get_db()
    song = db.execute("SELECT id FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    if not song: db.close(); raise HTTPException(404, "Not found")
    db.execute("INSERT OR IGNORE INTO liked_songs (user_id,song_id) VALUES (?,?)", (user["id"], song["id"]))
    db.commit(); db.close()
    return {"liked": True}

@app.delete("/songs/{youtube_id}/like")
def unlike_song(youtube_id: str, user=Depends(get_current_user)):
    db = get_db()
    song = db.execute("SELECT id FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    if not song: db.close(); raise HTTPException(404, "Not found")
    db.execute("DELETE FROM liked_songs WHERE user_id=? AND song_id=?", (user["id"], song["id"]))
    db.commit(); db.close()
    return {"liked": False}

@app.get("/liked")
def liked_songs(user=Depends(get_current_user),
                sort: str = Query("date", enum=["date","title","artist"])):
    db = get_db()
    order = {"date":"ls.liked_at DESC","title":"s.title ASC","artist":"s.artist ASC"}[sort]
    rows = db.execute(f"""
        SELECT s.*, ls.liked_at FROM liked_songs ls
        JOIN songs s ON s.id=ls.song_id
        WHERE ls.user_id=? ORDER BY {order}
    """, (user["id"],)).fetchall()
    db.close()
    return {"songs": [dict(r) for r in rows]}

# ── Playlists ─────────────────────────────────────────────────────────────────

@app.post("/playlists")
def create_playlist(req: CreatePlaylistRequest, user=Depends(get_current_user)):
    db = get_db()
    db.execute("INSERT INTO playlists (user_id,name,shared) VALUES (?,?,?)",
               (user["id"], req.name, 1 if req.shared else 0))
    db.commit()
    p = db.execute("SELECT * FROM playlists WHERE user_id=? ORDER BY id DESC LIMIT 1", (user["id"],)).fetchone()
    db.close()
    return dict(p)

@app.get("/playlists")
def get_playlists(user=Depends(get_current_user)):
    db = get_db()
    rows = db.execute("""
        SELECT p.*, u.username as owner_name FROM playlists p
        JOIN users u ON u.id=p.user_id
        WHERE p.user_id=? OR p.shared=1
        ORDER BY p.user_id=? DESC, p.created_at DESC
    """, (user["id"], user["id"])).fetchall()
    result = []
    for p in rows:
        p = dict(p)
        first = db.execute("""
            SELECT s.youtube_id FROM playlist_songs ps
            JOIN songs s ON s.id=ps.song_id WHERE ps.playlist_id=? LIMIT 1
        """, (p["id"],)).fetchone()
        p["thumbnail"] = f"https://img.youtube.com/vi/{first['youtube_id']}/mqdefault.jpg" if first else None
        p["song_count"] = db.execute("SELECT COUNT(*) FROM playlist_songs WHERE playlist_id=?", (p["id"],)).fetchone()[0]
        result.append(p)
    db.close()
    return {"playlists": result}

@app.get("/playlists/{playlist_id}")
def get_playlist(playlist_id: int, user=Depends(get_current_user)):
    db = get_db()
    p = db.execute("""
        SELECT p.*, u.username as owner_name FROM playlists p
        JOIN users u ON u.id=p.user_id
        WHERE p.id=? AND (p.user_id=? OR p.shared=1)
    """, (playlist_id, user["id"])).fetchone()
    if not p: db.close(); raise HTTPException(404, "Playlist not found")
    songs = db.execute("""
        SELECT s.*, ps.added_at as added_to_playlist FROM playlist_songs ps
        JOIN songs s ON s.id=ps.song_id WHERE ps.playlist_id=? ORDER BY ps.added_at
    """, (playlist_id,)).fetchall()
    songs = [dict(s) for s in songs]
    p = dict(p)
    p["thumbnail"] = f"https://img.youtube.com/vi/{songs[0]['youtube_id']}/mqdefault.jpg" if songs and songs[0].get("youtube_id") else None
    p["can_edit"] = p["user_id"] == user["id"]
    db.close()
    return {"playlist": p, "songs": songs}

@app.patch("/playlists/{playlist_id}")
def update_playlist(playlist_id: int, req: UpdatePlaylistRequest, user=Depends(get_current_user)):
    db = get_db()
    p = db.execute("SELECT * FROM playlists WHERE id=? AND user_id=?", (playlist_id, user["id"])).fetchone()
    if not p: db.close(); raise HTTPException(404, "Not yours")
    if req.name is not None:
        db.execute("UPDATE playlists SET name=? WHERE id=?", (req.name, playlist_id))
    if req.shared is not None:
        db.execute("UPDATE playlists SET shared=? WHERE id=?", (1 if req.shared else 0, playlist_id))
    db.commit(); db.close()
    return {"updated": True}

@app.post("/playlists/{playlist_id}/songs/{youtube_id}")
def add_to_playlist(playlist_id: int, youtube_id: str, user=Depends(get_current_user)):
    db = get_db()
    p = db.execute("SELECT id FROM playlists WHERE id=? AND (user_id=? OR shared=1)", (playlist_id, user["id"])).fetchone()
    if not p: db.close(); raise HTTPException(404, "Not found")
    song = db.execute("SELECT id FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    if not song: db.close(); raise HTTPException(404, "Play the song first")
    db.execute("INSERT OR IGNORE INTO playlist_songs (playlist_id,song_id) VALUES (?,?)", (playlist_id, song["id"]))
    db.commit(); db.close()
    return {"added": True}

@app.delete("/playlists/{playlist_id}/songs/{youtube_id}")
def remove_from_playlist(playlist_id: int, youtube_id: str, user=Depends(get_current_user)):
    db = get_db()
    p = db.execute("SELECT id FROM playlists WHERE id=? AND user_id=?", (playlist_id, user["id"])).fetchone()
    if not p: db.close(); raise HTTPException(404, "Not yours")
    song = db.execute("SELECT id FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    if song:
        db.execute("DELETE FROM playlist_songs WHERE playlist_id=? AND song_id=?", (playlist_id, song["id"]))
        db.commit()
    db.close()
    return {"removed": True}

@app.delete("/playlists/{playlist_id}")
def delete_playlist(playlist_id: int, user=Depends(get_current_user)):
    db = get_db()
    p = db.execute("SELECT id FROM playlists WHERE id=? AND user_id=?", (playlist_id, user["id"])).fetchone()
    if not p: db.close(); raise HTTPException(404, "Not yours")
    db.execute("DELETE FROM playlist_songs WHERE playlist_id=?", (playlist_id,))
    db.execute("DELETE FROM playlists WHERE id=?", (playlist_id,))
    db.commit(); db.close()
    return {"deleted": True}

# ── Admin ─────────────────────────────────────────────────────────────────────

@app.get("/admin/users")
def list_users(user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    db = get_db()
    users = db.execute("SELECT id,username,created_at FROM users ORDER BY id").fetchall()
    db.close()
    return {"users": [dict(u) for u in users]}

@app.delete("/admin/users/{user_id}")
def delete_user(user_id: int, user=Depends(get_current_user)):
    if user["id"] != 1: raise HTTPException(403, "Admin only")
    if user_id == 1: raise HTTPException(400, "Cannot delete admin")
    db = get_db()
    for q in [
        "DELETE FROM play_history WHERE user_id=?",
        "DELETE FROM liked_songs WHERE user_id=?",
        "DELETE FROM playlist_songs WHERE playlist_id IN (SELECT id FROM playlists WHERE user_id=?)",
        "DELETE FROM playlists WHERE user_id=?",
        "DELETE FROM users WHERE id=?"
    ]:
        db.execute(q, (user_id,))
    db.commit(); db.close()
    return {"deleted": True}



# ── Spotify Import ────────────────────────────────────────────────────────────

class SpotifyImportRequest(BaseModel):
    url: str
    shared: bool = False

# Track import jobs in memory
_import_jobs = {}  # job_id -> {status, total, done, playlist_id, errors}

# ── Spotify OAuth (admin connects the family-wide Spotify account) ────────────

@app.get("/spotify/auth/status")
def spotify_auth_status(user=Depends(get_current_user)):
    from spotify import connection_info
    from config import SPOTIFY_REDIRECT_URI, SPOTIFY_CLIENT_ID
    info = connection_info()
    info["is_admin"] = (user["id"] == 1)
    info["configured"] = bool(SPOTIFY_CLIENT_ID and SPOTIFY_REDIRECT_URI)
    info["redirect_uri"] = SPOTIFY_REDIRECT_URI or None
    return info

@app.get("/spotify/auth/start")
def spotify_auth_start(user=Depends(get_current_user)):
    """Admin calls this to get the Spotify authorize URL. Encodes the
    Butler user id into `state` so the callback can record who connected."""
    if user["id"] != 1:
        raise HTTPException(403, "Only the admin can connect Spotify")
    from spotify import make_state, build_auth_url
    try:
        token_part = make_state()
        # state = <random>:<user_id> — callback verifies the random part
        state = f"{token_part}:{user['id']}"
        url = build_auth_url(state)
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"url": url}

@app.get("/spotify/callback")
async def spotify_auth_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """Spotify redirects the browser here after the user authorizes.
    No auth dependency — this is an unauthenticated browser redirect.
    Path must match a Redirect URI registered in the Spotify dashboard."""
    from spotify import (
        consume_state, exchange_code, fetch_me_with_token, save_connection
    )

    def html_page(title: str, body: str, ok: bool) -> HTMLResponse:
        color = "#1db954" if ok else "#f15e6c"
        return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title>
<style>
body{{background:#121212;color:#fff;font-family:-apple-system,BlinkMacSystemFont,sans-serif;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}}
.card{{max-width:420px;padding:32px;background:#1e1e1e;border-radius:12px}}
h1{{color:{color};margin:0 0 12px 0;font-size:1.4rem}}
p{{color:#b3b3b3;line-height:1.5;font-size:14px}}
button{{background:{color};color:#000;border:0;padding:10px 24px;border-radius:24px;
font-weight:700;cursor:pointer;margin-top:16px}}
</style></head><body><div class="card">
<h1>{title}</h1><p>{body}</p>
<button onclick="window.close();if(window.opener)window.opener.location.reload();else location.href='/'">Close</button>
</div></body></html>""")

    if error:
        return html_page("Authorization denied",
                         f"Spotify returned: {error}. You can close this window.",
                         ok=False)
    if not code or not state:
        return html_page("Missing code", "Spotify didn't send back an auth code.", ok=False)

    try:
        token_part, _, user_id_str = state.partition(":")
        if not consume_state(token_part):
            return html_page("Invalid or expired state",
                             "Please start the connect flow again from Butler.",
                             ok=False)
        butler_user_id = int(user_id_str or "1")
    except Exception:
        return html_page("Bad state", "State parameter was malformed.", ok=False)

    try:
        tokens = await exchange_code(code)
    except Exception as e:
        return html_page("Token exchange failed", str(e), ok=False)

    refresh_token = tokens.get("refresh_token")
    access_token = tokens.get("access_token")
    scope = tokens.get("scope", "")
    if not refresh_token:
        return html_page("No refresh token",
                         "Spotify didn't return a refresh token. Try connecting again.",
                         ok=False)

    me = await fetch_me_with_token(access_token) if access_token else {"display_name": None}
    username = me.get("display_name") or "unknown"

    save_connection(refresh_token, scope, butler_user_id, username)

    return html_page(
        "Spotify connected!",
        f"Connected as <b>{username}</b>. You can close this window and return to Butler.",
        ok=True,
    )

@app.post("/spotify/auth/disconnect")
def spotify_auth_disconnect(user=Depends(get_current_user)):
    if user["id"] != 1:
        raise HTTPException(403, "Only the admin can disconnect Spotify")
    from spotify import disconnect
    disconnect()
    return {"disconnected": True}

@app.post("/spotify/import")
async def spotify_import(req: SpotifyImportRequest, user=Depends(get_current_user)):
    from spotify import extract_playlist_id, fetch_playlist
    import uuid

    try:
        playlist_id = extract_playlist_id(req.url)
    except ValueError as e:
        raise HTTPException(400, str(e))

    try:
        result = await fetch_playlist(playlist_id)
    except Exception as e:
        raise HTTPException(400, str(e))

    tracks = result.get("tracks", [])
    if not tracks:
        raise HTTPException(400, "Playlist is empty or could not be read")

    db = get_db()
    db.execute("INSERT INTO playlists (user_id, name, shared) VALUES (?,?,?)",
               (user["id"], result.get("name", "Imported Playlist"), 1 if req.shared else 0))
    db.commit()
    butler_pid = db.execute("SELECT id FROM playlists WHERE user_id=? ORDER BY id DESC LIMIT 1",
                            (user["id"],)).fetchone()["id"]
    db.close()

    job_id = str(uuid.uuid4())[:8]
    initial_errors = []
    if result.get("truncated"):
        initial_errors.append(
            "Note: Spotify limited us to the first 100 tracks of this playlist. "
            "For longer playlists, use the CSV import."
        )
    _import_jobs[job_id] = {
        "status": "running", "total": len(tracks), "done": 0,
        "playlist_id": butler_pid, "playlist_name": result.get("name", "Imported"),
        "errors": initial_errors, "found": 0
    }

    asyncio.create_task(_run_import(job_id, butler_pid, tracks))
    return {"job_id": job_id, "playlist_id": butler_pid, "total": len(tracks), "name": result.get("name")}

async def _run_import(job_id: str, playlist_id: int, tracks: list):
    from downloader import search_youtube, ensure_downloaded
    from songs_db import add_track
    job = _import_jobs[job_id]

    for track in tracks:
        try:
            q = f"{track['title']} {track['artist']}"
            expected_dur = track.get("duration") or None
            results = search_youtube(q, max_results=5 if expected_dur else 2)
            if not results:
                job["errors"].append(f"Not found: {track['title']}")
                job["done"] += 1
                continue

            best, _matched = pick_best_match(results, expected_dur)
            youtube_id = best["youtube_id"]
            title_key = f"{best['title'].lower()}|{(best['artist'] or '').lower()}"
            thumbnail = find_album_art(best["title"], best["artist"], youtube_id)

            db = get_db()
            db.execute("""
                INSERT OR IGNORE INTO songs (title, artist, duration, youtube_id, downloaded, title_key, thumbnail)
                VALUES (?,?,?,?,0,?,?)
            """, (best["title"], best["artist"], best["duration"], youtube_id, title_key, thumbnail))
            db.commit()
            song = db.execute("SELECT id FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
            if song:
                db.execute("INSERT OR IGNORE INTO playlist_songs (playlist_id, song_id) VALUES (?,?)",
                           (playlist_id, song["id"]))
                db.commit()
            db.close()
            add_track(best["title"], best["artist"], best["duration"])

            # Download in background
            asyncio.create_task(ensure_downloaded(youtube_id))

            job["found"] += 1
        except Exception as e:
            job["errors"].append(f"{track['title']}: {str(e)[:60]}")

        job["done"] += 1
        await asyncio.sleep(0.3)  # be gentle with YouTube

    job["status"] = "done"

@app.post("/spotify/import-csv")
async def spotify_import_csv(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    shared: bool = Form(False),
    user=Depends(get_current_user)
):
    import csv, io, uuid

    if not (file.filename or '').lower().endswith('.csv'):
        raise HTTPException(400, "File must be a .csv")

    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(400, "CSV too large (max 5 MB)")
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = raw.decode('latin-1')
        except Exception:
            raise HTTPException(400, "Could not decode CSV — please save as UTF-8")

    tracks = []
    try:
        reader = csv.DictReader(io.StringIO(text))
        # Normalise headers so we tolerate small variations
        field_map = {(h or '').strip().lower(): h for h in (reader.fieldnames or [])}
        title_key = field_map.get('track name') or field_map.get('track_name') or field_map.get('name')
        artist_key = (field_map.get('artist name(s)') or field_map.get('artist name')
                      or field_map.get('artist names') or field_map.get('artist')
                      or field_map.get('artists'))
        duration_key = (field_map.get('duration (ms)') or field_map.get('duration_ms')
                         or field_map.get('duration ms'))
        if not title_key or not artist_key:
            raise HTTPException(400, "CSV must include 'Track Name' and 'Artist Name(s)' columns (Exportify format)")
        for row in reader:
            title = (row.get(title_key) or '').strip()
            artist = (row.get(artist_key) or '').strip()
            duration = None
            if duration_key:
                try:
                    duration = int(float(row.get(duration_key) or 0)) // 1000 or None
                except (TypeError, ValueError):
                    duration = None
            if title:
                tracks.append({"title": title, "artist": artist, "duration": duration})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"Could not parse CSV: {str(e)[:120]}")

    if not tracks:
        raise HTTPException(400, "No valid tracks found in CSV")

    playlist_name = (name or '').strip()
    if not playlist_name:
        playlist_name = (file.filename or 'Imported Playlist').rsplit('.', 1)[0] or 'Imported Playlist'

    db = get_db()
    db.execute("INSERT INTO playlists (user_id, name, shared) VALUES (?,?,?)",
               (user["id"], playlist_name, 1 if shared else 0))
    db.commit()
    butler_pid = db.execute(
        "SELECT id FROM playlists WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (user["id"],)
    ).fetchone()["id"]
    db.close()

    job_id = str(uuid.uuid4())[:8]
    _import_jobs[job_id] = {
        "status": "running", "total": len(tracks), "done": 0,
        "playlist_id": butler_pid, "playlist_name": playlist_name,
        "errors": [], "found": 0
    }

    asyncio.create_task(_run_import(job_id, butler_pid, tracks))
    return {"job_id": job_id, "playlist_id": butler_pid, "total": len(tracks), "name": playlist_name}

@app.get("/spotify/import/{job_id}")
def import_status(job_id: str, user=Depends(get_current_user)):
    job = _import_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return job

# ── Static — must be last ─────────────────────────────────────────────────────
# ── Daily mix ─────────────────────────────────────────────────────────────────
@app.get("/daily-mix")
def daily_mix(user=Depends(get_current_user)):
    """Return today's Daily Mix songs for this user (empty if not built yet)."""
    db = get_db()
    p = db.execute(
        "SELECT id, name FROM playlists WHERE user_id=? AND name='Daily Mix' LIMIT 1",
        (user["id"],),
    ).fetchone()
    if not p:
        db.close()
        return {"playlist": None, "songs": []}
    songs = db.execute(
        """
        SELECT s.* FROM playlist_songs ps
        JOIN songs s ON s.id = ps.song_id
        WHERE ps.playlist_id=?
        ORDER BY ps.added_at
        """,
        (p["id"],),
    ).fetchall()
    songs = [dict(s) for s in songs]
    playlist = dict(p)
    playlist["thumbnail"] = (
        f"https://img.youtube.com/vi/{songs[0]['youtube_id']}/mqdefault.jpg"
        if songs and songs[0].get("youtube_id") else None
    )
    playlist["song_count"] = len(songs)
    db.close()
    return {"playlist": playlist, "songs": songs}


@app.post("/daily-mix/regenerate")
def daily_mix_regenerate(user=Depends(get_current_user)):
    """Trigger a regeneration for the current user (synchronous, fire-and-forget)."""
    import subprocess
    import sys
    base_dir = os.path.dirname(os.path.abspath(__file__))
    subprocess.Popen(
        [sys.executable, os.path.join(base_dir, "daily_mix.py")],
        cwd=base_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"queued": True}

# ── Top artists (for dashboard) ───────────────────────────────────────────────
@app.get("/top-artists")
def top_artists(user=Depends(get_current_user), limit: int = Query(8, le=30)):
    db = get_db()
    rows = db.execute(
        """
        SELECT s.artist, COUNT(*) c, MAX(s.thumbnail) thumb, MAX(s.youtube_id) seed_yid
        FROM play_history ph JOIN songs s ON s.id = ph.song_id
        WHERE ph.user_id=? AND s.artist IS NOT NULL AND s.artist != ''
        GROUP BY s.artist ORDER BY c DESC LIMIT ?
        """,
        (user["id"], limit),
    ).fetchall()
    db.close()
    return {"artists": [
        {"name": r["artist"], "play_count": r["c"],
         "thumbnail": r["thumb"], "seed_youtube_id": r["seed_yid"]}
        for r in rows
    ]}

# ── Lyrics ────────────────────────────────────────────────────────────────────
import requests as _lrc_requests


def _clean_title_for_lrclib(t: str, artist: str = "") -> str:
    """Aggressive YouTube-title → song-title cleaner for lrclib matching."""
    if not t:
        return ""
    s = t
    # Remove parentheticals/brackets containing promotional terms
    promo = (r"(?:official|video|music\s*video|lyric(?:s)?|audio|hd|hq|4k|"
             r"remaster.*?|live.*?|slowed.*?|sped.*?up|reverb|bass\s*boost|"
             r"remix|edit|mashup|cover|tiktok|extended|version)")
    s = re.sub(r"\s*[\(\[][^\(\)\[\]]*" + promo + r"[^\(\)\[\]]*[\)\]]\s*",
               " ", s, flags=re.IGNORECASE)
    # Remove any remaining parentheticals that are short marketing-y blurbs
    s = re.sub(r"\s*[\(\[][^\(\)\[\]]{0,40}[\)\]]\s*", " ", s)
    # Strip "ft. X" / "feat X" / "featuring X" — up to a separator
    s = re.sub(r"\s+(?:ft\.?|feat\.?|featuring|w/|with)\s+[^\-–—,|]+",
               "", s, flags=re.IGNORECASE)
    # If artist appears at the start ("Drake - We Made It"), drop that prefix
    if artist:
        a = re.escape(artist.strip())
        s = re.sub(rf"^\s*{a}\s*[-–—:]\s*", "", s, flags=re.IGNORECASE)
    # Drop trailing " - Slowed", " - Remix", etc.
    s = re.sub(r"\s+[-–—]\s+(slow.*|sped.*|remix|edit|mashup|version|cover|live).*$",
               "", s, flags=re.IGNORECASE)
    # Collapse whitespace + smart quotes
    s = re.sub(r"\s+", " ", s).strip(" -–—:,\u2018\u2019\u201c\u201d\"'\t")
    return s

def _clean_artist_for_lrclib(a: str) -> str:
    if not a:
        return ""
    s = a
    # Drop "ft." segments from artist field too
    s = re.split(r"\s+(?:ft\.?|feat\.?|featuring|with|x|&|,)\s+", s, maxsplit=1, flags=re.IGNORECASE)[0]
    return s.strip()

def _fetch_lrclib(title: str, artist: str, expected_duration=None, tolerance: int = 2) -> dict | None:
    """Try get(), then several search() variants. Returns the first hit with
    lyrics whose duration matches our actual track within `tolerance` seconds.

    lrclib is matched by title/artist text alone, same as YouTube search --
    same problem, same fix. A title match with no duration check can return
    lyrics for a different version of the song entirely (a remix, a live
    recording, a different song that just shares a title), which then
    scrolls out of sync with real playback. Without a known expected
    duration (nothing to compare against), falls back to the old
    first-result behavior.
    """
    headers = {"User-Agent": "Butler/1.0"}
    def _has_lyrics(d): return bool((d or {}).get("plainLyrics") or (d or {}).get("syncedLyrics"))
    def _duration_ok(d):
        if not expected_duration:
            return True
        dur = (d or {}).get("duration")
        if not dur:
            return True  # lrclib didn't give us a duration to check -- can't rule it out
        return abs(dur - expected_duration) <= tolerance

    # Stage 1: exact get
    try:
        r = _lrc_requests.get(
            "https://lrclib.net/api/get",
            params={"track_name": title, "artist_name": artist},
            timeout=6, headers=headers,
        )
        if r.status_code == 200:
            data = r.json()
            if _has_lyrics(data) and _duration_ok(data):
                return data
    except Exception:
        pass

    # Stage 2: structured search -- score every candidate across every query
    # variant by duration closeness, take the closest one that's actually
    # within tolerance, instead of the first result of the first query that
    # happens to have lyrics at all.
    attempts = [
        {"track_name": title, "artist_name": artist},
        {"track_name": title},
        {"q": f"{title} {artist}".strip()},
        {"q": title},
    ]
    best, best_diff = None, None
    for params in attempts:
        try:
            r = _lrc_requests.get(
                "https://lrclib.net/api/search",
                params=params, timeout=6, headers=headers,
            )
            if r.status_code != 200:
                continue
            items = r.json() or []
            for item in items[:8]:
                if not _has_lyrics(item):
                    continue
                if not expected_duration:
                    return item  # nothing to compare against -- old behavior
                dur = item.get("duration")
                if not dur:
                    continue
                diff = abs(dur - expected_duration)
                if diff <= tolerance and (best_diff is None or diff < best_diff):
                    best, best_diff = item, diff
        except Exception:
            continue
        if best is not None:
            break
    return best

@app.get("/lyrics/{youtube_id}")
def get_lyrics(youtube_id: str, force: bool = False, user=Depends(get_current_user)):
    db = get_db()
    if not force:
        row = db.execute(
            "SELECT plain, synced, source, fetched_at FROM lyrics WHERE youtube_id=?",
            (youtube_id,),
        ).fetchone()
        if row:
            db.close()
            return {
                "youtube_id": youtube_id,
                "plain": row["plain"] or "",
                "synced": row["synced"] or "",
                "source": row["source"] or "cache",
                "cached": True,
            }
    song = db.execute(
        "SELECT title, artist, duration FROM songs WHERE youtube_id=?", (youtube_id,)
    ).fetchone()
    if not song:
        db.close(); raise HTTPException(404, "Song not found")
    artist = _clean_artist_for_lrclib((song["artist"] or "").strip())
    title = _clean_title_for_lrclib(song["title"] or "", artist=artist)
    data = _fetch_lrclib(title, artist, expected_duration=song["duration"])
    plain = (data or {}).get("plainLyrics") or ""
    synced = (data or {}).get("syncedLyrics") or ""
    source = "lrclib" if data else "none"
    db.execute(
        "INSERT OR REPLACE INTO lyrics (youtube_id, plain, synced, source, fetched_at) "
        "VALUES (?,?,?,?, CURRENT_TIMESTAMP)",
        (youtube_id, plain, synced, source),
    )
    db.commit(); db.close()
    return {
        "youtube_id": youtube_id,
        "plain": plain,
        "synced": synced,
        "source": source,
        "cached": False,
    }

# ── Now playing / cross-client sync + remote control ────────────────
import time as _np_time
_NOW_PLAYING: dict[int, dict] = {}
_PLAYBACK_COMMANDS: dict[int, list[dict]] = {}

@app.post("/now-playing/heartbeat")
def now_playing_heartbeat(body: dict, user=Depends(get_current_user)):
    """Clients call this every few seconds while playing so other clients on
    the same account can see it, and -- via device_id -- send it remote
    control commands (see /now-playing/command below)."""
    yid = (body or {}).get("youtube_id") or ""
    device_id = str((body or {}).get("device_id") or "")[:64]
    if not yid:
        # An idle device announcing "nothing playing here" should only
        # clear the shared state if IT was the one that owned it -- not
        # blow away another device's active session just because this one
        # happens to poll on the same interval. Without this check, any
        # second idle tab/device on the account would silently stomp
        # whatever another device was actively broadcasting.
        existing = _NOW_PLAYING.get(user["id"])
        if not existing or existing.get("device_id") == device_id:
            _NOW_PLAYING.pop(user["id"], None)
        return {"ok": True}
    _NOW_PLAYING[user["id"]] = {
        "youtube_id": yid,
        "position_ms": int((body or {}).get("position_ms") or 0),
        "duration_ms": int((body or {}).get("duration_ms") or 0),
        "is_playing": bool((body or {}).get("is_playing")),
        "device": str((body or {}).get("device") or "client")[:32],
        "device_id": str((body or {}).get("device_id") or "")[:64],
        "updated_at": _np_time.time(),
    }
    return {"ok": True}

@app.get("/now-playing")
def now_playing(user=Depends(get_current_user)):
    state = _NOW_PLAYING.get(user["id"])
    if not state:
        return {"song": None}
    age = _np_time.time() - state["updated_at"]
    if age > 30:  # stale -- client probably closed
        return {"song": None, "stale_age": age}
    db = get_db()
    song_row = db.execute(
        "SELECT * FROM songs WHERE youtube_id=?", (state["youtube_id"],)
    ).fetchone()
    db.close()
    song = dict(song_row) if song_row else {"youtube_id": state["youtube_id"]}
    # If clients sent a position recently, advance it by the time-since-heartbeat
    # so the web UI scrubber moves smoothly.
    extrapolated = state["position_ms"]
    if state["is_playing"]:
        extrapolated = min(
            state["duration_ms"] or extrapolated + int(age * 1000),
            extrapolated + int(age * 1000),
        )
    return {
        "song": song,
        "position_ms": extrapolated,
        "duration_ms": state["duration_ms"],
        "is_playing": state["is_playing"],
        "device": state["device"],
        "device_id": state.get("device_id", ""),
        "updated_at": state["updated_at"],
    }

@app.post("/now-playing/command")
def now_playing_command(body: dict, user=Depends(get_current_user)):
    """Queue a remote-control command for a specific device on this same
    account -- e.g. controlling the phone that's actually playing from the
    laptop you're sitting at. The target device picks these up next time it
    polls /now-playing/commands (every couple seconds while active)."""
    target = str((body or {}).get("device_id") or "").strip()
    action = str((body or {}).get("action") or "").strip()
    if not target or action not in ("play", "pause", "next", "prev", "seek"):
        raise HTTPException(400, "Invalid command")
    cmd = {
        "target_device_id": target,
        "action": action,
        "seek_ms": int((body or {}).get("seek_ms") or 0),
        "created_at": _np_time.time(),
    }
    _PLAYBACK_COMMANDS.setdefault(user["id"], []).append(cmd)
    return {"ok": True}

@app.get("/now-playing/commands")
def now_playing_commands(device_id: str, user=Depends(get_current_user)):
    """A device polls this with its own device_id to receive (and consume)
    any pending remote-control commands sent to it."""
    pending = _PLAYBACK_COMMANDS.get(user["id"], [])
    mine = [c for c in pending if c["target_device_id"] == device_id]
    if mine:
        _PLAYBACK_COMMANDS[user["id"]] = [c for c in pending if c["target_device_id"] != device_id]
    return {"commands": mine}

@app.get("/")
def serve_index():
    # No caching for the app shell: Cloudflare (and browsers) sit in front of
    # this and a rebuilt/redeployed container should be visible immediately,
    # not stuck behind an edge cache until a manual purge happens.
    return FileResponse(
        "static/index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

# ── Scrobbling (ListenBrainz) ────────────────────────────────────
@app.get("/settings/scrobbling")
def get_scrobble_settings(user=Depends(get_current_user)):
    cfg = scrobbling.get_config(user["id"])
    token = cfg.get("listenbrainz_token") if cfg else None
    return {
        "enabled": bool(cfg and cfg.get("enabled")),
        "has_token": bool(token),
        "token_preview": (token[:4] + "\u2026" + token[-4:]) if token and len(token) > 8 else None,
    }

@app.post("/settings/scrobbling")
def save_scrobble_settings(body: dict, user=Depends(get_current_user)):
    token = (body.get("listenbrainz_token") or "").strip()
    enabled = bool(body.get("enabled", True))
    db = get_db()
    existing = db.execute("SELECT listenbrainz_token FROM scrobble_config WHERE user_id=?", (user["id"],)).fetchone()
    db.close()
    # Keep the existing token if the client sends a blank one back (e.g. just toggling enabled)
    if not token and existing:
        token = existing["listenbrainz_token"] or ""
    scrobbling.save_config(user["id"], token, enabled)
    return {"ok": True}

@app.post("/songs/{youtube_id}/scrobble")
async def scrobble_song(youtube_id: str, user=Depends(get_current_user)):
    """Called by the native web/Android client once a track has been played
    past the standard scrobble threshold (half its duration, or 4 minutes,
    whichever is shorter) -- not on every play start, to avoid over-counting
    skips. Subsonic clients hit /rest/scrobble.view instead, which also
    routes here."""
    db = get_db()
    song = db.execute("SELECT * FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
    db.close()
    if not song:
        raise HTTPException(404, "Song not found")
    await scrobbling.scrobble_for_user(user["id"], dict(song))
    return {"ok": True}

app.include_router(subsonic_router)

app.mount("/", StaticFiles(directory="static", html=True), name="static")

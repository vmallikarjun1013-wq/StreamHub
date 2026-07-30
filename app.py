import os
import json
import sqlite3
import secrets
import threading
import uuid
from datetime import datetime
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                    session, flash, jsonify, send_from_directory, g, abort)
from flask_socketio import SocketIO, emit, join_room, leave_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

import ai_effects

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("STREAMHUB_DB_PATH", os.path.join(BASE_DIR, "streamhub.db"))
UPLOAD_VIDEOS = os.path.join(BASE_DIR, "uploads", "videos")
UPLOAD_THUMBS = os.path.join(BASE_DIR, "uploads", "thumbnails")
UPLOAD_AVATARS = os.path.join(BASE_DIR, "uploads", "avatars")
PROCESSED_DIR = os.path.join(BASE_DIR, "processed")

ALLOWED_VIDEO_EXT = {"mp4", "mov", "avi", "mkv", "webm"}
ALLOWED_IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
CATEGORIES = ["Gaming", "Education", "Music", "Movies", "Sports",
              "Technology", "AI", "Other"]

app = Flask(__name__)
app.secret_key = os.environ.get("STREAMHUB_SECRET_KEY", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 MB uploads

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# In-memory job progress tracker: {video_id: percent}
PROCESSING_PROGRESS = {}

# In-memory WebRTC signaling registry: {stream_id: {"broadcaster_sid": str|None,
#                                                    "viewer_sids": set[str]}}
# NOTE: this lives in process memory, so the app must run as a single worker
# process (see Procfile / render.yaml — already configured for -w 1). That
# matches the existing constraint from SQLite + PROCESSING_PROGRESS above.
LIVE_ROOMS = {}


def _live_room(stream_id):
    return LIVE_ROOMS.setdefault(stream_id, {"broadcaster_sid": None, "viewer_sids": set()})


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    first_time = not os.path.exists(DB_PATH)
    db = sqlite3.connect(DB_PATH)
    with open(os.path.join(BASE_DIR, "schema.sql")) as f:
        db.executescript(f.read())
    if first_time:
        # No hardcoded demo password. Use STREAMHUB_ADMIN_PASSWORD if the
        # operator set one (e.g. via a Kubernetes/Docker secret); otherwise
        # generate a random one-time password and surface it exactly once.
        admin_password = os.environ.get("STREAMHUB_ADMIN_PASSWORD")
        generated = admin_password is None
        if generated:
            admin_password = secrets.token_urlsafe(12)
        db.execute(
            "INSERT INTO users (username, email, password_hash, is_admin, bio) "
            "VALUES (?, ?, ?, 1, ?)",
            ("admin", "admin@streamhub.local",
             generate_password_hash(admin_password), "StreamHub administrator"),
        )
        db.commit()
        if generated:
            creds_path = os.path.join(os.path.dirname(DB_PATH), "ADMIN_CREDENTIALS.txt")
            with open(creds_path, "w") as f:
                f.write(
                    "StreamHub — first-run admin account\n"
                    "-------------------------------------\n"
                    f"username: admin\npassword: {admin_password}\n\n"
                    "Log in, then go to Account > Settings and change this "
                    "password immediately. Delete this file afterwards.\n"
                )
            banner = (
                "\n" + "=" * 60 +
                "\n  StreamHub: first run — admin account created\n" +
                f"    username: admin\n    password: {admin_password}\n" +
                f"  (also saved to {creds_path})\n" +
                "  Log in and change this password right away, then delete\n"
                "  that file.\n" + "=" * 60 + "\n"
            )
            print(banner, flush=True)
    db.close()


def query(sql, args=(), one=False):
    cur = get_db().execute(sql, args)
    rv = cur.fetchall()
    return (rv[0] if rv else None) if one else rv


def execute(sql, args=()):
    db = get_db()
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid


# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or not user["is_admin"]:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return query("SELECT * FROM users WHERE id = ?", (uid,), one=True)


@app.context_processor
def inject_globals():
    return {
        "current_user": current_user(),
        "categories": CATEGORIES,
        "unread_notifications": (
            query("SELECT COUNT(*) c FROM notifications WHERE user_id=? AND is_read=0",
                  (session["user_id"],), one=True)["c"]
            if session.get("user_id") else 0
        ),
    }


def allowed_file(filename, allowed_ext):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in allowed_ext


def unique_filename(filename):
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else "bin"
    return f"{uuid.uuid4().hex}.{ext}"


def notify(user_id, content, link=""):
    execute("INSERT INTO notifications (user_id, content, link) VALUES (?, ?, ?)",
            (user_id, content, link))


# --------------------------------------------------------------------------
# Auth routes
# --------------------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form["username"].strip()
        email = request.form["email"].strip().lower()
        password = request.form["password"]
        confirm = request.form.get("confirm_password", "")

        if len(username) < 3:
            flash("Username must be at least 3 characters.", "danger")
        elif password != confirm:
            flash("Passwords do not match.", "danger")
        elif len(password) < 6:
            flash("Password must be at least 6 characters.", "danger")
        elif query("SELECT id FROM users WHERE username=? OR email=?",
                   (username, email), one=True):
            flash("Username or email already registered.", "danger")
        else:
            uid = execute(
                "INSERT INTO users (username, email, password_hash, two_factor_enabled) "
                "VALUES (?, ?, ?, ?)",
                (username, email, generate_password_hash(password),
                 1 if request.form.get("two_factor") else 0),
            )
            session["user_id"] = uid
            flash("Account created! A verification email would be sent in production "
                  "(email delivery is simulated in this build).", "success")
            return redirect(url_for("home"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        identifier = request.form["identifier"].strip().lower()
        password = request.form["password"]
        user = query("SELECT * FROM users WHERE username=? OR email=?",
                     (identifier, identifier), one=True)
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            flash(f"Welcome back, {user['username']}!", "success")
            nxt = request.args.get("next")
            return redirect(nxt or url_for("home"))
        flash("Invalid username/email or password.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("home"))


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        flash("If an account exists for that email, a reset link has been sent "
              "(simulated in this build — wire up Flask-Mail / SES for production).",
              "info")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


# --------------------------------------------------------------------------
# Home / discovery
# --------------------------------------------------------------------------
@app.route("/")
def home():
    cat = request.args.get("category", "")
    q = request.args.get("q", "").strip()

    base = ("SELECT videos.*, users.username, users.avatar FROM videos "
            "JOIN users ON users.id = videos.user_id "
            "WHERE videos.visibility='public' AND videos.processing_status != 'failed'")
    args = []
    if cat and cat != "All":
        if cat == "Shorts":
            base += " AND videos.is_short = 1"
        else:
            base += " AND videos.category = ?"
            args.append(cat)
    if q:
        base += " AND (videos.title LIKE ? OR videos.tags LIKE ? OR videos.description LIKE ?)"
        args += [f"%{q}%", f"%{q}%", f"%{q}%"]

    trending = query(base + " ORDER BY videos.views DESC LIMIT 8", args)
    recent = query(base + " ORDER BY videos.created_at DESC LIMIT 12", args)
    shorts = query(base + " AND videos.is_short=1 ORDER BY videos.created_at DESC LIMIT 8", args)

    recommended = recent[:6] if not q and not cat else recent

    live_now = query(
        "SELECT live_streams.*, users.username, users.avatar FROM live_streams "
        "JOIN users ON users.id = live_streams.user_id "
        "WHERE status='live' ORDER BY started_at DESC LIMIT 6"
    )

    return render_template("index.html", trending=trending, recent=recent,
                           shorts=shorts, recommended=recommended,
                           live_now=live_now, active_category=cat or "All", query=q)


# --------------------------------------------------------------------------
# New uploads (reverse-chronological discovery feed)
# --------------------------------------------------------------------------
@app.route("/new-uploads")
def new_uploads():
    kind = request.args.get("type", "all")
    base = ("SELECT videos.*, users.username, users.avatar FROM videos "
            "JOIN users ON users.id = videos.user_id "
            "WHERE videos.visibility='public' AND videos.processing_status != 'failed'")
    if kind == "shorts":
        base += " AND videos.is_short = 1"
    elif kind == "videos":
        base += " AND videos.is_short = 0"
    latest = query(base + " ORDER BY videos.created_at DESC LIMIT 48")
    return render_template("new_uploads.html", latest=latest, active_type=kind)


# --------------------------------------------------------------------------
# Upload
# --------------------------------------------------------------------------
@app.route("/upload", methods=["GET", "POST"])
@login_required
def upload():
    if request.method == "POST":
        video_file = request.files.get("video")
        if not video_file or video_file.filename == "":
            flash("Please select a video file.", "danger")
            return redirect(url_for("upload"))
        if not allowed_file(video_file.filename, ALLOWED_VIDEO_EXT):
            flash("Unsupported video format.", "danger")
            return redirect(url_for("upload"))

        fname = unique_filename(secure_filename(video_file.filename))
        video_path = os.path.join(UPLOAD_VIDEOS, fname)
        video_file.save(video_path)

        # Thumbnail: either user-uploaded or auto-generated via ffmpeg
        thumb_file = request.files.get("thumbnail")
        thumb_name = f"{os.path.splitext(fname)[0]}.jpg"
        thumb_path = os.path.join(UPLOAD_THUMBS, thumb_name)
        if thumb_file and thumb_file.filename and allowed_file(thumb_file.filename, ALLOWED_IMAGE_EXT):
            thumb_file.save(thumb_path)
        else:
            ai_effects.extract_thumbnail(video_path, thumb_path)

        duration = ai_effects.get_video_duration(video_path)
        is_short = 1 if duration and duration <= 60 else 0

        effects = request.form.getlist("effects")
        bg_replace = request.form.get("bg_replace_preset")
        if "background-replace" in effects and bg_replace:
            effects = [e for e in effects if e != "background-replace"]
            effects.append(f"bg-{bg_replace}")

        title = request.form.get("title", "").strip() or "Untitled video"
        category = request.form.get("category", "Other")

        video_id = execute(
            "INSERT INTO videos (user_id, title, description, filename, thumbnail, "
            "category, tags, playlist, visibility, comments_enabled, age_restricted, "
            "scheduled_at, ai_effects, duration, is_short, processing_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (session["user_id"], title, request.form.get("description", ""),
             fname, thumb_name, category, request.form.get("tags", ""),
             request.form.get("playlist", ""),
             request.form.get("visibility", "public"),
             1 if request.form.get("comments_enabled") else 0,
             1 if request.form.get("age_restricted") else 0,
             request.form.get("scheduled_at") or None,
             json.dumps(effects), duration, is_short,
             "processing" if effects else "ready"),
        )

        if effects:
            t = threading.Thread(target=_process_video_job,
                                  args=(video_id, video_path, effects), daemon=True)
            t.start()

        flash("Video uploaded! " + ("AI effects are processing in the background."
              if effects else "It's live now."), "success")
        return redirect(url_for("my_videos"))

    return render_template("upload.html")


def _process_video_job(video_id, input_path, effects):
    PROCESSING_PROGRESS[video_id] = 0
    output_path = os.path.join(PROCESSED_DIR, f"{video_id}_{os.path.basename(input_path)}")
    try:
        ai_effects.process_video(
            input_path, output_path, effects,
            progress_cb=lambda p: PROCESSING_PROGRESS.__setitem__(video_id, p),
        )
        rel_name = os.path.relpath(output_path, PROCESSED_DIR)
        with app.app_context():
            db = sqlite3.connect(DB_PATH)
            db.execute("UPDATE videos SET filename=?, processing_status='ready' WHERE id=?",
                       ("processed::" + rel_name, video_id))
            db.commit()
            db.close()
    except Exception as e:
        with app.app_context():
            db = sqlite3.connect(DB_PATH)
            db.execute("UPDATE videos SET processing_status='failed' WHERE id=?", (video_id,))
            db.commit()
            db.close()
        print("AI processing failed:", e)
    finally:
        PROCESSING_PROGRESS[video_id] = 100


@app.route("/api/upload/progress/<int:video_id>")
@login_required
def upload_progress(video_id):
    video = query("SELECT processing_status FROM videos WHERE id=?", (video_id,), one=True)
    if not video:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "percent": PROCESSING_PROGRESS.get(video_id, 100),
        "status": video["processing_status"],
    })


@app.route("/api/generate-ai-metadata", methods=["POST"])
@login_required
def generate_ai_metadata():
    data = request.get_json(force=True)
    category = data.get("category", "Other")
    tags = data.get("tags", "")
    filename = data.get("filename", "video")
    title = ai_effects.generate_ai_title(category, tags, filename)
    description = ai_effects.generate_ai_description(category, tags, title)
    hashtags = ai_effects.generate_ai_hashtags(category, tags, title)
    return jsonify({"title": title, "description": description, "hashtags": hashtags})


# --------------------------------------------------------------------------
# Watch / player
# --------------------------------------------------------------------------
def resolve_video_path(filename):
    if filename.startswith("processed::"):
        return PROCESSED_DIR, filename.split("::", 1)[1]
    return UPLOAD_VIDEOS, filename


@app.route("/media/video/<path:filename>")
def media_video(filename):
    folder, real_name = resolve_video_path(filename)
    return send_from_directory(folder, real_name)


@app.route("/media/thumbnail/<path:filename>")
def media_thumbnail(filename):
    return send_from_directory(UPLOAD_THUMBS, filename)


@app.route("/media/avatar/<path:filename>")
def media_avatar(filename):
    return send_from_directory(UPLOAD_AVATARS, filename)


@app.route("/watch/<int:video_id>")
def watch(video_id):
    video = query(
        "SELECT videos.*, users.username, users.avatar, users.id as owner_id "
        "FROM videos JOIN users ON users.id = videos.user_id WHERE videos.id=?",
        (video_id,), one=True)
    if not video:
        abort(404)

    execute("UPDATE videos SET views = views + 1 WHERE id=?", (video_id,))
    if session.get("user_id"):
        execute("INSERT INTO watch_history (user_id, video_id) VALUES (?, ?)",
                (session["user_id"], video_id))

    comments = query(
        "SELECT comments.*, users.username, users.avatar FROM comments "
        "JOIN users ON users.id = comments.user_id "
        "WHERE video_id=? ORDER BY comments.created_at DESC", (video_id,))
    likes = query("SELECT COUNT(*) c FROM reactions WHERE video_id=? AND type='like'",
                 (video_id,), one=True)["c"]
    dislikes = query("SELECT COUNT(*) c FROM reactions WHERE video_id=? AND type='dislike'",
                     (video_id,), one=True)["c"]
    subscribers = query("SELECT COUNT(*) c FROM subscriptions WHERE channel_id=?",
                        (video["owner_id"],), one=True)["c"]

    is_subscribed = False
    user_reaction = None
    is_saved = False
    if session.get("user_id"):
        is_subscribed = bool(query(
            "SELECT 1 FROM subscriptions WHERE subscriber_id=? AND channel_id=?",
            (session["user_id"], video["owner_id"]), one=True))
        r = query("SELECT type FROM reactions WHERE video_id=? AND user_id=?",
                  (video_id, session["user_id"]), one=True)
        user_reaction = r["type"] if r else None
        is_saved = bool(query("SELECT 1 FROM saved_videos WHERE video_id=? AND user_id=?",
                              (video_id, session["user_id"]), one=True))

    recommended = query(
        "SELECT videos.*, users.username FROM videos JOIN users ON users.id=videos.user_id "
        "WHERE videos.id != ? AND videos.visibility='public' "
        "ORDER BY videos.views DESC LIMIT 8", (video_id,))

    ai_summary = (f"AI Summary: This {video['category'].lower()} video titled "
                  f"\"{video['title']}\" runs about {int(video['duration'] or 0)} seconds. "
                  f"Auto-generated chapters and captions are available once processing completes.")

    return render_template("watch.html", video=video, comments=comments,
                           likes=likes, dislikes=dislikes, subscribers=subscribers,
                           is_subscribed=is_subscribed, user_reaction=user_reaction,
                           is_saved=is_saved, recommended=recommended,
                           ai_summary=ai_summary)


@app.route("/video/<int:video_id>/react/<kind>", methods=["POST"])
@login_required
def react_video(video_id, kind):
    if kind not in ("like", "dislike"):
        abort(400)
    existing = query("SELECT * FROM reactions WHERE video_id=? AND user_id=?",
                     (video_id, session["user_id"]), one=True)
    if existing and existing["type"] == kind:
        execute("DELETE FROM reactions WHERE id=?", (existing["id"],))
    elif existing:
        execute("UPDATE reactions SET type=? WHERE id=?", (kind, existing["id"]))
    else:
        execute("INSERT INTO reactions (video_id, user_id, type) VALUES (?,?,?)",
                (video_id, session["user_id"], kind))
    return redirect(url_for("watch", video_id=video_id))


@app.route("/video/<int:video_id>/save", methods=["POST"])
@login_required
def save_video(video_id):
    existing = query("SELECT * FROM saved_videos WHERE video_id=? AND user_id=?",
                     (video_id, session["user_id"]), one=True)
    if existing:
        execute("DELETE FROM saved_videos WHERE id=?", (existing["id"],))
    else:
        execute("INSERT INTO saved_videos (video_id, user_id) VALUES (?,?)",
                (video_id, session["user_id"]))
    return redirect(url_for("watch", video_id=video_id))


@app.route("/video/<int:video_id>/comment", methods=["POST"])
@login_required
def add_comment(video_id):
    content = request.form.get("content", "").strip()
    if content:
        blocked_words = {"idiot", "stupid", "hate", "trash"}  # simple moderation demo
        flagged = 1 if any(w in content.lower() for w in blocked_words) else 0
        execute("INSERT INTO comments (video_id, user_id, content, flagged) VALUES (?,?,?,?)",
                (video_id, session["user_id"], content, flagged))
        if flagged:
            flash("Your comment was flagged by AI moderation for review.", "warning")
    return redirect(url_for("watch", video_id=video_id))


@app.route("/channel/<int:channel_id>/subscribe", methods=["POST"])
@login_required
def subscribe(channel_id):
    if channel_id == session["user_id"]:
        return redirect(request.referrer or url_for("home"))
    existing = query("SELECT * FROM subscriptions WHERE subscriber_id=? AND channel_id=?",
                     (session["user_id"], channel_id), one=True)
    if existing:
        execute("DELETE FROM subscriptions WHERE id=?", (existing["id"],))
    else:
        execute("INSERT INTO subscriptions (subscriber_id, channel_id) VALUES (?,?)",
                (session["user_id"], channel_id))
        notify(channel_id, f"{current_user()['username']} subscribed to your channel!")
    return redirect(request.referrer or url_for("home"))


# --------------------------------------------------------------------------
# My videos
# --------------------------------------------------------------------------
@app.route("/my-videos")
@login_required
def my_videos():
    videos = query("SELECT * FROM videos WHERE user_id=? ORDER BY created_at DESC",
                   (session["user_id"],))
    return render_template("my_videos.html", videos=videos)


@app.route("/video/<int:video_id>/edit", methods=["GET", "POST"])
@login_required
def edit_video(video_id):
    video = query("SELECT * FROM videos WHERE id=?", (video_id,), one=True)
    if not video or video["user_id"] != session["user_id"]:
        abort(403)
    if request.method == "POST":
        thumb_file = request.files.get("thumbnail")
        thumb_name = video["thumbnail"]
        if thumb_file and thumb_file.filename and allowed_file(thumb_file.filename, ALLOWED_IMAGE_EXT):
            thumb_name = f"{uuid.uuid4().hex}.jpg"
            thumb_file.save(os.path.join(UPLOAD_THUMBS, thumb_name))

        execute(
            "UPDATE videos SET title=?, description=?, category=?, tags=?, "
            "visibility=?, comments_enabled=?, age_restricted=?, thumbnail=? WHERE id=?",
            (request.form.get("title", video["title"]),
             request.form.get("description", video["description"]),
             request.form.get("category", video["category"]),
             request.form.get("tags", video["tags"]),
             request.form.get("visibility", video["visibility"]),
             1 if request.form.get("comments_enabled") else 0,
             1 if request.form.get("age_restricted") else 0,
             thumb_name, video_id),
        )
        flash("Video updated.", "success")
        return redirect(url_for("my_videos"))
    return render_template("edit_video.html", video=video)


@app.route("/video/<int:video_id>/delete", methods=["POST"])
@login_required
def delete_video(video_id):
    video = query("SELECT * FROM videos WHERE id=?", (video_id,), one=True)
    if not video or video["user_id"] != session["user_id"]:
        abort(403)
    execute("DELETE FROM videos WHERE id=?", (video_id,))
    flash("Video deleted.", "info")
    return redirect(url_for("my_videos"))


@app.route("/video/<int:video_id>/analytics")
@login_required
def video_analytics(video_id):
    video = query("SELECT * FROM videos WHERE id=?", (video_id,), one=True)
    if not video or video["user_id"] != session["user_id"]:
        abort(403)
    likes = query("SELECT COUNT(*) c FROM reactions WHERE video_id=? AND type='like'",
                 (video_id,), one=True)["c"]
    dislikes = query("SELECT COUNT(*) c FROM reactions WHERE video_id=? AND type='dislike'",
                     (video_id,), one=True)["c"]
    comment_count = query("SELECT COUNT(*) c FROM comments WHERE video_id=?",
                          (video_id,), one=True)["c"]
    return render_template("analytics.html", video=video, likes=likes,
                           dislikes=dislikes, comment_count=comment_count)


# --------------------------------------------------------------------------
# Account
# --------------------------------------------------------------------------
@app.route("/account")
@login_required
def account():
    user = current_user()
    subs_count = query("SELECT COUNT(*) c FROM subscriptions WHERE channel_id=?",
                       (user["id"],), one=True)["c"]
    following_count = query("SELECT COUNT(*) c FROM subscriptions WHERE subscriber_id=?",
                            (user["id"],), one=True)["c"]
    playlists = query(
        "SELECT DISTINCT playlist FROM videos WHERE user_id=? AND playlist != ''",
        (user["id"],))
    liked = query(
        "SELECT videos.*, users.username FROM reactions "
        "JOIN videos ON videos.id = reactions.video_id "
        "JOIN users ON users.id = videos.user_id "
        "WHERE reactions.user_id=? AND reactions.type='like' "
        "ORDER BY reactions.created_at DESC", (user["id"],))
    history = query(
        "SELECT videos.*, users.username, watch_history.watched_at FROM watch_history "
        "JOIN videos ON videos.id = watch_history.video_id "
        "JOIN users ON users.id = videos.user_id "
        "WHERE watch_history.user_id=? ORDER BY watch_history.watched_at DESC LIMIT 30",
        (user["id"],))
    saved = query(
        "SELECT videos.*, users.username FROM saved_videos "
        "JOIN videos ON videos.id = saved_videos.video_id "
        "JOIN users ON users.id = videos.user_id "
        "WHERE saved_videos.user_id=? ORDER BY saved_videos.created_at DESC", (user["id"],))
    notifications = query(
        "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 20",
        (user["id"],))
    execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (user["id"],))

    return render_template("account.html", user=user, subs_count=subs_count,
                           following_count=following_count, playlists=playlists,
                           liked=liked, history=history, saved=saved,
                           notifications=notifications)


@app.route("/account/settings", methods=["GET", "POST"])
@login_required
def account_settings():
    user = current_user()
    if request.method == "POST":
        form_type = request.form.get("form_type")
        if form_type == "profile":
            avatar_file = request.files.get("avatar")
            avatar_name = user["avatar"]
            if avatar_file and avatar_file.filename and allowed_file(avatar_file.filename, ALLOWED_IMAGE_EXT):
                avatar_name = unique_filename(secure_filename(avatar_file.filename))
                avatar_file.save(os.path.join(UPLOAD_AVATARS, avatar_name))
            execute("UPDATE users SET bio=?, avatar=? WHERE id=?",
                    (request.form.get("bio", ""), avatar_name, user["id"]))
            flash("Profile updated.", "success")
        elif form_type == "appearance":
            execute("UPDATE users SET dark_mode=? WHERE id=?",
                    (1 if request.form.get("dark_mode") else 0, user["id"]))
            flash("Appearance updated.", "success")
        elif form_type == "privacy":
            execute("UPDATE users SET two_factor_enabled=? WHERE id=?",
                    (1 if request.form.get("two_factor") else 0, user["id"]))
            flash("Privacy settings updated.", "success")
        elif form_type == "password":
            if check_password_hash(user["password_hash"], request.form.get("current_password", "")):
                new_pw = request.form.get("new_password", "")
                if len(new_pw) >= 6:
                    execute("UPDATE users SET password_hash=? WHERE id=?",
                            (generate_password_hash(new_pw), user["id"]))
                    flash("Password changed.", "success")
                else:
                    flash("New password too short.", "danger")
            else:
                flash("Current password incorrect.", "danger")
        return redirect(url_for("account_settings"))
    return render_template("settings.html", user=user)


@app.route("/channel/<int:user_id>")
def channel(user_id):
    owner = query("SELECT * FROM users WHERE id=?", (user_id,), one=True)
    if not owner:
        abort(404)
    videos = query(
        "SELECT * FROM videos WHERE user_id=? AND visibility='public' "
        "ORDER BY created_at DESC", (user_id,))
    subs_count = query("SELECT COUNT(*) c FROM subscriptions WHERE channel_id=?",
                       (user_id,), one=True)["c"]
    is_subscribed = False
    if session.get("user_id"):
        is_subscribed = bool(query(
            "SELECT 1 FROM subscriptions WHERE subscriber_id=? AND channel_id=?",
            (session["user_id"], user_id), one=True))
    return render_template("channel.html", owner=owner, videos=videos,
                           subs_count=subs_count, is_subscribed=is_subscribed)


# --------------------------------------------------------------------------
# Live streaming
# --------------------------------------------------------------------------
@app.route("/live")
@login_required
def live():
    active = query("SELECT * FROM live_streams WHERE user_id=? AND status='live'",
                   (session["user_id"],), one=True)
    live_channels = query(
        "SELECT live_streams.*, users.username, users.avatar FROM live_streams "
        "JOIN users ON users.id = live_streams.user_id "
        "WHERE status='live' AND live_streams.user_id != ? ORDER BY started_at DESC",
        (session["user_id"],))
    return render_template("live.html", active=active, live_channels=live_channels)


@app.route("/live/start", methods=["POST"])
@login_required
def live_start():
    existing = query("SELECT * FROM live_streams WHERE user_id=? AND status='live'",
                     (session["user_id"],), one=True)
    if existing:
        return redirect(url_for("live"))
    title = request.form.get("title", "").strip() or f"{current_user()['username']}'s live stream"
    bg = request.form.get("background_filter", "none")
    execute("INSERT INTO live_streams (user_id, title, background_filter) VALUES (?,?,?)",
            (session["user_id"], title, bg))
    flash("You're live!", "success")
    return redirect(url_for("live"))


@app.route("/live/end", methods=["POST"])
@login_required
def live_end():
    ending = query("SELECT id FROM live_streams WHERE user_id=? AND status='live'",
                   (session["user_id"],), one=True)
    execute("UPDATE live_streams SET status='ended', ended_at=CURRENT_TIMESTAMP "
            "WHERE user_id=? AND status='live'", (session["user_id"],))
    if ending:
        socketio.emit("broadcaster-left", {}, room=_room_name(ending["id"]))
        LIVE_ROOMS.pop(ending["id"], None)
    flash("Stream ended.", "info")
    return redirect(url_for("live"))


@app.route("/live/<int:stream_id>")
def watch_live(stream_id):
    stream = query(
        "SELECT live_streams.*, users.username, users.avatar FROM live_streams "
        "JOIN users ON users.id = live_streams.user_id WHERE live_streams.id=?",
        (stream_id,), one=True)
    if not stream:
        abort(404)
    if stream["status"] == "live":
        execute("UPDATE live_streams SET viewer_count = viewer_count + 1 WHERE id=?", (stream_id,))
    chat = query("SELECT * FROM live_chat WHERE stream_id=? ORDER BY created_at ASC LIMIT 100",
                (stream_id,))
    is_owner = session.get("user_id") == stream["user_id"]
    return render_template("watch_live.html", stream=stream, chat=chat, is_owner=is_owner)


@app.route("/live/<int:stream_id>/chat", methods=["GET", "POST"])
def live_chat(stream_id):
    if request.method == "POST":
        content = request.form.get("content", "").strip()
        if content:
            username = current_user()["username"] if session.get("user_id") else "Guest"
            execute("INSERT INTO live_chat (stream_id, user_id, username, content) "
                    "VALUES (?,?,?,?)", (stream_id, session.get("user_id"), username, content))
        return ("", 204)
    since_id = request.args.get("since", 0, type=int)
    rows = query("SELECT * FROM live_chat WHERE stream_id=? AND id > ? ORDER BY id ASC",
                (stream_id, since_id))
    return jsonify([dict(r) for r in rows])


@app.route("/api/ice-servers")
def api_ice_servers():
    """WebRTC ICE server config for viewers/broadcasters. Always includes public
    STUN. If TURN env vars are set (recommended once viewers hit real-world
    NATs/firewalls in production), it's included too — see README."""
    servers = [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
    ]
    turn_url = os.environ.get("STREAMHUB_TURN_URL")
    if turn_url:
        servers.append({
            "urls": turn_url,
            "username": os.environ.get("STREAMHUB_TURN_USERNAME", ""),
            "credential": os.environ.get("STREAMHUB_TURN_CREDENTIAL", ""),
        })
    return jsonify({"iceServers": servers})


# --------------------------------------------------------------------------
# WebRTC signaling (Socket.IO) — relays offers/answers/ICE candidates so a
# broadcaster's browser can open a real peer connection to each viewer's
# browser. The server never touches the video itself, only the handshake.
# Topology: broadcaster is the hub, one RTCPeerConnection per viewer — fine
# for a demo-scale audience; see README for swapping in a real SFU at scale.
# --------------------------------------------------------------------------
def _room_name(stream_id):
    return f"stream-{stream_id}"


@socketio.on("join-stream")
def ws_join_stream(data):
    try:
        stream_id = int(data.get("stream_id"))
    except (TypeError, ValueError):
        return
    role = data.get("role")
    sid = request.sid
    join_room(_room_name(stream_id))
    room = _live_room(stream_id)

    if role == "broadcaster":
        room["broadcaster_sid"] = sid
    else:
        room["viewer_sids"].add(sid)
        if room["broadcaster_sid"]:
            emit("viewer-joined", {"viewer_sid": sid}, room=room["broadcaster_sid"])
        else:
            emit("broadcaster-unavailable", {}, room=sid)

    emit("viewer-count", {"count": len(room["viewer_sids"])}, room=_room_name(stream_id))


@socketio.on("webrtc-offer")
def ws_offer(data):
    to_sid = data.get("to_sid")
    if to_sid:
        emit("webrtc-offer", {"from_sid": request.sid, "sdp": data.get("sdp")}, room=to_sid)


@socketio.on("webrtc-answer")
def ws_answer(data):
    to_sid = data.get("to_sid")
    if to_sid:
        emit("webrtc-answer", {"from_sid": request.sid, "sdp": data.get("sdp")}, room=to_sid)


@socketio.on("webrtc-ice-candidate")
def ws_ice_candidate(data):
    to_sid = data.get("to_sid")
    if to_sid:
        emit("webrtc-ice-candidate",
             {"from_sid": request.sid, "candidate": data.get("candidate")}, room=to_sid)


def _cleanup_sid(sid, stream_id):
    if stream_id is None:
        return
    try:
        stream_id = int(stream_id)
    except (TypeError, ValueError):
        return
    room = LIVE_ROOMS.get(stream_id)
    if not room:
        return
    room_name = _room_name(stream_id)
    if room["broadcaster_sid"] == sid:
        room["broadcaster_sid"] = None
        emit("broadcaster-left", {}, room=room_name)
    if sid in room["viewer_sids"]:
        room["viewer_sids"].discard(sid)
        if room["broadcaster_sid"]:
            emit("viewer-left", {"viewer_sid": sid}, room=room["broadcaster_sid"])
    emit("viewer-count", {"count": len(room["viewer_sids"])}, room=room_name)
    leave_room(room_name, sid=sid)


@socketio.on("leave-stream")
def ws_leave_stream(data):
    _cleanup_sid(request.sid, data.get("stream_id"))


@socketio.on("disconnect")
def ws_disconnect():
    sid = request.sid
    for stream_id, room in list(LIVE_ROOMS.items()):
        if room["broadcaster_sid"] == sid or sid in room["viewer_sids"]:
            _cleanup_sid(sid, stream_id)


# --------------------------------------------------------------------------
# Admin panel
# --------------------------------------------------------------------------
@app.route("/admin")
@login_required
@admin_required
def admin_dashboard():
    stats = {
        "users": query("SELECT COUNT(*) c FROM users", one=True)["c"],
        "videos": query("SELECT COUNT(*) c FROM videos", one=True)["c"],
        "live_streams": query("SELECT COUNT(*) c FROM live_streams WHERE status='live'", one=True)["c"],
        "reports": query("SELECT COUNT(*) c FROM reports WHERE status='open'", one=True)["c"],
        "flagged_comments": query("SELECT COUNT(*) c FROM comments WHERE flagged=1", one=True)["c"],
    }
    storage_bytes = 0
    for folder in (UPLOAD_VIDEOS, UPLOAD_THUMBS, UPLOAD_AVATARS, PROCESSED_DIR):
        for f in os.listdir(folder):
            fp = os.path.join(folder, f)
            if os.path.isfile(fp):
                storage_bytes += os.path.getsize(fp)
    stats["storage_mb"] = round(storage_bytes / (1024 * 1024), 2)
    return render_template("admin/dashboard.html", stats=stats)


@app.route("/admin/users")
@login_required
@admin_required
def admin_users():
    users = query("SELECT * FROM users ORDER BY created_at DESC")
    return render_template("admin/users.html", users=users)


@app.route("/admin/users/<int:user_id>/toggle-admin", methods=["POST"])
@login_required
@admin_required
def admin_toggle_admin(user_id):
    user = query("SELECT * FROM users WHERE id=?", (user_id,), one=True)
    execute("UPDATE users SET is_admin=? WHERE id=?", (0 if user["is_admin"] else 1, user_id))
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_delete_user(user_id):
    execute("DELETE FROM users WHERE id=?", (user_id,))
    flash("User removed.", "info")
    return redirect(url_for("admin_users"))


@app.route("/admin/videos")
@login_required
@admin_required
def admin_videos():
    videos = query(
        "SELECT videos.*, users.username FROM videos "
        "JOIN users ON users.id=videos.user_id ORDER BY videos.created_at DESC")
    return render_template("admin/videos.html", videos=videos)


@app.route("/admin/videos/<int:video_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_delete_video(video_id):
    execute("DELETE FROM videos WHERE id=?", (video_id,))
    flash("Video removed.", "info")
    return redirect(url_for("admin_videos"))


@app.route("/admin/live")
@login_required
@admin_required
def admin_live():
    streams = query(
        "SELECT live_streams.*, users.username FROM live_streams "
        "JOIN users ON users.id=live_streams.user_id ORDER BY started_at DESC")
    return render_template("admin/live.html", streams=streams)


@app.route("/admin/reports")
@login_required
@admin_required
def admin_reports():
    reports = query("SELECT * FROM reports ORDER BY created_at DESC")
    flagged_comments = query(
        "SELECT comments.*, users.username, videos.title as video_title FROM comments "
        "JOIN users ON users.id=comments.user_id "
        "JOIN videos ON videos.id=comments.video_id WHERE flagged=1")
    return render_template("admin/reports.html", reports=reports, flagged_comments=flagged_comments)


@app.route("/admin/comments/<int:comment_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_delete_comment(comment_id):
    execute("DELETE FROM comments WHERE id=?", (comment_id,))
    return redirect(url_for("admin_reports"))


@app.route("/admin/analytics")
@login_required
@admin_required
def admin_analytics():
    top_videos = query(
        "SELECT videos.*, users.username FROM videos "
        "JOIN users ON users.id=videos.user_id ORDER BY views DESC LIMIT 10")
    by_category = query(
        "SELECT category, COUNT(*) c, SUM(views) v FROM videos GROUP BY category")
    return render_template("admin/analytics.html", top_videos=top_videos, by_category=by_category)


@app.route("/report/<target_type>/<int:target_id>", methods=["POST"])
def submit_report(target_type, target_id):
    execute("INSERT INTO reports (reporter_id, target_type, target_id, reason) VALUES (?,?,?,?)",
            (session.get("user_id"), target_type, target_id, request.form.get("reason", "")))
    flash("Thanks — our AI moderation team will review this.", "info")
    return redirect(request.referrer or url_for("home"))


# --------------------------------------------------------------------------
# Error handlers
# --------------------------------------------------------------------------
@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, message="Forbidden"), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, message="Page not found"), 404


@app.errorhandler(413)
def too_large(e):
    return render_template("error.html", code=413, message="File too large"), 413


if __name__ == "__main__":
    init_db()
    debug_mode = os.environ.get("STREAMHUB_DEBUG", "0") == "1"
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, debug=debug_mode, host="0.0.0.0", port=port,
                 allow_unsafe_werkzeug=True)
else:
    # Imported by gunicorn (e.g. `gunicorn --worker-class gthread --threads 8 -w 1 app:app`)
    init_db()

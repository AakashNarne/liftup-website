from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from google.cloud import firestore
from google.api_core.exceptions import DeadlineExceeded, ServiceUnavailable
from dotenv import load_dotenv
import firebase_admin
from firebase_admin import credentials
import os
import re
import time
import json

# -------------------- APP SETUP --------------------

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "1234")

PAGE_SIZE = 4
CACHE_TTL = 30
CACHE = {}

# -------------------- FIRESTORE INIT (RENDER SAFE) --------------------

def init_firestore():
    if not firebase_admin._apps:
        firebase_creds = os.getenv("FIREBASE_CREDENTIALS")

        if not firebase_creds:
            raise RuntimeError("FIREBASE_CREDENTIALS environment variable not set")

        cred_dict = json.loads(firebase_creds)
        cred = credentials.Certificate(cred_dict)
        firebase_admin.initialize_app(cred)

    return firestore.Client()

db = init_firestore()
submissions_ref = db.collection("submissions")

# -------------------- PROFANITY FILTER --------------------

PROFANITY_PATTERNS = [
    r"f[\W_]*u[\W_]*c[\W_]*k",
    r"s[\W_]*h[\W_]*i[\W_]*t",
    r"b[\W_]*i[\W_]*t[\W_]*c[\W_]*h",
    r"a[\W_]*s[\W_]*s[\W_]*h[\W_]*o[\W_]*l[\W_]*e",
]

def contains_profanity(text):
    text = (text or "").lower()
    return any(re.search(p, text) for p in PROFANITY_PATTERNS)

# -------------------- SUBMISSION BUILDER --------------------

def build_submission(data, flagged=False):
    return {
        **data,
        "status": "flagged" if flagged else "pending",
        "profanity_flagged": flagged,
        "reported": False,
        "report_reason": "Auto-flagged profanity" if flagged else None,
        "report_count": 0,
        "hidden": flagged,
        "created_at": firestore.SERVER_TIMESTAMP,
    }

# -------------------- PUBLIC QUERY --------------------

def approved_messages_query(school_level, recipient_type, cursor=None):
    q = (
        submissions_ref
        .where("status", "==", "approved")
        .where("hidden", "==", False)
        .where("reported", "==", False)
        .order_by("created_at", direction=firestore.Query.DESCENDING)
    )

    if school_level != "all":
        q = q.where("school_level", "==", school_level)
    else:
        q = q.where("recipient_type", "==", "teacher")

    if cursor:
        q = q.start_after({"created_at": cursor})

    return q.limit(PAGE_SIZE)

# -------------------- SHARED PAGE HANDLER --------------------

def handle_page(school_level, recipient_type, template):
    error = None

    if request.method == "POST":
        recipient = request.form.get("recipient_name", "").strip()
        message = request.form.get("message", "").strip()
        name = request.form.get("name", "").strip()
        anonymous = request.form.get("anonymous") == "on"

        if not recipient:
            error = "Recipient name is required."
        elif not message:
            error = "Message cannot be empty."
        elif contains_profanity(message):
            submissions_ref.add(build_submission({
                "name": None if anonymous else name,
                "recipient_name": recipient,
                "message": message,
                "anonymous": anonymous,
                "school_level": school_level,
                "recipient_type": recipient_type,
            }, flagged=True))
            error = "Message blocked due to inappropriate language."
        else:
            submissions_ref.add(build_submission({
                "name": None if anonymous else name,
                "recipient_name": recipient,
                "message": message,
                "anonymous": anonymous,
                "school_level": school_level,
                "recipient_type": recipient_type,
            }))

    cursor_raw = request.args.get("last")
    cursor = None

    if cursor_raw:
        try:
            cursor = firestore.Timestamp.from_iso8601(cursor_raw)
        except ValueError:
            pass

    cache_key = f"{school_level}:{recipient_type}:{cursor_raw}"
    now = time.time()

    if request.method == "GET" and cache_key in CACHE:
        data, ts = CACHE[cache_key]
        if now - ts < CACHE_TTL:
            return data

    try:
        docs = list(approved_messages_query(
            school_level, recipient_type, cursor
        ).stream(timeout=3))
    except (DeadlineExceeded, ServiceUnavailable):
        return render_template(template, messages=[], error=error, next_cursor=None)

    messages = [
        {"id": d.id, **d.to_dict()}
        for d in docs if d.to_dict().get("created_at")
    ]

    next_cursor = (
        messages[-1]["created_at"].isoformat()
        if len(messages) == PAGE_SIZE else None
    )

    result = render_template(
        template,
        messages=messages,
        error=error,
        next_cursor=next_cursor,
    )

    if request.method == "GET":
        CACHE[cache_key] = (result, now)

    return result

# -------------------- HOME (DYNAMIC STATS) --------------------

@app.route("/")
def home():
    try:
        approved_query = (
            submissions_ref
            .where("status", "==", "approved")
            .where("hidden", "==", False)
            .where("reported", "==", False)
        )

        docs = list(approved_query.stream())

        total_messages = len(docs)

        school_levels = set()
        for d in docs:
            level = d.to_dict().get("school_level")
            if level:
                school_levels.add(level)

        total_sections = len(school_levels)

    except Exception as e:
        print("Stats error:", e)
        total_messages = 0
        total_sections = 0

    return render_template(
        "index.html",
        total_messages=total_messages,
        school_sections=total_sections
    )

# -------------------- PUBLIC ROUTES --------------------

@app.route("/middle-school", methods=["GET", "POST"])
def middle_school():
    return handle_page("middle", "student", "middle_school.html")

@app.route("/high-school", methods=["GET", "POST"])
def high_school():
    return handle_page("high", "student", "high_school.html")

@app.route("/teachers", methods=["GET", "POST"])
def teachers():
    return handle_page("all", "teacher", "teachers.html")

# -------------------- REPORTING --------------------

@app.route("/report/<doc_id>", methods=["POST"])
def report_message(doc_id):
    ref = submissions_ref.document(doc_id)
    doc = ref.get()

    if doc.exists:
        data = doc.to_dict()
        count = data.get("report_count", 0) + 1
        update = {"report_count": count, "reported": True}
        if count >= 2:
            update["hidden"] = True
        ref.update(update)

    return redirect(request.referrer or url_for("home"))

# -------------------- AUTH --------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST" and request.form.get("password") == ADMIN_PASSWORD:
        session["admin"] = True
        return redirect(url_for("admin"))
    return render_template("login.html")

# -------------------- ADMIN DASHBOARD --------------------

@app.route("/admin")
def admin():
    if not session.get("admin"):
        return redirect(url_for("login"))

    moderation_docs = (
        submissions_ref
        .where("status", "in", ["pending", "flagged"])
        .stream()
    )

    submissions = [(d.id, d.to_dict()) for d in moderation_docs]
    all_docs = list(submissions_ref.stream())

    analytics = {
        "total": len(all_docs),
        "approved": sum(1 for d in all_docs if d.to_dict().get("status") == "approved"),
        "pending": sum(1 for d in all_docs if d.to_dict().get("status") == "pending"),
        "flagged": sum(1 for d in all_docs if d.to_dict().get("status") == "flagged"),
        "rejected": sum(1 for d in all_docs if d.to_dict().get("status") == "rejected"),
        "reported": sum(1 for d in all_docs if d.to_dict().get("reported")),
        "hidden": sum(1 for d in all_docs if d.to_dict().get("hidden")),
    }

    return render_template(
        "admin.html",
        submissions=submissions,
        analytics=analytics,
    )

# -------------------- ADMIN ACTIONS --------------------

@app.route("/approve/<doc_id>", methods=["POST"])
def approve(doc_id):
    if not session.get("admin"):
        return jsonify({"success": False}), 403

    submissions_ref.document(doc_id).update({
        "status": "approved",
        "hidden": False
    })
    return jsonify({"success": True})

@app.route("/reject/<doc_id>", methods=["POST"])
def reject(doc_id):
    if not session.get("admin"):
        return jsonify({"success": False}), 403

    submissions_ref.document(doc_id).update({
        "status": "rejected",
        "hidden": True
    })
    return jsonify({"success": True})

# -------------------- RUN --------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
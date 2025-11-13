# app.py
import os
import re
import tempfile
import requests
from flask import Flask, render_template, request, jsonify
from dotenv import load_dotenv
from openai import OpenAI
import fitz  # PyMuPDF
from yt_dlp import YoutubeDL

load_dotenv()
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
if not OPENAI_KEY:
    raise RuntimeError("OPENAI_API_KEY missing in .env")

client = OpenAI(api_key=OPENAI_KEY)
app = Flask(__name__)

# Simple in-memory store for demo (replace with DB for production)
stored_text = ""
stored_source = ""  # small label (pdf/text/youtube) for UI help

# -------------------------
# Helpers
# -------------------------
def get_youtube_id(url: str) -> str:
    """Simple extraction supporting watch?v=, youtu.be, /embed/ and raw ids."""
    if not url:
        return ""
    url = url.strip()
    # raw 11-char id
    if len(url) == 11 and all(c.isalnum() or c in "-_" for c in url):
        return url
    # fall back to parsing by common patterns
    m = re.search(r"(?:v=|\/)([0-9A-Za-z_-]{11})(?:&|$)", url)
    if m:
        return m.group(1)
    # youtu.be short
    m = re.search(r"youtu\.be\/([0-9A-Za-z_-]{11})", url)
    if m:
        return m.group(1)
    return url

def parse_subtitle_text(raw: str) -> str:
    """
    Strip VTT/TTML/XML/JSON noise and return joined text.
    This is intentionally permissive: removes tags, timestamps, cue headers.
    """
    if not raw:
        return ""
    # Remove XML/HTML-like tags
    s = re.sub(r"<[^>]+>", " ", raw)
    # Remove VTT timestamps e.g. 00:00:01.234 --> 00:00:03.456
    s = re.sub(r"\d{2}:\d{2}:\d{2}\.\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}\.\d{3}", " ", s)
    # Remove simple timestamps like 00:01:23.456
    s = re.sub(r"\d{1,2}:\d{2}:\d{2}\.\d{1,3}", " ", s)
    # Remove WEBVTT header or cue numbers
    s = re.sub(r"WEBVTT|Kind: captions|Language:.*", " ", s, flags=re.IGNORECASE)
    # collapse whitespace
    s = re.sub(r"\s+", " ", s).strip()
    return s

def extract_youtube_text_with_ytdlp(url: str, lang_preference="en") -> str:
    """
    Use yt_dlp to fetch subtitles (prefer uploaded subs, then automatic).
    Returns concatenated plain text or raises RuntimeError with friendly message.
    """
    vid = get_youtube_id(url)
    if not vid:
        raise RuntimeError("Could not extract a YouTube video id from the input.")

    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        # we won't write files to disk, we'll inspect info dict
        "no_warnings": True,
    }

    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        raise RuntimeError(f"yt_dlp failed to fetch video info: {type(e).__name__}: {e}")

    # yt_dlp returns 'subtitles' (uploaded) and 'automatic_captions' (auto-generated)
    subs = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}

    # Look for preferred language first
    def get_text_from_entry(entry_list):
        # entry_list is a list of candidate subtitle dicts; each dict may have 'url'
        if not entry_list:
            return None
        for e in entry_list:
            url = e.get("url")
            if not url:
                continue
            try:
                r = requests.get(url, timeout=15)
                if r.status_code == 200 and r.text.strip():
                    return parse_subtitle_text(r.text)
            except Exception:
                continue
        return None

    # Try uploaded subtitles (explicit)
    text = get_text_from_entry(subs.get(lang_preference))
    if text:
        return text

    # Try any language uploaded subtitles (pick first)
    for k in subs.keys():
        text = get_text_from_entry(subs.get(k))
        if text:
            return text

    # Try automatic captions in preferred language
    text = get_text_from_entry(auto.get(lang_preference))
    if text:
        return text

    # Try any automatic captions
    for k in auto.keys():
        text = get_text_from_entry(auto.get(k))
        if text:
            return text

    # If no subs available, we can optionally fallback to audio download + speech-to-text
    raise RuntimeError("No subtitles/captions found for this video (uploaded or automatic).")

def extract_pdf_text(file_storage) -> str:
    """Extract text from PDF using PyMuPDF (fitz)."""
    data = file_storage.read()
    try:
        text = ""
        with fitz.open(stream=data, filetype="pdf") as doc:
            for page in doc:
                text += page.get_text()
        if not text.strip():
            raise RuntimeError("PDF contained no extractable text (it may be scanned).")
        return text
    except Exception as e:
        raise RuntimeError(f"Failed to read PDF: {type(e).__name__}: {e}")

# -------------------------
# Routes
# -------------------------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/upload", methods=["POST"])
def upload():
    global stored_text, stored_source
    url = (request.form.get("url") or "").strip()
    text = (request.form.get("text") or "").strip()
    file = request.files.get("file")

    try:
        if url:
            stored_text = extract_youtube_text_with_ytdlp(url)
            stored_source = "YouTube"
            return jsonify({"message": "✅ YouTube transcript extracted and saved."})
        elif file and file.filename:
            stored_text = extract_pdf_text(file)
            stored_source = "PDF"
            return jsonify({"message": "✅ PDF text extracted and saved."})
        elif text:
            stored_text = text
            stored_source = "Text"
            return jsonify({"message": "✅ Text saved."})
        else:
            return jsonify({"message": "⚠️ Please provide a YouTube URL, upload a PDF, or paste text."}), 400
    except RuntimeError as e:
        return jsonify({"message": f"⚠️ {e}"}), 400
    except Exception as e:
        return jsonify({"message": f"⚠️ Unexpected error: {type(e).__name__}: {e}"}), 500

@app.route("/ask", methods=["POST"])
def ask():
    global stored_text
    question = (request.form.get("question") or "").strip()
    if not question:
        return jsonify({"answer": "⚠️ Please type a question."}), 400
    if not stored_text:
        return jsonify({"answer": "⚠️ No context saved yet. Upload/paste text or a YouTube URL first."}), 400

    # Safety: trim long contexts for demo
    max_chars = 30000
    context = stored_text if len(stored_text) <= max_chars else stored_text[:max_chars] + "\n\n[TRUNCATED]"

    prompt = (
        "You are a helpful assistant. Answer the user's question using ONLY the provided context. "
        "If the answer is not in the context, say you don't know based on the provided information.\n\n"
        f"CONTEXT:\n{context}\n\nQUESTION:\n{question}\n\nAnswer concisely:"
    )

    try:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=512,
            temperature=0.2,
        )
        answer = resp.choices[0].message.content
    except Exception as e:
        answer = f"⚠️ Error calling OpenAI: {type(e).__name__}: {e}"

    return jsonify({"answer": answer})

@app.route("/generate_quiz", methods=["POST"])
def generate_quiz():
    global stored_text
    if not stored_text:
        return jsonify({"message": "⚠️ No context saved. Upload or paste text / provide YouTube URL first."}), 400

    # determine #questions from request or default
    try:
        count = int(request.form.get("count", 5))
    except Exception:
        count = 5

    # trim context for prompt
    max_chars = 20000
    context = stored_text if len(stored_text) <= max_chars else stored_text[:max_chars] + "\n\n[TRUNCATED]"

    prompt = (
        f"You are a helpful teacher. Using only the CONTEXT below, generate {count} multiple-choice "
        "questions (4 options each) about important points in the context. For each question, provide:\n"
        "- question text\n- four options labeled A, B, C, D\n- the correct option letter\n- a one-sentence explanation for the correct answer\n\n"
        f"CONTEXT:\n{context}\n\nFormat the output as JSON list of objects like:\n"
        '[{{"q":"...", "options":["A...","B...","C...","D..."], "answer":"B", "explanation":"..."}}, ...]'
    )

    try:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=1200,
        )
        raw = resp.choices[0].message.content
    except Exception as e:
        return jsonify({"message": f"⚠️ Error calling OpenAI: {type(e).__name__}: {e}"}), 500

    # Try to extract JSON from model output
    try:
        # sometimes model wraps JSON inside ``` — try to pull JSON substring
        json_text = raw.strip()
        # remove triple backticks if present
        if json_text.startswith("```"):
            json_text = "\n".join(json_text.splitlines()[1:-1])
        import json
        quiz = json.loads(json_text)
        return jsonify({"message": "✅ Quiz generated.", "quiz": quiz})
    except Exception:
        # If parsing failed, return raw text so user can see the answer and we can debug
        return jsonify({"message": "⚠️ Could not parse model JSON output. Returning raw text.", "raw": raw})

# Debug route to see stored text (local dev only)
@app.route("/debug/stored", methods=["GET"])
def debug_stored():
    return jsonify({"stored_source": stored_source, "stored_length": len(stored_text), "snippet": stored_text[:1000]})

if __name__ == "__main__":
    app.run(debug=True, port=5000)

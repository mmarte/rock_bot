"""
make_reel.py
------------
Generates a 60-second Facebook/Instagram Reel — 100% free:
  1. Groq  → writes Spanish script
  2. Kokoro → converts to Spanish voiceover (free, local, no API key)
  3. Wikimedia Commons → actual photos of the band (new, 2026-10-26)
  4. MoviePy → assembles 9:16 vertical Reel (photo slideshow, Ken Burns)

Output: reels/reel_YYYYMMDD.mp4  — download from GitHub Actions artifacts,
        upload to Facebook/Instagram manually (takes ~5 minutes)

Run manually:  python make_reel.py
Runs via cron: every day at 09:00 UTC (GitHub Actions)

2026-10-26, user decision: STOP chasing YouTube downloads. YouTube
footage from GitHub Actions IPs is bot-blocked even with cookies and
ios/tv clients, and Pexels stock is generic, not the band. The reel
now uses actual band photos first (Wikimedia Commons, freely licensed),
with Pexels video as fallback only when Commons has too few usable
photos. YouTube download code stays in the file but is no longer
called from make_reel().
"""

import os
import random
import re
import requests
import json
import tempfile
import shutil
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv
from groq import Groq

try:
    from find_video import get_video_for_topic
except Exception:
    get_video_for_topic = None

load_dotenv()

# Strip: a pasted GitHub secret with a trailing newline breaks HTTP
# headers — Pexels failed 2026-10-25 with "Invalid leading whitespace
# ... in header value" because PEXELS_KEY was not stripped.
GROQ_API_KEY  = (os.getenv("GROQ_API_KEY") or "").strip()
PEXELS_KEY    = (os.getenv("PEXELS_API_KEY") or "").strip()
YOUTUBE_API_KEY = (os.getenv("YOUTUBE_API_KEY") or "").strip()

OUTPUT_DIR = Path("reels")
OUTPUT_DIR.mkdir(exist_ok=True)


def _resolve_ffmpeg():
    """Return a usable ffmpeg binary path.
    The Actions 'Install ffmpeg' step is flaky (apt failed Dec 3 run #231
    in 4s, Nov 11 after 14 min). imageio-ffmpeg ships a static ffmpeg
    via pip and is already in requirements.txt, so use the system binary
    when present and fall back to the bundled one — putting its directory
    on PATH so subprocess 'ffmpeg' calls and MoviePy both resolve.
    """
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        # The bundled binary is named ffmpeg-linux-...-vX.Y.Z, so its
        # directory on PATH is not enough: link it as `ffmpeg` in a fresh
        # temp dir and prepend that dir, so literal `ffmpeg` subprocess
        # calls and MoviePy both resolve.
        bindir = tempfile.mkdtemp(prefix="ffmpeg-bin-")
        try:
            os.symlink(exe, os.path.join(bindir, "ffmpeg"))
        except Exception:
            pass
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")
        print("  ffmpeg: system binary missing — using bundled imageio-ffmpeg: " + exe)
        return exe
    except Exception as e:
        print("  ffmpeg: no system binary and bundled fallback failed (" + str(e) + ")")
        return "ffmpeg"


FFMPEG = _resolve_ffmpeg()

# 2026-12-06: when a reel run fails, the reason used to live only in the
# Actions job log, which needs auth to read — so failures stayed
# undiagnosed for weeks (runs 229/230). Record the failure in log.json
# and push it, so the next failure is visible in the repo itself.
_FAILURE = {"reason": ""}


def _report_reel_failure(reason):
    """Append a failed reel entry to log.json and push it. Best-effort:
    never raises, so reporting a failure cannot mask the failure itself.
    """
    import json as _json
    import subprocess as _sp
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        entry = {
            "post_id": "reel_" + stamp,
            "status": "failed",
            "error": (reason or "unknown")[:500],
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
        log_path = Path("log.json")
        log = []
        if log_path.exists():
            with open(log_path, encoding="utf-8") as f:
                log = _json.load(f)
        if not isinstance(log, list):
            log = []
        log.append(entry)
        with open(log_path, "w", encoding="utf-8") as f:
            _json.dump(log, f, ensure_ascii=False, indent=2)
        print("  Failure recorded in log.json: " + entry["error"][:120])
        for cmd in (
            ["git", "config", "user.name", "Rock Bot"],
            ["git", "config", "user.email", "bot@mejorrockespanol.com"],
            ["git", "add", "log.json"],
            ["git", "commit", "-m", "bot: reel " + stamp + " failed — " + entry["error"][:80]],
            ["git", "push"],
        ):
            _sp.run(cmd, capture_output=True, timeout=60)
    except Exception as e:
        print("  (could not record failure in log: " + str(e) + ")")

# Reel topics — RANDOM each run, not a fixed 12-band rotation.
# 2026-10-26, user correction: the old code rotated 12 bands by
# calendar day, so every manual run on the same day picked the same
# band (Oct 26 was always Molotov, which is why all the test reels
# were Molotov). Text posts already pick randomly from a broad pool
# (generate.py COUNTRY_BAND_POOLS); reels now do the same.
# Core 12 keep their hand-written angles/searches. Every other band
# gets a generic angle/search — Groq still writes a fresh, different
# script per band per run, so the post itself is never a repeat, even
# when a band comes up again weeks later.
CORE_TOPICS = [
    {"topic": "Soda Stereo",              "search": "rock concert argentina crowd",   "angle": "el legado eterno de Soda Stereo"},
    {"topic": "Heroes del Silencio",      "search": "rock band spain concert stage",  "angle": "el fenómeno de Heroes del Silencio"},
    {"topic": "Maná",                     "search": "latin rock concert mexico city", "angle": "por qué Maná es el rey del rock mexicano"},
    {"topic": "Café Tacvba",              "search": "alternative rock concert band",  "angle": "los más originales del rock en español"},
    {"topic": "Molotov",                  "search": "punk rock concert energy crowd", "angle": "la banda más explosiva del rock en español"},
    {"topic": "Gustavo Cerati",           "search": "guitarist electric guitar solo", "angle": "el genio que cambió el rock en español"},
    {"topic": "rock en español años 90",  "search": "rock concert 90s nostalgia",     "angle": "la época dorada del rock en español"},
    {"topic": "Los Fabulosos Cadillacs",  "search": "ska rock concert argentina",     "angle": "ska + rock = Los Fabulosos Cadillacs"},
    {"topic": "Caifanes",                 "search": "gothic rock concert mexico",     "angle": "Caifanes, la banda más oscura y brillante"},
    {"topic": "Bunbury",                  "search": "rock singer spain concert tour", "angle": "Bunbury, el eterno rebelde del rock"},
    {"topic": "Divididos",                "search": "rock band argentina concert",    "angle": "el rock más puro de Argentina"},
    {"topic": "La Ley",                   "search": "rock band chile concert stage",  "angle": "La Ley y el rock chileno en su mejor momento"},
]

# Broad pool, mirroring generate.py's country pools plus other major
# rock en español acts. Country is only used for the generic angle.
EXPANDED_BANDS = [
    ("Fito Páez", "Argentina"), ("La Renga", "Argentina"), ("Charly García", "Argentina"),
    ("Los Piojos", "Argentina"), ("Enanitos Verdes", "Argentina"), ("Babasónicos", "Argentina"),
    ("Attaque 77", "Argentina"), ("Virus", "Argentina"), ("Luis Alberto Spinetta", "Argentina"),
    ("Patricio Rey y sus Redonditos de Ricota", "Argentina"), ("Bersuit Vergarabat", "Argentina"),
    ("Miranda!", "Argentina"),
    ("El Tri", "México"), ("Zoé", "México"), ("Panteon Rococo", "México"), ("Cuca", "México"),
    ("Maldita Vecindad", "México"), ("Santa Sabina", "México"), ("Fobia", "México"),
    ("Kinky", "México"), ("Control Machete", "México"), ("Los de Abajo", "México"),
    ("Enrique Bunbury", "España"), ("Mecano", "España"), ("Hombres G", "España"),
    ("Radio Futura", "España"), ("Los Rodríguez", "España"), ("Extremoduro", "España"),
    ("Ska-P", "España"), ("Jarabe de Palo", "España"), ("Barricada", "España"),
    ("Los Secretos", "España"), ("Alaska y Dinarama", "España"),
    ("Los Prisioneros", "Chile"), ("Los Tres", "Chile"), ("Lucybell", "Chile"),
    ("Joe Vasconcellos", "Chile"),
    ("Juanes", "Colombia"), ("Aterciopelados", "Colombia"), ("Bomba Estéreo", "Colombia"),
    ("No Te Va Gustar", "Uruguay"), ("El Cuarteto de Nos", "Uruguay"), ("La Vela Puerca", "Uruguay"),
    ("Líbido", "Perú"), ("Los Mojarras", "Perú"), ("Frágil", "Perú"),
    ("Caramelos de Cianuro", "Venezuela"), ("Desorden Público", "Venezuela"), ("Zapato 3", "Venezuela"),
    ("La Máquina Camaleón", "Ecuador"), ("Los Rabanes", "Panamá"), ("Fiel a la Vega", "Puerto Rico"),
    ("Alux Nahual", "Guatemala"), ("Gandhi", "Costa Rica"), ("Malpaís", "Costa Rica"),
    ("Toque Profundo", "República Dominicana"), ("Octavia", "Bolivia"), ("Flou", "Paraguay"),
    ("Habana Abierta", "Cuba"), ("Intocable", "México"),
]

def _build_reel_topics():
    topics = list(CORE_TOPICS)
    core_names = {t["topic"] for t in topics}
    for band, country in EXPANDED_BANDS:
        if band in core_names:
            continue
        topics.append({
            "topic": band,
            "search": f"{band} rock concert",
            "angle": f"la historia y el legado de {band}, el rock de {country} en su mejor momento",
        })
    # Monthly pool additions (pool_refresh.py, fully automated). Additive only.
    try:
        _p = Path(__file__).with_name("pool_additions.json")
        _data = json.loads(_p.read_text(encoding="utf-8"))
        _known = {t["topic"].lower() for t in topics} | {c.lower() for c in core_names}
        for _entry in _data.get("reels") or []:
            _band = (_entry.get("topic") or "").strip()
            _country = (_entry.get("country") or "").strip()
            if _band and _band.lower() not in _known:
                topics.append({
                    "topic": _band,
                    "search": f"{_band} rock concert",
                    "angle": f"la historia y el legado de {_band}, el rock de {_country} en su mejor momento" if _country else f"la historia y el legado de {_band}",
                })
                _known.add(_band.lower())
    except FileNotFoundError:
        pass
    except Exception as _e:
        print(f"  reel pool_additions.json not loaded: {_e}")
    return topics

REEL_TOPICS = _build_reel_topics()

SCRIPT_SYSTEM = """Eres el guionista de "Mejor Rock en Español".
Escribes guiones cortos y apasionantes para Reels de 60 segundos.

ESTRUCTURA OBLIGATORIA:
- Gancho inicial (5 seg): frase impactante que engancha de inmediato
- Desarrollo (40 seg): 3-4 datos fascinantes e interesantes
- Cierre (10 seg): pregunta que invite a comentar

REGLAS:
- Español conversacional y energético
- NUNCA copies letras de canciones
- Sin indicaciones de escena, sin paréntesis, solo el texto a narrar
- EXACTAMENTE entre 130 y 150 palabras
- Solo datos REALES y verificables: no inventes nombres de integrantes, álbumes, canciones, fechas ni datos biográficos (ciudad de nacimiento, etc.); ante la duda, usa solo hechos seguros"""


# ---------------------------------------------------------------------------
# Wikipedia facts grounding + programmatic date gate (2026-11-05)
# Mirrors generate.py's text-post grounding: the Nov 5 spot-check showed
# the Héroes del Silencio reel inventing a singer ("la voz" Valdivia),
# a city (Barcelona, not Zaragoza) and a song, with only a prompt rule
# to stop it — reels had no grounding at all. Now the script prompt gets
# the band's Wikipedia lead as its ONLY fact source, and the script is
# date-gated with code before TTS: any year/decade not supported by the
# lead fails that model attempt; if no model passes, generate_script
# returns "" and the run aborts loudly (existing fail-loud behaviour),
# instead of publishing a fabricated reel. The caption is built from
# this script (publish_reel.py build_caption), so grounding the script
# grounds the caption too.
# Honest limit, same as text posts: wrong cities, member roles and
# invented song titles with no date attached are NOT caught by the gate —
# only the grounding prompt defends those. The gate is deliberately
# date-only so it almost never false-positives.
# ---------------------------------------------------------------------------

_WIKI_FACTS_UA = {"User-Agent": "rock_bot-reels/1.0 (Lo Mejor del Rock en Espanol; fact grounding)"}
_WIKI_FACTS_CACHE = {}


def _wiki_norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


_BAND_DISAMBIG = ("(banda)", "(band)", "(grupo)", "(grupo musical)",
                  "(cantante)", "(m\u00fasico)", "(musician)", "(singer)")
_DISAMBIG_RE = re.compile(r"(?i)may refer to|desambiguaci|puede referirse|se puede referir")
_MUSIC_RE = re.compile(
    r"(?i)\b(banda|grupo|rock|pop|música|music|cantante|singer"
    r"|músico|musician|álbum|album|discograf|trovador|sonero|dúo|trío)"
)
# Parentheticals that mark the article as a NON-musical work (film, novel,
# book, …) — never accept these as the band, even when the extract happens
# to contain a music word. Found 2026-11-05: "Los chicos de la banda
# (película)" passed the music check on the word "banda" in its own title,
# while the real band's one-sentence lead (71 chars) was skipped by the
# 120-char minimum — so grounding returned a 1970 film's facts for the band.
_NONMUSIC_DISAMBIG_RE = re.compile(
    r"(?i)\((película|pelicula|film|movie|novela|libro|book|serie|videojuego"
    r"|obra|relato|cómic|comic|programa|telenovela|documental)\)"
)


def _rank_article_titles(titles, key):
    scored = []
    for t in titles:
        plain = re.sub(r"\s*\([^)]*\)\s*$", "", t).strip()
        pnorm = _wiki_norm(plain)
        if not key or key not in pnorm:
            continue
        score = (
            1 if any(d in t.lower() for d in _BAND_DISAMBIG) else 0,
            1 if pnorm == key else 0,
        )
        scored.append((score, t))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [t for _, t in scored]


def get_wikipedia_facts(band):
    """Short verified-facts block for a band from Wikipedia, or "" if none."""
    key = _wiki_norm(band)
    if key in _WIKI_FACTS_CACHE:
        return _WIKI_FACTS_CACHE[key]
    facts = ""
    for wiki in ("es.wikipedia.org", "en.wikipedia.org"):
        try:
            r = requests.get(
                "https://" + wiki + "/w/api.php",
                headers=_WIKI_FACTS_UA,
                params={"action": "opensearch", "search": band, "limit": 8,
                        "namespace": 0, "format": "json"},
                timeout=20,
            )
            r.raise_for_status()
            titles = (r.json() or [None, []])[1]
            for title in _rank_article_titles(titles, key)[:4]:
                if _NONMUSIC_DISAMBIG_RE.search(title):
                    continue
                r2 = requests.get(
                    "https://" + wiki + "/w/api.php",
                    headers=_WIKI_FACTS_UA,
                    params={"action": "query", "format": "json", "formatversion": "2",
                            "prop": "extracts", "exintro": "1", "explaintext": "1",
                            "exsectionformat": "plain", "redirects": "1",
                            "titles": title},
                    timeout=20,
                )
                r2.raise_for_status()
                pages = (r2.json().get("query") or {}).get("pages") or []
                extract = (pages[0].get("extract") or "").strip() if pages else ""
                # Short leads are valid (Los Chicos' real lead is 71 chars).
                if len(extract) < 50 or _DISAMBIG_RE.search(extract):
                    continue
                if _MUSIC_RE.search(extract[:600]):
                    facts = extract[:1500]
                    break
            if facts:
                break
        except Exception:
            continue
    _WIKI_FACTS_CACHE[key] = facts
    return facts


_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_DECADE_WORD = {"sesenta": 1960, "setenta": 1970, "ochenta": 1980, "noventa": 1990}
# Decade forms: "años 2000" / "década de 2000" (4-digit), "años 80" /
# "década de los ochenta" (2-digit/word after años/década), bare "los 80"
# (rock decades only, 50-99 — "los 15 años" is a count, not a decade),
# and "80s". A decade span is masked out before the year pass, so
# "los 2000" is checked as the 2000s decade, not as the year 2000.
_DECADE_RE = re.compile(
    r"(?i)\b(?:a\u00f1os|los|(?:la\s+)?d\u00e9cada\s+de(?:\s+los)?)\s+((?:19|20)\d{2})(?!\d)\b"
    r"|\b(?:a\u00f1os|(?:la\s+)?d\u00e9cada\s+de(?:\s+los)?)\s+(\d{2}|sesenta|setenta|ochenta|noventa)(?!\d)\b"
    r"|\blos\s+([5-9]\d)(?!\d)\b"
    r"|\b(\d{2})s\b"
)


def _unsupported_date_claims(text, facts):
    """Date tokens (years, decades, quoted titles when facts are empty)
    in `text` with no support in `facts`. Returns offending tokens."""
    bad = []
    fnorm = _wiki_norm(facts) if facts else ""
    text = text or ""
    decades = list(_DECADE_RE.finditer(text))
    masked = text
    for m in reversed(decades):
        masked = masked[:m.start()] + " " * (m.end() - m.start()) + masked[m.end():]
    for m in _YEAR_RE.finditer(masked):
        if m.group(0) not in fnorm:
            bad.append(m.group(0))
    for m in decades:
        tok = (m.group(1) or m.group(2) or m.group(3) or m.group(4) or "").lower()
        if tok.isdigit():
            start = int(tok) if len(tok) == 4 else int(tok) + 1900
        else:
            start = _DECADE_WORD.get(tok)
        if start is None:
            continue
        if not any(str(y) in fnorm for y in range(start, start + 10)):
            bad.append(m.group(0).strip())
    if not facts:
        for m in re.finditer(r"[\u201c\"«]([^\"\u201d»]{3,60})[\"\u201d»]", text or ""):
            bad.append("\u201c" + m.group(1) + "\u201d")
    return bad


def _recent_reel_topics(limit=10):
    """Last reel topics from log.json, so random picks avoid repeats.

    publish_reel.py logs the topic (parsed from the script file) for
    every published reel, so this file, committed by the workflow,
    is the recent-history source. Old log entries without a topic
    are simply ignored. If log.json is missing (local run), no
    exclusion is applied — random choice alone still varies.
    """
    try:
        import json as _json
        log_path = Path("log.json")
        if not log_path.exists():
            return []
        entries = _json.loads(log_path.read_text(encoding="utf-8"))
        topics = []
        for e in reversed(entries):
            t = e.get("topic")
            if t and e.get("post_type") == "reel" and t not in topics:
                topics.append(t)
            if len(topics) >= limit:
                break
        return topics
    except Exception:
        return []


def pick_topic(forced_topic=None) -> dict:
    if forced_topic:
        for t in REEL_TOPICS:
            if t["topic"].lower() == forced_topic.lower():
                return t
        # Manual override for a band not in the pool: generic angle.
        return {"topic": forced_topic, "search": f"{forced_topic} rock concert",
                "angle": f"la historia y el legado de {forced_topic} en el rock en español"}
    recent = _recent_reel_topics()
    available = [t for t in REEL_TOPICS if t["topic"] not in recent]
    if not available:
        available = REEL_TOPICS[:]
    chosen = random.choice(available)
    print(f"  Picked topic: {chosen['topic']} (pool: {len(REEL_TOPICS)} bands, excluding last {len(recent)} reel topics)")
    return chosen


# TTS-only pronunciation fixes (2026-10-25, user request: correct band
# name pronunciation). Applied ONLY to the voiceover text, never to the
# saved script file or the reel caption, so captions keep the correct
# spelling (e.g. Tacvba, Cadillacs) while the voice says the name the
# way fans say it. Longest names first, so "Café Tacvba" is replaced
# before the bare "Tacvba" rule.
TTS_PRONUNCIATION = {
    "Café Tacvba": "Café Tacuba",
    "Tacvba": "Tacuba",
    "Los Fabulosos Cadillacs": "Los Fabulosos Cadilacs",
    "Cadillacs": "Cadilacs",
    "Héroes del Silencio": "Éroes del Silencio",
}


def _apply_tts_pronunciation(text: str) -> str:
    for name in sorted(TTS_PRONUNCIATION, key=len, reverse=True):
        text = text.replace(name, TTS_PRONUNCIATION[name])
    return text


def generate_script(topic_data: dict) -> str:
    client = Groq(api_key=GROQ_API_KEY)
    topic = topic_data["topic"]
    facts = get_wikipedia_facts(topic)
    if facts:
        facts_block = (
            "DATOS VERIFICADOS sobre " + topic + " (fuente: Wikipedia \u2014 tu \u00daNICA fuente de hechos):\n"
            + facts + "\n"
            "REGLA: todo nombre, fecha, \u00e1lbum, canci\u00f3n e integrante debe salir de estos datos. "
            "Lo que no aparezca aqu\u00ed, NO lo inventes: usa frases generales sin datos concretos.\n\n"
        )
    else:
        facts_block = (
            "No se encontraron datos verificados sobre " + topic + ". "
            "REGLA: NO inventes nombres, fechas, \u00e1lbumes, canciones ni integrantes. "
            "Escribe solo afirmaciones generales y verdaderas.\n\n"
        )
    prompt = (
        f"Escribe un guión de Reel de 60 segundos sobre: {topic}\n"
        f"Ángulo: {topic_data['angle']}\n\n"
        + facts_block +
        f"OBLIGATORIO: escribe EXACTAMENTE entre 140 y 155 palabras. "
        f"Cuenta las palabras antes de responder. "
        f"Si tienes menos de 140 palabras, agrega más detalles y ejemplos. "
        f"Solo el texto a narrar, sin indicaciones de escena."
    )
    # Same fallback chain as generate.py: gpt-oss-120b can return empty
    # content, and older models were retired on Groq. Try each model in
    # order and return the first non-empty script; an empty script must
    # never reach TTS, because Kokoro then returns no audio and the
    # whole reel run produces no mp4 (seen 2026-10-25).
    for model in ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"):
        try:
            completion = client.chat.completions.create(
                model       = model,
                messages    = [
                    {"role": "system", "content": SCRIPT_SYSTEM},
                    {"role": "user",   "content": prompt},
                ],
                temperature = 0.85,
                max_tokens  = 400,
            )
            text = (completion.choices[0].message.content or "").strip()
            if text:
                # Programmatic date gate: a script whose years/decades
                # aren't in the Wikipedia facts fails this model attempt
                # and the next model is tried. All models failing returns
                # "" so the run aborts loudly instead of narrating
                # invented facts.
                bad = _unsupported_date_claims(text, facts)
                if bad:
                    print(f"  Groq {model} script failed date gate {bad}, trying next model...")
                    continue
                return text
            print(f"  Groq {model} returned empty script, trying next model...")
        except Exception as e:
            print(f"  Groq {model} failed: {e}, trying next model...")
    return ""


def text_to_speech_kokoro(script: str, output_path: str) -> str | None:
    """
    Generate Spanish voiceover using Kokoro TTS.
    Kokoro is 100% free, open-source, runs locally — no API key needed.
    Install: pip install kokoro soundfile
    Kokoro supports Spanish with the 'es' language code.
    """
    # Voiceover text only: pronounce band names correctly, keep the
    # written script/caption spelling unchanged (see TTS_PRONUNCIATION).
    script = _apply_tts_pronunciation(script)
    try:
        from kokoro import KPipeline
        import soundfile as sf
        import numpy as np

        print("  Loading Kokoro TTS (first run downloads ~500MB model)...")
        pipeline = KPipeline(lang_code="es")   # Spanish

        # Generate audio — Kokoro returns audio chunks
        audio_chunks = []
        for chunk in pipeline(script, voice="ef_dora"):  # Spanish female voice
            if chunk.audio is not None:
                audio_chunks.append(chunk.audio)

        if not audio_chunks:
            print("  Kokoro returned no audio. Falling back to gTTS...")
            return text_to_speech_gtts(script, output_path)

        # Concatenate chunks and save as WAV
        audio = np.concatenate(audio_chunks)
        sf.write(output_path, audio, 24000)
        print(f"  Audio saved: {output_path}")
        return output_path

    except ImportError:
        print("  Kokoro not installed. Run: pip install kokoro soundfile")
        print("  Falling back to gTTS (Google TTS, also free)...")
        return text_to_speech_gtts(script, output_path)
    except Exception as e:
        print(f"  Kokoro error: {e}")
        print("  Falling back to gTTS...")
        return text_to_speech_gtts(script, output_path)


def text_to_speech_gtts(script: str, output_path: str) -> str | None:
    """
    Fallback: Google Text-to-Speech (gTTS) — free, no API key.
    Quality is lower than Kokoro but works everywhere.
    Install: pip install gtts
    """
    script = _apply_tts_pronunciation(script)
    try:
        from gtts import gTTS
        # gTTS always outputs MP3 bytes. Do NOT save them to a .wav path.
        # Use .mp3 so downstream (MoviePy) can decode correctly.
        mp3_path = output_path
        if mp3_path.lower().endswith(".wav"):
            mp3_path = mp3_path[:-4] + ".mp3"
        tts = gTTS(text=script, lang="es", slow=False)
        tts.save(mp3_path)
        print(f"  Audio saved via gTTS: {mp3_path}")
        return mp3_path
    except ImportError:
        print("  gTTS not installed. Run: pip install gtts")
        return None
    except Exception as e:
        print(f"  gTTS error: {e}")
        return None


def get_pexels_videos(query: str, count: int = 6) -> list:
    if not PEXELS_KEY:
        print("  PEXELS_API_KEY not set.")
        return []
    try:
        r = requests.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": PEXELS_KEY},
            params={
                "query":       query,
                "per_page":    15,
                "orientation": "portrait",
                "size":        "medium",
            },
            timeout=15,
        )
        r.raise_for_status()
        videos = r.json().get("videos", [])
        urls = []
        sample = random.sample(videos, min(count, len(videos)))
        for v in sample:
            files = sorted(
                [f for f in v["video_files"] if f.get("quality") in ("hd", "sd")],
                key=lambda x: x.get("width", 0),
            )
            if files:
                # Prefer the highest-resolution variant for better final quality.
                urls.append(files[-1]["link"])
        return urls
    except Exception as e:
        print(f"  Pexels video error: {e}")
        return []


def download_file(url: str, path: str) -> bool:
    # Strip Commons utm tracking params — they are not part of the
    # file URL and only add noise to logs.
    url = url.split("?", 1)[0]
    for attempt in range(3):
        try:
            r = requests.get(
                url, timeout=60, stream=True,
                headers={"User-Agent": "rock_bot/1.0 (Lo Mejor del Rock en Espanol)"},
            )
            if r.status_code == 429 and attempt < 2:
                print(f"  Download rate-limited (429), waiting {5 * (attempt + 1)}s and retrying: {path}")
                import time as _time
                _time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)
            return True
        except Exception as e:
            if attempt < 2:
                import time as _time
                _time.sleep(5)
                continue
            print(f"  Download error: {e}")
            return False
    return False


def _add_wikimedia_page(page, photos, sources, seen_urls, count, topic):
    """Filter one Commons page, download it if usable, append to photos."""
    info_list = page.get("imageinfo") or []
    if not info_list:
        return
    info = info_list[0]
    mime = info.get("mime", "")
    width = info.get("width", 0)
    height = info.get("height", 0)
    title = page.get("title", "")
    low = title.lower()
    if mime not in ("image/jpeg", "image/png"):
        return
    if width < 900 or height < 600:
        return
    if any(bad in low for bad in ("logo", "icon", "album cover", "single cover", "signature")):
        return
    # 2026-10-27, Barricada run: WITHOUT this filter, Commons
    # returned historic "Barricade Paris 1871" photos for the Spanish
    # band Barricada, and the reel published photos of 19th-century
    # barricades, not the band. A usable photo's title must contain
    # the band name (accents stripped, so "Maná" matches "Mana").
    # This is stricter than ideal — a member-only title will be
    # skipped — but a wrong-band photo is worse than falling back
    # to Pexels, so wrong is excluded, not hoped away.
    import unicodedata as _ud
    def _norm(s):
        return "".join(c for c in _ud.normalize("NFD", s.lower()) if _ud.category(c) != "Mn")
    if _norm(topic) not in _norm(title):
        return
    # 2026-10-27, user follow-up: title alone is not enough for
    # common-noun bands (Barricada, La Ley, Virus, Cuca). When Commons
    # returns categories for a file, at least one category must be
    # band/concert/music/rock related, or contain the band name.
    # Historic barricade photos have categories like "Barricades"
    # and "Paris Commune" — neither matches, so they are rejected
    # even if their title somehow passed the title filter.
    cats = page.get("categories") or []
    if cats:
        cat_text = " ".join(_norm(c.get("title", "")) for c in cats)
        band_norm = _norm(topic)
        music_kw = ("concert", "band", "music", "rock",
                    "live performance", "musicians")
        has_name = band_norm in cat_text
        has_music = any(kw in cat_text for kw in music_kw)
        # 2026-10-29, Amen gate check: single-word band names are the
        # weak spot — "Amen" (Peruvian rock band) matched "Amen Bank"
        # (a Tunisian bank) on the substring "amen", whose categories
        # carry no music signal. For single-word topics, require BOTH
        # the band name and a music/concert keyword in the categories;
        # a wrong-band photo is worse than falling back to Pexels.
        if " " not in band_norm.strip():
            if not (has_name and has_music):
                return
        elif not has_name and not has_music:
            return
    url = info.get("thumburl") or info.get("url")
    if not url or url in seen_urls:
        return
    seen_urls.add(url)
    ext = ".jpg" if mime == "image/jpeg" else ".png"
    slug = "".join(c if c.isalnum() else "_" for c in topic)[:20]
    local = OUTPUT_DIR / f"photo_{slug}_{len(photos)}{ext}"
    if download_file(url, str(local)):
        photos.append(str(local))
        meta = info.get("extmetadata") or {}
        lic = (meta.get("LicenseShortName") or {}).get("value", "unknown")
        artist = (meta.get("Artist") or {}).get("value", "")
        sources.append(f"{title} | {url} | License: {lic} | Artist: {artist}")
        print(f"    Photo {len(photos)} OK: {title}")


def _get_wikipedia_band_photo(topic: str, photos: list, sources: list, seen_urls: set):
    """One guaranteed band photo: the infobox image from the band's
    Wikipedia article (Spanish Wikipedia first, then English).

    This is the strongest relevance signal available: the image
    comes from the band's own article, not from a text search that
    can match a common noun (Barricada = barricade). It does not
    need to pass the Commons title filter, because its source is
    the band's page itself. If Wikipedia has no image, return
    quietly — Commons is the next source, not a failure.
    """
    import unicodedata as _ud
    def _norm(s):
        return "".join(c for c in _ud.normalize("NFD", s.lower()) if _ud.category(c) != "Mn")
    headers = {"User-Agent": "rock_bot/1.0 (Lo Mejor del Rock en Espanol)"}
    for wiki in ("es.wikipedia.org", "en.wikipedia.org"):
        try:
            sr = requests.get(
                f"https://{wiki}/w/api.php",
                headers=headers,
                params={"action": "query", "format": "json", "formatversion": "2",
                        "list": "search", "srsearch": f"{topic} banda rock", "srlimit": "5"},
                timeout=20,
            )
            sr.raise_for_status()
            results = sr.json().get("query", {}).get("search", []) or []
            page_title = None
            for r in results:
                if _norm(topic) in _norm(r.get("title", "")):
                    page_title = r["title"]
                    break
            if not page_title:
                continue
            pi = requests.get(
                f"https://{wiki}/w/api.php",
                headers=headers,
                params={"action": "query", "format": "json", "formatversion": "2",
                        "titles": page_title, "prop": "pageimages",
                        "piprop": "original", "pithumbsize": "1600"},
                timeout=20,
            )
            pi.raise_for_status()
            pages = pi.json().get("query", {}).get("pages", []) or []
            if not pages or not pages[0].get("original", {}).get("source"):
                continue
            url = pages[0]["original"]["source"].split("?", 1)[0]
            if url in seen_urls:
                continue
            slug = "".join(c if c.isalnum() else "_" for c in topic)[:20]
            local = OUTPUT_DIR / f"photo_{slug}_wikipedia.jpg"
            if download_file(url, str(local)):
                # Wikipedia infobox images can be smaller than the
                # Commons 900px bar — accept >=500px here, because
                # relevance is guaranteed by the article source.
                try:
                    from PIL import Image as _PIL
                    with _PIL.open(local) as _im:
                        if _im.width < 500:
                            print(f"  Wikipedia photo too small ({_im.width}px), skipping: {page_title}")
                            local.unlink(missing_ok=True)
                            continue
                except Exception:
                    pass
                seen_urls.add(url)
                photos.append(str(local))
                sources.append(f"Wikipedia: {page_title} ({wiki}) | {url}")
                print(f"    Photo 1 OK (Wikipedia band article): {page_title}")
                return True
        except Exception as e:
            print(f"  Wikipedia photo error ({wiki}): {e}")
            continue
    return False


def get_wikimedia_photos(topic: str, count: int = 6, sources_path=None) -> list:
    """Actual photos of the band from Wikimedia Commons (freely licensed).

    2026-10-26, user decision: stop chasing YouTube downloads, use
    actual photos instead of Pexels stock or YouTube video. Commons
    is the legal source for this: its photos are CC-licensed or public
    domain, unlike official YouTube footage or promotional photos
    scraped from Google/Instagram, which would be copyrighted.
    Returns local file paths (downloaded into reels/), plus a sources
    file with title/URL/license per photo for attribution, when
    sources_path is given. Returns [] when Commons has too few usable
    photos, so the caller can fall back to Pexels video.
    """
    headers = {"User-Agent": "rock_bot/1.0 (Lo Mejor del Rock en Espanol; https://www.tiktok.com/@mejorrockespanol)"}
    photos = []
    sources = []
    seen_urls = set()
    # Strongest relevance first: the band's own Wikipedia article image.
    _get_wikipedia_band_photo(topic, photos, sources, seen_urls)

    def _get_with_retry(params):
        # Commons rate-limits (429) — seen 2026-10-26 on a manual check.
        # Wait and retry twice before giving up on that query, so a
        # transient 429 does not kill the whole photo path.
        for attempt in range(3):
            r = requests.get(
                "https://commons.wikimedia.org/w/api.php",
                headers=headers, params=params, timeout=20,
            )
            if r.status_code == 429 and attempt < 2:
                print("  Wikimedia rate-limited (429), waiting 10s and retrying...")
                import time as _time
                _time.sleep(10)
                continue
            r.raise_for_status()
            return r.json()
        return {}

    # First, try the band's Commons category — far more precise than
    # text search, which for Molotov returned mostly PDFs and an
    # opening-band photo. Category names vary, and plain names are
    # ambiguous ("Barricada" is also a common noun — its plain
    # category is 19th-century barricades, not the band), so try
    # the "(band)" form FIRST, then the plain name. With the
    # title-must-contain-band filter above, a wrong plain category
    # now yields zero photos instead of wrong photos.
    for cat in (f"{topic} (band)", topic):
        if len(photos) >= count:
            break
        try:
            data = _get_with_retry({
                "action": "query", "format": "json", "formatversion": "2",
                "list": "categorymembers",
                "cmtitle": f"Category:{cat}",
                "cmtype": "file", "cmlimit": "50",
            })
            members = data.get("query", {}).get("categorymembers", []) or []
            if not members:
                continue
            print(f"  Wikimedia category found: Category:{cat} ({len(members)} files)")
            # imageinfo in batches, by page title
            titles = "|".join(m.get("title", "") for m in members if m.get("title"))
            if not titles:
                continue
            info_data = _get_with_retry({
                "action": "query", "format": "json", "formatversion": "2",
                "titles": titles, "prop": "imageinfo|categories",
                "iiprop": "url|size|mime|extmetadata", "iiurlwidth": "1600",
                "cllimit": "max",
            })
            pages = info_data.get("query", {}).get("pages", []) or []
            # Reuse the same per-page filtering below by treating these
            # pages as search results.
            for page in pages:
                if len(photos) >= count:
                    break
                _add_wikimedia_page(page, photos, sources, seen_urls, count, topic)
        except Exception as e:
            print(f"  Wikimedia category error ({cat}): {e}")
            continue

    queries = [f"{topic} band", f"{topic} concert", topic]
    for query in queries:
        if len(photos) >= count:
            break
        try:
            data = _get_with_retry({
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "generator": "search",
                "gsrnamespace": "6",
                # filetype:bitmap excludes the PDFs text search
                # returned for Molotov (5 of 8 results were PDFs).
                "gsrsearch": f"{query} filetype:bitmap",
                "gsrlimit": "20",
                "prop": "imageinfo|categories",
                "iiprop": "url|size|mime|extmetadata",
                "iiurlwidth": "1600",
                "cllimit": "max",
            })
            pages = data.get("query", {}).get("pages", []) or []
        except Exception as e:
            print(f"  Wikimedia search error ({query}): {e}")
            continue
        for page in pages:
            if len(photos) >= count:
                break
            _add_wikimedia_page(page, photos, sources, seen_urls, count, topic)
    if sources_path and sources:
        try:
            Path(sources_path).write_text("\n".join(sources) + "\n", encoding="utf-8")
        except Exception:
            pass
    return photos


_TEMP_COOKIES_PATH = None
_COOKIES_LOGGED = False


def _youtube_cookies_path():
    """Return a cookies.txt path for yt-dlp, or None.

    2026-10-26: android/web player clients alone do NOT beat YouTube's
    bot check from GitHub Actions runner IPs (all 10 videos blocked on
    2026-10-26, three runs in a row). The yt-dlp-recommended fix is
    cookies from a real browser session. Two ways to supply them,
    never in chat and never logged:
      - YOUTUBE_COOKIES_FILE: path to a cookies.txt file on disk.
      - YOUTUBE_COOKIES: the cookies.txt content itself, passed as a
        GitHub Actions secret into the workflow env. It is written to
        a temp file here (never committed, never printed) and deleted
        after the YouTube clip loop finishes.
    Without either, downloads will keep failing from CI and the reel
    falls back to Pexels stock, which is expected, not a code bug.
    """
    global _TEMP_COOKIES_PATH, _COOKIES_LOGGED
    cookies_file = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
    if cookies_file and os.path.exists(cookies_file):
        if not _COOKIES_LOGGED:
            print("  Using YouTube cookies from file (values never logged).")
            _COOKIES_LOGGED = True
        return cookies_file
    cookies_content = os.getenv("YOUTUBE_COOKIES", "")
    if cookies_content.strip():
        if _TEMP_COOKIES_PATH is None:
            import tempfile
            fd, tmp = tempfile.mkstemp(prefix="youtube_cookies_", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(cookies_content)
            _TEMP_COOKIES_PATH = tmp
        if not _COOKIES_LOGGED:
            print("  Using YouTube cookies from secret (values never logged).")
            _COOKIES_LOGGED = True
        return _TEMP_COOKIES_PATH
    if not _COOKIES_LOGGED:
        print("  No YouTube cookies configured — CI runner IPs are bot-blocked, expect Pexels fallback.")
        _COOKIES_LOGGED = True
    return None


def _cleanup_youtube_cookies():
    global _TEMP_COOKIES_PATH
    if _TEMP_COOKIES_PATH and os.path.exists(_TEMP_COOKIES_PATH):
        try:
            os.remove(_TEMP_COOKIES_PATH)
        except Exception:
            pass
    _TEMP_COOKIES_PATH = None


def download_youtube_video(video_url: str, output_path: str) -> bool:
    if get_video_for_topic is None:
        print("  YouTube download helper unavailable.")
        return False
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        print("  yt-dlp not installed. Install with: pip install yt_dlp")
        return False

    print(f"  Downloading YouTube footage: {video_url}")
    # 2026-10-25: default web client hit YouTube's "Sign in to confirm
    # you're not a bot" check from GitHub Actions IPs, so the download
    # failed and the reel fell back to Pexels. Android client is far
    # less likely to hit that check, and needs no cookies.
    # 2026-10-26: android/web also blocked from CI IPs, and cookies
    # alone (22:15 UTC run, "Using YouTube cookies from secret") also
    # did NOT unblock CI downloads. YouTube now also enforces a PO
    # token for many clients, which cookies do not provide. Adding
    # ios/tv clients as well is the next cheap test: yt-dlp tries
    # clients in order, and ios/tv have historically needed less
    # verification. If this still fails, the remaining CI options
    # are a PO-token provider or a residential proxy, both heavy,
    # or accepting Pexels stock — not another client shuffle.
    ydl_opts = {
        "format": "best[ext=mp4]+bestaudio/best",
        "outtmpl": output_path,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "merge_output_format": "mp4",
        "extractor_args": {"youtube": {"player_client": ["android", "ios", "web", "tv"]}},
    }
    cookies_path = _youtube_cookies_path()
    if cookies_path:
        ydl_opts["cookiefile"] = cookies_path
    try:
        with YoutubeDL(ydl_opts) as ydl:
            ydl.download([video_url])
        return os.path.exists(output_path)
    except Exception as e:
        print(f"  yt-dlp error: {e}")
        return False


def get_youtube_clips(topic: str, count: int = 2) -> list:
    if get_video_for_topic is None:
        return []
    clips = []
    used_ids = []
    # Try extra videos: a single bot-blocked download must not kill the
    # whole YouTube path (old code used break, so one failure fell back
    # to Pexels even when other videos would have downloaded).
    for _ in range(count + 4):
        if len(clips) >= count:
            break
        video = get_video_for_topic(topic, used_ids)
        if not video:
            break
        video_id = video["url"].split("v=")[-1].split("&")[0]
        used_ids.append(video_id)
        filename = OUTPUT_DIR / f"yt_clip_{video_id}.mp4"
        if filename.exists() or download_youtube_video(video["url"], str(filename)):
            clips.append(str(filename))
        else:
            continue
    # Temp cookies file (from YOUTUBE_COOKIES secret content) must not
    # linger on disk after the run. A user-supplied YOUTUBE_COOKIES_FILE
    # path is never deleted — only the temp file we created is.
    _cleanup_youtube_cookies()
    return clips


def assemble_reel(audio_path: str, video_urls: list, output_path: str) -> bool:
    try:
        # Patch Pillow ANTIALIAS removal (Pillow 10+ removed it, MoviePy 1.0.3 needs it)
        import PIL.Image as _PILImage
        if not hasattr(_PILImage, "ANTIALIAS"):
            _PILImage.ANTIALIAS = _PILImage.LANCZOS

        from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_videoclips, CompositeAudioClip

        TARGET_W, TARGET_H = 1080, 1920

        narration_audio = AudioFileClip(audio_path)
        # Do NOT add +1.0 here: the 2026-10-25 run set video/narration
        # duration to narration+1 (57.4s) while the wav itself was ~56s,
        # and MoviePy failed reading audio at t=56.35-56.40 with
        # "clip duration=56 seconds". Video length must never exceed
        # the actual narration file length.
        duration = narration_audio.duration
        print(f"  Narration duration: {duration:.1f}s")

        # Download clips to a permanent temp folder (avoids Windows file-locking issue)
        clips_dir = OUTPUT_DIR / "tmp_clips"
        clips_dir.mkdir(exist_ok=True)
        clip_paths = []

        for i, src in enumerate(video_urls):
            if src.startswith("http://") or src.startswith("https://"):
                tmp = str(clips_dir / f"clip_{i}.mp4")
                if download_file(src, tmp):
                    clip_paths.append(tmp)
            elif os.path.exists(src):
                clip_paths.append(src)
            else:
                print(f"    Skipping invalid source: {src}")

        clips = []
        for i, path in enumerate(clip_paths):
            try:
                is_photo = path.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
                if is_photo:
                    # Photo slideshow (2026-10-26): actual band photos,
                    # not video. Static 10s per photo, hard cuts, no
                    # clip audio — narration carries the reel. Ken Burns
                    # zoom is intentionally NOT done here: a
                    # time-varying resize changes frame size mid-clip
                    # and breaks MoviePy concatenate in CI. A stable
                    # slideshow is the reliable v1; zoom/crossfade can
                    # be added later only if this version proves out.
                    from moviepy.editor import ImageClip
                    # 2026-10-27, Barricada run: a grayscale historic
                    # photo broke assembly with "could not broadcast
                    # input array from shape (1920,1080) into shape
                    # (1920,1080,3)" — MoviePy concatenate expects
                    # RGB frames. Convert EVERY photo to RGB first,
                    # so grayscale and RGBA photos cannot break the
                    # reel, and so a partial mp4 is never written.
                    rgb_path = str(clips_dir / f"photo_rgb_{i}.jpg")
                    with _PILImage.open(path) as _im:
                        _im.convert("RGB").save(rgb_path)
                    clip = ImageClip(rgb_path)
                    clip = clip.set_duration(10.0)
                else:
                    clip = VideoFileClip(path)
                ratio = clip.w / clip.h
                tgt   = TARGET_W / TARGET_H
                if ratio > tgt:
                    new_w = int(clip.h * tgt)
                    clip  = clip.crop(x1=(clip.w - new_w) // 2, width=new_w)
                else:
                    new_h = int(clip.w / tgt)
                    clip  = clip.crop(y1=(clip.h - new_h) // 2, height=new_h)
                clip = clip.resize((TARGET_W, TARGET_H))
                if not is_photo:
                    clip = clip.subclip(0, min(clip.duration, 10.0))
                clips.append(clip)
                print(f"    Clip {i} OK ({clip.duration:.1f}s, {'photo' if is_photo else 'video'})")
            except Exception as e:
                print(f"    Clip {i} error: {e}")

        if not clips:
            print("  No valid clips — cannot assemble Reel.")
            narration_audio.close()
            shutil.rmtree(clips_dir, ignore_errors=True)
            return False

        # Loop clips to fill audio duration
        while sum(c.duration for c in clips) < duration:
            clips.extend(clips[:])
        clips = clips[:20]

        video = concatenate_videoclips(clips, method="compose")
        video = video.subclip(0, min(duration, video.duration))

        # Prefer actual clip audio when available, otherwise use narration only.
        if video.audio is not None:
            print("  Using actual clip audio with narration overlay.")
            # 2026-11-03: normalize clip loudness BEFORE mixing. Source clips
            # vary wildly (quiet interview vs. loud concert), so the old fixed
            # 0.65 mix drowned the narration only in some reels. loudnorm to
            # -23 LUFS makes the mix ratio predictable; 0.35 then keeps the
            # music clearly under the narration (~13 dB of separation).
            try:
                import subprocess
                raw_audio_path = os.path.join(clips_dir, "clip_audio_raw.m4a")
                norm_audio_path = os.path.join(clips_dir, "clip_audio_norm.m4a")
                video.audio.write_audiofile(raw_audio_path, logger=None)
                subprocess.run(
                    ["ffmpeg", "-y", "-i", raw_audio_path,
                     "-af", "loudnorm=I=-23:TP=-2:LRA=7",
                     "-c:a", "aac", norm_audio_path],
                    check=True, capture_output=True, timeout=120,
                )
                clip_audio = AudioFileClip(norm_audio_path).volumex(0.35)
                print("  Clip audio loudness-normalized (-23 LUFS).")
            except Exception as e:
                print(f"  Loudness normalization failed ({e}); using plain mix.")
                clip_audio = video.audio.volumex(0.35)
            # Cap narration at its real length: extending an AudioFileClip
            # beyond its file length makes MoviePy read past EOF.
            narration = narration_audio.volumex(1.0).set_duration(
                min(video.duration, narration_audio.duration)
            )
            mixed_audio = CompositeAudioClip([clip_audio, narration])
            mixed_audio = mixed_audio.set_duration(video.duration)
            video = video.set_audio(mixed_audio)
        else:
            print("  No clip audio found; using narration only.")
            video = video.set_audio(narration_audio)

        video.write_videofile(
            output_path,
            fps         = 30,
            codec       = "libx264",
            audio_codec = "aac",
            audio_bitrate = "128k",
            bitrate     = "4000k",
            verbose     = False,
            logger      = None,
            # Instagram ProcessingFailedError fix attempt 2026-10-26:
            # IG requires H.264 in yuv420p (not yuv444/HDR) and AAC
            # ~128 kbps. MoviePy/ffmpeg defaults can vary by source
            # clip, so force both explicitly. Also log ffprobe streams
            # after writing, so the next run's log shows the exact
            # codec/pixel-format/sample-rate IG received.
            ffmpeg_params = ["-pix_fmt", "yuv420p"],
        )
        video.close()
        narration_audio.close()
        try:
            import subprocess
            probe = subprocess.run(
                ["ffprobe", "-hide_banner", output_path],
                capture_output=True, text=True, timeout=30,
            )
            print(f"  Reel ffprobe:\n{probe.stderr.strip()}")
        except Exception as e:
            print(f"  ffprobe skipped: {e}")

        # Clean up temp clips after MoviePy has fully released file handles
        shutil.rmtree(clips_dir, ignore_errors=True)
        return True

    except ImportError:
        print("  MoviePy not installed. Run: pip install moviepy==1.0.3")
        return False
    except Exception as e:
        print(f"  Assembly error: {e}")
        # 2026-10-27: a failed assembly left a partial mp4 on disk,
        # and the next workflow step published that partial/stale file
        # to Facebook and Instagram anyway. Never leave a partial
        # file behind — delete it, so publish cannot pick it up.
        try:
            if os.path.exists(output_path):
                os.remove(output_path)
                print(f"  Deleted partial output: {output_path}")
        except Exception:
            pass
        return False


def make_reel(forced_topic=None):
    now        = datetime.now(timezone.utc)
    stamp      = now.strftime("%Y%m%d")
    topic_data = pick_topic(forced_topic)

    print(f"[{now.isoformat()}] Making Reel: {topic_data['topic']}")
    print(f"  Angle: {topic_data['angle']}\n")

    # Step 1 — Script
    print("  Step 1: Writing script with Groq...")
    script = generate_script(topic_data)
    print(f"  Script ({len(script.split())} words):\n  {script[:120]}...\n")
    if not script:
        print("  Script generation failed on all Groq models — aborting before TTS, so the run fails loudly instead of producing an empty script and no mp4.")
        # 2026-11-12: this used to `return` (exit 0), so the Nov 12 run
        # reported SUCCESS after 3 seconds with no reel at all. Fail loud.
        _FAILURE["reason"] = "Step 1 script generation failed on all Groq models"
        import sys as _sys
        _sys.exit(1)

    script_path = OUTPUT_DIR / f"reel_{stamp}_script.txt"
    script_path.write_text(
        f"Topic: {topic_data['topic']}\nAngle: {topic_data['angle']}\n\n{script}",
        encoding="utf-8"
    )

    # Step 2 — TTS (Kokoro first, gTTS fallback)
    audio_path = str(OUTPUT_DIR / f"reel_{stamp}_audio.wav")
    print("  Step 2: Generating Spanish voiceover (Kokoro TTS)...")
    audio_file = text_to_speech_kokoro(script, audio_path)

    if not audio_file:
        print("  Audio generation failed. Script saved for manual recording.")
        print(f"  Script: {script_path}")
        # 2026-11-12: silent `return` (exit 0) hid this failure — see script step.
        _FAILURE["reason"] = "Step 2 TTS audio generation failed"
        import sys as _sys
        _sys.exit(1)

    # Step 3 — Visuals, new order 2026-10-26 (user decision):
    # 1) Actual band photos: Wikipedia band article image first,
    #    then Wikimedia Commons, both relevance-checked.
    # 2) Pexels stock video, ONLY if fewer than 2 relevant photos.
    #    Correctness beats variety: 2 correct band photos looped
    #    is better than 6 wrong photos or generic stock, and a
    #    single correct photo looped for 60s is a static reel, so
    #    the floor is 2, not 1.
    # YouTube downloads are DISABLED here on purpose — CI downloads
    # are bot-blocked even with cookies and ios/tv clients, and chasing
    # them further wastes every run. get_youtube_clips() stays in the
    # file, unused, in case a future PO-token/proxy solution revives it.
    print(f"\n  Step 3: Looking for actual photos of '{topic_data['topic']}'...")
    print("  YouTube footage disabled per user decision 2026-10-26 — using photos instead.")
    print("  Relevance rule: every photo must come from the band's Wikipedia article, or have the band name in its title AND a band/concert/music category — otherwise it is dropped, not published.")
    sources_path = OUTPUT_DIR / f"reel_{stamp}_photos.txt"
    video_urls = get_wikimedia_photos(topic_data["topic"], count=6, sources_path=str(sources_path))
    if len(video_urls) >= 2:
        print(f"  Found {len(video_urls)} relevant band photo(s). Sources: {sources_path}")
        if sources_path.exists():
            for _line in sources_path.read_text(encoding="utf-8").splitlines():
                print(f"    Source: {_line[:160]}")
    else:
        if video_urls:
            print(f"  Only {len(video_urls)} relevant photo(s) — falling back to Pexels video, so the reel still assembles.")
        else:
            print("  No relevant band photos — falling back to Pexels video.")
        video_urls = []
        print(f"  Step 3 fallback: Fetching Pexels clips ('{topic_data['search']}')...")
        video_urls = get_pexels_videos(topic_data["search"], count=6)
        print(f"  Found {len(video_urls)} stock clips.")

    if not video_urls:
        print("  No photos or clips found. Audio saved — edit manually in CapCut.")
        # 2026-11-12: silent `return` (exit 0) hid this failure — see script step.
        _FAILURE["reason"] = "Step 3 no photos or clips found"
        import sys as _sys
        _sys.exit(1)

    # Step 4 — Assemble
    output_path = str(OUTPUT_DIR / f"reel_{stamp}.mp4")
    print(f"\n  Step 4: Assembling Reel with MoviePy...")
    ok = assemble_reel(audio_file, video_urls, output_path)

    if ok:
        mb = os.path.getsize(output_path) / 1024 / 1024
        print(f"\n  Reel ready: {output_path} ({mb:.1f} MB)")
        print(f"  Script:     {script_path}\n")

        # Step 5 — Upload to YouTube as a Short
        # CI: set GitHub secrets YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN
        _yt_ci = _youtube_env_configured()
        if os.getenv("GITHUB_ACTIONS", "").lower() == "true" and not _yt_ci:
            print(
                "  Step 5: YouTube Short skipped in Actions — add secrets "
                "YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN "
                "(run locally: python make_reel.py --auth after deleting youtube_token.json)."
            )
        else:
            print("  Step 5: Uploading to YouTube as a Short...")
            yt_url = upload_youtube_short(output_path, topic_data, script)
            if yt_url:
                print(f"  YouTube Short: {yt_url}")
            else:
                print(
                    "  YouTube Short: skipped (set env YouTube OAuth trio, or youtube_client_secret.json + youtube_token.json, or run make_reel.py --auth)"
                )

        print(f"\n  Next step: publish_reel.py handles Facebook, Instagram, X and TikTok")
        print(f"  from this same reel file. YouTube Short is Step 5 above.")
        print(f"  Manual upload is only needed if a platform step fails in publish_reel.py.")
    else:
        print(f"\n  Assembly failed. Audio at: {audio_path}")
        # Exit non-zero so the GitHub workflow STOPS here and does
        # NOT run publish_reel.py on a stale/partial file. On
        # 2026-10-27 a zero exit here let publish run anyway and
        # publish a broken reel to Facebook and Instagram.
        _FAILURE["reason"] = "Step 4 MoviePy assembly failed"
        import sys as _sys
        _sys.exit(1)


# ---------------------------------------------------------------------------
# YouTube Shorts upload
# ---------------------------------------------------------------------------

YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"


def _youtube_env_configured() -> bool:
    return all(
        os.getenv(k, "").strip()
        for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN")
    )


def _credentials_from_env() -> object | None:
    """Non-interactive OAuth for CI: refresh token + client id/secret."""
    cid = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
    csec = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
    rt = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rt):
        return None
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request

        creds = Credentials(
            token=None,
            refresh_token=rt,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=cid,
            client_secret=csec,
            scopes=[YOUTUBE_UPLOAD_SCOPE],
        )
        creds.refresh(Request())
        return creds
    except Exception as e:
        print(f"  YouTube env credentials error: {e}")
        if "invalid_grant" in str(e):
            print("  -> invalid_grant means YOUTUBE_REFRESH_TOKEN is expired/revoked. "
                  "Fix: locally delete youtube_token.json, run python make_reel.py --auth, "
                  "and update GitHub secret YOUTUBE_REFRESH_TOKEN with the new token it prints.")
        return None


def _credentials_from_files() -> object | None:
    """Local: youtube_client_secret.json + youtube_token.json (pickle)."""
    import pickle

    client_secret_file = "youtube_client_secret.json"
    token_file = "youtube_token.json"
    if not os.path.exists(client_secret_file):
        return None
    try:
        from google.auth.transport.requests import Request

        SCOPES = [YOUTUBE_UPLOAD_SCOPE]
        creds = None
        if os.path.exists(token_file):
            with open(token_file, "rb") as f:
                creds = pickle.load(f)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                print("  YouTube auth required — run: python make_reel.py --auth")
                return None
            with open(token_file, "wb") as f:
                pickle.dump(creds, f)
        return creds
    except Exception as e:
        print(f"  YouTube file credentials error: {e}")
        return None


def upload_youtube_short(video_path, topic_data, script):
    """
    Upload the assembled Reel as a YouTube Short.
    Uses YouTube Data API v3 with OAuth2.

    **GitHub Actions:** set env `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`,
    `YOUTUBE_REFRESH_TOKEN` (get refresh token via `python make_reel.py --auth` locally).

    **Local file flow:**
    1. Save OAuth client JSON as youtube_client_secret.json
    2. Run: python make_reel.py --auth  (opens browser once)
    3. Saves youtube_token.json
    """
    try:
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        creds = _credentials_from_env() or _credentials_from_files()
        if not creds:
            return None

        youtube = build("youtube", "v3", credentials=creds)

        # Build title and description
        title       = "Lo Mejor del Rock en Español: " + topic_data["topic"] + " #Shorts"
        description = script + "\n\n#RockEnEspañol #LoMejordelRockenEspañol #Shorts #" + topic_data["topic"].replace(" ", "")

        request = youtube.videos().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title":       title[:100],
                    "description": description[:5000],
                    "tags":        ["rock en español", "rock latino", topic_data["topic"], "shorts"],
                    "categoryId":  "10",   # Music
                },
                "status": {
                    "privacyStatus": "public",
                    "selfDeclaredMadeForKids": False,
                },
            },
            media_body=MediaFileUpload(video_path, chunksize=-1, resumable=True),
        )

        print("  Uploading to YouTube (this may take a minute)...")
        response = None
        while response is None:
            status, response = request.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                print(f"    Upload: {pct}%")

        video_id = response.get("id", "")
        return "https://youtube.com/shorts/" + video_id if video_id else None

    except ImportError:
        print("  YouTube upload libs not installed. Run:")
        print("  pip install google-api-python-client google-auth-oauthlib")
        return None
    except Exception as e:
        print(f"  YouTube upload error: {e}")
        return None


def run_auth():
    """One-time OAuth flow to authorize YouTube uploads. Run: python make_reel.py --auth"""
    import pickle
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
        SCOPES = [YOUTUBE_UPLOAD_SCOPE]
        flow = InstalledAppFlow.from_client_secrets_file("youtube_client_secret.json", SCOPES)
        # offline + consent so Google returns a refresh_token (needed for CI / non-interactive refresh)
        creds = flow.run_local_server(
            port=0,
            access_type="offline",
            prompt="consent",
        )
        with open("youtube_token.json", "wb") as f:
            pickle.dump(creds, f)
        print("YouTube authorization complete! Token saved to youtube_token.json\n")
        if creds.refresh_token:
            print("--- Copy into GitHub Actions secret: YOUTUBE_REFRESH_TOKEN ---")
            print(creds.refresh_token)
            print("--- Also add YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET from the same OAuth client (Google Cloud Console → Credentials). ---\n")
        else:
            print(
                "WARNING: No refresh_token returned. Delete youtube_token.json and run --auth again,\n"
                "or revoke the app's access in your Google account and retry.\n"
            )
    except Exception as e:
        print(f"Auth error: {e}")


if __name__ == "__main__":
    import sys
    if "--auth" in sys.argv:
        run_auth()
    else:
        # Manual override, e.g. python make_reel.py --topic "Zoé"
        # Default (no --topic) is a random band, excluding recent reels.
        forced = None
        if "--topic" in sys.argv:
            idx = sys.argv.index("--topic")
            if idx + 1 < len(sys.argv):
                forced = sys.argv[idx + 1]
        try:
            make_reel(forced)
        except SystemExit as e:
            if e.code not in (0, None):
                _report_reel_failure(_FAILURE["reason"] or "SystemExit(%s)" % e.code)
            raise
        except Exception:
            import traceback
            _report_reel_failure(traceback.format_exc())
            raise SystemExit(1)

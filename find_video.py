"""
find_video.py
-------------
Finds a relevant YouTube video given a topic string (band name, era, etc.)
Returns video metadata for use in generate.py.
"""

import os
import random
import re
import unicodedata
import requests
from dotenv import load_dotenv

load_dotenv()

YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")

SKIP_KEYWORDS = [
    "cover", "covers", "reaccion", "reacción", "reaction",
    "compilacion", "compilación", "compilation",
    "karaoke", "tutorial", "how to", "aprende",
]

# Suffixes to add variety — bot picks one randomly per search
VIDEO_SUFFIXES = [
    "video oficial",
    "concierto en vivo",
    "en vivo",
    "unplugged",
    "live performance",
    "documental",
]

# General fallback pool
FALLBACK_TERMS = [
    "Soda Stereo video oficial",
    "Maná concierto en vivo",
    "Heroes del Silencio video oficial",
    "Café Tacvba video oficial",
    "Molotov video oficial",
    "Caifanes video oficial",
    "Bunbury video oficial",
    "Los Fabulosos Cadillacs video",
    "La Ley video oficial",
    "Divididos video oficial",
    "Los Prisioneros video oficial",
    "Intocable en vivo",
    "Jarabe de Palo video",
    "Rata Blanca video oficial",
    "Fito Paez video oficial",
]


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _artist_variants(artist: str) -> list[str]:
    """Normalized artist name, plus the same name without a leading article
    (titles often drop it: "Cuarteto de Nos" for El Cuarteto de Nos)."""
    name = _norm(artist)
    variants = [name]
    for article in ("los ", "las ", "la ", "el "):
        if name.startswith(article):
            variants.append(name[len(article):])
    return [v for v in variants if v]


def video_matches_artist(title: str, channel: str, artists) -> bool:
    """True only when the video is plausibly BY one of `artists`.

    2026-12-21: a pending Cinema post linked "Harry Styles - Cinema
    (Acoustic Lyric Video)" — the band name matched a song title, and
    search_youtube picked randomly from the top results with no artist
    check at all. Recent published posts show the same species (a Café
    Tacvba post linking a Los Fabulosos Cadillacs video, Soda Stereo
    linking Rolling Stones, Flou linking Ñengo Flow).

    Multi-word names are distinctive enough anywhere in the title or
    channel. Single-word names (Cinema, Flou, Kraken) must lead the
    title or appear in the channel name, so a same-named song by
    someone else cannot pass. Spacing is ignored (Radicales51 vs
    "Radicales 51"). No match means no video: callers fall back to a
    text post instead of publishing the wrong artist.
    """
    if isinstance(artists, str):
        artists = [artists]
    title_n, channel_n = _norm(title), _norm(channel)
    title_sq, channel_sq = title_n.replace(" ", ""), channel_n.replace(" ", "")
    for artist in artists:
        for name in _artist_variants(artist):
            squashed = name.replace(" ", "")
            if " " in name:
                if name in title_n or name in channel_n or squashed in title_sq:
                    return True
            else:
                if title_n == name or title_n.startswith(name + " ") or title_sq.startswith(squashed) or squashed in channel_sq:
                    return True
    return False


# Spanish-context markers: whole normalized tokens that show up in a
# Spanish-language rock video's title/description (song titles, "en vivo",
# "video oficial", lyrics, credits). Strong markers are Spanish content
# words; weak markers are function words that need corroboration.
# Deliberately excludes tokens common in other languages ("a", unaccented
# "album", "music", "video").
_SPANISH_STRONG = {
    "vivo", "oficial", "concierto", "cancion", "banda", "presentacion",
    "grabado", "directo", "acustico", "musica", "espanol", "disco",
    "guitarra", "letra", "pais", "corazon", "noche", "amor", "quiero",
    "siempre", "nunca", "historia", "nuevo", "nueva", "tema", "voz",
}
_SPANISH_WEAK = {
    "de", "la", "el", "los", "las", "en", "un", "una", "con", "por",
    "para", "del", "al", "su", "es", "rock", "como", "cuando", "donde",
    "todo", "toda", "esta", "este", "ese", "esa", "mi", "tu", "me",
    "te", "se", "lo", "le", "ya", "mas", "muy", "sin", "sobre",
}


def video_has_spanish_context(title: str, channel: str, description: str, artists=None) -> bool:
    """Second identity signal beyond the artist name (2026-12-26).

    The Dec 23 artist gate cannot tell homonyms apart: a pending Anima
    Mundi post (Cuban prog band) linked "Anima mundi - Treasure
    (Official Video, 2026)", a Serbian jazz project — the multi-word
    name was in the title, so it passed, and the generated text never
    named the band and invented "los hermanos Cárdenas". That video's
    title/description contain no Spanish at all; a real rock-en-español
    video almost always carries Spanish in its song title, credits or
    description. Pass on one strong Spanish marker, two weak ones, or
    one weak marker plus the artist named in the channel (official
    channel with a terse title, e.g. "Area 12 - Enrique el Punk").
    Honest limit: a homonym with Spanish text (e.g. another Spanish-
    speaking act with the same name) still passes; this catches the
    foreign-language species that actually occurred.
    """
    tokens = set(_norm(f"{title} {channel} {description}").split())
    if tokens & _SPANISH_STRONG:
        return True
    weak = tokens & _SPANISH_WEAK
    if len(weak) >= 2:
        return True
    if weak and artists:
        if isinstance(artists, str):
            artists = [artists]
        channel_n = _norm(channel)
        return any(name in channel_n
                   for artist in artists
                   for name in _artist_variants(artist))
    return False


def search_youtube(query: str, used_ids: list | None = None, artists=None) -> dict | None:
    if not YOUTUBE_API_KEY:
        return None
    used_ids = used_ids or []
    try:
        r = requests.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={
                "key":               YOUTUBE_API_KEY,
                "q":                 query,
                "part":              "snippet",
                "type":              "video",
                "videoCategoryId":   "10",
                "maxResults":        15,
                "relevanceLanguage": "es",
                "safeSearch":        "none",
            },
            timeout=10,
        )
        r.raise_for_status()
        items = r.json().get("items", [])
        if not items:
            return None
        filtered = [
            i for i in items
            if i["id"]["videoId"] not in used_ids
            and not any(kw in i["snippet"]["title"].lower() for kw in SKIP_KEYWORDS)
        ]
        if artists:
            # Artist gate: never fall back to an unmatched video. The old
            # fallback below (any unused result) is what let a Harry Styles
            # song through as the band Cinema.
            filtered = [
                i for i in filtered
                if video_matches_artist(i["snippet"]["title"],
                                        i["snippet"]["channelTitle"], artists)
                and video_has_spanish_context(
                    i["snippet"]["title"],
                    i["snippet"]["channelTitle"],
                    i["snippet"].get("description", ""), artists)
            ]
            if not filtered:
                return None
        elif not filtered:
            filtered = [i for i in items if i["id"]["videoId"] not in used_ids]
        if not filtered:
            return None
        pick = random.choice(filtered[:8])
        return {
            "video_id":    pick["id"]["videoId"],
            "title":       pick["snippet"]["title"],
            "channel":     pick["snippet"]["channelTitle"],
            "description": pick["snippet"]["description"][:300],
            "url":         f"https://www.youtube.com/watch?v={pick['id']['videoId']}",
        }
    except Exception as e:
        print(f"    YouTube error: {e}")
        return None


def get_video_for_topic(topic: str, used_ids: list | None = None, artists=None) -> dict | None:
    """
    Find a YouTube video for a specific topic (e.g. 'Soda Stereo', 'Heroes del Silencio').
    Tries topic + suffix first, then fallback pool.
    """
    if not YOUTUBE_API_KEY:
        return None
    used_ids = used_ids or []

    # Try topic-specific search with a random suffix
    suffix = random.choice(VIDEO_SUFFIXES)
    video  = search_youtube(f"{topic} {suffix}", used_ids, artists=artists)

    # Fallback to general pool — only when no artist gate is set. With a
    # gate, a general-pool video is by definition the wrong artist.
    if not video and not artists:
        video = search_youtube(random.choice(FALLBACK_TERMS), used_ids)

    return video


if __name__ == "__main__":
    topics = ["Soda Stereo", "Maná", "Heroes del Silencio", "Café Tacvba",
              "Molotov", "Caifanes", "Bunbury"]
    used = []
    for t in topics:
        print(f"\nTopic: {t}")
        v = get_video_for_topic(t, used)
        if v:
            print(f"  {v['title']}")
            print(f"  {v['url']}")
            used.append(v["video_id"])
        else:
            print("  No video found")

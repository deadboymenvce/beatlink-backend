"""
Deterministic extraction of social contacts from a Spotify artist biography.

Spotify's linked `externalLinks` only ever carry Instagram / Twitter, and many artists
don't link anything at all — but a lot of them write their handles straight into the bio
("instagram: @x", "x on ig", "tiktok.com/@x", …). This parser reads that free text and
returns canonical profile URLs, so we can contact an artist even with zero linked socials,
and only fall back to a name-based web search when the bio yields nothing.

No LLM / no network — pure text parsing, so it adds zero latency and zero dependency to the
scan hot path. Handles: label→handle and handle→label ("x on ig"), with or without a leading
"@", raw profile URLs, HTML entities (&#64; → @), emoji labels, and messy separators. It is
conservative with labels, but a bare "@handle" with no platform context IS read as the artist's
Instagram (founder, 2026-12-18: "@snejanamusic ₊˚⊹♡" was ignored; most artists who write only
"@x" in a Spotify bio mean their Instagram). It is the last Instagram source of the bio, after a
URL and a label, and the caller uses it only when the Spotify page links no Instagram. A handle
already labelled as TikTok or X, the end of an email address, or someone else's handle ("prod by
@x", "feat @x", "mgmt @x") is never taken.

Per-platform URL conventions differ and are respected exactly:
  Instagram → https://www.instagram.com/<handle>/      (no @)
  TikTok    → https://www.tiktok.com/@<handle>          (keeps the @)
  Twitter/X → https://twitter.com/<handle>              (no @)
"""

import html
import re
import unicodedata

# A valid handle across IG / TikTok / Twitter: letters, digits, dot, underscore.
_HANDLE = r"[A-Za-z0-9._]{2,30}"

# Label synonyms per platform. Order matters only for readability; matching is per-platform.
_LABELS = {
    "instagram": ["instagram", "instagramm", "insta", "ig", "igg", "the gram", "gram"],
    "tiktok":    ["tiktok", "tik tok", "tik-tok", "tt"],
    "twitter":   ["twitter", "tweet", "twt"],  # bare "x" handled separately, it's too ambiguous
}

# Emoji labels (a bio often uses these instead of a word).
_EMOJI_LABELS = {
    "instagram": ["\U0001F4F7", "\U0001F4F8"],           # 📷 📸
    "tiktok":    ["\U0001F3B5", "\U0001F3B6"],           # 🎵 🎶
    "twitter":   ["\U0001F426"],                          # 🐦
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Trailing characters that are sentence punctuation, never part of a handle (IG/TikTok/Twitter
# all forbid a trailing dot; underscore CAN end an IG handle so it is NOT stripped).
_TRAIL = ".,;:!?)]}’'\"·|/\\-–—"


def _clean_handle(raw):
    if not raw:
        return None
    h = raw.strip().lstrip("@").strip()
    h = h.rstrip(_TRAIL)
    # Guard against accidental capture of a bare label / junk.
    if len(h) < 2 or len(h) > 30:
        return None
    if not re.fullmatch(_HANDLE, h):
        return None
    return h


def _ig_url(h):
    return f"https://www.instagram.com/{h}/" if h else None

def _tiktok_url(h):
    return f"https://www.tiktok.com/@{h}" if h else None

def _twitter_url(h):
    return f"https://twitter.com/{h}" if h else None


def _find_url(text, host_re):
    m = re.search(host_re, text, re.IGNORECASE)
    return _clean_handle(m.group(1)) if m else None


# Common artist-bio prose words that can sit right before "on <platform>" and get
# mistaken for a handle ("my music on instagram" → "music"). Only consulted for a
# no-"@" "handle on ig" match, where the risk exists.
_PROSE_WORDS = {
    "music", "musics", "song", "songs", "beat", "beats", "track", "tracks",
    "sound", "sounds", "video", "videos", "content", "stuff", "everything",
    "life", "work", "works", "page", "pages", "story", "stories", "post",
    "posts", "more", "here", "out", "now", "live", "daily", "updates", "news",
    "links", "link", "booking", "business", "everyday", "everyone", "follow",
    "check", "listen", "streaming", "available", "official",
}


def _looks_like_handle(h):
    # For a no-"@" "handle on ig" match, avoid grabbing a plain prose word
    # ("check me out on ig" → "out", "my music on ig" → "music"): accept only if it
    # has a handle-ish marker (digit, dot, underscore), or is reasonably long AND
    # not a common bio word.
    if re.search(r"[0-9._]", h):
        return True
    return len(h) >= 5 and h.lower() not in _PROSE_WORDS


def _find_labelled(text, labels, emojis):
    """Match 'label: @handle' / 'IG@handle' / '📷 @handle' AND 'handle on label' / '@handle (label)'."""
    label_alt = "|".join(re.escape(l) for l in labels)
    emoji_alt = "".join(re.escape(e) for e in emojis)

    # label → handle:  "ig: @x", "instagram - x", "IG@x", "📷 @x", "ig @x"
    #   Connector is a punctuation separator OR an "@" — never a bare space, which
    #   would false-match prose ("instagram is my life"). \b anchors word labels.
    m = re.search(
        r"(?:\b(?:" + label_alt + r")\b|[" + (emoji_alt or "￿") + r"])"
        r"\s*(?:[:=\-–—>→]|@)\s*@?(" + _HANDLE + r")",
        text, re.IGNORECASE,
    )
    if m:
        h = _clean_handle(m.group(1))
        if h and h.lower() not in [l.lower() for l in labels]:
            return h

    # handle → label:  "lolkillyrslf on ig", "@x on instagram", "x (ig)"
    #   Connector "on" / "@" / "(" / "[" required (not a bare space).
    m = re.search(
        r"(@?)(" + _HANDLE + r")\s*(?:on|@|\(|\[)\s*\b(?:" + label_alt + r")\b",
        text, re.IGNORECASE,
    )
    if m:
        had_at = m.group(1) == "@"
        h = _clean_handle(m.group(2))
        if h and h.lower() not in [l.lower() for l in labels] and (had_at or _looks_like_handle(h)):
            return h

    return None


# A bare "@handle": an "@" not glued to a word (so never the "@" of an email) followed by a handle.
_BARE_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])@(" + _HANDLE + r")")


# Words that put someone else's handle in a bio: a producer, a featured artist, a manager, a label.
_CREDIT_RE = re.compile(r"(?:\bprod(?:uced)?\.?|\bby|\bfeat\.?|\bft\.?|\bwith|\bw/|\bx|\bmgmt|\bmanage(?:d|ment|r)?|\blabel|\bsigned(?:\s+to)?|\bbooking|&)\s*[:\-]?\s*$", re.IGNORECASE)


def _find_bare(text, taken):
    """The first bare "@handle" of the bio that is not already another platform's handle nor someone else's."""
    for m in _BARE_RE.finditer(text):
        if _CREDIT_RE.search(text[max(0, m.start() - 25):m.start()]):
            continue
        h = _clean_handle(m.group(1))
        # "@gmail.com" style leftovers and handles that end like a domain are not Instagram handles.
        if not h or re.search(r"\.(com|net|org|fr|de|io|co|me|app|link|ly)$", h, re.IGNORECASE):
            continue
        if h.lower() in taken:
            continue
        return h
    return None


def extract_contacts(bio_text):
    """
    Returns {'instagram': url|None, 'tiktok': url|None, 'twitter': url|None, 'email': str|None}.
    Every value is None when the bio is empty or holds nothing recognizable.
    """
    out = {"instagram": None, "tiktok": None, "twitter": None, "email": None}
    if not bio_text or not isinstance(bio_text, str):
        return out

    text = html.unescape(bio_text)  # &#64; -> @, &amp; -> & etc.

    # ── Instagram ──
    ig = _find_url(text, r"(?:https?://)?(?:www\.)?instagram\.com/(?:stories/)?(" + _HANDLE + r")")
    if ig and ig.lower() in _IG_RESERVED:
        ig = None
    if not ig:
        ig = _find_labelled(text, _LABELS["instagram"], _EMOJI_LABELS["instagram"])
    out["instagram"] = _ig_url(ig)

    # ── TikTok (url may already contain the @) ──
    tk = _find_url(text, r"(?:https?://)?(?:www\.)?tiktok\.com/@?(" + _HANDLE + r")")
    if not tk:
        tk = _find_labelled(text, _LABELS["tiktok"], _EMOJI_LABELS["tiktok"])
    out["tiktok"] = _tiktok_url(tk)

    # ── Twitter / X ──
    tw = _find_url(text, r"(?:https?://)?(?:www\.)?(?:twitter|x)\.com/(" + _HANDLE + r")")
    if not tw:
        tw = _find_labelled(text, _LABELS["twitter"], _EMOJI_LABELS["twitter"])
    if not tw:
        # "x: @handle" / "x - @handle" only — never a bare "x", too many false hits.
        m = re.search(r"\bx\b\s*(?:[:=\-–—>→])\s*@?(" + _HANDLE + r")", text, re.IGNORECASE)
        if m:
            tw = _clean_handle(m.group(1))
    out["twitter"] = _twitter_url(tw)

    # ── Instagram, last: a bare "@handle" (see the module docstring) ──
    if not ig:
        ig = _find_bare(text, {x.lower() for x in (tk, tw) if x})
        out["instagram"] = _ig_url(ig)

    # ── Email ──
    m = _EMAIL_RE.search(text)
    if m:
        out["email"] = m.group(0).rstrip(_TRAIL)

    return out


# ── Instagram links that are not a profile, and names that do not match (engine 2.0.21, founder 2026-12-27) ──
# A link to a story names its owner ("instagram.com/stories/<handle>/..."): it becomes that profile. A post, a reel, an invite
# or a page of Instagram itself names no profile: no contact rather than "@p", "@invites" or "@stories" shown to a producer.
_IG_RESERVED = {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv", "invites", "share", "about", "legal",
                "developer", "web", "challenge", "s", "_u", "ar", "lite", "privacy", "help", "directory", "tags", "locations"}


def normalize_instagram_url(url):
    """The profile URL of an Instagram link, or None when the link names no profile."""
    if not url or not isinstance(url, str):
        return None
    m = re.search(r"instagram\.com/(?:_u/)?([^/?#\s]+)(?:/([^/?#\s]+))?", url, re.IGNORECASE)
    if not m:
        return None
    first, second = m.group(1).lower(), (m.group(2) or "")
    if first == "stories":
        h = _clean_handle(second)
        return _ig_url(h.lower()) if h and h.lower() not in _IG_RESERVED else None
    if first in _IG_RESERVED:
        return None
    h = _clean_handle(m.group(1))
    return _ig_url(h) if h else None


def instagram_handle(url):
    m = re.search(r"instagram\.com/([^/?#\s]+)", url or "", re.IGNORECASE)
    return m.group(1).lower() if m else None


_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b", "$": "s", "@": "a"})
_EXTRA = str.maketrans({"ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d", "ß": "ss", "æ": "ae", "œ": "oe"})


def _norm(s):
    s = unicodedata.normalize("NFKD", (s or "").translate(_EXTRA))
    return re.sub(r"[^a-z0-9$]", "", "".join(c for c in s if not unicodedata.combining(c)).lower())


def _variants(s):
    a = _norm(s).replace("$", "s")
    b = a.translate(_LEET)
    c = re.sub(r"[0-9]", "", a)
    d = re.sub(r"(.)\1+", r"\1", b)
    return {v for v in (a, b, c, d) if v}


def name_matches_handle(name, handle, title=None):
    """True when a handle found by searching an artist's NAME plausibly belongs to that artist. Used only for what a name search
    returns (Google's results, a bio-link page found by it): a handle the artist linked or wrote is never checked.
    Accepted: the name inside the handle or the handle inside the name (after accents, case, punctuation, digits as letters and
    doubled letters are set aside); or every word of the name (3+ letters) starting in the handle with one of them whole; or the
    search result's own title naming the artist and the handle holding the name's longest word."""
    h = _norm(handle)
    words = [w for w in (_norm(x) for x in re.split(r"[\s\-_.,&/+×]+", name or "")) if w]
    whole = _norm(name)
    if len(h) < 2 or len(whole) < 3:
        return False
    for n in _variants(name):
        for hv in _variants(handle):
            if len(n) >= 3 and n in hv:
                return True
            if len(hv) >= 4 and hv in n and len(hv) >= 0.6 * len(n):
                return True
    long_words = [w for w in words if len(w) >= 3]
    if len(long_words) >= 2 and all(w[:3] in h for w in long_words) and any(w in h for w in long_words if len(w) >= 4):
        return True
    if title:
        t = _norm(title)
        longest = max(words, key=len) if words else ""
        if whole in t and len(longest) >= 4 and longest in h:
            return True
    return False


def name_corroborated(name, handle, texts):
    """A second chance for a handle that name_matches_handle refused, from the other results of the SAME search (no request).
    Artists often shorten part of their name in the handle ("Getbusy Vmonie" is @gbg.vmonie7, Get Busy Gang). Accepted only when
    the handle holds a name word of 5+ letters AND one result's text names the artist in full (the words in order, whole words)
    and, in that same text, the handle itself (@gbg.vmonie7) or its letters as one word (#gbgvmonie). Founder, 2026-12-27."""
    h = _norm(handle)
    words = [w for w in (_norm(x) for x in re.split(r"[\s\-_.,&/+×]+", name or "")) if w]
    if not words or len(h) < 4 or not any(len(w) >= 5 and w in h for w in words):
        return False
    core = re.sub(r"[0-9]", "", h)
    if len(core) < 5:
        return False
    phrase = re.compile(r"(?<![a-z0-9])" + r"[^a-z0-9]*".join(re.escape(w) for w in words) + r"(?![a-z0-9])")
    at = "@" + (handle or "").lower()
    for t in texts or []:
        low = unicodedata.normalize("NFKD", (t or "").lower())
        low = "".join(c for c in low if not unicodedata.combining(c))
        if not phrase.search(low):
            continue
        if at in low or any(re.sub(r"[0-9]", "", tok) == core for tok in re.findall(r"[a-z0-9]+", low)):
            return True
    return False


def has_any_contact(contacts):
    return any(contacts.get(k) for k in ("instagram", "tiktok", "twitter", "email"))

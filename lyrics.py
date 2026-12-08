"""Find time-synced lyrics on LRCLIB and turn them into mute windows."""
import hashlib
import json
import re
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import yaml

API = "https://lrclib.net/api"
USER_AGENT = "CleanFilter/1.0 (personal Spotify swear filter)"
DURATION_TOLERANCE = 3.0
VARIANT_WORDS = ("instrumental", "karaoke", "remix", "live", "acoustic", "sped up", "slowed",
                 "nightcore", "cover", "8d", "reverb")

_LRC_LINE = re.compile(r"^\s*((?:\[\d+:\d{1,2}(?:[.:]\d{1,3})?\]\s*)+)(.*)$")
_LRC_TS = re.compile(r"\[(\d+):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_WORD_TS = re.compile(r"<(\d+):(\d{1,2}(?:[.:]\d{1,3})?)>")


@dataclass
class Word:
    text: str
    start: float
    end: float


@dataclass
class Line:
    text: str
    start: float
    end: float
    words: list = field(default_factory=list)


@dataclass
class Source:
    """One timed version of the lyrics (a single LRCLIB record)."""
    record_id: int
    word_timed: bool
    lines: list


@dataclass
class SongLyrics:
    status: str  # timed | untimed | instrumental | notfound | error
    sources: list = field(default_factory=list)
    plain_texts: list = field(default_factory=list)
    message: str = ""

    @property
    def best(self):
        return next((s for s in self.sources if s.word_timed), self.sources[0] if self.sources else None)


def _secs(minutes: str, seconds: str) -> float:
    return int(minutes) * 60 + float(seconds.replace(":", "."))


def _line_cap(start: float, text: str) -> float:
    return start + max(4.0, 0.9 * len(text.split()) + 2.0)


def parse_lrc(text: str, duration: float | None = None) -> list:
    """Parse LRC (incl. multi-stamp lines, [offset:] and <mm:ss> word tags) into Lines."""
    offset, entries = 0.0, []
    for raw in text.splitlines():
        off = re.match(r"\s*\[offset:\s*([+-]?\d+)\s*\]", raw, re.I)
        if off:
            offset = int(off.group(1)) / 1000
            continue
        m = _LRC_LINE.match(raw)
        if m:
            for ts in _LRC_TS.finditer(m.group(1)):
                entries.append((_secs(*ts.groups()), m.group(2)))
    entries = sorted((max(0.0, t - offset), body) for t, body in entries)

    lines = []
    for i, (start, body) in enumerate(entries):
        next_start = entries[i + 1][0] if i + 1 < len(entries) else (duration or start + 8.0)
        plain = _WORD_TS.sub("", body).strip()
        if not plain:
            continue
        end = min(max(next_start, start + 0.5), _line_cap(start, plain))
        words = []
        parts = _WORD_TS.split(body)
        if len(parts) > 1:
            stamps = [(_secs(parts[k], parts[k + 1]), parts[k + 2]) for k in range(1, len(parts) - 2, 3)]
            stamps = [(t - offset, w) for t, w in stamps]
            for j, (t, w) in enumerate(stamps):
                if w.strip():
                    w_end = stamps[j + 1][0] if j + 1 < len(stamps) else end
                    words.append(Word(w.strip(), t, max(w_end, t + 0.05)))
        lines.append(Line(plain, start, end, words))
    return lines


def parse_lyricsfile(text: str) -> list:
    """Parse LRCLIB's YAML 'lyricsfile' (line + word timings). Syllables of one word are merged."""
    data = yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}
    lines = []
    for ln in data.get("lines") or []:
        if not isinstance(ln, dict) or "start_ms" not in ln:
            continue
        start = ln["start_ms"] / 1000
        raw_words = [w for w in (ln.get("words") or []) if isinstance(w, dict) and "start_ms" in w]
        text_ = str(ln.get("text") or "".join(str(w.get("text", "")) for w in raw_words)).strip()
        end = ln["end_ms"] / 1000 if ln.get("end_ms") else _line_cap(start, text_)
        words, buf, buf_start = [], "", None
        for j, w in enumerate(raw_words):
            piece = str(w.get("text", ""))
            if buf_start is None:
                buf_start = w["start_ms"] / 1000
            buf += piece
            is_last = j + 1 == len(raw_words)
            if piece.endswith((" ", "\t")) or is_last:
                w_end = raw_words[j + 1]["start_ms"] / 1000 if not is_last else end
                if w.get("end_ms"):
                    w_end = w["end_ms"] / 1000
                if buf.strip():
                    words.append(Word(buf.strip(), buf_start, min(max(w_end, buf_start + 0.05), buf_start + 3.0)))
                buf, buf_start = "", None
        if text_:
            lines.append(Line(text_, start, max(end, start + 0.05), words))
    return lines


def word_timing_ok(lines: list) -> bool:
    """Reject auto-generated junk where words are a few ms apart or out of order."""
    multi = [ln for ln in lines if len(ln.words) >= 3]
    if not multi:
        return False
    bad = 0
    for ln in multi:
        avg = (ln.end - ln.start) / len(ln.words)
        ordered = all(a.start <= b.start for a, b in zip(ln.words, ln.words[1:]))
        inside = ln.words[0].start >= ln.start - 0.5 and ln.words[-1].start <= ln.end + 0.5
        if avg < 0.07 or not ordered or not inside:
            bad += 1
    return bad / len(multi) < 0.2


def strip_brackets(title: str) -> str:
    return re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", title)


def core_title(title: str, artist: str = "") -> str:
    """'✨ Tap In [V4] (feat. X)' -> 'Tap In'; 'Song - Remastered 2011' -> 'Song'."""
    t = strip_brackets(title)
    if artist and t.lower().startswith(artist.lower() + " - "):
        t = t[len(artist) + 3:]
    t = re.split(r"\s+[-\u2013\u2014]\s+", t)[0]
    t = re.split(r"\s+(?:feat\.?|ft\.?|with|prod\.?)\s+", t, flags=re.I)[0]
    t = "".join(ch for ch in t if unicodedata.category(ch)[0] in "LNZP" or ch in "'&$")
    return re.sub(r"\s+", " ", t).strip() or title.strip()


def _norm(s: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^\w ]", " ", s)).strip()


def _variants(title: str) -> set:
    t = title.lower()
    return {v for v in VARIANT_WORDS if re.search(rf"\b{re.escape(v)}\b", t)}


def primary_artist(artist: str) -> str:
    return re.split(r"\s*(?:,|&|\bfeat\.?|\bft\.?|\bx\b|;)\s*", artist, flags=re.I)[0].strip() or artist


def is_match(rec: dict, title: str, artist: str) -> bool:
    rec_title, rec_artist = str(rec.get("trackName") or ""), str(rec.get("artistName") or "")
    if _variants(rec_title) != _variants(title):
        return False
    a, b = _norm(core_title(title, artist)), _norm(core_title(rec_title, rec_artist))
    if not a or not b or (a != b and SequenceMatcher(None, a, b).ratio() < 0.85):
        return False
    pa, ra = _norm(primary_artist(artist)), _norm(rec_artist)
    return bool(pa) and (pa in ra or ra in pa or SequenceMatcher(None, pa, ra).ratio() >= 0.7)


def sources_from_record(rec: dict, duration: float | None) -> list:
    """Every trustworthy timing in one record: word-level lyricsfile and/or line-level LRC."""
    out = []
    if rec.get("lyricsfile"):
        try:
            lf = parse_lyricsfile(rec["lyricsfile"])
            if word_timing_ok(lf):
                out.append(Source(rec.get("id", 0), True, lf))
        except (yaml.YAMLError, TypeError, KeyError, ValueError):
            pass
    if rec.get("syncedLyrics"):
        lines = parse_lrc(rec["syncedLyrics"], duration)
        word_timed = word_timing_ok(lines)
        if not word_timed:
            for ln in lines:
                ln.words = []
        if lines:
            out.append(Source(rec.get("id", 0), word_timed, lines))
    return out


def build_song(records: list, title: str, artist: str, duration: float | None) -> SongLyrics:
    matches = [r for r in records if is_match(r, title, artist)]
    if not matches:
        return SongLyrics("notfound", message="No lyrics found for this song")

    def dur_diff(r):
        return abs(float(r.get("duration") or 0) - duration) if duration else 0.0

    timed_recs = [r for r in matches if dur_diff(r) <= DURATION_TOLERANCE and not r.get("instrumental")
                  and (r.get("syncedLyrics") or r.get("lyricsfile"))]
    sources = []
    for r in sorted(timed_recs, key=dur_diff):
        sources.extend(sources_from_record(r, duration))
    sources = [s for s in sources if s.word_timed][:3] + [s for s in sources if not s.word_timed][:2]
    plain = [str(r.get("plainLyrics") or r.get("syncedLyrics") or "") for r in matches if not r.get("instrumental")]
    plain = [p for p in plain if p.strip()]

    if sources:
        return SongLyrics("timed", sources, plain)
    close = [r for r in matches if dur_diff(r) <= DURATION_TOLERANCE]
    if (close and all(r.get("instrumental") for r in close)) or (not plain and any(r.get("instrumental") for r in matches)):
        return SongLyrics("instrumental", message="Instrumental")
    if plain:
        return SongLyrics("untimed", [], plain, "Lyrics found, but without timing")
    return SongLyrics("notfound", message="No lyrics found for this song")


def merge_windows(windows: list, gap: float = 0.25) -> list:
    out = []
    for start, end in sorted(windows):
        if out and start <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [tuple(w) for w in out]


def mute_windows(song: SongLyrics, swears, include_mild: bool, whole_line: bool, margin: float) -> list:
    """Mute windows for a song.

    Whole-line mode unions every timed version, so a swear in any version gets muted.
    Word mode uses only word-timed versions when there are any (whole lines otherwise).
    """
    sources = song.sources
    if not whole_line and any(s.word_timed for s in sources):
        sources = [s for s in sources if s.word_timed]
    windows = []
    for src in sources:
        for ln in src.lines:
            in_line = swears.count(ln.text, include_mild)
            hits = [w for w in ln.words if swears.is_swear(w.text, include_mild)]
            if not in_line and not hits:
                continue
            if whole_line or len(hits) < in_line:
                windows.append((ln.start - margin, ln.end + margin))
            else:
                windows.extend((w.start - margin, w.end + margin) for w in hits)
    return merge_windows(windows)


class LyricsClient:
    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _get(self, path: str, params: dict) -> list:
        url = f"{API}/{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        last_err = None
        for _ in range(2):
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.load(resp)
                    return data if isinstance(data, list) else [data]
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return []
                last_err = e
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_err = e
        raise ConnectionError(f"Lyrics server unreachable: {last_err}")

    def fetch(self, title: str, artist: str, duration: float | None) -> SongLyrics:
        key = hashlib.sha1(f"{title}|{artist}|{round(duration or 0)}".encode()).hexdigest()
        cache_file = self.cache_dir / f"{key}.json"
        if cache_file.exists():
            records = json.loads(cache_file.read_text(encoding="utf-8"))
            return build_song(records, title, artist, duration)
        try:
            core, main_artist = core_title(title, artist), primary_artist(artist)
            records = self._get("search", {"track_name": core, "artist_name": main_artist})
            if not any(is_match(r, title, artist) for r in records):
                records += self._get("search", {"q": f"{core} {main_artist}"})
        except ConnectionError as e:
            return SongLyrics("error", message=str(e))
        keep = ("id", "trackName", "artistName", "albumName", "duration", "instrumental",
                "plainLyrics", "syncedLyrics", "lyricsfile")
        records = [{k: r.get(k) for k in keep} for r in records if is_match(r, title, artist)]
        if records:
            cache_file.write_text(json.dumps(records), encoding="utf-8")
        return build_song(records, title, artist, duration)

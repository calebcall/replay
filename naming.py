"""Conservative, metadata-free identities for Replay's mounted libraries."""

import re
import unicodedata

VIDEO = frozenset(
    ".mkv .webm .mp4 .m4v .mov .3gp .3g2 .f4v .avi .divx .ts .m2ts .mts "
    ".mpg .mpeg .wmv .asf .flv .ogv .ogm".split()
)
TAG = re.compile(
    r"(?i)[({\[](?:(?:tmdb|tvdb)(?:id)?[-=]\d+|(?:imdb(?:id)?[-=])?tt\d{7,10})[)}\]]"
)
YEAR = re.compile(r"(?<![^\W_])(?:19|20)\d{2}(?![^\W_])")
EXTRA = re.compile(
    r"(?i)(?:^|[ ._-])(?:trailers?|samples?|featurettes?|extras?|deleted scenes?|behind the scenes|interviews?|outtakes?|bloopers?)$"
)
SEPARATOR = r"[ ._-]*"
LABEL = r"(?:season|series|serie|seria|série|séria|staffel|saison|temporada|stagione|sæson|kausi|säsong|seizoen|seasong|sezon|sezona|sezóna|sezonul|시즌|シーズン|сезон|s)"
SEASON = re.compile(rf"(?i)(?<![^\W_]){LABEL}{SEPARATOR}(\d{{1,4}})(?![^\W_])")
REVERSED = re.compile(rf"(?i)^(\d{{1,4}})(?:st|nd|rd|th)?[ ._-]+{LABEL}\b")
EP = r"e(?:p(?:isode)?)?"
COORD = re.compile(
    rf"(?i)(?<![^\W_])s(?:eason)?{SEPARATOR}(\d{{1,4}}){SEPARATOR}(?:{EP}|x{SEPARATOR}e?){SEPARATOR}(\d+)"
)
CROSS = re.compile(r"(?i)(?<![^\W_])(\d{1,4})xe?(\d+)")
ONLY = re.compile(rf"(?i)(?<![^\W_]){EP}{SEPARATOR}(\d+)")
DATE = re.compile(
    r"(?<!\d)(?:\d{4}[-._ ]\d{1,2}[-._ ]\d{1,2}|\d{1,2}[-._ ]\d{1,2}[-._ ]\d{4})(?!\d)"
)
TECH = re.compile(
    r"(?i)(?:^|[ ._\[-])(?:\d{3,4}[pi]|web[ .-]?dl|webrip|blu[ .-]?ray|hdtv|x26[45]|h\.?26[45]|hevc|av1|aac|ddp|dts|flac|opus)\b"
)
RANGE = re.compile(r"(?i)^[ ._]*(?:[-+&][ ._]*(?:s\d+)?(?:e|x)?|e|x)\d+(?![\da-z])")
NUMBER = re.compile(r"(?i)(?:^|[ ._-])(\d{1,5})(?:v\d+)?(?=$|[ ._\[-])")


def normalize(title):
    return "".join(
        c for c in unicodedata.normalize("NFKD", title).casefold() if c.isalnum()
    )


def title_year(text):
    text = TAG.sub(" ", text)
    # The last year distinguishes numeric titles like Blade Runner 2049 (2017).
    for match in reversed(list(YEAR.finditer(text))):
        title = normalize(text[: match.start()])
        if title:
            return title, int(match[0])
    return normalize(text), None


def season_folder(name):
    name = unicodedata.normalize("NFC", name)
    if re.fullmatch(r"\d{1,4}", name):
        return int(name)
    match = SEASON.search(name) or REVERSED.match(name)
    return int(match[1]) if match else None


def show_folder(name):
    """Keep a qualified title and offer a bare alias for regional editions."""
    name = TAG.sub(" ", name)
    pack = SEASON.search(name)
    season = None
    if pack and normalize(name[: pack.start()]):
        name = name[: pack.start()]
        season = int(pack[1])
    title, year = title_year(name)
    regional = re.search(
        r"(?i)\s*[\[(](?:us|uk|au|ca|nz|fr|de|es|it|jp|kr|br|qc|usa|aus)[\])]\s*(?:[\[(]?\d{4}[\])]?)?\s*$",
        name,
    )
    alias = normalize(name[: regional.start()]) if regional else None
    return title, alias, season, year


def numbered(stem, season):
    """Weak numbers need an explicit season, except compact and dash forms."""
    text = TECH.split(stem, 1)[0].rstrip(" ._-")
    if re.search(r"\d\s*[-+&]\s*\d|\d\.\d(?:$|\s)", text):
        # Only a leading 2-03 is a season/episode pair.
        dash = re.match(r"^(\d)-(\d{2})(?=$|[ ._])", text)
        if not dash:
            return
        return dash[1], dash[2], dash
    bracket = re.search(r"\[(\d{1,5})\]", text)
    compact = re.search(r"(?:^|[._])(\d{3})(?=$|[ ._-])", text)
    hit = bracket or compact or NUMBER.search(text)
    if not hit or YEAR.fullmatch(hit[1]):
        return
    digits = hit[1]
    if hit is compact and (season is None or season == int(digits[0])):
        season = int(digits[0])
        digits = digits[1:]
    return season, digits, hit


def episode(stem, season=None):
    """Return (season, episode, title prefix), or None when unsafe to schedule."""
    stem = TAG.sub(" ", stem)
    matches = list(COORD.finditer(stem))
    matches.extend(
        [
            m
            for m in CROSS.finditer(stem)
            if len(m[1]) < 3
            and m[0].lower() not in {"3x2", "4x3", "16x9", "16x10", "21x9"}
        ]
    )
    if matches:
        if len(matches) != 1:
            return
        hit = matches[0]
        season, digits = hit.groups()
    elif DATE.search(stem) or CROSS.search(stem):
        return
    elif hit := ONLY.search(stem):
        digits = hit[1]
    else:
        parsed = numbered(stem, season)
        if not parsed:
            return
        season, digits, hit = parsed
    tail = TECH.split(stem[hit.end() :], 1)[0]
    # A spaced title separator can introduce an episode title that is a year.
    if re.match(r"^ +[-] +(?:19|20)\d{2}\b", tail):
        tail = tail.lstrip(" -")
    if (
        not season
        or not int(season)
        or len(digits) > 5
        or not int(digits)
        or RANGE.match(tail)
        or ONLY.search(tail)
    ):
        return
    return int(season), int(digits), title_year(stem[: hit.start()])

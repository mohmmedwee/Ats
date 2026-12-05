"""Arabic dialect identification from a transcript.

A fast lexical classifier: each dialect has marker words that are common in speech and
rare elsewhere (Egyptian "عايز", Levantine "هلق", Gulf "وايد", Maghrebi "بزاف" ...).
Markers shared by several dialects split their weight. It needs no model call, so it
runs on every caller turn; it is a heuristic, and short or formal utterances come
back "msa" or "unknown". A trained classifier can replace `detect` behind the same
interface.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# dialect key -> (label, locale used for voices and recognition)
DIALECTS: dict[str, tuple[str, str]] = {
    "saudi": ("Saudi Arabic", "ar-SA"),
    "gulf": ("Gulf Arabic", "ar-AE"),
    "egyptian": ("Egyptian Arabic", "ar-EG"),
    "levantine": ("Levantine Arabic", "ar-JO"),
    "iraqi": ("Iraqi Arabic", "ar-IQ"),
    "maghrebi": ("Maghrebi Arabic (Darija)", "ar-MA"),
    "msa": ("Modern Standard Arabic", "ar-SA"),
}

_MARKERS: dict[str, tuple[str, ...]] = {
    "وش": ("saudi",),
    "ايش": ("saudi", "levantine"),
    "ابغى": ("saudi",),
    "ابغي": ("saudi",),
    "تبغى": ("saudi",),
    "مره": ("saudi",),
    "كذا": ("saudi", "gulf"),
    "حيل": ("saudi",),
    "الحين": ("saudi", "gulf"),
    "زين": ("saudi", "gulf", "iraqi"),
    "يعطيك": ("saudi", "gulf"),
    "ودي": ("saudi", "gulf"),
    "تبي": ("gulf", "saudi"),
    "ابي": ("gulf", "saudi"),
    "وايد": ("gulf",),
    "عيل": ("gulf",),
    "يالس": ("gulf",),
    "الياي": ("gulf",),
    "ياي": ("gulf",),
    "بغيت": ("gulf", "maghrebi"),
    "شلون": ("gulf", "iraqi"),
    "شلونك": ("gulf", "iraqi"),
    "اشلون": ("gulf", "iraqi"),
    "عايز": ("egyptian",),
    "عايزه": ("egyptian",),
    "عاوز": ("egyptian",),
    "ازاي": ("egyptian",),
    "ازيك": ("egyptian",),
    "دلوقتي": ("egyptian",),
    "دلوقت": ("egyptian",),
    "كده": ("egyptian",),
    "اوي": ("egyptian",),
    "خالص": ("egyptian",),
    "بتاع": ("egyptian",),
    "بتاعي": ("egyptian",),
    "النهارده": ("egyptian",),
    "امتى": ("egyptian",),
    "حاجه": ("egyptian",),
    "مش": ("egyptian", "levantine"),
    "فين": ("egyptian", "maghrebi"),
    "ده": ("egyptian",),
    "هلق": ("levantine",),
    "هلا": ("gulf", "saudi", "levantine"),
    "هلأ": ("levantine",),
    "كتير": ("levantine",),
    "بدي": ("levantine",),
    "بدك": ("levantine",),
    "منيح": ("levantine",),
    "هيك": ("levantine",),
    "ليش": ("levantine", "gulf", "saudi"),
    "لسا": ("levantine", "egyptian"),
    "هون": ("levantine",),
    "شو": ("levantine", "gulf"),
    "اكو": ("iraqi",),
    "ماكو": ("iraqi",),
    "هوايه": ("iraqi",),
    "هسه": ("iraqi",),
    "شكو": ("iraqi",),
    "شنو": ("iraqi", "maghrebi", "gulf"),
    "خوش": ("iraqi",),
    "اريد": ("iraqi", "msa"),
    "بزاف": ("maghrebi",),
    "واش": ("maghrebi",),
    "ديال": ("maghrebi",),
    "ديالي": ("maghrebi",),
    "دابا": ("maghrebi",),
    "كيفاش": ("maghrebi",),
    "علاش": ("maghrebi",),
    "مزيان": ("maghrebi",),
    "واخا": ("maghrebi",),
    "لاباس": ("maghrebi",),
    "سوف": ("msa",),
    "لماذا": ("msa",),
    "ماذا": ("msa",),
    "الذي": ("msa",),
    "التي": ("msa",),
    "ليس": ("msa",),
    "لكن": ("msa",),
    "حيث": ("msa",),
    "اود": ("msa",),
    "هل": ("msa",),
}

_DIACRITICS = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u0640]")
_WORD = re.compile(r"[\u0621-\u064a\u0660-\u0669\u067e\u0686\u06a4\u06af]+")
_PREFIXES = ("و", "ف", "ب")


def normalize(text: str) -> str:
    text = _DIACRITICS.sub("", text)
    text = re.sub(r"[\u0622\u0623\u0625\u0671]", "ا", text)
    text = text.replace("ى", "ي").replace("ة", "ه").replace("گ", "ك").replace("چ", "ك")
    return text


@dataclass
class DialectGuess:
    dialect: str  # a key of DIALECTS, or "unknown"
    confidence: float
    scores: dict[str, float] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return DIALECTS.get(self.dialect, ("Unknown", ""))[0]

    @property
    def locale(self) -> str | None:
        return DIALECTS[self.dialect][1] if self.dialect in DIALECTS else None

    def as_dict(self) -> dict[str, object]:
        return {
            "dialect": self.dialect,
            "label": self.label,
            "locale": self.locale,
            "confidence": round(self.confidence, 2),
        }


def detect(text: str) -> DialectGuess:
    raw = text
    text = normalize(text)
    words = _WORD.findall(text)
    if not words:
        return DialectGuess("unknown", 0.0)
    scores: dict[str, float] = {}
    for w in words:
        dialects = _MARKERS.get(w)
        if dialects is None and len(w) > 3 and w[0] in _PREFIXES:
            dialects = _MARKERS.get(w[1:])
        if dialects is None:
            continue
        for d in dialects:
            scores[d] = scores.get(d, 0.0) + 1.0 / len(dialects)
    # Letters that only some dialects write.
    if "گ" in raw or "چ" in raw:
        for d in ("iraqi", "gulf"):
            scores[d] = scores.get(d, 0.0) + 0.5
    if not scores:
        return DialectGuess("unknown", 0.0)
    total = sum(scores.values())
    best = max(scores, key=lambda d: scores[d])
    # Confidence grows with the share of evidence and with how much evidence there is.
    confidence = (scores[best] / total) * min(1.0, 0.5 + 0.25 * scores[best])
    return DialectGuess(best, confidence, {k: round(v, 2) for k, v in scores.items()})

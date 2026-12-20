from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class VisaResult:
    status: str  # yes | likely | no | unknown
    confidence: float
    evidence: list[str] = field(default_factory=list)
    visa_type: str | None = None
    known_sponsor: bool = False


def _compile(phrases) -> list[tuple[str, re.Pattern]]:
    # Word boundaries (and no leading hyphen) so "us citizen" doesn't match inside "non-us citizens".
    return [(p.lower(), re.compile(rf"(?<![\w-]){re.escape(p.lower())}(?!\w)")) for p in phrases or []]


class VisaDetector:
    def __init__(self, patterns: dict, sponsor_lookup=None):
        self.positive = _compile(patterns.get("positive_universal"))
        self.negative = _compile(patterns.get("negative"))
        self.negative_by_country = {c: _compile(v) for c, v in (patterns.get("negative_by_country") or {}).items()}
        self.by_country = {c: _compile(v) for c, v in (patterns.get("by_country") or {}).items()}
        self.default_sponsored = set(patterns.get("employer_sponsored_by_default", []))
        self.sponsor_lookup = sponsor_lookup or (lambda company: set())

    def detect(self, text: str, country: str | None, company: str = "") -> VisaResult:
        low = " ".join(text.lower().split())
        negative_rules = self.negative + self.negative_by_country.get(country, [])
        negatives = [p for p, rx in negative_rules if rx.search(low)]
        if negatives:
            return VisaResult("no", 0.95, [f"negative: {p}" for p in negatives[:3]])

        evidence: list[str] = []
        visa_type = None
        hits = [p for p, rx in self.positive if rx.search(low)]
        evidence += [f"keyword: {p}" for p in hits]
        country_hits: list[tuple[str, str]] = [
            (code, p) for code, rules in self.by_country.items() if country in (None, code)
            for p, rx in rules if rx.search(low)
        ]
        if country is None:
            # Location unknown: a country-specific visa name is still a signal, but count it once so
            # reposted JDs mentioning several countries' visas don't inflate confidence.
            country_hits = country_hits[:1]
        for code, phrase in country_hits:
            hits.append(phrase)
            evidence.append(f"visa type ({code}): {phrase}")
            visa_type = visa_type or phrase

        sponsor_countries = self.sponsor_lookup(company) if company else set()
        known = bool(country and country in sponsor_countries)
        if known:
            # A sponsor licence means the company *can* sponsor, not that this role will, so "likely".
            evidence.append(f"official sponsor register ({country})")

        confidence = 0.0
        if hits:
            confidence = min(0.5 + 0.15 * len(hits), 0.95)
        if known:
            confidence = max(confidence, 0.6) + (0.15 if hits else 0.0)
        if country in self.default_sponsored:
            evidence.append(f"employer-sponsored work visa is standard in {country}")
            confidence = max(confidence, 0.6)
        confidence = round(min(confidence, 0.97), 2)

        if hits:
            return VisaResult("yes", confidence, evidence, visa_type, known)
        if confidence > 0:
            return VisaResult("likely", confidence, evidence, visa_type, known)
        return VisaResult("unknown", 0.2, evidence, None, known)

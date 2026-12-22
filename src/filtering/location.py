from __future__ import annotations

import re

COUNTRIES: dict[str, list[str]] = {
    "IN": ["india", "bengaluru", "bangalore", "hyderabad", "pune", "chennai", "mumbai", "gurgaon", "gurugram",
           "noida", "new delhi", "delhi", "kolkata", "ahmedabad", "kochi", "trivandrum", "coimbatore"],
    "GB": ["united kingdom", "uk", "england", "scotland", "wales", "northern ireland", "great britain", "london",
           "manchester", "edinburgh", "glasgow", "birmingham", "bristol", "cambridge", "oxford", "leeds", "belfast"],
    "IE": ["ireland", "dublin", "cork", "galway", "limerick"],
    "US": ["united states", "usa", "u.s.", "new york", "san francisco", "seattle", "austin", "boston", "chicago",
           "los angeles", "denver", "atlanta", "washington dc", "mountain view", "palo alto", "san jose"],
    "CA": ["canada", "toronto", "vancouver", "montreal", "ottawa", "calgary", "waterloo"],
    "DE": ["germany", "deutschland", "berlin", "munich", "münchen", "hamburg", "frankfurt", "cologne", "köln",
           "stuttgart", "düsseldorf", "dusseldorf", "leipzig"],
    "NL": ["netherlands", "the netherlands", "holland", "amsterdam", "rotterdam", "utrecht", "eindhoven", "the hague"],
    "FR": ["france", "paris", "lyon", "toulouse", "nantes", "sophia antipolis"],
    "CH": ["switzerland", "zurich", "zürich", "geneva", "genève", "basel", "lausanne", "bern", "zug"],
    "LU": ["luxembourg"],
    "BE": ["belgium", "brussels", "antwerp", "ghent"],
    "ES": ["spain", "madrid", "barcelona", "valencia", "málaga", "malaga"],
    "PT": ["portugal", "lisbon", "lisboa", "porto"],
    "IT": ["italy", "milan", "milano", "rome", "turin"],
    "AT": ["austria", "vienna", "wien"],
    "SE": ["sweden", "stockholm", "gothenburg", "malmö"],
    "DK": ["denmark", "copenhagen"],
    "NO": ["norway", "oslo"],
    "FI": ["finland", "helsinki"],
    "PL": ["poland", "warsaw", "kraków", "krakow", "wroclaw", "wrocław", "gdansk"],
    "LT": ["lithuania", "vilnius", "kaunas"],
    "MT": ["malta", "valletta", "sliema", "st julian"],
    "CY": ["cyprus", "limassol", "nicosia", "larnaca"],
    "CZ": ["czech republic", "czechia", "prague"],
    "EE": ["estonia", "tallinn"],
    "AE": ["united arab emirates", "uae", "dubai", "abu dhabi", "sharjah"],
    "SA": ["saudi arabia", "ksa", "riyadh", "jeddah", "dammam", "khobar", "neom"],
    "QA": ["qatar", "doha"],
    "KW": ["kuwait"],
    "OM": ["oman", "muscat"],
    "BH": ["bahrain", "manama"],
    "SG": ["singapore"],
    "MY": ["malaysia", "kuala lumpur", "penang", "cyberjaya"],
    "JP": ["japan", "tokyo", "osaka", "kyoto", "fukuoka"],
    "HK": ["hong kong"],
    "AU": ["australia", "sydney", "melbourne", "brisbane", "perth", "adelaide", "canberra"],
    "NZ": ["new zealand", "auckland", "wellington"],
}

US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
    "OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)
CA_PROVINCES = {"ON", "BC", "QC", "AB", "MB", "NS", "SK", "NB", "NL", "PE"}

_ALIASES = sorted(
    ((alias, code) for code, aliases in COUNTRIES.items() for alias in aliases),
    key=lambda pair: -len(pair[0]),
)
_REMOTE = re.compile(r"\b(remote|anywhere|work from home|wfh|distributed)\b", re.I)


def detect_country(location: str) -> str | None:
    if not location:
        return None
    parts = [p.strip() for p in location.split(",") if p.strip()]
    if parts:
        last = parts[-1]
        if last.upper() in {"US", "USA"}:
            return "US"
        if len(parts) >= 2 and len(last) == 2 and last.isupper():
            if last in US_STATES:
                return "US"
            if last in CA_PROVINCES:
                return "CA"
            if last in COUNTRIES:
                return last
    text = f" {location.lower()} "
    for alias, code in _ALIASES:
        if re.search(rf"(?<![\w]){re.escape(alias)}(?![\w])", text):
            return code
    return None


def is_remote(location: str, title: str = "") -> bool:
    return bool(_REMOTE.search(f"{location} {title}"))

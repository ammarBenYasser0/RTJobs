"""Formatting utilities for source and query labels."""

import urllib.parse

LINKEDIN_GEO_MAP = {
    "106155005": "Egypt",
    "100459316": "Saudi Arabia",
    "91000007": "EMEA",
    "102713980": "United Arab Emirates",
    "103644278": "United States",
    "102890719": "Netherlands",
    "101165590": "United Kingdom",
    "101282230": "Germany",
    "105072130": "Poland",
    "105149562": "Canada",
    "104305776": "Australia",
}

SOURCE_NAMES = {
    "linkedin": "LinkedIn",
    "wuzzuf": "Wuzzuf",
    "indeed": "Indeed",
    "workable": "Workable",
    "tanqeeb": "Tanqeeb",
    "naukrigulf": "NaukriGulf",
}


def format_label(
    source: str,
    url: str = "",
    extra: dict | None = None,
    query_name: str = "",
) -> str:
    """Format human-readable label e.g. 'LinkedIn (Saudi Arabia)', 'Tanqeeb (Egypt)'."""
    source_name = SOURCE_NAMES.get((source or "").lower(), (source or "").capitalize() or "Job")

    name = query_name or (extra.get("query_name") if isinstance(extra, dict) else "")
    if name and str(name).strip():
        return str(name).strip()

    if not url:
        if extra and isinstance(extra, dict) and extra.get("location"):
            return f"{source_name} ({extra['location']})"
        return source_name

    try:
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        loc = None

        if "location" in params and params["location"][0].strip():
            loc = params["location"][0].strip()
        elif "geoId" in params and params["geoId"][0].strip():
            geo_id = params["geoId"][0].strip()
            loc = LINKEDIN_GEO_MAP.get(geo_id, geo_id)
        elif "l" in params and params["l"][0].strip():
            loc = params["l"][0].strip()
        elif parsed.netloc.startswith(("sa.", "saudi.")):
            loc = "Saudi Arabia"
        elif parsed.netloc.startswith(("eg.", "egypt.")):
            loc = "Egypt"
        elif "workable.com" in parsed.netloc:
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] == "search":
                loc = parts[1].replace("-", " ").title()

        kw = None
        if "keywords" in params and params["keywords"][0].strip():
            kw = params["keywords"][0].strip()
        elif "q" in params and params["q"][0].strip():
            kw = params["q"][0].strip()

        details = []
        if loc:
            if loc.lower() == "emea":
                details.append("EMEA")
            elif loc.lower() == "uae":
                details.append("UAE")
            elif loc.lower() == "usa":
                details.append("USA")
            else:
                details.append(loc.title())
        elif extra and isinstance(extra, dict) and extra.get("location"):
            details.append(str(extra["location"]).title())

        if kw and not loc:
            clean_kw = kw.replace("developer", "").replace("Developer", "").strip()
            details.append(clean_kw.title() if clean_kw else kw.title())

        if details:
            return f"{source_name} ({', '.join(details)})"
        return source_name
    except Exception:
        return source_name

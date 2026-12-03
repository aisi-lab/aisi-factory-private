"""Read the public studio price lists without authenticated service calls."""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import re
from html import unescape
from urllib.request import urlopen

RUNWAY = "https://docs.dev.runwayml.com/guides/pricing/"
SETUP = "https://docs.dev.runwayml.com/guides/setup/"
RESOLVE = "https://www.blackmagicdesign.com/products/davinciresolve"


def fetch_studio_tariffs():
    documents = {}
    checksums = {}
    for url in (RUNWAY, SETUP, RESOLVE):
        with urlopen(url, timeout=15) as response:
            if response.geturl() != url:
                raise ValueError("Unexpected tariff page redirect")
            data = response.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError("Tariff page exceeds size limit")
        checksums[url] = hashlib.sha256(data).hexdigest()
        html = data.decode("utf-8")
        html = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", " ", html, flags=re.I | re.S)
        documents[url] = " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())

    def read(url, pattern):
        match = re.search(pattern, documents[url], re.I)
        if not match:
            raise ValueError(f"Could not verify price on {url}: {pattern}")
        return Decimal(match[1])

    rates = {
        name: read(RUNWAY, rf"\b{re.escape(name)}\s+(\d+(?:\.\d+)?) credits per second")
        for name in ("gen4_turbo", "gen4.5", "veo3.1 (audio)")
    }
    credit = read(RUNWAY, r"\$(\d+\.\d+) per credit")
    voice = read(RUNWAY, r"eleven_v4\s+.*?then (\d+) credits per 1,000 characters")
    first_payment = read(SETUP, r"minimum payment of \$(\d+)")
    studio = read(RESOLVE, r"DaVinci Resolve Studio Buy Online Now \$(\d+)")
    if not re.search(r"DaVinci Resolve Free Download Now", documents[RESOLVE], re.I):
        raise ValueError("Could not verify free Resolve edition")
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "sources_sha256": checksums,
        "video_usd_per_second": {name: str(rate * credit) for name, rate in rates.items()},
        "eleven_v4_usd_per_1000_chars": str(voice * credit),
        "runway_initial_credit_purchase_usd": str(first_payment),
        "resolve_free_usd": "0",
        "resolve_studio_usd": str(studio),
    }


def studio_quote(tariffs, draft, final, editor):
    rates = tariffs["video_usd_per_second"]
    draft_cost = Decimal(rates[draft]) * 60
    final_cost = Decimal(rates[final]) * 20
    voice = Decimal(tariffs["eleven_v4_usd_per_1000_chars"]) * 2
    total = draft_cost + final_cost + voice
    license_cost = tariffs["resolve_free_usd" if editor == "free" else "resolve_studio_usd"]
    return (
        f"Черновики Runway {draft}: 20 с × 3 попытки = ${draft_cost:.2f}.\n"
        f"Финал Runway {final}: 20 с × 1 попытка = ${final_cost:.2f}.\n"
        f"Озвучка Eleven v4: 2 × 1000 символов = ${voice:.2f}.\n"
        f"**Расход API на ролик: ${total:.2f}.** "
        f"Минимальное первое пополнение: ${tariffs['runway_initial_credit_purchase_usd']}. "
        f"DaVinci Resolve {editor}: лицензия ${license_cost}. "
        "Сценарий сметы: 40 с собственной съёмки и 20 с генерации. "
        "Работа людей, оборудование, музыка и налоги не оценены.\n"
    )

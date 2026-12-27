"""Earliest eligible trading dates. A ticker is not an issuer identifier.

Add a rule only for a documented new security. Long trading gaps, price jumps,
and disagreements between feeds alone are not evidence of a different issuer.
"""

# Use exchange trade dates. Where a filing only bounds the possible start,
# keep the conservative bound in the label and never create a bar for that day.
LISTINGS = {
    "AACI": (
        "2026-03-27",
        "Armada Acquisition Corp. III (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2092897/000119312526108609/d109662d8k.htm",
    ),
    "AACIU": (
        "2026-02-18",
        "Armada Acquisition Corp. III (units)",
        "https://www.sec.gov/Archives/edgar/data/2092897/000119312526064395/d55550dex992.htm",
    ),
    "AACIW": (
        "2026-03-27",
        "Armada Acquisition Corp. III (warrants)",
        "https://www.sec.gov/Archives/edgar/data/2092897/000119312526108609/d109662d8k.htm",
    ),
    "AIB": (
        "2026-03-17",
        "AIB Data Centers Inc. (formerly BlockchAIn Digital Infrastructure)",
        "https://www.sec.gov/Archives/edgar/data/2070542/000121390026120619/R7.htm",
    ),
    "AKTS": (
        "2026-01-09",
        "Aktis Oncology, Inc.",
        "https://investors.aktisoncology.com/shareholder-services/investor-faqs",
    ),
    "ARTC": (
        "2026-02-27",
        "Art Technology Acquisition Corp. (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2086545/000121390026019947/ea027820802ex99-1_art.htm",
    ),
    "BRKH": (
        "2026-07-14",
        "Burtech Acquisition Corp II (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2098707/000121390026077285/ea029770701ex99-1.htm",
    ),
    "BRKHU": (
        "2026-05-22",
        "Burtech Acquisition Corp II (units)",
        "https://www.sec.gov/Archives/edgar/data/2098707/000121390026061109/ea029210001ex99-1.htm",
    ),
    "BRKHW": (
        "2026-07-14",
        "Burtech Acquisition Corp II (warrants)",
        "https://www.sec.gov/Archives/edgar/data/2098707/000121390026077285/ea029770701ex99-1.htm",
    ),
    "BSP": (
        "2026-07-01",
        "Bending Spoons S.p.A.",
        "https://www.nasdaq.com/press-release/bending-spoons-spa-announces-closing-initial-public-offering-2026-07-02",
    ),
    "CLBR": (
        "2026-03-27",
        "Colombier Acquisition Corp. III (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2091024/000121390026034101/ea028302001ex99-1_colomb3.htm",
    ),
    "CRCL": (
        "2025-06-05",
        "Circle Internet Group, Inc.",
        "https://www.circle.com/pressroom/circle-announces-pricing-of-upsized-initial-public-offering",
    ),
    "HYAC": (
        "2026-11-09",
        "Haymaker Acquisition Corp V (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2111838/000119312526453840/d168770dex991.htm",
    ),
    "HYAC.U": (
        "2026-09-17",
        "Haymaker Acquisition Corp V (units)",
        "https://www.sec.gov/Archives/edgar/data/2111838/000119312526398119/d176853dex991.htm",
    ),
    "LFTO": (
        "2026-06-04",
        "Liftoff Mobile, Inc.",
        "https://www.sec.gov/Archives/edgar/data/1850351/000162828026073522/lfto-20260930.htm",
    ),
    "MNTN": (
        "2025-05-22",
        "MNTN, Inc.",
        "https://ir.mountain.com/news/news-details/2025/MNTN-Reports-Strong-Second-Quarter-2025-Results/default.aspx",
    ),
    "MSGR": (
        "2026-10-21",
        "MSG Rangers Corp. (includes when-issued trading)",
        "https://www.sec.gov/Archives/edgar/data/1636519/000119312526409143/d126791dex991.htm",
    ),
    "MTAL": (
        "2026-04-14",
        "Metals Acquisition Corp. II (earliest announced separation)",
        "https://www.sec.gov/Archives/edgar/data/2107724/000121390026041519/ea028553101ex99-1.htm",
    ),
    "PBLS": (
        "2026-06-10",
        "Parabilis Medicines, Inc.",
        "https://www.sec.gov/Archives/edgar/data/1657677/000119312526264521/pbls_fwp.htm",
    ),
    "RNA": (
        "2026-02-27",
        "Atrium Therapeutics, Inc.",
        "https://www.sec.gov/Archives/edgar/data/2093101/000119312526083227/d87849d8k.htm",
    ),
    "SATS": (
        "2026-10-20",
        "Strive, Inc. (Series A preferred)",
        "https://www.sec.gov/Archives/edgar/data/1920406/000095010326015849/dp255260_ex9901.htm",
    ),
    "SHOT": (
        "2026-07-17",
        "RMG ML Sports Holdings (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2104879/000121390026077565/ea029775801ex99-1.htm",
    ),
    "SONN": (
        "2026-11-12",
        "Southern Company (2026 corporate units, prospectus lower bound)",
        "https://www.sec.gov/Archives/edgar/data/92122/000009212226000080/so2026equityunitsfinalpros.htm",
    ),
    "SPCX": (
        "2026-06-12",
        "Space Exploration Technologies Corp.",
        "https://www.sec.gov/Archives/edgar/data/1181412/000162828026042466/spaceexplorationtechnologi.htm",
    ),
    "TP": (
        "2026-08-07",
        "Ticketplus Ltd.",
        "https://www.sec.gov/Archives/edgar/data/2104296/000121390026087325/ea030123601ex99-2.htm",
    ),
    "TREO": (
        "2026-08-20",
        "Tactical Resources Corp.",
        "https://www.sec.gov/Archives/edgar/data/2041208/000121390026129842/ea031543301ex99-2.htm",
    ),
    "TWLVU": (
        "2025-12-12",
        "Twelve Seas Investment Company III (units)",
        "https://www.sec.gov/Archives/edgar/data/2052243/000121390025121719/ea026964701ex99-2_twelve3.htm",
    ),
    "VIDA": (
        "2026-05-15",
        "VIDA Global Inc.",
        "https://www.nasdaq.com/press-release/vida-announces-closing-initial-public-offering-2026-05-18",
    ),
}


def first_trade(symbol):
    return LISTINGS.get(symbol, ("0001-01-01",))[0]


def valid_identity(key, day):
    return key.startswith("i:") or day >= first_trade(key[2:])


def install_boundaries(db):
    db.execute("""CREATE TEMP TABLE IF NOT EXISTS listing_dates(
        symbol VARCHAR PRIMARY KEY, start_et DATE NOT NULL, issuer VARCHAR, evidence VARCHAR)""")
    db.executemany(
        "INSERT OR IGNORE INTO listing_dates VALUES (?, ?, ?, ?)",
        [(code, *info) for code, info in LISTINGS.items()],
    )

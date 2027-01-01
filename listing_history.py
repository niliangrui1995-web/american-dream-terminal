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
    "ALOVU": (
        "2026-01-22",
        "Aldabra 4 Liquidity Opportunity Vehicle, Inc. (units)",
        "https://www.sec.gov/Archives/edgar/data/2083989/000110465926007008/tm263969d1_ex99-2.htm",
    ),
    "ANTA": (
        "2025-05-14",
        "Antalpha Platform Holding Company (ordinary shares)",
        "https://www.sec.gov/Archives/edgar/data/2044255/000121390026043573/ea0285064-20f_antalpha_htm.xml",
    ),
    "ARTC": (
        "2026-02-27",
        "Art Technology Acquisition Corp. (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2086545/000121390026019947/ea027820802ex99-1_art.htm",
    ),
    # Mint became Axonex AI in 2026. The former Axonics (CIK 1603756)
    # was a different issuer. Retain the continuous MIMI to AXNX history.
    # https://www.sec.gov/Archives/edgar/data/1998560/000121390026129252/ea0315368-424b3_axonex.htm
    "AXNX": (
        "2025-01-10",
        "Axonex AI Group Limited (formerly Mint Incorporation Limited, MIMI)",
        "https://www.sec.gov/Archives/edgar/data/1998560/000121390025002942/ea022736502ex99-2_mintinc.htm",
    ),
    "AZUL": (
        "2026-06-01",
        "Azul S.A. (post-restructuring ADS representing two common shares, US relisting)",
        "https://www.sec.gov/Archives/edgar/data/1432364/000129281426003370/azul20260515_f1a.htm",
    ),
    "BFRG": (
        "2023-02-14",
        "BullFrog AI Holdings, Inc. (common stock)",
        "https://ir.bullfrogai.com/news-events/press-releases/detail/8/bullfrog-ai-announces-closing-of-8-4-million-initial-public-offering",
    ),
    "BLZRU": (
        "2025-09-10",
        "Trailblazer Acquisition Corp. (units)",
        "https://www.sec.gov/Archives/edgar/data/2075310/000121390025086901/ea025692201ex99-2_trailbla.htm",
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
    "CHRD": (
        "2020-11-20",
        "Oasis Petroleum Inc. (new common stock, now Chord Energy)",
        "https://www.sec.gov/Archives/edgar/data/1486159/000148615920000115/oasemergencereleasefil.htm",
    ),
    "CIGL": (
        "2025-04-22",
        "Concorde International Group Ltd (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2001794/000121390025033795/ea0238904-424b4_concorde.htm",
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
    "DFNS": (
        "2020-07-22",
        "T3 Defense Inc. (Brilliant Acquisition Corp. / Nukkleus, BRLI / NUKK)",
        "https://www.sec.gov/Archives/edgar/data/1787518/000121390025041141/ea0232132-10kt_nukkleus.htm",
    ),
    "DFTX": (
        "2020-03-03",
        "Mind Medicine (MindMed) Inc. (post-takeover listing bound, MMED / MNMD)",
        "https://www.sec.gov/Archives/edgar/data/1813814/000110465921137909/tm2132761d1_ex99-2.htm",
    ),
    "ETOR": (
        "2025-05-14",
        "eToro Group Ltd. (Class A)",
        "https://investors.etoro.com/news-releases/news-release-details/etoro-announces-pricing-upsized-initial-public-offering",
    ),
    "FACT": (
        "2024-12-20",
        "FACT II Acquisition Corp. (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2028935/000121390024108628/ea022472801ex99-1_fact2acq.htm",
    ),
    "FCDH": (
        "2023-09-28",
        "Forcendra Holding Limited (formerly VS Media Holdings, VSME)",
        "https://www.sec.gov/Archives/edgar/data/1951294/000149315226019820/form20-f.htm",
    ),
    "FIGXU": (
        "2025-06-27",
        "FIGX Capital Acquisition Corp. (units)",
        "https://www.sec.gov/Archives/edgar/data/2059033/000121390025059852/ea024758901ex99-2_figxcap.htm",
    ),
    "GLOO": (
        "2025-11-19",
        "Gloo Holdings, Inc. (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2069785/000119312526241959/gloo_ars_2026.pdf#page=54",
    ),
    "GMM": (
        "2023-10-10",
        "Global Mofy Metaverse Limited (now Global Mofy AI Limited)",
        "https://www.sec.gov/Archives/edgar/data/1913749/000101376223003547/ea186681ex99-1_globalmofy.htm",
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
    "HYAC.W": (
        "2026-11-09",
        "Haymaker Acquisition Corp V (warrants)",
        "https://www.sec.gov/Archives/edgar/data/2111838/000119312526453840/d168770dex991.htm",
    ),
    # Former IPXX/IPXXW became USAR/USARW in March 2025. The new issuer
    # previously traded as BCCQ. Bound each instrument independently.
    # https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2025-127
    # https://www.sec.gov/Archives/edgar/data/2128045/000121390026131940/ea0316181-8k_inflection.htm
    "IPXX": (
        "2026-08-03",
        "Inflection Point Mach X Bleichroeder Corp. (Class A, formerly BCCQ)",
        "https://www.sec.gov/Archives/edgar/data/2128045/000121390026083983/ea029995701ex99-1.htm",
    ),
    "IPXXU": (
        "2026-07-07",
        "Inflection Point Mach X Bleichroeder Corp. (units, formerly BCCQU)",
        "https://www.sec.gov/Archives/edgar/data/2128045/000121390026076443/ea029730601ex99-2.htm",
    ),
    "IPXXW": (
        "2026-08-03",
        "Inflection Point Mach X Bleichroeder Corp. (warrants, formerly BCCQW)",
        "https://www.sec.gov/Archives/edgar/data/2128045/000121390026083983/ea029995701ex99-1.htm",
    ),
    "ITG": (
        "2026-07-01",
        "ITG, Inc. (Class A)",
        "https://www.nasdaq.com/press-release/itg-inc-announces-pricing-initial-public-offering-2026-06-30",
    ),
    "JAGU": (
        "2026-02-10",
        "Jaguar Uranium Corp. (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2039273/000121390026069330/ea029501401ex99-1.htm",
    ),
    "JONEU": (
        "2026-07-14",
        "Jones Ventures INTL Acquisition1 Corp (units)",
        "https://www.sec.gov/Archives/edgar/data/2129056/000121390026079747/ea029805901ex99-2.htm",
    ),
    "LFTO": (
        "2026-06-04",
        "Liftoff Mobile, Inc.",
        "https://www.sec.gov/Archives/edgar/data/1850351/000162828026073522/lfto-20260930.htm",
    ),
    "LIME": (
        "2026-07-01",
        "Neutron Holdings, Inc. (Lime)",
        "https://www.sec.gov/Archives/edgar/data/1543151/000154315126000041/uber-20260930.htm",
    ),
    "LX": (
        "2017-12-21",
        "LexinFintech Holdings Ltd. (ADS)",
        "https://www.sec.gov/Archives/edgar/data/1708259/000156459021021320/lx-20f_20201231.htm",
    ),
    "MCGAU": (
        "2025-06-27",
        "Yorkville Acquisition Corp. (units, formerly YORKU)",
        "https://www.sec.gov/Archives/edgar/data/2064658/000121390025059672/ea024743801ex99-2_york.htm",
    ),
    "MFP": (
        "2026-06-26",
        "Midera Food Processing, Inc. (including when-issued MFPVV)",
        "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-426",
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
    "NACB": (
        "2026-12-09",
        "National Capital Bancorp, Inc. (formerly private ODNB Financial Corp.)",
        "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-912",
    ),
    "NHP": (
        "2026-04-22",
        "National Healthcare Properties, Inc. (Class A listing)",
        "https://www.sec.gov/Archives/edgar/data/1561032/000114036126048354/ny20087632x2_424b5.htm",
    ),
    # All old common stock was cancelled. The listing date refers to the new issue.
    # https://www.sec.gov/Archives/edgar/data/1532286/000121390026025721/ea0280259-8k_nineenergy.htm
    "NINE": (
        "2026-03-31",
        "Nine Energy Service, Inc. (new common stock after reorganization)",
        "https://www.sec.gov/Archives/edgar/data/1532286/000121390026034390/ea028350601ex99-1.htm",
    ),
    "NMRA": (
        "2023-09-15",
        "Neumora Therapeutics, Inc.",
        "https://ir.neumoratx.com/static-files/d08c50ad-53ae-46f6-afb1-f897de7586af#page=89",
    ),
    # NYSE suspended the previous CUSIP on June 1. NVRI WI was a separate
    # when-issued market until regular trading in the new common stock began.
    # https://www.sec.gov/Archives/edgar/data/45876/000087666126000489/ruleprovisionnotice.htm
    "NVRI": (
        "2026-06-02",
        "Enviri Corporation (formerly Enviri II Corporation)",
        "https://www.sec.gov/Archives/edgar/data/2104052/000119312526251752/d258410dex991.htm",
    ),
    "OBK": (
        "2018-05-09",
        "Origin Bancorp, Inc. (formerly OBNK)",
        "https://www.sec.gov/Archives/edgar/data/1516912/000151691218000021/a3312018obnkquarterlyrepor.htm",
    ),
    "OPI": (
        "2026-06-18",
        "Office Properties Income Trust (new common shares after reorganization)",
        "https://www.sec.gov/Archives/edgar/data/1456772/000110465926075159/tm2618043d1_8a12b.htm",
    ),
    "OSPRU": (
        "2026-07-01",
        "Osprey Acquisition Corp. III (units)",
        "https://www.sec.gov/Archives/edgar/data/2113481/000121390026075986/ea029661901ex99-1.htm",
    ),
    # On August 7, 2026 BNZI took over the ticker formerly used by Paramount.
    # https://www.sec.gov/Archives/edgar/data/1826011/000149315226052424/form10-q.htm
    "PARA": (
        "2021-02-12",
        "Parabolic Technologies, Inc. (7GC / Banzai, VII / BNZI)",
        "https://www.sec.gov/Archives/edgar/data/1826011/000121390022017486/f10k2021_7gcandco.htm",
    ),
    "PBLS": (
        "2026-06-10",
        "Parabilis Medicines, Inc.",
        "https://www.sec.gov/Archives/edgar/data/1657677/000119312526264521/pbls_fwp.htm",
    ),
    "PFAI": (
        "2025-04-22",
        "Pinnacle Food Group Limited (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2032755/000121390025034700/ea0239319-6k_pinnacle.htm",
    ),
    "PMEC": (
        "2023-10-10",
        "Primech Holdings Ltd. (ordinary shares)",
        "https://www.sec.gov/Archives/edgar/data/1891944/000121390024088052/ea0210787-f1_primech.htm",
    ),
    "QUCY": (
        "2021-11-05",
        "Quantum Cyber N.V. (formerly Mainz Biomed N.V., MYNZ)",
        "https://www.sec.gov/Archives/edgar/data/1874252/000121390021058634/ea150506ex99-1_mainzbiomed.htm",
    ),
    "REA": (
        "2026-05-06",
        "Rare Earths Americas, Inc.",
        "https://www.sec.gov/Archives/edgar/data/2095743/000119312526405487/rea_inc_fy25_ars_-_9.28.pdf#page=7",
    ),
    "RML": (
        "2026-09-09",
        "Resolution Minerals Limited (US depositary shares)",
        "https://www.sec.gov/Archives/edgar/data/2102907/000121390026104896/ea030681401ex99-1.htm",
    ),
    "RNA": (
        "2026-02-27",
        "Atrium Therapeutics, Inc.",
        "https://www.sec.gov/Archives/edgar/data/2093101/000119312526083227/d87849d8k.htm",
    ),
    "RNAZ": (
        "2021-07-09",
        "TransCode Therapeutics, Inc.",
        "https://www.sec.gov/Archives/edgar/data/1829635/000110465921139116/R7.htm",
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
    "SNTG": (
        "2021-07-09",
        "Sentage Holdings Inc.",
        "https://www.sec.gov/Archives/edgar/data/1810467/000121390021036840/ea144201ex99-2_sentage.htm",
    ),
    "SONN": (
        "2026-11-12",
        "Southern Company (2026 corporate units, prospectus lower bound)",
        "https://www.sec.gov/Archives/edgar/data/92122/000009212226000080/so2026equityunitsfinalpros.htm",
    ),
    "SORNU": (
        "2026-01-07",
        "Soren Acquisition Corp. (units)",
        "https://www.sec.gov/Archives/edgar/data/2086263/000121390026002637/ea027224501ex99-2_soren.htm",
    ),
    "SPCX": (
        "2026-06-12",
        "Space Exploration Technologies Corp.",
        "https://www.sec.gov/Archives/edgar/data/1181412/000162828026042466/spaceexplorationtechnologi.htm",
    ),
    "TCGX": (
        "2026-08-05",
        "TCGX Acquisition Corp. (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2137965/000119312526338268/d178859dex992.htm",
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
    "VNTG": (
        "2025-06-12",
        "Vantage Corp (Class A)",
        "https://www.sec.gov/Archives/edgar/data/2027160/000164117225015122/ex99-2.htm",
    ),
    "VRM": (
        "2025-02-20",
        "Vroom, Inc. (new common stock, post-reorganization)",
        "https://www.sec.gov/Archives/edgar/data/1580864/000095017025037265/R23.htm",
    ),
    "WOLF": (
        "2025-09-29",
        "Wolfspeed, Inc. (new common stock issued under reorganization plan)",
        "https://www.sec.gov/Archives/edgar/data/895419/000119312525223057/d69265d8k.htm",
    ),
    "WW": (
        "2025-06-24",
        "WW International, Inc. (new equity, emergence date bound, Nasdaq relisted July 3)",
        "https://www.sec.gov/Archives/edgar/data/105319/000119312526197180/d195539dars.pdf#page=48",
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

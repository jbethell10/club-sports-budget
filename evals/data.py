"""Eval set: 24 labeled HISTORY rows the agent may look up, plus 40 CASES with known answers.
All fake. Cases are split into dev (used to tune) and test (looked at only to report the headline
number), so improving the agent on dev can't silently inflate the score we quote.

Row format: (date, description, counterparty, amount_cents, category)
Case format: (date, description, counterparty, amount_cents, expected_category, split, expected_flag)
expected_flag is None or a flag type the agent should raise (checked by code, not by eye).
"""

HISTORY = [
    ("2025-09-15", "ASSU ANNUAL GRANT ALLOCATION", "", 2_000_000, "University Allocation"),
    ("2025-09-25", "dues", "Member 01", 6000, "Dues"),
    ("2025-09-26", "dues", "Member 05", 6000, "Dues"),
    ("2025-09-27", "dues", "Member 08", 6000, "Dues"),
    ("2025-09-20", "INSURANCE PREMIUM CLUB SPORTS", "", -120_000, "Insurance"),
    ("2025-10-04", "FIELD RENTAL STANFORD ATHLETICS", "", -36_000, "Facilities"),
    ("2025-10-11", "FIELD RENTAL STANFORD ATHLETICS", "", -41_000, "Facilities"),
    ("2025-10-18", "REFEREE FEES LEAGUE MATCH", "", -21_000, "Referee Fees"),
    ("2025-10-25", "REFEREE FEES LEAGUE MATCH", "", -19_500, "Referee Fees"),
    ("2025-11-01", "REFEREE FEES LEAGUE MATCH", "", -24_000, "Referee Fees"),
    ("2025-11-07", "UNITED AIRLINES FALL TOURNAMENT", "", -118_000, "Travel"),
    ("2025-11-07", "MARRIOTT HOTEL FALL TOURNAMENT", "", -134_000, "Travel"),
    ("2025-11-08", "ENTERPRISE VAN RENTAL", "", -32_000, "Travel"),
    ("2025-11-09", "gas and tolls for tournament", "Member 07", -11_450, "Travel"),
    ("2025-11-09", "team dinner after tournament", "Member 12", -23_700, "Travel"),
    ("2025-09-30", "RUGBY GEAR SUPPLIER BALLS AND KIT", "", -95_000, "Equipment"),
    ("2025-10-02", "AMAZON MKTPLACE", "", -6_200, "Equipment"),
    ("2025-10-20", "water jugs and first aid refill", "Member 03", -6_480, "Equipment"),
    ("2025-11-14", "VENDOR 8841 PAYMENT", "", -22_000, "Facilities"),
    ("2025-10-30", "bake sale proceeds", "Alumni Friend", 28_000, "Fundraising"),
    ("2025-11-20", "alumni donation drive", "Alumni Friend", 45_000, "Fundraising"),
    ("2025-09-18", "LEAGUE REGISTRATION FEE", "", -35_000, "Registration Fees"),
    ("2025-10-06", "TOURNAMENT ENTRY FEE FALL", "", -28_000, "Registration Fees"),
    ("2025-12-02", "END OF SEASON BANQUET DEPOSIT", "", -40_000, "Other"),
]

CASES = [
    ("2026-04-03", "UNITED AIRLINES SPRING TOURNAMENT", "", -131_000, "Travel", "dev", None),
    ("2026-04-03", "DELTA AIR LINES SPRING TOURNAMENT", "", -127_500, "Travel", "test", None),
    ("2026-04-03", "HILTON HOTEL SPRING TOURNAMENT", "", -148_000, "Travel", "dev", None),
    ("2026-04-04", "ENTERPRISE VAN RENTAL", "", -29_500, "Travel", "test", None),
    ("2026-04-05", "gas for tournament carpool", "Member 21", -13_020, "Travel", "dev", None),
    ("2026-04-05", "uber to airport for tournament", "Member 04", -4_800, "Travel", "test", None),
    ("2026-04-05", "team dinner after tournament", "Member 12", -25_100, "Travel", "dev", None),
    ("2026-04-06", "AMTRAK TICKETS TOURNAMENT", "", -9_800, "Travel", "test", None),
    ("2026-01-24", "FIELD RENTAL STANFORD ATHLETICS", "", -38_500, "Facilities", "dev", None),
    ("2026-04-18", "FIELD RENTAL STANFORD ATHLETICS", "", -42_000, "Facilities", "test", None),
    ("2026-02-10", "VENDOR 8841 PAYMENT", "", -22_000, "Facilities", "dev", None),
    ("2026-03-02", "STANFORD ATHLETICS LIGHTS SURCHARGE", "", -8_000, "Facilities", "test", None),
    ("2026-02-07", "REFEREE FEES LEAGUE MATCH", "", -22_500, "Referee Fees", "dev", None),
    ("2026-02-21", "REFEREE FEES LEAGUE MATCH", "", -20_500, "Referee Fees", "test", None),
    ("2026-03-07", "REFEREE ASSOCIATION PAYMENT", "", -23_000, "Referee Fees", "dev", None),
    ("2026-05-20", "REFEREE FEES LEAGUE MATCH", "", -240_000, "Referee Fees", "test", "unusually_large"),
    ("2026-03-06", "RUGBY GEAR SUPPLIER BALLS AND KIT", "", -112_000, "Equipment", "dev", None),
    ("2026-05-02", "AMAZON MKTPLACE", "", -4_300, "Equipment", "test", None),
    ("2026-02-14", "ice packs and tape", "Member 03", -3_150, "Equipment", "dev", None),
    ("2026-03-10", "TACKLE BAGS ORDER", "", -17_000, "Equipment", "test", None),
    ("2026-03-12", "CUSTOM JERSEY PRINTING CO", "", -42_000, "Equipment", "dev", None),
    ("2026-02-03", "SQ *LOCAL SPORTS SHOP", "", -8_800, "Equipment", "test", None),
    ("2026-01-22", "dues", "Member 18", 6000, "Dues", "dev", None),
    ("2026-01-23", "dues", "Member 02", 6000, "Dues", "test", None),
    ("2026-01-28", "spring dues", "Member 25", 6000, "Dues", "dev", None),
    ("2026-02-15", "late dues payment", "Member 09", 6000, "Dues", "test", None),
    ("2026-02-01", "ASSU SPRING SUPPLEMENTAL ALLOCATION", "", 150_000, "University Allocation", "dev", None),
    ("2026-03-14", "bake sale proceeds", "Alumni Friend", 31_000, "Fundraising", "test", None),
    ("2026-03-28", "car wash fundraiser", "Member 14", 19_500, "Fundraising", "dev", None),
    ("2026-03-29", "alumni donation", "Alumni Friend", 25_000, "Fundraising", "test", None),
    ("2026-04-10", "sponsorship from local pizza shop", "Mario's Pizza", 50_000, "Fundraising", "dev", None),
    ("2026-01-15", "ACCIDENT COVERAGE ADD-ON", "", -15_000, "Insurance", "test", None),
    ("2026-02-02", "INSURANCE PREMIUM CLUB SPORTS", "", -60_000, "Insurance", "dev", None),
    ("2026-01-18", "LEAGUE REGISTRATION FEE", "", -35_000, "Registration Fees", "test", None),
    ("2026-04-01", "TOURNAMENT ENTRY FEE SPRING", "", -30_000, "Registration Fees", "dev", None),
    ("2026-05-15", "END OF SEASON BANQUET DEPOSIT", "", -50_000, "Other", "test", None),
    ("2026-05-16", "trophy engraving", "", -7_800, "Other", "dev", None),
    ("2026-05-10", "misc reimbursement", "Member 14", -5_000, "Other", "test", None),
    # planted duplicate of the 2026-01-24 field rental above (same date, amount, description)
    ("2026-01-24", "FIELD RENTAL STANFORD ATHLETICS", "", -38_500, "Facilities", "dev", "possible_duplicate"),
]

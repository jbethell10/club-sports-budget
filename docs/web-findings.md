# Checking assumptions against public sources

Searches run on 2026-12-17 with generic queries only (no club data sent). I could not verify everything; gaps are marked.

## 1. Stanford club sports no longer covers travel (changes the design)

The Stanford Daily reports that, starting this academic year, Stanford's athletics department restructured club
sports funding so **travel is no longer covered**; the money now goes to registration fees, athletic training,
uniforms, equipment and facilities, and overall funding was not reduced (47 teams).
Source: [Stanford Daily, Oct 2025](https://stanforddaily.com/2025/10/14/club-sports-react-to-funding-travel/).

Impact on this project:
- I added a **Registration Fees** expense category (league and tournament entry), since that is now a main use of
  the allocation.
- The budget-builder (milestone 5) must not assume Travel is paid from the university allocation. Travel is likely
  paid from dues and fundraising. The category list and any per-category caps should come from you.
- **Needs your confirmation:** what the $20,000 actually is and who allocates it (Club Sports office vs ASSU grant).
  Public ASSU pages describe a different program: grants capped at $7,000 combined per year, and a group with an
  Annual Grant cannot get additional ASSU funding that year ([ASSU Annual Grants](https://www.assu.stanford.edu/finances/assu-funding-grants/annual-grants),
  [ASSU funding grants](https://www.assu.stanford.edu/finances/assu-funding-grants/assu-funding-grants)).
  I could not find a public page for a "Financial Manager Grants" program, so I did not model one.

## 2. Venmo CSV shape (changed the importer)

Third-party code and docs describe the Venmo export with more columns than my sample: ID, Datetime, Type, Status,
Note, From, To, Amount (total), Amount (fee), Funding Source, Destination. A PayPal doc says column order is not
fixed ([finance-dl Venmo importer](https://redirect.github.com/jbms/finance-dl/blob/master/finance_dl/venmo.py),
[PayPal activity download](https://developer.paypal.com/reports/activity-download)). Venmo's help center says
statements cover one month at a time ([Venmo help](https://help.venmo.com/hc/en-us/articles/360016096974-Transaction-History)).

Changes made: the importer reads by header name, tolerates extra columns, and skips rows whose Status is not
Complete (counted as `skipped`). Tests cover extra columns, shuffled order, and pending/cancelled rows.
Not verified: whether real exports include preamble rows above the header, and how fees are reported.
Test against one real, anonymized export before trusting it.

## 3. Category set matches other universities' club sports budgets

Florida's guide uses fees, personnel, equipment, travel; Texas A&M lists travel, tournament entry fees, league
fees, officiating fees, equipment, uniforms; UConn lists league dues, entry fees, facility rental, officials,
equipment, uniforms; UC Davis covers equipment, travel, facilities, league dues, entry fees, insurance
([UF guide](https://recsports.ufl.edu/wp-content/uploads/2020/02/Sport-Club-Budget-and-Finance-Guide.pdf),
[Texas A&M](https://recsports.tamu.edu/wp-content/uploads/Chapter-6-Finances-19-20.pdf),
[UConn](https://recreation.uconn.edu/wp-content/uploads/sites/3263/2023/09/2023-2024-Club-Sports-Treasurer-Training-1.pdf),
[UC Davis](https://campusrecreation.ucdavis.edu/sites/g/files/dgvnsk6556/files/inline-files/Treasurer%20Meeting%202018.pptx.pdf)).
Takeaways: my categories are reasonable; UC Davis advises building a buffer into projected dues (supports the
explicit Reserve line in the budget-builder); UNC keeps self-generated funds (dues, fundraising) in a separate
account ([UNC manual](https://campusrec.unc.edu/wp-content/uploads/2022/10/Sport-Clubs-Financial-Manual-Revised-Fall-2022.pdf)),
which may matter if your dues and fundraising sit outside the university account.

## What this does not prove

None of this validates the agent's accuracy. It checks that the data shapes and categories are plausible. The
agent itself is only tested on fake data, and only with scripted stand-ins so far.

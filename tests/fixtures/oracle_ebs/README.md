# Synthetic Oracle EBS R12 extract (MVP fixture)

This folder stands in for an Oracle E-Business Suite system during the MVP. It holds CSV extracts of the EBS base tables listed in [docs/architecture.md §4a.4](../../../docs/architecture.md), shaped as ADF would land them in the raw zone. Everything is fictional: companies, people, banks, BICs, tax IDs and account numbers are all generated.

The data is mostly clean. A known set of data-quality problems is injected on purpose, and every one is listed in [`expected_issues.json`](expected_issues.json) with the keys of the affected rows. That file is the golden answer key for the profiler, dedupe and data-quality recommenders (§4b.3 "Evals").

## Regenerate

```bash
python tests/fixtures/oracle_ebs/generate.py                       # defaults: seed 42, 150 customers, 80 suppliers, 300 items
python tests/fixtures/oracle_ebs/generate.py --seed 7 --customers 2000 --suppliers 800 --items 5000 --out /tmp/ebs_big
```

Standard library only. The same seed always gives the same files, so the committed CSVs and answer key stay in step with the script.

## Tables

| Object | Tables |
|---|---|
| Customer | `HZ_PARTIES`, `HZ_CUST_ACCOUNTS`, `HZ_PARTY_SITES`, `HZ_LOCATIONS`, `HZ_CUST_ACCT_SITES_ALL`, `HZ_CUST_SITE_USES_ALL` |
| Supplier | `AP_SUPPLIERS`, `AP_SUPPLIER_SITES_ALL`, `AP_SUPPLIER_CONTACTS` (supplier parties are also in `HZ_PARTIES`, as in R12) |
| Bank details | `IBY_EXT_BANK_ACCOUNTS`, `IBY_ACCOUNT_OWNERS` (account → owning party), `CE_BANK_BRANCHES_V` (bank, branch number / routing, BIC) |
| Material | `MTL_SYSTEM_ITEMS_B`, `MTL_SYSTEM_ITEMS_TL` (US and D languages), `MTL_ITEM_CATEGORIES`, `MTL_CATEGORIES_B`, `MTL_UNITS_OF_MEASURE`, `MTL_UOM_CONVERSIONS` (`INVENTORY_ITEM_ID = 0` is a standard conversion), `MTL_PARAMETERS` |

Each table carries the subset of real R12 columns the MVP needs. `IBY_ACCOUNT_OWNERS`, `CE_BANK_BRANCHES_V` and `MTL_CATEGORIES_B` are not in the §4a.4 list, but they are needed to join bank accounts to owners, validate BICs and routing numbers, and turn categories into material groups.

Reference values (also in `expected_issues.json` → `reference`):

- **Operating units** (`ORG_ID`): 101 US, 102 UK, 103 EU.
- **Inventory orgs**: 100 `MST` (item master), 201 `CHI` Chicago, 202 `MAN` Manchester, 203 `FRA` Frankfurt. These map to S/4 plants.
- **Payment terms** (`TERMS_ID` / `PAYMENT_TERM_ID`): 10001 Net 30, 10002 Net 45, 10003 Net 60, 10004 Immediate.
- **Tax IDs**: US and CA in `HZ_PARTIES.JGZZ_FISCAL_CODE`, EU and UK VAT numbers in `HZ_PARTIES.TAX_REFERENCE`. On suppliers, `NUM_1099` (US) or `VAT_REGISTRATION_NUM`.

## Injected issues

| ID | What the agent should catch | Expected action |
|---|---|---|
| BP-DUP-01 | Same customer twice: same tax ID, name and address written differently | Merge |
| BP-DUP-02 | Likely duplicate: name typo, no tax ID on one side, same address | Review queue |
| BP-DUP-03 | Three-way customer duplicate cluster | Merge cluster |
| BP-DUP-04 | Supplier set up twice with the same tax ID | Merge, check bank accounts |
| BP-CV-01 | Same HZ party is both customer and supplier | One BP, two roles |
| BP-CV-02 | Same legal entity as customer and supplier on two different parties | Merge to one BP, two roles |
| BANK-01 | IBAN fails mod-97 check | Reject bank detail |
| BANK-02 | IBAN country differs from the account country | Reject bank detail |
| BANK-03 | No account number and no IBAN | Reject bank detail |
| BANK-04 | Same IBAN on two unrelated suppliers | Block both for review |
| BANK-05 | IBAN with spaces / lower case | Fix |
| BANK-06 | Malformed BIC on a bank branch | Fix or reject |
| BANK-07 | US routing number fails the ABA checksum | Reject |
| BANK-08 | Supplier's only bank account is end-dated | Don't migrate it, flag |
| ADDR-01..04 | Country as a name, missing or malformed postal code, US address without state | Fix or reject |
| TAX-01 | Tax ID in an invalid format for its country | Reject the tax number |
| NAME-01 | Names needing trim / case clean-up | Fix |
| EMAIL-01 | Invalid contact email | Drop and flag |
| STATUS-01/02 | Inactive customers, end-dated suppliers | Exclude from scope |
| REF-01/02 | Account site pointing to a missing party site; supplier with no pay site | Reject / flag |
| MAT-DUP-01 | Same part under several item numbers with differently worded descriptions | Review queue, merge |
| MAT-DUP-02 | Item numbers that differ only by case and a trailing space | Merge |
| UOM-01 | Primary UoM code not defined (`Ea`, `EACH`, `PC`) | Value-map |
| UOM-02 | Legacy synonym `PCS` used next to `EA` | Map both to one S/4 unit |
| UOM-03 | Primary UoM differs between master and child org | Use master UoM, convert |
| UOM-04 | Item in Case (`CS`) with no conversion to its base unit | Reject until case size is known |
| UOM-05 | Weight UoM written as `kg`, `Kg`, `LBS` | Value-map |
| MAT-Q-01..06 | Missing description, zero/negative weight, unmapped item type `ZZ_MISC`, obsolete items, no category, description over 40 characters | Various (see key) |
| MAT-REF-01/02 | Item in a child org but not in the master org; missing US translation row | Reject / flag |

`expected_issues.json` also lists **`not_duplicates`**: look-alike records the agent must *not* merge (similar names in different countries with different tax IDs, one party with two customer accounts, and parts such as `BOLT HEX M10X50` vs `M10X60`). These measure false positives in dedupe.

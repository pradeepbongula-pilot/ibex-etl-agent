#!/usr/bin/env python3
"""Generate a synthetic Oracle E-Business Suite (R12) extract for the MVP.

The output stands in for what ADF would land in the raw zone after reading the
EBS base tables listed in docs/architecture.md section 4a.4: Business Partners
(customers and suppliers) and Materials (items). No Oracle system is needed.

The data is clean by default, and then a known set of data-quality problems is
injected on purpose. Every injected problem is written to ``expected_issues.json``
with the keys of the affected rows, so the file works as a golden answer key for
the profiler, dedupe and data-quality recommenders (architecture section 4b.3).

Everything is fictional: company names, people, banks, BICs, tax IDs and
account numbers are generated. Output is deterministic for a given ``--seed``.

Usage:
    python tests/fixtures/oracle_ebs/generate.py            # defaults
    python tests/fixtures/oracle_ebs/generate.py --seed 7 --customers 500

Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import itertools
import json
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------

# country -> cities (city, state/province, postal prefix), currency, operating unit
COUNTRIES = {
    "US": dict(cities=[("Chicago", "IL", "606"), ("Houston", "TX", "770"), ("Atlanta", "GA", "303"),
                       ("Columbus", "OH", "432"), ("Denver", "CO", "802"), ("Phoenix", "AZ", "850")],
               currency="USD", org_id=101, suffixes=["Inc", "LLC", "Corp"], weight=40),
    "CA": dict(cities=[("Toronto", "ON", "M5V"), ("Calgary", "AB", "T2P"), ("Montreal", "QC", "H3B")],
               currency="CAD", org_id=101, suffixes=["Inc", "Ltd"], weight=8),
    "GB": dict(cities=[("London", None, "EC1A"), ("Manchester", None, "M1"), ("Birmingham", None, "B1"),
                       ("Leeds", None, "LS1")],
               currency="GBP", org_id=102, suffixes=["Ltd", "plc"], weight=20),
    "DE": dict(cities=[("Frankfurt am Main", None, "603"), ("Munich", None, "803"), ("Hamburg", None, "203"),
                       ("Stuttgart", None, "701")],
               currency="EUR", org_id=103, suffixes=["GmbH", "AG"], weight=18),
    "FR": dict(cities=[("Paris", None, "750"), ("Lyon", None, "690")],
               currency="EUR", org_id=103, suffixes=["SA", "SARL"], weight=7),
    "NL": dict(cities=[("Amsterdam", None, "10"), ("Rotterdam", None, "30")],
               currency="EUR", org_id=103, suffixes=["B.V."], weight=7),
}
COUNTRY_NAMES = {"US": "United States", "CA": "Canada", "GB": "United Kingdom", "DE": "Germany",
                 "FR": "France", "NL": "Netherlands"}
OPERATING_UNITS = {101: "Ibex US Operations", 102: "Ibex UK Operations", 103: "Ibex EU Operations"}

NAME_ROOTS = ["Acme", "Apex", "Summit", "Northwind", "Bluewater", "Ironclad", "Redwood", "Silverline",
              "Granite", "Keystone", "Pioneer", "Horizon", "Vertex", "Cobalt", "Meridian", "Crescent",
              "Falcon", "Harbor", "Lakeside", "Orion", "Pinnacle", "Quantum", "Riverside", "Sterling",
              "Titan", "Unity", "Vanguard", "Westfield", "Zenith", "Atlas", "Beacon", "Cascade", "Delta",
              "Evergreen", "Frontier", "Gateway", "Highland", "Liberty", "Monarch", "Nova", "Oakridge",
              "Prairie", "Sentinel", "Trident", "Valley", "Windsor", "Brightwater", "Copperfield"]
INDUSTRIES = ["Industrial Supply", "Logistics", "Manufacturing", "Packaging", "Chemicals", "Engineering",
              "Electronics", "Foods", "Metals", "Plastics", "Automotive", "Pharma", "Textiles", "Energy",
              "Construction", "Medical Devices", "Paper", "Tooling"]
FIRST_NAMES = ["Alex", "Sam", "Jordan", "Taylor", "Morgan", "Casey", "Jamie", "Robin", "Chris", "Pat",
               "Dana", "Lee", "Kim", "Avery", "Quinn", "Riley", "Sasha", "Noor", "Mika", "Elena"]
LAST_NAMES = ["Smith", "Meyer", "Dubois", "Jansen", "Patel", "Garcia", "Brown", "Schmidt", "Martin",
              "de Vries", "Wilson", "Fischer", "Bernard", "Clark", "Wagner", "Lambert", "Hughes", "Visser"]
STREETS = {
    "US": ["Industrial Pkwy", "Commerce Dr", "Market St", "Lakeview Ave", "Harbor Blvd", "Oak St"],
    "CA": ["King St W", "Bay St", "Centre St", "Rue Sherbrooke"],
    "GB": ["Mill Lane", "High Street", "Station Road", "Victoria Street", "Canal Street"],
    "DE": ["Hauptstraße", "Industriestraße", "Bahnhofstraße", "Mainzer Landstraße", "Gewerbering"],
    "FR": ["Rue de la République", "Avenue Jean Jaurès", "Boulevard Voltaire", "Rue du Commerce"],
    "NL": ["Keizersgracht", "Industrieweg", "Stationsplein", "Havenstraat"],
}
# Fictional banks with well-formed BICs (bank code, country, location).
BANKS = {
    "US": [("First Lakeshore Bank", "FLSB", "US", "44"), ("Prairie National Bank", "PRNB", "US", "6S")],
    "CA": [("Northern Maple Bank", "NMPB", "CA", "T2")],
    "GB": [("Thames Mercantile Bank", "THMB", "GB", "2L"), ("Pennine Savings Bank", "PNSB", "GB", "22")],
    "DE": [("Rheinland Handelsbank", "RHHB", "DE", "FF"), ("Bayerische Gewerbebank", "BYGB", "DE", "MM")],
    "FR": [("Banque du Rhône", "BDRH", "FR", "PP")],
    "NL": [("Polder Handelsbank", "PLDH", "NL", "2A")],
}
TERMS = {10001: "Net 30", 10002: "Net 45", 10003: "Net 60", 10004: "Immediate"}

# Inventory organisations (MTL_PARAMETERS). The agent must map these to S/4 plants.
INV_ORGS = [
    # id, code, master id, country, cost method (1=Standard, 2=Average)
    (100, "MST", 100, "US", 1),
    (201, "CHI", 100, "US", 1),
    (202, "MAN", 100, "GB", 2),
    (203, "FRA", 100, "DE", 1),
]
MASTER_ORG = 100

# (UNIT_OF_MEASURE, UOM_CODE, UOM_CLASS, BASE_UOM_FLAG, DESCRIPTION, standard conversion rate or None)
UOMS = [
    ("Each", "EA", "Quantity", "Y", "Each", 1),
    ("Pieces", "PCS", "Quantity", "N", "Pieces (legacy synonym of Each)", 1),
    ("Dozen", "DZ", "Quantity", "N", "Dozen", 12),
    ("Pair", "PR", "Quantity", "N", "Pair", 2),
    ("Box", "BX", "Quantity", "N", "Box (quantity is item-specific)", None),
    ("Case", "CS", "Quantity", "N", "Case (quantity is item-specific)", None),
    ("Roll", "RL", "Quantity", "N", "Roll (quantity is item-specific)", None),
    ("Meter", "M", "Length", "Y", "Meter", 1),
    ("Centimeter", "CM", "Length", "N", "Centimeter", 0.01),
    ("Foot", "FT", "Length", "N", "Foot", 0.3048),
    ("Kilogram", "KG", "Weight", "Y", "Kilogram", 1),
    ("Gram", "G", "Weight", "N", "Gram", 0.001),
    ("Pound", "LB", "Weight", "N", "Pound", 0.45359237),
    ("Liter", "L", "Volume", "Y", "Liter", 1),
    ("Milliliter", "ML", "Volume", "N", "Milliliter", 0.001),
    ("Gallon", "GAL", "Volume", "N", "US Gallon", 3.78541),
]
UOM_NAME = {u[1]: u[0] for u in UOMS}

# ---------------------------------------------------------------------------
# Column layouts (subset of the real R12 columns that the MVP needs)
# ---------------------------------------------------------------------------

COLUMNS = {
    "HZ_PARTIES": ["PARTY_ID", "PARTY_NUMBER", "PARTY_NAME", "PARTY_TYPE", "JGZZ_FISCAL_CODE",
                   "TAX_REFERENCE", "DUNS_NUMBER_C", "ADDRESS1", "CITY", "POSTAL_CODE", "STATE", "COUNTRY",
                   "EMAIL_ADDRESS", "PRIMARY_PHONE_NUMBER", "STATUS", "CREATED_BY_MODULE",
                   "CREATION_DATE", "LAST_UPDATE_DATE"],
    "HZ_CUST_ACCOUNTS": ["CUST_ACCOUNT_ID", "PARTY_ID", "ACCOUNT_NUMBER", "ACCOUNT_NAME", "STATUS",
                         "CUSTOMER_TYPE", "CUSTOMER_CLASS_CODE", "PAYMENT_TERM_ID", "CREATION_DATE",
                         "LAST_UPDATE_DATE"],
    "HZ_LOCATIONS": ["LOCATION_ID", "ADDRESS1", "ADDRESS2", "CITY", "POSTAL_CODE", "STATE", "PROVINCE",
                     "COUNTRY", "CREATION_DATE", "LAST_UPDATE_DATE"],
    "HZ_PARTY_SITES": ["PARTY_SITE_ID", "PARTY_ID", "LOCATION_ID", "PARTY_SITE_NUMBER",
                       "IDENTIFYING_ADDRESS_FLAG", "STATUS", "CREATION_DATE"],
    "HZ_CUST_ACCT_SITES_ALL": ["CUST_ACCT_SITE_ID", "CUST_ACCOUNT_ID", "PARTY_SITE_ID", "ORG_ID", "STATUS",
                               "BILL_TO_FLAG", "SHIP_TO_FLAG", "CREATION_DATE"],
    "HZ_CUST_SITE_USES_ALL": ["SITE_USE_ID", "CUST_ACCT_SITE_ID", "SITE_USE_CODE", "PRIMARY_FLAG",
                              "LOCATION", "STATUS", "ORG_ID", "PAYMENT_TERM_ID", "CREATION_DATE"],
    "AP_SUPPLIERS": ["VENDOR_ID", "SEGMENT1", "VENDOR_NAME", "VENDOR_NAME_ALT", "PARTY_ID",
                     "VENDOR_TYPE_LOOKUP_CODE", "NUM_1099", "VAT_REGISTRATION_NUM", "ENABLED_FLAG",
                     "START_DATE_ACTIVE", "END_DATE_ACTIVE", "TERMS_ID", "INVOICE_CURRENCY_CODE",
                     "PAYMENT_CURRENCY_CODE", "CREATION_DATE", "LAST_UPDATE_DATE"],
    "AP_SUPPLIER_SITES_ALL": ["VENDOR_SITE_ID", "VENDOR_ID", "VENDOR_SITE_CODE", "ORG_ID", "ADDRESS_LINE1",
                              "CITY", "STATE", "ZIP", "COUNTRY", "LOCATION_ID", "PARTY_SITE_ID",
                              "PURCHASING_SITE_FLAG", "PAY_SITE_FLAG", "INACTIVE_DATE", "CREATION_DATE"],
    "AP_SUPPLIER_CONTACTS": ["VENDOR_CONTACT_ID", "VENDOR_SITE_ID", "FIRST_NAME", "LAST_NAME",
                             "EMAIL_ADDRESS", "PHONE", "INACTIVE_DATE", "CREATION_DATE"],
    "CE_BANK_BRANCHES_V": ["BRANCH_PARTY_ID", "BANK_PARTY_ID", "BANK_NAME", "BANK_NUMBER",
                           "BANK_BRANCH_NAME", "BRANCH_NUMBER", "EFT_SWIFT_CODE", "BANK_HOME_COUNTRY"],
    "IBY_EXT_BANK_ACCOUNTS": ["EXT_BANK_ACCOUNT_ID", "BANK_ID", "BRANCH_ID", "COUNTRY_CODE",
                              "BANK_ACCOUNT_NAME", "BANK_ACCOUNT_NUM", "IBAN", "CURRENCY_CODE", "START_DATE",
                              "END_DATE", "CREATION_DATE"],
    "IBY_ACCOUNT_OWNERS": ["ACCOUNT_OWNER_ID", "EXT_BANK_ACCOUNT_ID", "ACCOUNT_OWNER_PARTY_ID",
                           "PRIMARY_FLAG", "END_DATE"],
    "MTL_PARAMETERS": ["ORGANIZATION_ID", "ORGANIZATION_CODE", "MASTER_ORGANIZATION_ID",
                       "PRIMARY_COST_METHOD", "CALENDAR_CODE"],
    "MTL_UNITS_OF_MEASURE": ["UNIT_OF_MEASURE", "UOM_CODE", "UOM_CLASS", "BASE_UOM_FLAG", "DESCRIPTION",
                             "DISABLE_DATE"],
    "MTL_UOM_CONVERSIONS": ["UNIT_OF_MEASURE", "UOM_CODE", "UOM_CLASS", "INVENTORY_ITEM_ID",
                            "CONVERSION_RATE", "DEFAULT_CONVERSION_FLAG", "DISABLE_DATE"],
    "MTL_CATEGORIES_B": ["CATEGORY_ID", "STRUCTURE_ID", "SEGMENT1", "SEGMENT2", "DESCRIPTION", "ENABLED_FLAG"],
    "MTL_SYSTEM_ITEMS_B": ["INVENTORY_ITEM_ID", "ORGANIZATION_ID", "SEGMENT1", "DESCRIPTION",
                           "PRIMARY_UOM_CODE", "PRIMARY_UNIT_OF_MEASURE", "ITEM_TYPE",
                           "INVENTORY_ITEM_STATUS_CODE", "INVENTORY_ITEM_FLAG", "STOCK_ENABLED_FLAG",
                           "PURCHASING_ITEM_FLAG", "CUSTOMER_ORDER_FLAG", "PLANNING_MAKE_BUY_CODE",
                           "UNIT_WEIGHT", "WEIGHT_UOM_CODE", "LIST_PRICE_PER_UNIT", "LOT_CONTROL_CODE",
                           "SERIAL_NUMBER_CONTROL_CODE", "SHELF_LIFE_DAYS", "CREATION_DATE",
                           "LAST_UPDATE_DATE"],
    "MTL_SYSTEM_ITEMS_TL": ["INVENTORY_ITEM_ID", "ORGANIZATION_ID", "LANGUAGE", "SOURCE_LANG",
                            "DESCRIPTION", "LONG_DESCRIPTION"],
    "MTL_ITEM_CATEGORIES": ["INVENTORY_ITEM_ID", "ORGANIZATION_ID", "CATEGORY_SET_ID", "CATEGORY_ID"],
}


# ---------------------------------------------------------------------------
# Checksums and formats
# ---------------------------------------------------------------------------

def iban_check_digits(country: str, bban: str) -> str:
    rearranged = bban + country + "00"
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return f"{98 - int(numeric) % 97:02d}"


def iban_is_valid(iban: str) -> bool:
    s = iban.replace(" ", "").upper()
    if len(s) < 15:
        return False
    rearranged = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1
    except ValueError:
        return False


def aba_check_digit(first8: str) -> str:
    w = [3, 7, 1, 3, 7, 1, 3, 7]
    total = sum(int(d) * wt for d, wt in zip(first8, w))
    return str((10 - total % 10) % 10)


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

class EbsGenerator:
    def __init__(self, seed: int, n_customers: int, n_suppliers: int, n_items: int):
        self.r = random.Random(seed)
        self.seed = seed
        self.n_customers = n_customers
        self.n_suppliers = n_suppliers
        self.n_items = n_items
        self.t: dict[str, list[dict]] = {name: [] for name in COLUMNS}
        self.issues: list[dict] = []
        self.traps: list[dict] = []
        self.ids = {k: itertools.count(start) for k, start in [
            ("party", 1001), ("party_num", 50001), ("acct", 3001), ("acct_num", 10001), ("loc", 7001),
            ("psite", 8001), ("acct_site", 9001), ("site_use", 11001), ("vendor", 20001),
            ("vendor_num", 4001), ("vsite", 21001), ("vcontact", 22001), ("branch", 600001),
            ("bank_acct", 610001), ("owner", 620001), ("item", 2001), ("category", 501)]}
        self.used_names: set[str] = set()
        self.used_tax: set[str] = set()
        self.branches: dict[str, list[dict]] = {}
        # party_id -> info used for injecting variants later
        self.party_info: dict[int, dict] = {}

    # -- small helpers ------------------------------------------------------
    def nid(self, key: str) -> int:
        return next(self.ids[key])

    def date(self, y0: int = 2008, y1: int = 2024) -> str:
        start = dt.datetime(y0, 1, 1)
        span = (dt.datetime(y1, 12, 31) - start).total_seconds()
        d = start + dt.timedelta(seconds=self.r.randint(0, int(span)))
        return d.strftime("%Y-%m-%d %H:%M:%S")

    def later(self, d: str) -> str:
        base = dt.datetime.strptime(d, "%Y-%m-%d %H:%M:%S")
        cap = dt.datetime(2025, 11, 30)
        span = max(int((cap - base).total_seconds()), 1)
        return (base + dt.timedelta(seconds=self.r.randint(0, span))).strftime("%Y-%m-%d %H:%M:%S")

    def digits(self, n: int) -> str:
        return "".join(str(self.r.randint(0, 9)) for _ in range(n))

    def letters(self, n: int) -> str:
        return "".join(self.r.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(n))

    def issue(self, issue_id: str, category: str, obj: str, keys: dict, description: str,
              expected_action: str, severity: str = "error"):
        self.issues.append(dict(issue_id=issue_id, category=category, object=obj, severity=severity,
                                keys=keys, description=description, expected_action=expected_action))

    def pick_country(self) -> str:
        codes = list(COUNTRIES)
        return self.r.choices(codes, weights=[COUNTRIES[c]["weight"] for c in codes])[0]

    def company_name(self, country: str) -> str:
        for _ in range(1000):
            n = f"{self.r.choice(NAME_ROOTS)} {self.r.choice(INDUSTRIES)} {self.r.choice(COUNTRIES[country]['suffixes'])}"
            core = n.rsplit(" ", 1)[0]
            if core not in self.used_names:
                self.used_names.add(core)
                return n
        raise RuntimeError("ran out of company names")

    def tax_id(self, country: str) -> str:
        while True:
            t = {"US": lambda: f"{self.r.randint(10, 99)}-{self.digits(7)}",
                 "CA": lambda: f"{self.digits(9)}RT0001",
                 "GB": lambda: "GB" + self.digits(9),
                 "DE": lambda: "DE" + self.digits(9),
                 "FR": lambda: "FR" + self.digits(2) + self.digits(9),
                 "NL": lambda: "NL" + self.digits(9) + "B01"}[country]()
            if t not in self.used_tax:
                self.used_tax.add(t)
                return t

    def postal(self, country: str, prefix: str) -> str:
        if country == "US":
            return prefix + self.digits(2)
        if country == "CA":
            return f"{prefix} {self.r.randint(1, 9)}{self.letters(1)}{self.r.randint(1, 9)}"
        if country == "GB":
            return f"{prefix} {self.r.randint(1, 9)}{self.letters(2)}"
        if country == "NL":
            return f"{prefix}{self.digits(2)} {self.letters(2)}"
        return prefix + self.digits(2)  # DE, FR: 5 digits

    def street(self, country: str) -> str:
        s = self.r.choice(STREETS[country])
        no = self.r.randint(1, 250)
        if country in ("DE", "NL"):
            return f"{s} {no}"
        if country == "FR":
            return f"{no} {s}"
        return f"{no * (10 if country in ('US', 'CA') else 1)} {s}"

    def phone(self, country: str) -> str:
        return {"US": f"+1 312 555 01{self.digits(2)}", "CA": f"+1 416 555 01{self.digits(2)}",
                "GB": f"+44 20 7946 0{self.digits(3)}", "DE": f"+49 69 9{self.digits(6)}",
                "FR": f"+33 1 99 {self.digits(2)} {self.digits(2)} {self.digits(2)}",
                "NL": f"+31 20 7{self.digits(6)}"}[country]

    @staticmethod
    def slug(name: str) -> str:
        return "".join(ch for ch in name.lower().rsplit(" ", 1)[0] if ch.isalnum())

    def tax_columns(self, country: str, tax: str | None) -> tuple[str, str]:
        """(JGZZ_FISCAL_CODE, TAX_REFERENCE): US/CA keep the taxpayer ID, EU keeps the VAT number."""
        if tax is None:
            return "", ""
        return (tax, "") if country in ("US", "CA") else ("", tax)

    # -- addresses ------------------------------------------------------------
    def new_location(self, country: str, address1: str | None = None, city: tuple | None = None,
                     postal: str | None = None) -> dict:
        c = city or self.r.choice(COUNTRIES[country]["cities"])
        created = self.date()
        loc = dict(LOCATION_ID=self.nid("loc"), ADDRESS1=address1 or self.street(country), ADDRESS2="",
                   CITY=c[0], POSTAL_CODE=postal or self.postal(country, c[2]),
                   STATE=c[1] if country == "US" else "", PROVINCE=c[1] if country == "CA" else "",
                   COUNTRY=country, CREATION_DATE=created, LAST_UPDATE_DATE=self.later(created))
        self.t["HZ_LOCATIONS"].append(loc)
        return loc

    def new_party_site(self, party_id: int, loc: dict, identifying: bool) -> dict:
        ps_id = self.nid("psite")
        ps = dict(PARTY_SITE_ID=ps_id, PARTY_ID=party_id, LOCATION_ID=loc["LOCATION_ID"],
                  PARTY_SITE_NUMBER=str(ps_id + 100000), IDENTIFYING_ADDRESS_FLAG="Y" if identifying else "N",
                  STATUS="A", CREATION_DATE=loc["CREATION_DATE"])
        self.t["HZ_PARTY_SITES"].append(ps)
        return ps

    # -- parties --------------------------------------------------------------
    def new_party(self, country: str, name: str | None = None, tax: str | None | bool = True,
                  loc: dict | None = None, module: str = "TCA_V2_API") -> dict:
        name = name or self.company_name(country)
        if tax is True:
            tax = self.tax_id(country)
        elif tax is False:
            tax = None
        loc = loc or self.new_location(country)
        fiscal, vat = self.tax_columns(country, tax)
        created = self.date()
        party = dict(PARTY_ID=self.nid("party"), PARTY_NUMBER=str(self.nid("party_num")), PARTY_NAME=name,
                     PARTY_TYPE="ORGANIZATION", JGZZ_FISCAL_CODE=fiscal, TAX_REFERENCE=vat,
                     DUNS_NUMBER_C=self.digits(9) if self.r.random() < 0.35 else "",
                     ADDRESS1=loc["ADDRESS1"], CITY=loc["CITY"], POSTAL_CODE=loc["POSTAL_CODE"],
                     STATE=loc["STATE"] or loc["PROVINCE"], COUNTRY=loc["COUNTRY"],
                     EMAIL_ADDRESS=f"info@{self.slug(name)}.example.com", PRIMARY_PHONE_NUMBER=self.phone(country),
                     STATUS="A", CREATED_BY_MODULE=module, CREATION_DATE=created,
                     LAST_UPDATE_DATE=self.later(created))
        self.t["HZ_PARTIES"].append(party)
        ps = self.new_party_site(party["PARTY_ID"], loc, identifying=True)
        self.party_info[party["PARTY_ID"]] = dict(party=party, loc=loc, party_site=ps, country=country, tax=tax)
        return party

    def new_customer_account(self, party: dict, country: str, name: str | None = None,
                             ship_to_extra: bool | None = None) -> dict:
        info = self.party_info[party["PARTY_ID"]]
        created = self.later(party["CREATION_DATE"])
        acct = dict(CUST_ACCOUNT_ID=self.nid("acct"), PARTY_ID=party["PARTY_ID"],
                    ACCOUNT_NUMBER=str(self.nid("acct_num")), ACCOUNT_NAME=name or party["PARTY_NAME"],
                    STATUS="A", CUSTOMER_TYPE="R",
                    CUSTOMER_CLASS_CODE=self.r.choice(["DISTRIBUTOR", "OEM", "END CUSTOMER", "RETAIL"]),
                    PAYMENT_TERM_ID=self.r.choice(list(TERMS)), CREATION_DATE=created,
                    LAST_UPDATE_DATE=self.later(created))
        self.t["HZ_CUST_ACCOUNTS"].append(acct)
        org_id = COUNTRIES[country]["org_id"]
        sites = [(info["party_site"], info["loc"], True)]
        if ship_to_extra if ship_to_extra is not None else self.r.random() < 0.3:
            loc2 = self.new_location(country)
            sites.append((self.new_party_site(party["PARTY_ID"], loc2, identifying=False), loc2, False))
        for ps, loc, is_bill in sites:
            site = dict(CUST_ACCT_SITE_ID=self.nid("acct_site"), CUST_ACCOUNT_ID=acct["CUST_ACCOUNT_ID"],
                        PARTY_SITE_ID=ps["PARTY_SITE_ID"], ORG_ID=org_id, STATUS="A",
                        BILL_TO_FLAG="P" if is_bill else "", SHIP_TO_FLAG="P" if is_bill else "Y",
                        CREATION_DATE=created)
            self.t["HZ_CUST_ACCT_SITES_ALL"].append(site)
            uses = ["BILL_TO", "SHIP_TO"] if is_bill else ["SHIP_TO"]
            for u in uses:
                self.t["HZ_CUST_SITE_USES_ALL"].append(dict(
                    SITE_USE_ID=self.nid("site_use"), CUST_ACCT_SITE_ID=site["CUST_ACCT_SITE_ID"],
                    SITE_USE_CODE=u, PRIMARY_FLAG="Y" if is_bill else "N",
                    LOCATION=f"{loc['CITY'].upper()}-{u.split('_')[0]}-{site['CUST_ACCT_SITE_ID']}",
                    STATUS="A", ORG_ID=org_id, PAYMENT_TERM_ID=acct["PAYMENT_TERM_ID"] if u == "BILL_TO" else "",
                    CREATION_DATE=created))
        info.setdefault("accounts", []).append(acct)
        return acct

    def new_supplier(self, party: dict, country: str, name: str | None = None,
                     vendor_type: str = "VENDOR", tax_override: str | None = None,
                     site_loc: dict | None = None, pay_site: bool = True) -> dict:
        info = self.party_info[party["PARTY_ID"]]
        tax = tax_override if tax_override is not None else info["tax"]
        created = self.date()
        cur = COUNTRIES[country]["currency"]
        v = dict(VENDOR_ID=self.nid("vendor"), SEGMENT1=str(self.nid("vendor_num")),
                 VENDOR_NAME=name or party["PARTY_NAME"], VENDOR_NAME_ALT="", PARTY_ID=party["PARTY_ID"],
                 VENDOR_TYPE_LOOKUP_CODE=vendor_type,
                 NUM_1099=tax if country == "US" and tax else "",
                 VAT_REGISTRATION_NUM=tax if country not in ("US",) and tax else "",
                 ENABLED_FLAG="Y", START_DATE_ACTIVE=created[:10], END_DATE_ACTIVE="",
                 TERMS_ID=self.r.choice(list(TERMS)), INVOICE_CURRENCY_CODE=cur, PAYMENT_CURRENCY_CODE=cur,
                 CREATION_DATE=created, LAST_UPDATE_DATE=self.later(created))
        self.t["AP_SUPPLIERS"].append(v)
        loc = site_loc or info["loc"]
        ps = info["party_site"] if loc is info["loc"] else self.new_party_site(party["PARTY_ID"], loc, False)
        site = dict(VENDOR_SITE_ID=self.nid("vsite"), VENDOR_ID=v["VENDOR_ID"],
                    VENDOR_SITE_CODE=loc["CITY"].upper()[:15], ORG_ID=COUNTRIES[country]["org_id"],
                    ADDRESS_LINE1=loc["ADDRESS1"], CITY=loc["CITY"], STATE=loc["STATE"] or loc["PROVINCE"],
                    ZIP=loc["POSTAL_CODE"], COUNTRY=loc["COUNTRY"], LOCATION_ID=loc["LOCATION_ID"],
                    PARTY_SITE_ID=ps["PARTY_SITE_ID"], PURCHASING_SITE_FLAG="Y",
                    PAY_SITE_FLAG="Y" if pay_site else "N", INACTIVE_DATE="", CREATION_DATE=created)
        self.t["AP_SUPPLIER_SITES_ALL"].append(site)
        fn, ln = self.r.choice(FIRST_NAMES), self.r.choice(LAST_NAMES)
        self.t["AP_SUPPLIER_CONTACTS"].append(dict(
            VENDOR_CONTACT_ID=self.nid("vcontact"), VENDOR_SITE_ID=site["VENDOR_SITE_ID"], FIRST_NAME=fn,
            LAST_NAME=ln, EMAIL_ADDRESS=f"{fn.lower()}.{ln.lower().replace(' ', '')}@{self.slug(v['VENDOR_NAME'])}.example.com",
            PHONE=self.phone(country), INACTIVE_DATE="", CREATION_DATE=created))
        info.setdefault("vendors", []).append(dict(vendor=v, site=site))
        return v

    # -- banks ----------------------------------------------------------------
    def build_branches(self):
        for country, banks in BANKS.items():
            self.branches[country] = []
            for bank_name, code, cc, loc in banks:
                bank_party = self.nid("branch")
                for b in range(2):
                    if country == "US":
                        first8 = self.digits(8)
                        branch_no = first8 + aba_check_digit(first8)
                    elif country == "GB":
                        branch_no = f"{self.digits(2)}-{self.digits(2)}-{self.digits(2)}"
                    elif country == "DE":
                        branch_no = self.digits(8)
                    elif country == "CA":
                        branch_no = self.digits(5)
                    else:
                        branch_no = self.digits(5)
                    row = dict(BRANCH_PARTY_ID=self.nid("branch"), BANK_PARTY_ID=bank_party, BANK_NAME=bank_name,
                               BANK_NUMBER={"CA": self.digits(3)}.get(country, code),
                               BANK_BRANCH_NAME=f"{bank_name} - {COUNTRIES[country]['cities'][b % len(COUNTRIES[country]['cities'])][0]}",
                               BRANCH_NUMBER=branch_no,
                               EFT_SWIFT_CODE=f"{code}{cc}{loc}" + ("" if b == 0 else self.letters(3)),
                               BANK_HOME_COUNTRY=country)
                    self.t["CE_BANK_BRANCHES_V"].append(row)
                    self.branches[country].append(row)

    def account_numbers(self, country: str, branch: dict) -> tuple[str, str]:
        """(BANK_ACCOUNT_NUM, IBAN) with a valid IBAN for IBAN countries."""
        if country in ("US", "CA"):
            return self.digits(self.r.choice([9, 10, 12])), ""
        if country == "GB":
            acct = self.digits(8)
            bban = branch["BANK_NUMBER"] + branch["BRANCH_NUMBER"].replace("-", "") + acct
        elif country == "DE":
            acct = self.digits(10)
            bban = branch["BRANCH_NUMBER"] + acct
        elif country == "FR":
            acct = self.digits(11)
            bban = self.digits(5) + branch["BRANCH_NUMBER"] + acct + self.digits(2)
        else:  # NL
            acct = self.digits(10)
            bban = branch["BANK_NUMBER"] + acct
        return acct, country + iban_check_digits(country, bban) + bban

    def new_bank_account(self, owner_party: dict, country: str, branch: dict | None = None,
                         acct_num: str | None = None, iban: str | None = None) -> dict:
        branch = branch or self.r.choice(self.branches[country])
        if acct_num is None and iban is None:
            acct_num, iban = self.account_numbers(country, branch)
        created = self.date(2012)
        row = dict(EXT_BANK_ACCOUNT_ID=self.nid("bank_acct"), BANK_ID=branch["BANK_PARTY_ID"],
                   BRANCH_ID=branch["BRANCH_PARTY_ID"], COUNTRY_CODE=country,
                   BANK_ACCOUNT_NAME=owner_party["PARTY_NAME"], BANK_ACCOUNT_NUM=acct_num or "",
                   IBAN=iban or "", CURRENCY_CODE=COUNTRIES[country]["currency"], START_DATE=created[:10],
                   END_DATE="", CREATION_DATE=created)
        self.t["IBY_EXT_BANK_ACCOUNTS"].append(row)
        self.t["IBY_ACCOUNT_OWNERS"].append(dict(ACCOUNT_OWNER_ID=self.nid("owner"),
                                                 EXT_BANK_ACCOUNT_ID=row["EXT_BANK_ACCOUNT_ID"],
                                                 ACCOUNT_OWNER_PARTY_ID=owner_party["PARTY_ID"],
                                                 PRIMARY_FLAG="Y", END_DATE=""))
        return row

    # -- name/address variants used for duplicates -------------------------------
    def name_variant(self, name: str, style: str) -> str:
        core, suffix = name.rsplit(" ", 1)
        if style == "caps_punct":
            return f"{core.upper()}, {suffix.upper()}."
        if style == "long_suffix":
            longer = {"Inc": "Incorporated", "Corp": "Corporation", "Ltd": "Limited", "LLC": "L.L.C.",
                      "GmbH": "G.m.b.H.", "AG": "Aktiengesellschaft", "plc": "PLC", "SA": "S.A.",
                      "SARL": "S.A.R.L.", "B.V.": "BV"}
            return f"{core} {longer.get(suffix, suffix)}"
        if style == "typo":
            words = core.split(" ")
            w = words[0]
            i = max(1, min(len(w) - 2, 2))
            words[0] = w[:i] + w[i + 1] + w[i] + w[i + 2:]
            return f"{' '.join(words)} {suffix}"
        if style == "abbrev":
            abbr = {"Industrial": "Ind.", "Manufacturing": "Mfg", "Engineering": "Eng.", "Electronics": "Elec.",
                    "Chemicals": "Chem.", "Automotive": "Auto", "Construction": "Constr.", "Logistics": "Log.",
                    "Packaging": "Pkg", "Medical": "Med.", "Pharma": "Pharm.", "Textiles": "Tex."}
            short = " ".join(abbr.get(w, w) for w in core.split(" "))
            return f"{short} {suffix}" if short != core else f"{core.upper()} {suffix}"
        if style == "no_suffix":
            return core
        raise ValueError(style)

    @staticmethod
    def address_variant(addr: str) -> str:
        rep = {"Pkwy": "Parkway", "Dr": "Drive", "St": "Street", "Ave": "Avenue", "Blvd": "Boulevard",
               "Hauptstraße": "Hauptstr.", "Industriestraße": "Industriestr.", "Bahnhofstraße": "Bahnhofstr.",
               "Road": "Rd", "Street": "St.", "Lane": "Ln"}
        parts = addr.split(" ")
        out = [rep.get(p, p) for p in parts]
        return " ".join(out) if out != parts else addr.upper()

    # =========================================================================
    # Business partners
    # =========================================================================
    def build_business_partners(self):
        self.build_branches()
        customers: list[dict] = []
        suppliers: list[dict] = []

        for _ in range(self.n_customers):
            c = self.pick_country()
            p = self.new_party(c)
            self.new_customer_account(p, c)
            customers.append(p)
            if self.r.random() < 0.2:
                self.new_bank_account(p, c)

        for _ in range(self.n_suppliers):
            c = self.pick_country()
            p = self.new_party(c, module="AP_SUPPLIERS_API")
            self.new_supplier(p, c, vendor_type=self.r.choice(["VENDOR"] * 6 + ["CONTRACTOR"]))
            suppliers.append(p)
            self.new_bank_account(p, c)

        pool_c = customers[:]
        self.r.shuffle(pool_c)
        pool_s = suppliers[:]
        self.r.shuffle(pool_s)

        def take(pool, country=None):
            for i, p in enumerate(pool):
                if country is None or self.party_info[p["PARTY_ID"]]["country"] == country:
                    return pool.pop(i)
            return pool.pop()

        # BP-DUP-01: exact duplicate customers (same tax ID, name variant, same address).
        for style in ["caps_punct", "long_suffix", "abbrev"]:
            base = take(pool_c)
            info = self.party_info[base["PARTY_ID"]]
            c = info["country"]
            loc = self.new_location(c, address1=self.address_variant(info["loc"]["ADDRESS1"]),
                                    city=(info["loc"]["CITY"], info["loc"]["STATE"] or info["loc"]["PROVINCE"] or None, ""),
                                    postal=info["loc"]["POSTAL_CODE"])
            dup = self.new_party(c, name=self.name_variant(base["PARTY_NAME"], style), tax=info["tax"], loc=loc)
            self.new_customer_account(dup, c, ship_to_extra=False)
            self.issue("BP-DUP-01", "duplicate", "business_partner_customer",
                       {"HZ_PARTIES.PARTY_ID": [base["PARTY_ID"], dup["PARTY_ID"]]},
                       f"Same customer entered twice: same tax ID {info['tax']}, name '{base['PARTY_NAME']}' vs "
                       f"'{dup['PARTY_NAME']}', same address written differently.",
                       "merge into one BP (high confidence, tax ID match)")

        # BP-DUP-02: fuzzy duplicates, one record has no tax ID and a typo in the name.
        for _ in range(2):
            base = take(pool_c)
            info = self.party_info[base["PARTY_ID"]]
            c = info["country"]
            loc = self.new_location(c, address1=info["loc"]["ADDRESS1"],
                                    city=(info["loc"]["CITY"], info["loc"]["STATE"] or info["loc"]["PROVINCE"] or None, ""),
                                    postal=info["loc"]["POSTAL_CODE"])
            dup = self.new_party(c, name=self.name_variant(base["PARTY_NAME"], "typo"), tax=False, loc=loc)
            self.new_customer_account(dup, c, ship_to_extra=False)
            self.issue("BP-DUP-02", "duplicate", "business_partner_customer",
                       {"HZ_PARTIES.PARTY_ID": [base["PARTY_ID"], dup["PARTY_ID"]]},
                       f"Likely duplicate with no tax ID on one side: '{base['PARTY_NAME']}' vs '{dup['PARTY_NAME']}' "
                       "(name typo), identical street and postal code.",
                       "send to duplicate review queue (medium confidence)", severity="warning")

        # BP-DUP-03: a three-way duplicate cluster.
        base = take(pool_c, "US")
        info = self.party_info[base["PARTY_ID"]]
        cluster = [base["PARTY_ID"]]
        for style, with_tax in [("caps_punct", True), ("no_suffix", False)]:
            loc = self.new_location("US", address1=self.address_variant(info["loc"]["ADDRESS1"]) if with_tax else info["loc"]["ADDRESS1"],
                                    city=(info["loc"]["CITY"], info["loc"]["STATE"], ""), postal=info["loc"]["POSTAL_CODE"])
            d = self.new_party("US", name=self.name_variant(base["PARTY_NAME"], style),
                               tax=info["tax"] if with_tax else False, loc=loc)
            self.new_customer_account(d, "US", ship_to_extra=False)
            cluster.append(d["PARTY_ID"])
        self.issue("BP-DUP-03", "duplicate", "business_partner_customer", {"HZ_PARTIES.PARTY_ID": cluster},
                   f"Three records for the same customer '{base['PARTY_NAME']}' (two share the tax ID, one has none).",
                   "merge cluster into one BP; keep all three source keys in the xref")

        # BP-CV-01: same HZ party is both customer and supplier (normal in R12).
        for _ in range(5):
            base = take(pool_c)
            c = self.party_info[base["PARTY_ID"]]["country"]
            v = self.new_supplier(base, c)
            self.new_bank_account(base, c)
            self.issue("BP-CV-01", "customer_vendor", "business_partner",
                       {"HZ_PARTIES.PARTY_ID": [base["PARTY_ID"]],
                        "HZ_CUST_ACCOUNTS.CUST_ACCOUNT_ID": [a["CUST_ACCOUNT_ID"] for a in self.party_info[base["PARTY_ID"]]["accounts"]],
                        "AP_SUPPLIERS.VENDOR_ID": [v["VENDOR_ID"]]},
                       f"'{base['PARTY_NAME']}' is a customer and a supplier on the same HZ party.",
                       "one BP with customer and supplier roles", severity="info")

        # BP-CV-02: same legal entity as customer and supplier, but on two different parties.
        for style in ["long_suffix", "caps_punct", "no_suffix"]:
            base = take(pool_c)
            info = self.party_info[base["PARTY_ID"]]
            c = info["country"]
            sp = self.new_party(c, name=self.name_variant(base["PARTY_NAME"], style), tax=info["tax"],
                                module="AP_SUPPLIERS_API")
            v = self.new_supplier(sp, c)
            self.new_bank_account(sp, c)
            self.issue("BP-CV-02", "customer_vendor", "business_partner",
                       {"HZ_PARTIES.PARTY_ID": [base["PARTY_ID"], sp["PARTY_ID"]],
                        "AP_SUPPLIERS.VENDOR_ID": [v["VENDOR_ID"]]},
                       f"Customer '{base['PARTY_NAME']}' and supplier '{sp['PARTY_NAME']}' share tax ID "
                       f"{info['tax']} but sit on different parties.",
                       "merge into one BP with customer and supplier roles (tax ID match)")

        # BP-DUP-04: duplicate suppliers (two AP_SUPPLIERS rows, same VAT/1099).
        for style in ["caps_punct", "long_suffix"]:
            base = take(pool_s)
            info = self.party_info[base["PARTY_ID"]]
            c = info["country"]
            sp = self.new_party(c, name=self.name_variant(base["PARTY_NAME"], style), tax=info["tax"],
                                module="AP_SUPPLIERS_API")
            v = self.new_supplier(sp, c)
            self.new_bank_account(sp, c)
            orig_v = info["vendors"][0]["vendor"]
            self.issue("BP-DUP-04", "duplicate", "business_partner_supplier",
                       {"AP_SUPPLIERS.VENDOR_ID": [orig_v["VENDOR_ID"], v["VENDOR_ID"]],
                        "HZ_PARTIES.PARTY_ID": [base["PARTY_ID"], sp["PARTY_ID"]]},
                       f"Supplier set up twice: '{orig_v['VENDOR_NAME']}' and '{v['VENDOR_NAME']}' share tax ID {info['tax']}.",
                       "merge into one BP; check both bank accounts before choosing the survivor")

        # Traps: similar names that are NOT duplicates (different country and tax ID).
        for _ in range(2):
            base = take(pool_c, "US")
            core = base["PARTY_NAME"].rsplit(" ", 1)[0]
            p = self.new_party("GB", name=f"{core} Ltd")
            self.new_customer_account(p, "GB", ship_to_extra=False)
            self.traps.append(dict(trap_id="BP-NOTDUP-01", object="business_partner_customer",
                                   keys={"HZ_PARTIES.PARTY_ID": [base["PARTY_ID"], p["PARTY_ID"]]},
                                   description=f"'{base['PARTY_NAME']}' (US) and '{p['PARTY_NAME']}' (GB) look alike "
                                               "but have different tax IDs, countries and addresses.",
                                   expected_action="do not merge"))
        # Trap: one party with two customer accounts is one BP, not a duplicate.
        for _ in range(3):
            base = take(pool_c)
            c = self.party_info[base["PARTY_ID"]]["country"]
            a2 = self.new_customer_account(base, c, name=f"{base['PARTY_NAME']} - Service", ship_to_extra=True)
            self.traps.append(dict(trap_id="BP-NOTDUP-02", object="business_partner_customer",
                                   keys={"HZ_PARTIES.PARTY_ID": [base["PARTY_ID"]],
                                         "HZ_CUST_ACCOUNTS.CUST_ACCOUNT_ID": [a["CUST_ACCOUNT_ID"] for a in self.party_info[base["PARTY_ID"]]["accounts"]]},
                                   description="One party with two customer accounts. This is one BP, not a duplicate.",
                                   expected_action="one BP; keep both account numbers in the xref"))

        self.inject_bank_issues(pool_s)
        self.inject_address_and_master_issues(pool_c, pool_s)

    def inject_bank_issues(self, pool_s: list[dict]):
        accounts_by_party: dict[int, list[dict]] = {}
        for o in self.t["IBY_ACCOUNT_OWNERS"]:
            accounts_by_party.setdefault(o["ACCOUNT_OWNER_PARTY_ID"], []).append(o["EXT_BANK_ACCOUNT_ID"])
        acct_by_id = {a["EXT_BANK_ACCOUNT_ID"]: a for a in self.t["IBY_EXT_BANK_ACCOUNTS"]}

        def supplier_with_iban(eu_only=True):
            for i, p in enumerate(pool_s):
                for aid in accounts_by_party.get(p["PARTY_ID"], []):
                    a = acct_by_id[aid]
                    if (a["IBAN"] or not eu_only) and (not eu_only or a["COUNTRY_CODE"] in ("DE", "FR", "NL", "GB")):
                        pool_s.pop(i)
                        return p, a
            raise RuntimeError("not enough suppliers with IBAN; raise --suppliers")

        def vendor_ids(p):
            return [v["vendor"]["VENDOR_ID"] for v in self.party_info[p["PARTY_ID"]].get("vendors", [])]

        # BANK-01: IBAN check digits wrong (two digits swapped in the BBAN).
        for _ in range(3):
            p, a = supplier_with_iban()
            s = a["IBAN"]
            i = 6
            while s[i] == s[i + 1]:
                i += 1
            a["IBAN"] = s[:i] + s[i + 1] + s[i] + s[i + 2:]
            assert not iban_is_valid(a["IBAN"])
            self.issue("BANK-01", "bank", "business_partner_supplier",
                       {"IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [a["EXT_BANK_ACCOUNT_ID"]], "AP_SUPPLIERS.VENDOR_ID": vendor_ids(p)},
                       f"IBAN {a['IBAN']} fails the mod-97 check (transposed digits).",
                       "reject bank detail; ask the business for the correct IBAN")

        # BANK-02: IBAN country does not match the bank account country.
        p, a = supplier_with_iban()
        other = "DE" if a["COUNTRY_CODE"] != "DE" else "NL"
        br = self.r.choice(self.branches[other])
        _, foreign_iban = self.account_numbers(other, br)
        a["IBAN"] = foreign_iban
        self.issue("BANK-02", "bank", "business_partner_supplier",
                   {"IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [a["EXT_BANK_ACCOUNT_ID"]], "AP_SUPPLIERS.VENDOR_ID": vendor_ids(p)},
                   f"IBAN starts with {other} but the account country and bank branch are {a['COUNTRY_CODE']}.",
                   "reject bank detail")

        # BANK-03: missing account number and IBAN.
        for _ in range(2):
            p, a = supplier_with_iban(eu_only=False)
            a["BANK_ACCOUNT_NUM"], a["IBAN"] = "", ""
            self.issue("BANK-03", "bank", "business_partner_supplier",
                       {"IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [a["EXT_BANK_ACCOUNT_ID"]], "AP_SUPPLIERS.VENDOR_ID": vendor_ids(p)},
                       "Bank account has neither an account number nor an IBAN.",
                       "reject bank detail; load the BP without it and flag for follow-up")

        # BANK-04: same IBAN on two unrelated suppliers (possible fraud / copy-paste).
        p1, a1 = supplier_with_iban()
        p2, a2 = supplier_with_iban()
        a2["IBAN"], a2["BANK_ACCOUNT_NUM"], a2["COUNTRY_CODE"] = a1["IBAN"], a1["BANK_ACCOUNT_NUM"], a1["COUNTRY_CODE"]
        a2["BANK_ID"], a2["BRANCH_ID"], a2["CURRENCY_CODE"] = a1["BANK_ID"], a1["BRANCH_ID"], a1["CURRENCY_CODE"]
        self.issue("BANK-04", "bank", "business_partner_supplier",
                   {"IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [a1["EXT_BANK_ACCOUNT_ID"], a2["EXT_BANK_ACCOUNT_ID"]],
                    "AP_SUPPLIERS.VENDOR_ID": vendor_ids(p1) + vendor_ids(p2)},
                   f"Unrelated suppliers '{p1['PARTY_NAME']}' and '{p2['PARTY_NAME']}' have the same IBAN.",
                   "block both for review (possible fraud or copy error); do not merge the suppliers")

        # BANK-05: IBAN formatting only (spaces, lower case). Valid once cleaned.
        for _ in range(2):
            p, a = supplier_with_iban()
            s = a["IBAN"]
            a["IBAN"] = " ".join(s[i:i + 4] for i in range(0, len(s), 4)).lower()
            self.issue("BANK-05", "bank", "business_partner_supplier",
                       {"IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [a["EXT_BANK_ACCOUNT_ID"]]},
                       "IBAN stored with spaces and in lower case. Valid after cleaning.",
                       "fix: strip spaces and upper-case", severity="warning")

        # BANK-06: bank branch with a malformed BIC, and BANK-07: US branch with a bad ABA routing number.
        bad_bic = dict(BRANCH_PARTY_ID=self.nid("branch"), BANK_PARTY_ID=self.branches["DE"][0]["BANK_PARTY_ID"],
                       BANK_NAME=self.branches["DE"][0]["BANK_NAME"], BANK_NUMBER=self.branches["DE"][0]["BANK_NUMBER"],
                       BANK_BRANCH_NAME=f"{self.branches['DE'][0]['BANK_NAME']} - Hamburg", BRANCH_NUMBER=self.digits(8),
                       EFT_SWIFT_CODE="RHHB DE HH", BANK_HOME_COUNTRY="DE")
        first8 = self.digits(8)
        good = aba_check_digit(first8)
        bad_aba = dict(BRANCH_PARTY_ID=self.nid("branch"), BANK_PARTY_ID=self.branches["US"][0]["BANK_PARTY_ID"],
                       BANK_NAME=self.branches["US"][0]["BANK_NAME"], BANK_NUMBER=self.branches["US"][0]["BANK_NUMBER"],
                       BANK_BRANCH_NAME=f"{self.branches['US'][0]['BANK_NAME']} - Denver",
                       BRANCH_NUMBER=first8 + str((int(good) + 3) % 10), EFT_SWIFT_CODE="", BANK_HOME_COUNTRY="US")
        self.t["CE_BANK_BRANCHES_V"] += [bad_bic, bad_aba]
        for br, country, iid, desc in [
            (bad_bic, "DE", "BANK-06", "Bank branch BIC 'RHHB DE HH' has spaces and is not 8 or 11 characters."),
            (bad_aba, "US", "BANK-07", f"US routing number {bad_aba['BRANCH_NUMBER']} fails the ABA checksum."),
        ]:
            idx = next(i for i, p in enumerate(pool_s) if self.party_info[p["PARTY_ID"]]["country"] == country)
            p = pool_s.pop(idx)
            acct = self.new_bank_account(p, country, branch=br,
                                         **({} if country == "US" else dict(zip(("acct_num", "iban"), self.account_numbers("DE", br)))))
            self.issue(iid, "bank", "business_partner_supplier",
                       {"CE_BANK_BRANCHES_V.BRANCH_PARTY_ID": [br["BRANCH_PARTY_ID"]],
                        "IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [acct["EXT_BANK_ACCOUNT_ID"]],
                        "AP_SUPPLIERS.VENDOR_ID": vendor_ids(p)},
                       desc, "fix the BIC if the intent is clear (BANK-06), otherwise reject the bank detail")

        # BANK-08: supplier's only bank account is end-dated.
        p, a = supplier_with_iban(eu_only=False)
        a["END_DATE"] = "2021-06-30"
        self.issue("BANK-08", "bank", "business_partner_supplier",
                   {"IBY_EXT_BANK_ACCOUNTS.EXT_BANK_ACCOUNT_ID": [a["EXT_BANK_ACCOUNT_ID"]], "AP_SUPPLIERS.VENDOR_ID": vendor_ids(p)},
                   "Active supplier's only bank account was end-dated in 2021.",
                   "do not migrate the expired account; flag supplier as having no valid bank", severity="warning")

    def inject_address_and_master_issues(self, pool_c: list[dict], pool_s: list[dict]):
        def take(pool, country=None):
            for i, p in enumerate(pool):
                if country is None or self.party_info[p["PARTY_ID"]]["country"] == country:
                    return pool.pop(i)
            raise RuntimeError("pool exhausted; raise --customers/--suppliers")

        def set_loc(p, **kw):
            info = self.party_info[p["PARTY_ID"]]
            info["loc"].update(kw)
            for k_loc, k_party in [("COUNTRY", "COUNTRY"), ("POSTAL_CODE", "POSTAL_CODE"), ("STATE", "STATE")]:
                if k_loc in kw:
                    p[k_party] = kw[k_loc]
            return info["loc"]

        # ADDR-01: country stored as a name instead of the ISO code.
        for c in ["DE", "US"]:
            p = take(pool_c, c)
            loc = set_loc(p, COUNTRY=COUNTRY_NAMES[c])
            self.issue("ADDR-01", "address", "business_partner_customer",
                       {"HZ_LOCATIONS.LOCATION_ID": [loc["LOCATION_ID"]], "HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]]},
                       f"Country is '{COUNTRY_NAMES[c]}' instead of the ISO code '{c}'.",
                       f"fix: map to '{c}'", severity="warning")
        # ADDR-02: missing postal code.
        for c in ["GB", "US"]:
            p = take(pool_c, c)
            loc = set_loc(p, POSTAL_CODE="")
            self.issue("ADDR-02", "address", "business_partner_customer",
                       {"HZ_LOCATIONS.LOCATION_ID": [loc["LOCATION_ID"]], "HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]]},
                       "Postal code is missing; it is mandatory for this country in S/4.", "reject until fixed")
        # ADDR-03: postal code in the wrong format for the country.
        for c, bad in [("DE", "6031"), ("NL", "1012AB-X")]:
            p = take(pool_c, c)
            loc = set_loc(p, POSTAL_CODE=bad)
            self.issue("ADDR-03", "address", "business_partner_customer",
                       {"HZ_LOCATIONS.LOCATION_ID": [loc["LOCATION_ID"]], "HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]]},
                       f"Postal code '{bad}' does not match the {c} format.", "reject until fixed")
        # ADDR-04: US address without a state.
        p = take(pool_c, "US")
        loc = set_loc(p, STATE="")
        self.issue("ADDR-04", "address", "business_partner_customer",
                   {"HZ_LOCATIONS.LOCATION_ID": [loc["LOCATION_ID"]], "HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]]},
                   "US address has no state (region is mandatory for US in S/4).",
                   "fix: derive state from the postal code, then confirm", severity="warning")

        # TAX-01: tax ID in an invalid format.
        for c, bad in [("DE", "DE12345678"), ("GB", "GB12345678O"), ("US", "123456789")]:
            p = take(pool_c, c)
            fiscal, vat = self.tax_columns(c, bad)
            p["JGZZ_FISCAL_CODE"], p["TAX_REFERENCE"] = fiscal, vat
            self.issue("TAX-01", "tax_id", "business_partner_customer", {"HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]]},
                       f"Tax ID '{bad}' is not a valid {c} format.", "reject the tax number; keep the BP for review")

        # NAME-01: names that need cleansing (stray whitespace, all caps, double spaces).
        for fn in [lambda n: f"  {n} ", lambda n: n.upper().replace(" ", "  ", 1), lambda n: n + "."]:
            p = take(pool_c)
            p["PARTY_NAME"] = fn(p["PARTY_NAME"])
            for a in self.party_info[p["PARTY_ID"]]["accounts"]:
                a["ACCOUNT_NAME"] = p["PARTY_NAME"]
            self.issue("NAME-01", "cleansing", "business_partner_customer", {"HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]]},
                       f"Name '{p['PARTY_NAME']}' needs trimming or case normalisation.",
                       "fix: trim, collapse spaces, title case", severity="warning")

        # STATUS-01: inactive customers, STATUS-02: end-dated suppliers.
        for _ in range(5):
            p = take(pool_c)
            p["STATUS"] = "I"
            accts = self.party_info[p["PARTY_ID"]]["accounts"]
            for a in accts:
                a["STATUS"] = "I"
            self.issue("STATUS-01", "scope", "business_partner_customer",
                       {"HZ_PARTIES.PARTY_ID": [p["PARTY_ID"]],
                        "HZ_CUST_ACCOUNTS.CUST_ACCOUNT_ID": [a["CUST_ACCOUNT_ID"] for a in accts]},
                       "Inactive customer (party and account STATUS = 'I').",
                       "exclude from migration scope", severity="info")
        for _ in range(3):
            p = take(pool_s)
            for v in self.party_info[p["PARTY_ID"]]["vendors"]:
                v["vendor"]["END_DATE_ACTIVE"] = "2020-12-31"
                v["vendor"]["ENABLED_FLAG"] = "N"
                v["site"]["INACTIVE_DATE"] = "2020-12-31"
            self.issue("STATUS-02", "scope", "business_partner_supplier",
                       {"AP_SUPPLIERS.VENDOR_ID": [v["vendor"]["VENDOR_ID"] for v in self.party_info[p["PARTY_ID"]]["vendors"]]},
                       "Supplier end-dated in 2020 and disabled.", "exclude from migration scope", severity="info")

        # REF-01: customer account site that points to a party site that does not exist.
        p = take(pool_c)
        a = self.party_info[p["PARTY_ID"]]["accounts"][0]
        site = next(s for s in self.t["HZ_CUST_ACCT_SITES_ALL"] if s["CUST_ACCOUNT_ID"] == a["CUST_ACCOUNT_ID"])
        site["PARTY_SITE_ID"] = 899999
        self.issue("REF-01", "referential", "business_partner_customer",
                   {"HZ_CUST_ACCT_SITES_ALL.CUST_ACCT_SITE_ID": [site["CUST_ACCT_SITE_ID"]]},
                   "Account site points to PARTY_SITE_ID 899999, which does not exist in HZ_PARTY_SITES.",
                   "reject the site; the BP has no valid bill-to address")
        # REF-02: supplier with no pay site.
        p = take(pool_s)
        v = self.party_info[p["PARTY_ID"]]["vendors"][0]
        v["site"]["PAY_SITE_FLAG"] = "N"
        self.issue("REF-02", "referential", "business_partner_supplier",
                   {"AP_SUPPLIERS.VENDOR_ID": [v["vendor"]["VENDOR_ID"]]},
                   "Supplier has no pay site, so there is no address to pay to.",
                   "flag; supplier can be loaded for purchasing only after review", severity="warning")
        # EMAIL-01: invalid contact email.
        for bad in ["accounts.payable@", "j.smith at example.com"]:
            p = take(pool_s)
            site_id = self.party_info[p["PARTY_ID"]]["vendors"][0]["site"]["VENDOR_SITE_ID"]
            contact = next(c for c in self.t["AP_SUPPLIER_CONTACTS"] if c["VENDOR_SITE_ID"] == site_id)
            contact["EMAIL_ADDRESS"] = bad
            self.issue("EMAIL-01", "cleansing", "business_partner_supplier",
                       {"AP_SUPPLIER_CONTACTS.VENDOR_CONTACT_ID": [contact["VENDOR_CONTACT_ID"]]},
                       f"Contact email '{bad}' is not a valid address.", "drop the email and flag", severity="warning")

    # =========================================================================
    # Materials
    # =========================================================================
    def item_templates(self):
        r = self.r
        fin = ["ZINC PLATED", "STAINLESS A2", "GALVANISED", "STAINLESS A4"]
        return [
            # prefix, category (seg1, seg2), uom, item type, make/buy, weight kg, price, description factory
            ("FST", ("FASTENER", "BOLT"), "BX", "P", 2, 0.04, 12.0,
             lambda: f"BOLT HEX M{r.choice([6, 8, 10, 12, 16])}X{r.choice([20, 30, 40, 50, 60, 80])} {r.choice(fin)}"),
            ("FST", ("FASTENER", "NUT"), "BX", "P", 2, 0.01, 6.0,
             lambda: f"NUT HEX M{r.choice([6, 8, 10, 12, 16, 20])} {r.choice(fin)}"),
            ("FST", ("FASTENER", "SCREW"), "BX", "P", 2, 0.02, 9.0,
             lambda: f"SCREW SOCKET CAP M{r.choice([4, 5, 6, 8])}X{r.choice([10, 16, 20, 25])} {r.choice(fin)}"),
            ("BRG", ("BEARING", "BALL"), "EA", "P", 2, 0.11, 7.5,
             lambda: f"BEARING BALL {r.choice(range(6200, 6213))} {r.choice(['2RS', 'ZZ', 'OPEN'])}"),
            ("ELC", ("ELECTRICAL", "CABLE"), "M", "P", 2, 0.15, 1.8,
             lambda: f"CABLE CU {r.choice([2, 3, 4, 5])}C {r.choice(['1.5', '2.5', '4', '6'])}MM2 {r.choice(['PVC', 'LSZH'])} SHEATHED"),
            ("ELC", ("ELECTRICAL", "FUSE"), "EA", "P", 2, 0.01, 0.9,
             lambda: f"FUSE CARTRIDGE {r.choice([2, 4, 6, 10, 16, 20, 32])}A {r.choice(['FAST', 'SLOW'])} BLOW"),
            ("ELC", ("ELECTRICAL", "RELAY"), "EA", "P", 2, 0.05, 14.0,
             lambda: f"RELAY {r.choice([12, 24, 48])}VDC {r.choice([1, 2, 4])}P {r.choice([5, 10, 16])}A DIN RAIL"),
            ("PKG", ("PACKAGING", "CARTON"), "EA", "P", 2, 0.4, 1.2,
             lambda: f"CARTON CORRUGATED {r.choice([200, 300, 400, 600])}X{r.choice([200, 300, 400])}X{r.choice([100, 200, 300])}MM"),
            ("PKG", ("PACKAGING", "FILM"), "RL", "P", 2, 2.5, 18.0,
             lambda: f"STRETCH FILM {r.choice([450, 500])}MM X {r.choice([150, 300])}M {r.choice([17, 20, 23])}MU"),
            ("CHM", ("CHEMICAL", "LUBRICANT"), "KG", "P", 2, 1.0, 9.5,
             lambda: f"GREASE {r.choice(['LITHIUM EP2', 'LITHIUM EP3', 'CALCIUM', 'SYNTHETIC'])} {r.choice([1, 5, 18])}KG TUB"),
            ("CHM", ("CHEMICAL", "SOLVENT"), "L", "P", 2, 0.8, 6.0,
             lambda: f"SOLVENT {r.choice(['ISOPROPANOL 99%', 'ACETONE', 'MINERAL SPIRITS'])} {r.choice([1, 5, 20])}L"),
            ("FG", ("FINISHED", "PUMP"), "EA", "FG", 1, 38.0, 1450.0,
             lambda: f"PUMP CENTRIFUGAL {r.choice(['1.5', '2.2', '4', '5.5', '7.5'])}KW {r.choice([230, 400])}V {r.choice(['CAST IRON', 'SS316'])}"),
            ("FG", ("FINISHED", "MOTOR"), "EA", "FG", 1, 42.0, 980.0,
             lambda: f"MOTOR AC {r.choice(['1.5', '2.2', '4', '5.5', '7.5', '11'])}KW {r.choice([2, 4, 6])}POLE IE{r.choice([2, 3])}"),
            ("FG", ("FINISHED", "VALVE"), "EA", "FG", 1, 3.5, 210.0,
             lambda: f"VALVE BALL DN{r.choice([15, 20, 25, 32, 40, 50])} PN{r.choice([16, 40])} {r.choice(['SS316', 'BRASS', 'CARBON STEEL'])}"),
            ("SA", ("SUBASSEMBLY", "KIT"), "EA", "SA", 1, 1.2, 75.0,
             lambda: f"SEAL KIT PUMP {r.choice(['1.5', '2.2', '4', '5.5', '7.5'])}KW {r.choice(['VITON', 'EPDM', 'NBR'])}"),
        ]

    def build_materials(self):
        # Organisations, UoMs, standard conversions, categories.
        for oid, code, master, country, cost in INV_ORGS:
            self.t["MTL_PARAMETERS"].append(dict(ORGANIZATION_ID=oid, ORGANIZATION_CODE=code,
                                                 MASTER_ORGANIZATION_ID=master, PRIMARY_COST_METHOD=cost,
                                                 CALENDAR_CODE=f"{country}_CAL"))
        for name, code, cls, base, desc, rate in UOMS:
            self.t["MTL_UNITS_OF_MEASURE"].append(dict(UNIT_OF_MEASURE=name, UOM_CODE=code, UOM_CLASS=cls,
                                                       BASE_UOM_FLAG=base, DESCRIPTION=desc, DISABLE_DATE=""))
            if rate is not None:
                self.t["MTL_UOM_CONVERSIONS"].append(dict(UNIT_OF_MEASURE=name, UOM_CODE=code, UOM_CLASS=cls,
                                                          INVENTORY_ITEM_ID=0, CONVERSION_RATE=rate,
                                                          DEFAULT_CONVERSION_FLAG="N", DISABLE_DATE=""))
        templates = self.item_templates()
        cat_ids: dict[tuple, int] = {}
        for t in templates:
            if t[1] not in cat_ids:
                cid = self.nid("category")
                cat_ids[t[1]] = cid
                self.t["MTL_CATEGORIES_B"].append(dict(CATEGORY_ID=cid, STRUCTURE_ID=101, SEGMENT1=t[1][0],
                                                       SEGMENT2=t[1][1], DESCRIPTION=f"{t[1][0].title()} - {t[1][1].title()}",
                                                       ENABLED_FLAG="Y"))
        self.cat_ids = cat_ids
        self.items: dict[int, dict] = {}  # item id -> {"rows": {org: row}, ...}
        seq = {p: itertools.count(10001) for p in {t[0] for t in templates}}
        self.seq = seq
        used_desc: set[str] = set()
        by_desc: dict[str, int] = {}

        while len(self.items) < self.n_items:
            t = self.r.choice(templates)
            desc = t[7]()
            if desc in used_desc:
                continue
            used_desc.add(desc)
            iid = self.add_item(t, desc)
            by_desc[desc] = iid
        self.templates = templates
        self.by_desc = by_desc
        self.inject_material_issues()

    def add_item(self, t, desc: str, orgs: list[int] | None = None, segment1: str | None = None,
                 uom: str | None = None) -> int:
        prefix, cat, t_uom, itype, mb, w, price, _ = t
        iid = self.nid("item")
        seg = segment1 or f"{prefix}-{next(self.seq[prefix])}"
        uom = uom or t_uom
        created = self.date(2010)
        weight = round(w * self.r.uniform(0.8, 1.25), 3)
        master_row = dict(INVENTORY_ITEM_ID=iid, ORGANIZATION_ID=MASTER_ORG, SEGMENT1=seg, DESCRIPTION=desc,
                          PRIMARY_UOM_CODE=uom, PRIMARY_UNIT_OF_MEASURE=UOM_NAME.get(uom, uom), ITEM_TYPE=itype,
                          INVENTORY_ITEM_STATUS_CODE="Active", INVENTORY_ITEM_FLAG="Y", STOCK_ENABLED_FLAG="Y",
                          PURCHASING_ITEM_FLAG="Y" if mb == 2 else "N",
                          CUSTOMER_ORDER_FLAG="Y" if itype in ("FG", "SA") else "N", PLANNING_MAKE_BUY_CODE=mb,
                          UNIT_WEIGHT=weight, WEIGHT_UOM_CODE="KG",
                          LIST_PRICE_PER_UNIT=round(price * self.r.uniform(0.7, 1.4), 2),
                          LOT_CONTROL_CODE=2 if cat[0] == "CHEMICAL" else 1,
                          SERIAL_NUMBER_CONTROL_CODE=5 if itype == "FG" else 1,
                          SHELF_LIFE_DAYS=730 if cat[0] == "CHEMICAL" else "",
                          CREATION_DATE=created, LAST_UPDATE_DATE=self.later(created))
        if orgs is None:
            orgs = [o for o, p in [(201, 0.75), (202, 0.4), (203, 0.45)] if self.r.random() < p] or [201]
        rows = {MASTER_ORG: master_row}
        for o in orgs:
            rows[o] = dict(master_row, ORGANIZATION_ID=o)
        for o, row in rows.items():
            self.t["MTL_SYSTEM_ITEMS_B"].append(row)
            for lang in ("US", "D"):
                self.t["MTL_SYSTEM_ITEMS_TL"].append(dict(INVENTORY_ITEM_ID=iid, ORGANIZATION_ID=o, LANGUAGE=lang,
                                                          SOURCE_LANG="US", DESCRIPTION=desc, LONG_DESCRIPTION=""))
        self.t["MTL_ITEM_CATEGORIES"].append(dict(INVENTORY_ITEM_ID=iid, ORGANIZATION_ID=MASTER_ORG,
                                                  CATEGORY_SET_ID=1, CATEGORY_ID=self.cat_ids[cat]))
        if uom in ("BX", "CS", "RL"):
            rate = {"BX": self.r.choice([50, 100, 200]), "CS": self.r.choice([6, 12, 24]),
                    "RL": self.r.choice([1, 2])}[uom]
            name = UOM_NAME[uom]
            self.t["MTL_UOM_CONVERSIONS"].append(dict(UNIT_OF_MEASURE=name, UOM_CODE=uom, UOM_CLASS="Quantity",
                                                      INVENTORY_ITEM_ID=iid, CONVERSION_RATE=rate,
                                                      DEFAULT_CONVERSION_FLAG="N", DISABLE_DATE=""))
        self.items[iid] = dict(rows=rows, template=t, desc=desc)
        return iid

    def inject_material_issues(self):
        r = self.r
        tmpl = {t[1]: t for t in self.templates}
        clean = list(self.items)
        r.shuffle(clean)

        def pick(pred=lambda i: True):
            for k, iid in enumerate(clean):
                if pred(iid):
                    return clean.pop(k)
            raise RuntimeError("not enough items; raise --items")

        def seg(iid):
            return self.items[iid]["rows"][MASTER_ORG]["SEGMENT1"]

        # MAT-DUP-01: near-duplicate descriptions for the same physical part (different item numbers).
        near_dups = [
            (("FASTENER", "BOLT"), "BOLT HEX M10X50 ZINC PLATED", ["Hex Bolt M10 x 50mm Zinc-Plated", "BOLT,HEX,M10X50,ZN PL"]),
            (("BEARING", "BALL"), "BEARING BALL 6204 2RS", ["BALL BEARING 6204-2RS SEALED"]),
            (("FINISHED", "MOTOR"), "MOTOR AC 5.5KW 4POLE IE3", ["AC MOTOR 5,5 KW 4-POLE IE3", "ELEC MOTOR 5.5 KW 4P IE3 EFF"]),
            (("FINISHED", "VALVE"), "VALVE BALL DN25 PN40 SS316", ["BALL VALVE 1IN DN25 PN40 SS 316"]),
            (("CHEMICAL", "SOLVENT"), "SOLVENT ISOPROPANOL 99% 5L", ["IPA ISOPROPYL ALCOHOL 99 PCT 5 LTR"]),
            (("ELECTRICAL", "CABLE"), "CABLE CU 3C 2.5MM2 PVC SHEATHED", ["CABLE COPPER 3 CORE 2.5 SQMM PVC"]),
        ]
        for cat, canon, variants in near_dups:
            t = tmpl[cat]
            base = self.by_desc.get(canon)
            if base is None:
                base = self.add_item(t, canon)
                self.by_desc[canon] = base
            elif base in clean:
                clean.remove(base)
            ids = [base] + [self.add_item(t, v) for v in variants]
            self.issue("MAT-DUP-01", "duplicate", "product",
                       {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": ids},
                       f"Same part under {len(ids)} item numbers ({', '.join(seg(i) for i in ids)}): "
                       + " | ".join(f"'{self.items[i]['desc']}'" for i in ids),
                       "send to duplicate review queue; merge to one product and keep all item numbers in the xref",
                       severity="warning")

        # Traps: descriptions that differ only by a spec value. They are different parts.
        for cat, a, b in [(("FASTENER", "BOLT"), "BOLT HEX M10X50 ZINC PLATED", "BOLT HEX M10X60 ZINC PLATED"),
                          (("FINISHED", "MOTOR"), "MOTOR AC 5.5KW 4POLE IE3", "MOTOR AC 5.5KW 2POLE IE3")]:
            other = self.by_desc.get(b)
            if other is None:
                other = self.add_item(tmpl[cat], b)
            elif other in clean:
                clean.remove(other)
            self.traps.append(dict(trap_id="MAT-NOTDUP-01", object="product",
                                   keys={"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [self.by_desc[a], other]},
                                   description=f"'{a}' and '{b}' are near-identical text but different parts.",
                                   expected_action="do not merge"))

        # MAT-DUP-02: item number differs only by case and whitespace.
        base = pick(lambda i: self.items[i]["template"][0] == "BRG")
        t = self.items[base]["template"]
        dup = self.add_item(t, self.items[base]["desc"].title(), segment1=seg(base).lower() + " ")
        self.issue("MAT-DUP-02", "duplicate", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [base, dup]},
                   f"Item numbers '{seg(base)}' and '{seg(dup)}' differ only by case and a trailing space, "
                   "with the same description.", "merge; S/4 product numbers are upper case")

        # UOM-01: primary UoM code not defined in MTL_UNITS_OF_MEASURE.
        for bad_code, bad_name in [("Ea", "Each"), ("EACH", "Each"), ("PC", "Piece")]:
            iid = pick(lambda i: self.items[i]["rows"][MASTER_ORG]["PRIMARY_UOM_CODE"] == "EA")
            for row in self.items[iid]["rows"].values():
                row["PRIMARY_UOM_CODE"], row["PRIMARY_UNIT_OF_MEASURE"] = bad_code, bad_name
            self.issue("UOM-01", "uom", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid]},
                       f"Primary UoM '{bad_code}' is not defined in MTL_UNITS_OF_MEASURE.",
                       "fix: value-map to EA (S/4 'PC' or 'EA') after confirmation")

        # UOM-02: legacy synonym PCS used for some items; it means the same as EA.
        pcs = []
        for _ in range(4):
            iid = pick(lambda i: self.items[i]["rows"][MASTER_ORG]["PRIMARY_UOM_CODE"] == "EA")
            for row in self.items[iid]["rows"].values():
                row["PRIMARY_UOM_CODE"], row["PRIMARY_UNIT_OF_MEASURE"] = "PCS", "Pieces"
            pcs.append(iid)
        self.issue("UOM-02", "uom", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": pcs},
                   "Items use legacy UoM 'PCS', which converts 1:1 to 'EA'. Two codes for one unit.",
                   "value-map PCS and EA to the same S/4 unit", severity="warning")

        # UOM-03: primary UoM differs between master and child organisation for the same item.
        for _ in range(3):
            iid = pick(lambda i: self.items[i]["rows"][MASTER_ORG]["PRIMARY_UOM_CODE"] == "BX" and len(self.items[i]["rows"]) > 1)
            child = next(o for o in self.items[iid]["rows"] if o != MASTER_ORG)
            row = self.items[iid]["rows"][child]
            row["PRIMARY_UOM_CODE"], row["PRIMARY_UNIT_OF_MEASURE"] = "EA", "Each"
            self.issue("UOM-03", "uom", "product",
                       {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid], "MTL_SYSTEM_ITEMS_B.ORGANIZATION_ID": [MASTER_ORG, child]},
                       f"Item {seg(iid)} has primary UoM BX in the master org but EA in org {child}.",
                       "use the master org UoM as base unit; convert org-level quantities with the item's BX conversion")

        # UOM-04: item-specific UoM (CS) with no conversion to the base unit.
        no_conv = []
        for _ in range(2):
            iid = pick(lambda i: self.items[i]["template"][1][0] == "CHEMICAL" and self.items[i]["rows"][MASTER_ORG]["PRIMARY_UOM_CODE"] == "L")
            for row in self.items[iid]["rows"].values():
                row["PRIMARY_UOM_CODE"], row["PRIMARY_UNIT_OF_MEASURE"] = "CS", "Case"
            no_conv.append(iid)
        self.issue("UOM-04", "uom", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": no_conv},
                   "Primary UoM is Case (CS) but there is no item-specific conversion in MTL_UOM_CONVERSIONS, "
                   "so quantities cannot be converted.", "reject until the business supplies the case size")

        # UOM-05: weight UoM codes written inconsistently.
        for code in ["kg", "Kg", "LBS", "LBS"]:
            iid = pick()
            for row in self.items[iid]["rows"].values():
                row["WEIGHT_UOM_CODE"] = code
                if code == "LBS":
                    row["UNIT_WEIGHT"] = round(float(row["UNIT_WEIGHT"]) * 2.20462, 3)
            self.issue("UOM-05", "uom", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid]},
                       f"Weight UoM '{code}' is not a defined code (expected KG or LB).",
                       "fix: value-map kg/Kg to KG and LBS to LB", severity="warning")

        # MAT-Q-01: missing description.
        iid = pick()
        for row in self.items[iid]["rows"].values():
            row["DESCRIPTION"] = ""
        for tl in self.t["MTL_SYSTEM_ITEMS_TL"]:
            if tl["INVENTORY_ITEM_ID"] == iid:
                tl["DESCRIPTION"] = ""
        self.issue("MAT-Q-01", "mandatory", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid]},
                   "Item has no description (mandatory in S/4).", "reject until fixed")

        # MAT-Q-02: zero or negative unit weight on a stocked item.
        for wgt in [0, -1.5]:
            iid = pick()
            for row in self.items[iid]["rows"].values():
                row["UNIT_WEIGHT"] = wgt
            self.issue("MAT-Q-02", "validity", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid]},
                       f"Stocked item has unit weight {wgt}.", "warn; clear the weight if it is unknown", severity="warning")

        # MAT-Q-03: item type with no mapping to an S/4 product type.
        ids = []
        for _ in range(2):
            iid = pick()
            for row in self.items[iid]["rows"].values():
                row["ITEM_TYPE"] = "ZZ_MISC"
            ids.append(iid)
        self.issue("MAT-Q-03", "value_mapping", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": ids},
                   "Custom item type 'ZZ_MISC' has no S/4 product type mapping.",
                   "ask the user to choose a product type (e.g. HAWA or ROH)")

        # MAT-Q-04: obsolete items still assigned to organisations.
        ids = []
        for _ in range(4):
            iid = pick()
            for row in self.items[iid]["rows"].values():
                row["INVENTORY_ITEM_STATUS_CODE"] = "Obsolete"
            ids.append(iid)
        self.issue("MAT-Q-04", "scope", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": ids},
                   "Item status is 'Obsolete'.", "exclude from migration scope unless stock or open orders exist",
                   severity="info")

        # MAT-Q-05: missing category assignment.
        ids = []
        for _ in range(3):
            iid = pick()
            self.t["MTL_ITEM_CATEGORIES"] = [c for c in self.t["MTL_ITEM_CATEGORIES"] if c["INVENTORY_ITEM_ID"] != iid]
            ids.append(iid)
        self.issue("MAT-Q-05", "mandatory", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": ids},
                   "Item has no category in the Inventory category set, so no material group can be derived.",
                   "reject until a category is assigned, or default after confirmation")

        # MAT-REF-01: item exists in a child org but not in the master org.
        iid = pick(lambda i: len(self.items[i]["rows"]) > 1)
        self.t["MTL_SYSTEM_ITEMS_B"] = [x for x in self.t["MTL_SYSTEM_ITEMS_B"]
                                        if not (x["INVENTORY_ITEM_ID"] == iid and x["ORGANIZATION_ID"] == MASTER_ORG)]
        self.t["MTL_SYSTEM_ITEMS_TL"] = [x for x in self.t["MTL_SYSTEM_ITEMS_TL"]
                                         if not (x["INVENTORY_ITEM_ID"] == iid and x["ORGANIZATION_ID"] == MASTER_ORG)]
        self.issue("MAT-REF-01", "referential", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid]},
                   "Item exists in a child organisation but not in the master organisation (MST).",
                   "reject; the global product record cannot be built")

        # MAT-REF-02: no US-language translation row.
        iid = pick()
        self.t["MTL_SYSTEM_ITEMS_TL"] = [x for x in self.t["MTL_SYSTEM_ITEMS_TL"]
                                         if not (x["INVENTORY_ITEM_ID"] == iid and x["LANGUAGE"] == "US")]
        self.issue("MAT-REF-02", "referential", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": [iid]},
                   "Item has no US row in MTL_SYSTEM_ITEMS_TL; only the German row exists.",
                   "use MTL_SYSTEM_ITEMS_B.DESCRIPTION for the EN text and flag", severity="warning")

        # MAT-Q-06 (computed): descriptions longer than 40 characters (S/4 MAKTX limit).
        long_ids = sorted({x["INVENTORY_ITEM_ID"] for x in self.t["MTL_SYSTEM_ITEMS_B"]
                           if x["ORGANIZATION_ID"] == MASTER_ORG and len(x["DESCRIPTION"]) > 40})
        if long_ids:
            self.issue("MAT-Q-06", "length", "product", {"MTL_SYSTEM_ITEMS_B.INVENTORY_ITEM_ID": long_ids},
                       "Description is longer than 40 characters (S/4 product description limit).",
                       "propose an abbreviation; never truncate silently", severity="warning")

    # =========================================================================
    # Output
    # =========================================================================
    def write(self, out_dir: Path):
        data_dir = out_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        for name, cols in COLUMNS.items():
            with open(data_dir / f"{name}.csv", "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
                w.writeheader()
                for row in self.t[name]:
                    w.writerow({c: row.get(c, "") for c in cols})
        counts = {name: len(rows) for name, rows in self.t.items()}
        by_id: dict[str, int] = {}
        for i in self.issues:
            by_id[i["issue_id"]] = by_id.get(i["issue_id"], 0) + 1
        key = dict(
            source_system="Oracle E-Business Suite R12 (synthetic)",
            generator="tests/fixtures/oracle_ebs/generate.py",
            seed=self.seed,
            parameters=dict(customers=self.n_customers, suppliers=self.n_suppliers, items=self.n_items),
            row_counts=counts,
            reference=dict(operating_units=OPERATING_UNITS,
                           inventory_orgs={code: dict(organization_id=oid, country=c) for oid, code, _, c, _ in INV_ORGS},
                           payment_terms=TERMS),
            issue_counts=by_id,
            issues=self.issues,
            not_duplicates=self.traps,
        )
        with open(out_dir / "expected_issues.json", "w", encoding="utf-8") as f:
            json.dump(key, f, indent=2, ensure_ascii=False)
            f.write("\n")
        return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--customers", type=int, default=150)
    ap.add_argument("--suppliers", type=int, default=80)
    ap.add_argument("--items", type=int, default=300)
    ap.add_argument("--out", type=Path, default=HERE, help="output folder (default: next to this script)")
    a = ap.parse_args()
    g = EbsGenerator(a.seed, a.customers, a.suppliers, a.items)
    g.build_business_partners()
    g.build_materials()
    counts = g.write(a.out)
    width = max(len(k) for k in counts)
    for k, v in counts.items():
        print(f"{k:<{width}}  {v:>6}")
    print(f"\n{len(g.issues)} injected issues, {len(g.traps)} not-duplicate traps -> {a.out / 'expected_issues.json'}")


if __name__ == "__main__":
    main()

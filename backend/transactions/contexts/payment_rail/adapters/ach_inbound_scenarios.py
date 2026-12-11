"""Inbound ACH scenario fixtures: pure data builders for `SimulatedFedAch.inbound_file`.

Each returns the entries an originator's bank sends to Leafy, nothing more: the window, the
settlement date and the clock come from the caller. Receiver account numbers are real customers
of `backend/data/sample/leafy_bank_bian.accounts.json`, so a scenario can be received against the
seeded database. Each originator bank uses its own 8-digit id (the first digits of a routing
number in `ach_directory`), so traces from different scenarios never collide.

Accounts used (type, owner):
  716974731 CURRENT Grace Hopper     212100310 SAVINGS Grace Hopper
  828299311 CURRENT Frida Kahlo      514624177 SAVINGS Frida Kahlo
  989800989 CURRENT Claude Monet     212100477 CURRENT Grace Hopper
  310028841 CURRENT ABC Manufacturing Inc. (CORPORATE)
"""

from __future__ import annotations

from contexts.payment_rail.ports.ach_gateway import AchInboundEntry

# The A-R3 numbers (Dec 3 requirements): the file control states 412 entries and $2,418,900.00 in
# credits; one $22,800.00 entry is malformed, so 411 entries and $2,396,100.00 parse.
A_R3_STATED_ENTRIES = 412
A_R3_STATED_CREDIT_CENTS = 241_890_000
A_R3_MALFORMED_CENTS = 2_280_000
A_R3_MALFORMED_POSITION = 200                 # 1-based, within the file


def happy_payroll() -> list[AchInboundEntry]:
    """Five PPD payroll credits from ABC MFG INC (bank 11122233) to consumer accounts: three
    checking (code 22) and two savings (code 32). Total $6,296.25."""
    def credit(code, account, name, cents, number):
        return AchInboundEntry(
            originator_odfi_id="11122233", company_name="ABC MFG INC", company_id="1123456789",
            sec_code="PPD", transaction_code=code, account_number=account, amount_cents=cents,
            individual_name=name, individual_id=f"EMP{number:05d}", description="PAYROLL")
    return [
        credit("22", "716974731", "GRACE HOPPER", 125_000, 1),
        credit("22", "828299311", "FRIDA KAHLO", 98_050, 2),
        credit("22", "989800989", "CLAUDE MONET", 210_000, 3),
        credit("32", "212100310", "GRACE HOPPER", 132_575, 4),
        credit("32", "514624177", "FRIDA KAHLO", 64_000, 5),
    ]


def ccd_debit() -> list[AchInboundEntry]:
    """The PDF sample's $4,850.00 CCD debit, taken from the other side: NORTHWIND LTD's bank
    (22334455) debits the corporate customer ABC Manufacturing (checking, code 27)."""
    return [AchInboundEntry(
        originator_odfi_id="22334455", company_name="NORTHWIND LTD", company_id="1987654321",
        sec_code="CCD", transaction_code="27", account_number="310028841", amount_cents=485_000,
        individual_name="ABC MANUFACTURING INC", individual_id="INV20261",
        description="INV 20261")]


def a_c3() -> dict[str, list[AchInboundEntry]]:
    """A-C3: a $9,800.00 same-day PPD debit and a $4,000.00 PPD credit for a later window, both
    on Claude Monet's checking account 989800989 (the live run sets its available balance to
    $6,300.00). Deliver `debit` in a same-day window and `credit` in a later one."""
    return {
        "debit": [AchInboundEntry(
            originator_odfi_id="10200030", company_name="CITY POWER", company_id="1555000111",
            sec_code="PPD", transaction_code="27", account_number="989800989",
            amount_cents=980_000, individual_name="CLAUDE MONET", individual_id="ACCT77120",
            description="UTILITY")],
        "credit": [AchInboundEntry(
            originator_odfi_id="31140041", company_name="ACME STAFFING", company_id="1444000222",
            sec_code="PPD", transaction_code="22", account_number="989800989",
            amount_cents=400_000, individual_name="CLAUDE MONET", individual_id="EMP00931",
            description="PAYROLL")],
    }


def a_r3() -> list[AchInboundEntry]:
    """A-R3: 412 intended PPD credits from PAYROLL CO (bank 55507788) to four consumer checking
    accounts in rotation. Entry 200 is the $22,800.00 one, marked `malformed`: the file control
    still counts it, so the parsed file shows 411 entries and $2,396,100.00."""
    accounts = [("716974731", "GRACE HOPPER"), ("828299311", "FRIDA KAHLO"),
                ("989800989", "CLAUDE MONET"), ("212100477", "GRACE HOPPER")]
    good = A_R3_STATED_ENTRIES - 1
    good_total = A_R3_STATED_CREDIT_CENTS - A_R3_MALFORMED_CENTS
    base = good_total // good
    entries = []
    for position in range(1, A_R3_STATED_ENTRIES + 1):
        broken = position == A_R3_MALFORMED_POSITION
        account, name = accounts[position % len(accounts)]
        if broken:
            cents = A_R3_MALFORMED_CENTS
        elif position == A_R3_STATED_ENTRIES:
            cents = good_total - base * (good - 1)         # the last good entry takes the rest
        else:
            cents = base
        entries.append(AchInboundEntry(
            originator_odfi_id="55507788", company_name="PAYROLL CO", company_id="1666000333",
            sec_code="PPD", transaction_code="22", account_number=account, amount_cents=cents,
            individual_name=name, individual_id=f"EMP{position:05d}", description="PAYROLL",
            malformed=broken))
    return entries


# The names the operator route accepts. They double as the file header's 8-character reference code,
# which is how `Inbound/Retransmit` finds the entries to send again (the simulator keeps no files).
SCENARIOS = {
    "PAYROLL": happy_payroll,
    "CCD-DR": ccd_debit,
    "A-C3-DR": lambda: a_c3()["debit"],
    "A-C3-CR": lambda: a_c3()["credit"],
    "A-R3": a_r3,
}

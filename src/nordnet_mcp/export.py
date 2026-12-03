"""`nordnet-export`: log in by QR, download transactions and positions, exit.

Writes Nordnet's own export layouts so tools built for the manual web
export can read the result unchanged:

* `transactions-and-notes-export.csv`: the 30-column transactions export
  (UTF-16 LE with BOM, tab-separated, CRLF, Swedish decimal commas).
* `aktier_kontonummer-<account number>_<YYYY-MM-DD>.csv`: one holdings file
  per depot account, in the layout of the web's holdings export.

Security properties, by design:

* The session token lives only in process memory. Nothing is written to
  disk except the two file types above; nothing is logged.
* No keepalive: log in, fetch, exit.
* An allowlist (see `ALLOWLIST`) rejects any request the export does not
  need, before it is sent.
* Output is masked: account numbers are printed as their last three digits.
* It refuses to run inside an AI coding agent session (`CLAUDECODE` set), so
  raw account rows never pass through an agent's transcript.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import datetime as dt
import io
import os
import re
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import qrcode

from nordnet_mcp import auth, net
from nordnet_mcp.client import NordnetClient

NNTECH = r"api\.prod\.nntech\.io"


def _www(market: str) -> str:
    return rf"www\.nordnet\.{market}"


def _public(market: str) -> str:
    return rf"public\.nordnet\.{market}"


def allowlist(market: str) -> list[net.Rule]:
    www, pub = _www(market), _public(market)
    return [
        # Mobile BankID (QR), as on nordnet.se's login page
        ("POST", NNTECH, r"/authentication/v1/methods/swedish-bankid/authentication-orders"),
        ("GET", NNTECH, r"/authentication/v1/methods/swedish-bankid/authentication-orders/[0-9A-Za-z-]+"),
        # Nordnet-app QR login (LUNA), as in auth.py
        ("GET", NNTECH, r"/authentication/v1/methods/luna/start"),
        ("POST", NNTECH, r"/authentication/v1/methods/luna/poll"),
        ("GET", www, r"/next-external/csrf"),
        ("POST", www, r"/nnxapi/authentication/v2/sessions"),
        ("POST", www, r"/api/2/authentication/nnx-session/login"),
        ("GET", www, r"/nnxapi/authentication/v2/sessions/verify"),
        # ntag: auth._fetch_ntag loads an HTML page (GET only, no API path)
        ("GET", www, r"/(?!api/|nnxapi/)[^?]*"),
        # short-lived JWT for api.prod.nntech.io
        ("POST", www, r"/nnxapi/authorization/v1/tokens"),
        # data: accounts, positions, transactions (read only)
        ("GET", pub, r"/api/2/accounts"),
        ("GET", pub, r"/api/2/accounts/\d+/positions"),
        ("POST", NNTECH, r"/transaction/transaction-and-notes/v2/transactions/page"),
    ]


# --------------------------------------------------------------------------
# formatting (pure functions; unit-tested)

TX_HEADER = [
    "Id", "Bokföringsdag", "Affärsdag", "Likviddag", "Depå", "Transaktionstyp",
    "Värdepapper", "ISIN", "Antal", "Kurs", "Ränta", "Total Avgift", "Valuta",
    "Belopp", "Valuta", "Inköpsvärde", "Valuta", "Resultat", "Valuta",
    "Totalt antal", "Saldo", "Växlingskurs", "Transaktionstext",
    "Makuleringsdatum", "Notanummer", "Verifikationsnummer", "Courtage",
    "Valuta", "Referensvalutakurs", "Initial låneränta",
]

NBSP = "\xa0"
HOLDINGS_HEADER = [
    "Namn", "Valuta", "Antal", "GAV", "Idag %", "Senaste kurs",
    f"Belåningsv.{NBSP}SEK", "Värde", f"Värde{NBSP}SEK", "Avkast. %",
    f"Avkast.{NBSP}SEK", "ISIN", "Market",
]

TX_REQUIRED = ("backofficeTransactionId", "accountNumber", "transactionTypeName",
               "accountingDate", "amount", "balance")
POS_REQUIRED = ("qty", "instrument", "market_value", "market_value_acc")
POS_INSTRUMENT_REQUIRED = ("name", "isin_code", "currency")
NO_POSITIONS = {"KRED_KONTO", "SPARKONTO"}


class ExportError(RuntimeError):
    pass


def num(x) -> str:
    """Number -> Swedish decimal string; None -> ''."""
    if x is None or x == "":
        return ""
    d = Decimal(str(x))
    s = format(d.normalize(), "f") if d == d.to_integral() else format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s.replace(".", ",")


def _money(o: dict | None) -> tuple[str, str]:
    if not o or o.get("value") is None:
        return "", ""
    return num(o["value"]), (o.get("currencyCode") or o.get("currency") or "")


def _day(s: str | None) -> str:
    return (s or "")[:10]


def tx_row(r: dict) -> list[str]:
    missing = [k for k in TX_REQUIRED if r.get(k) in (None, "")]
    if missing:
        raise ExportError(f"transaction row lacks {missing} (field names only)")
    qty = r.get("quantity")
    price, _ = _money(r.get("price"))
    charges, charges_ccy = _money(r.get("totalCharges"))
    amount, amount_ccy = _money(r.get("amount"))
    acq, acq_ccy = _money(r.get("acquisitionCost"))
    note = r.get("noteInfo") or {}
    courtage, courtage_ccy = _money(note.get("commission"))
    interest, _ = _money(note.get("interest"))
    fxa = r.get("currencyAccountFxApproximation") or {}
    fx = r.get("fxPrice")
    if fx is None:
        fx = fxa.get("paymentToAccountCurrencyFxRate")
    return [
        str(r["backofficeTransactionId"]),
        _day(r.get("accountingDate")),
        _day(r.get("businessDate")),
        _day(r.get("settlementDate")),
        str(r["accountNumber"]),
        r["transactionTypeName"],
        r.get("instrumentName") or "",
        r.get("isinCode") or "",
        num(abs(Decimal(str(qty)))) if qty not in (None, "") else "",
        price,
        interest,
        charges, charges_ccy,
        amount, amount_ccy,
        acq, acq_ccy,
        "", "",            # Resultat, Valuta: not in the API
        "",                # Totalt antal: not in the API
        num((r.get("balance") or {}).get("value")),
        num(fx),
        r.get("transactionText") or "",
        "",                # Makuleringsdatum: cancellations are excluded
        str(r.get("contractNoteNumber") or ""),
        str(r.get("verificationNumber") or ""),
        courtage, courtage_ccy,
        "",                # Referensvalutakurs
        "",                # Initial låneränta
    ]


def position_row(p: dict) -> list[str]:
    missing = [k for k in POS_REQUIRED if p.get(k) in (None, "")]
    inst = p.get("instrument") or {}
    missing += [f"instrument.{k}" for k in POS_INSTRUMENT_REQUIRED if inst.get(k) in (None, "")]
    if missing:
        raise ExportError(f"position lacks {missing} (field names only)")
    value_sek = (p.get("market_value_acc") or {}).get("value")
    pawn = p.get("pawn_percent")
    lending = (Decimal(str(value_sek)) * Decimal(str(pawn)) / 100) if (pawn is not None and value_sek is not None) else None
    return [
        inst["name"],
        inst["currency"],
        num(p["qty"]),
        num((p.get("acq_price") or {}).get("value")),
        "",
        num((p.get("main_market_price") or {}).get("value")),
        num(lending.quantize(Decimal("0.01")) if lending is not None else None),
        num(p["market_value"].get("value")),
        num(value_sek),
        "", "",
        inst["isin_code"],
        "",
    ]


def write_table(path: Path, header: list[str], rows: list[list[str]]) -> None:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, delimiter="\t", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    w.writerow(header)
    w.writerows(rows)
    path.write_bytes(b"\xff\xfe" + buf.getvalue().encode("utf-16-le"))


def latest_booking(parent: Path) -> dt.date | None:
    """Latest Bokföringsdag in the newest dated upload folder under `parent`
    that holds a transactions export."""
    folders = sorted((p for p in parent.iterdir() if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)),
                     reverse=True) if parent.is_dir() else []
    for folder in folders:
        best = None
        for f in folder.glob("*.csv"):
            raw = f.read_bytes()
            if not raw.startswith(b"\xff\xfe"):
                continue
            rows = list(csv.reader(io.StringIO(raw.decode("utf-16"), newline=""), delimiter="\t"))
            if not rows or "Bokföringsdag" not in rows[0]:
                continue
            i = rows[0].index("Bokföringsdag")
            for r in rows[1:]:
                if len(r) > i and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r[i].strip()):
                    d = dt.date.fromisoformat(r[i].strip())
                    best = d if best is None or d > best else best
        if best:
            return best
    return None


def mask(accno) -> str:
    return "…" + str(accno)[-3:]


# --------------------------------------------------------------------------
# network


_jar: httpx.Cookies | None = None   # cookies from the login, in memory only


UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"


def _code(r: httpx.Response) -> str:
    """What a failed response says about itself: Nordnet's error code, or its
    content type and length. Never body text or values."""
    try:
        body = r.json()
    except ValueError:
        return f" ({r.headers.get('content-type', 'no content-type')}, {len(r.content)} bytes)"
    if isinstance(body, dict):
        code = body.get("code") or body.get("errorCode") or body.get("error")
        if isinstance(code, str) and len(code) <= 60:
            return f" ({code})"
        return f" (keys: {sorted(body)[:6]})"
    return ""


def _cookie_names(jar: httpx.Cookies | None) -> str:
    return ",".join(sorted({c.name for c in jar.jar})) if jar is not None else "none"


BANKID = "https://api.prod.nntech.io/authentication/v1/methods/swedish-bankid/authentication-orders"


def _qr_text(data: str) -> str:
    qr = qrcode.QRCode(border=2)
    qr.add_data(data)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()


async def _bankid_order(http: httpx.AsyncClient, headers: dict) -> str | None:
    """One BankID QR order: start, show the animated code, poll. Returns the
    order reference when approved, None when the order ended unapproved."""
    r = await http.post(f"{BANKID}?useCase=QR", headers=headers)
    r.raise_for_status()
    ref = r.json().get("orderReference")
    if not ref:
        raise ExportError("BankID start returned no orderReference")
    tty, last_qr, said = sys.stdout.isatty(), None, False
    while True:
        p = await http.get(f"{BANKID}/{ref}", headers=headers)
        p.raise_for_status()
        d = p.json()
        status, hint = d.get("status"), d.get("hintCode")
        if status == "PENDING":
            qr_data = d.get("qrData")
            if hint == "outstandingTransaction" and qr_data and qr_data != last_qr:
                last_qr = qr_data
                if tty:
                    sys.stdout.write("\x1b[H\x1b[2J")     # redraw in place: the code changes every second
                print("Open the BankID app and scan (the code refreshes every second):\n")
                print(_qr_text(qr_data), flush=True)
            elif hint == "userSign" and not said:
                said = True
                print("Scanned; approve in the BankID app.", flush=True)
            await asyncio.sleep(1)
            continue
        if status == "COMPLETE":
            return ref
        if status == "FAILED":
            print(f"BankID order ended ({hint or 'failed'}).", flush=True)
            return None
        raise ExportError(f"unexpected BankID status {status!r}")


async def login_bankid(client: NordnetClient, market: str) -> None:
    """Mobile BankID on another device (QR), as nordnet.se's login page does it.

    One client and one cookie jar for the whole sequence, like a browser tab:
    load the login page, run the BankID order, create the session
    (SWEDISH_BANKID, body from Nordnet's login bundle), the on-prem bridge,
    load the overview page (ntag), verify. The jar is kept in memory for the
    JWT call and dropped at exit."""
    global _jar
    if market != "se":
        raise ExportError("BankID login is Swedish only; use --login app for other markets")
    www = f"https://www.nordnet.{market}"
    api = {"Origin": www, "Referer": f"{www}/", "Accept": "application/json"}
    async with net.client(follow_redirects=True,
                          headers={"User-Agent": UA, "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8"}) as http:
        (await http.get(f"{www}/loggain", headers={"Accept": "text/html"})).raise_for_status()
        ref = None
        for attempt in range(3):
            ref = await _bankid_order(http, api)
            if ref:
                break
            if attempt < 2:
                print("New code:", flush=True)
        if not ref:
            raise ExportError("no BankID login after three orders")

        (await http.get(f"{www}/next-external/csrf")).raise_for_status()
        r = await http.post(
            f"{www}/nnxapi/authentication/v2/sessions",
            headers={**api, "ntag": auth._ntag},
            json={"authenticationProvider": "SWEDISH_BANKID", "countryCode": market.upper(),
                  "swedishBankId": {"orderReference": ref}},
        )
        if r.status_code not in (200, 204):
            raise ExportError(f"session creation failed: HTTP {r.status_code}{_code(r)}")
        token = r.cookies.get("NNX_SESSION_ID") or http.cookies.get("NNX_SESSION_ID")
        if not token:
            raise ExportError("no session cookie after BankID login")

        b = await http.post(f"{www}/api/2/authentication/nnx-session/login",
                            headers={**api, "client-id": "NEXT", "ntag": auth.NTAG_SENTINEL}, json={})
        if b.status_code >= 400:
            raise ExportError(f"session bridge failed: HTTP {b.status_code}{_code(b)}")

        page = await http.get(f"{www}/oversikt", headers={"Accept": "text/html"})
        page.raise_for_status()
        m = auth.NTAG_RE.search(page.text)
        if m:
            auth._ntag = m.group(1)

        v = await http.get(f"{www}/nnxapi/authentication/v2/sessions/verify",
                           headers={**api, "client-id": "NEXT", "ntag": auth._ntag})
        v.raise_for_status()
        if not v.json().get("hasOnpremSession"):
            raise ExportError("BankID approved, but Nordnet reports no working session")
        _jar = httpx.Cookies(http.cookies)

    client.session_token = token
    client.client_id = "NEXT"
    print("Logged in.", flush=True)


async def login(client: NordnetClient, market: str) -> None:
    for attempt in range(3):
        order = await auth._start_order()
        url = f"https://www.nordnet.{market}/login/web/app?signing_nonce={order['signing_nonce']}"
        qr = qrcode.QRCode(border=2)
        qr.add_data(url)
        qr.make(fit=True)
        print("\nScan with the Nordnet app (code valid ~100 s):\n", flush=True)
        qr.print_ascii(out=sys.stdout, invert=True)
        said_captured = False
        while True:
            await asyncio.sleep(2)
            res = await auth._poll_once()
            s = res["status"]
            if s in ("signed", "already_authenticated"):
                print("Logged in.", flush=True)
                return
            if s == "captured" and not said_captured:
                print("Scanned; approve in the app.", flush=True)
                said_captured = True
            elif s == "expired":
                print("Code expired." + (" New code:" if attempt < 2 else ""), flush=True)
                break
            elif s == "error":
                raise ExportError(res.get("message", "login failed"))
    raise ExportError("no login after three codes")


async def jwt(market: str, token: str) -> str:
    www = f"https://www.nordnet.{market}"
    headers = {"Accept": "*/*", "Origin": www, "Referer": f"{www}/", "User-Agent": UA}
    if _jar is None:
        headers["Cookie"] = f"NNX_SESSION_ID={token}"
    async with net.client(cookies=_jar) as http:
        r = await http.post(f"{www}/nnxapi/authorization/v1/tokens", headers=headers, json={})
        if r.status_code >= 400:
            raise ExportError(f"token endpoint: HTTP {r.status_code}{_code(r)}; cookies held: {_cookie_names(_jar)}")
        value = r.json().get("jwt")
    if not value:
        raise ExportError("token endpoint returned no jwt")
    return value


class Transactions:
    def __init__(self, market: str, token: str, locale: str):
        self.market, self.token, self.locale = market, token, locale
        self._jwt: str | None = None

    async def _post(self, http, body: dict):
        www = f"https://www.nordnet.{self.market}"
        for retry in range(2):
            if self._jwt is None:
                self._jwt = await jwt(self.market, self.token)
            r = await http.post(
                "https://api.prod.nntech.io/transaction/transaction-and-notes/v2/transactions/page",
                headers={"Authorization": f"Bearer {self._jwt}", "Accept": "*/*",
                         "Content-Type": "application/json", "Origin": www, "Referer": f"{www}/",
                         "x-locale": self.locale, "Accept-Language": self.locale},
                json=body,
            )
            if r.status_code == 401 and retry == 0:
                self._jwt = None      # expired JWT: fetch a fresh one once
                continue
            if r.status_code >= 400:
                raise ExportError(f"transactions page: HTTP {r.status_code}")
            return r.json()

    async def fetch(self, account_uuid: str, start: dt.date, end: dt.date, limit: int = 50) -> list[dict]:
        out, offset = [], 0
        async with net.client() as http:
            while True:
                page = await self._post(http, {
                    "accountIds": [account_uuid], "fromDate": start.isoformat(), "toDate": end.isoformat(),
                    "offset": offset, "limit": limit, "sort": "ACCOUNTING_DATE", "sortOrder": "DESC",
                    "includeCancellations": False, "transactionTypeFilters": [],
                })
                if not isinstance(page, list):
                    raise ExportError("transactions page: unexpected response shape")
                out.extend(page)
                if len(page) < limit:
                    return out
                offset += limit


UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


async def run(args) -> int:
    market = args.host.rsplit(".", 1)[-1].lower()
    net.enforce(allowlist(market))
    client = NordnetClient(session_token=None, host=args.host)
    auth.configure(client, host=args.host)
    try:
        await (login_bankid if args.login == "bankid" else login)(client, market)
        accounts = await client.get("/accounts", params={"include_credit_accounts": "true"})
        if not isinstance(accounts, list) or not accounts:
            raise ExportError("no accounts returned")
        tx = Transactions(market, client.session_token, args.locale)
        tx_rows, today = [], dt.date.today()
        snapshots: dict[str, list[list[str]]] = {}
        for a in accounts:
            accno, code, uuid = a.get("accno"), a.get("account_code") or a.get("type"), a.get("account_id")
            if accno is None or not isinstance(uuid, str) or not UUID.fullmatch(uuid):
                raise ExportError(f"account entry lacks accno or a UUID account_id (keys: {sorted(a)})")
            rows = await tx.fetch(uuid, args.start, args.end)
            tx_rows.extend(tx_row(r) for r in rows)
            dates = sorted(_day(r.get("accountingDate")) for r in rows)
            line = f"  {mask(accno):6} {code or '?':12} {len(rows):5} transactions"
            if dates:
                line += f"  {dates[0]} – {dates[-1]}"
            if code not in NO_POSITIONS:
                pos = await client.get(f"/accounts/{a['accid']}/positions")
                snapshots[str(accno)] = [position_row(p) for p in (pos or [])]
                line += f"  {len(snapshots[str(accno)]):3} positions"
            print(line, flush=True)
    finally:
        global _jar
        client.session_token = None
        _jar = None
        await client.close()
        net.disable()

    tx_rows.sort(key=lambda r: (r[1], int(r[0])), reverse=True)   # newest first, like the web export
    args.out.mkdir(parents=True, exist_ok=True)
    write_table(args.out / "transactions-and-notes-export.csv", TX_HEADER, tx_rows)
    for accno, rows in snapshots.items():
        write_table(args.out / f"aktier_kontonummer-{accno}_{today.isoformat()}.csv", HOLDINGS_HEADER, rows)
    print(f"\nWrote {len(tx_rows)} transactions and {len(snapshots)} holdings files to {args.out}", flush=True)
    return 0


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="nordnet-export", description=__doc__.split("\n")[0])
    p.add_argument("--out", type=Path, required=True, help="new or empty folder to write into")
    p.add_argument("--from", dest="start", type=dt.date.fromisoformat, help="first booking date (YYYY-MM-DD)")
    p.add_argument("--to", dest="end", type=dt.date.fromisoformat, default=dt.date.today(), help="last booking date (default today)")
    p.add_argument("--full", action="store_true", help="whole history (from 2000-01-01)")
    p.add_argument("--after-latest-in", type=Path, metavar="DIR",
                   help="start OVERLAP_DAYS before the latest booking in DIR's newest dated upload folder")
    p.add_argument("--overlap-days", type=int, default=35)
    p.add_argument("--host", default=os.environ.get("NORDNET_HOST", "public.nordnet.se"))
    p.add_argument("--locale", default="sv-SE")
    p.add_argument("--login", choices=("bankid", "app"), default="bankid",
                   help="bankid: Mobile BankID QR (default, Sweden); app: Nordnet-app QR (LUNA)")
    args = p.parse_args(argv)
    chosen = sum(bool(x) for x in (args.start, args.full, args.after_latest_in))
    if chosen != 1:
        p.error("give exactly one of --from, --full, --after-latest-in")
    if args.full:
        args.start = dt.date(2000, 1, 1)
    elif args.after_latest_in:
        last = latest_booking(args.after_latest_in)
        if last is None:
            p.error(f"no transactions export found under {args.after_latest_in}")
        args.start = last - dt.timedelta(days=args.overlap_days)
    if args.start > args.end:
        p.error("--from is after --to")
    return args


def main(argv=None) -> int:
    if os.environ.get("CLAUDECODE"):
        print("nordnet-export refuses to run inside an AI agent session; run it in your own terminal.",
              file=sys.stderr)
        return 2
    args = parse_args(argv)
    if args.out.exists() and any(args.out.iterdir()):
        print(f"{args.out} already has files; give a new or empty folder.", file=sys.stderr)
        return 2
    print(f"Window {args.start} – {args.end}; output {args.out}", flush=True)
    try:
        return asyncio.run(run(args))
    except (ExportError, net.BlockedRequest) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPStatusError as exc:
        # host and path only: queries and headers may carry identifiers
        print(f"Export failed: HTTP {exc.response.status_code} on {exc.request.url.host}{exc.request.url.path}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"Export failed: network error ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

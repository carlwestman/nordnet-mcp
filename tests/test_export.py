# tests/test_export.py — synthetic data only; no real account data.
import csv
import datetime as dt
import io

import httpx
import pytest

from nordnet_mcp import export, net

TRADE = {
    "transactionId": "00000000-0000-0000-0000-000000000001",
    "backofficeTransactionId": 1000000001,
    "accountId": "00000000-0000-0000-0000-0000000000aa",
    "accountNumber": 11111111,
    "transactionTypeName": "SÅLT",
    "transactionTypeCode": "SL",
    "verificationNumber": 2000000001,
    "contractNoteNumber": 3000000001,
    "instrumentName": "Example Fund ETF",
    "isinCode": "IE0000000001",
    "accountingDate": "2026-11-30",
    "businessDate": "2026-11-26",
    "valueDate": "2026-11-30",
    "settlementDate": "2026-11-30",
    "quantity": -12,
    "price": {"currencyCode": "EUR", "value": 101.25},
    "amount": {"currencyCode": "EUR", "value": 1213.5},
    "balance": {"currencyCode": "EUR", "value": 1500.05},
    "totalCharges": {"currencyCode": "EUR", "value": 1.5},
    "acquisitionCost": {"currencyCode": "EUR", "value": 1100},
    "noteInfo": {"commission": {"currencyCode": "EUR", "value": 1.5}},
}

DIVIDEND = {
    "backofficeTransactionId": 1000000002,
    "accountNumber": 11111111,
    "transactionTypeName": "UTDELNING",
    "accountingDate": "2026-12-01",
    "businessDate": "2026-12-01",
    "settlementDate": "2026-12-01",
    "isinCode": "US0000000002",
    "quantity": 40,
    "price": {"value": 0.25},
    "amount": {"currencyCode": "SEK", "value": 95.4},
    "balance": {"currencyCode": "SEK", "value": -10.0},
    "transactionText": "UTDELNING EXAMPLE",
    "currencyAccountFxApproximation": {"paymentToAccountCurrencyFxRate": 9.54},
}

POSITION = {
    "qty": 40,
    "instrument": {"name": "Example Inc", "isin_code": "US0000000002", "currency": "USD"},
    "acq_price": {"value": 50.0, "currency": "USD"},
    "main_market_price": {"value": 60.0, "currency": "USD"},
    "market_value": {"value": 2400.0, "currency": "USD"},
    "market_value_acc": {"value": 22896.0, "currency": "SEK"},
    "pawn_percent": 70,
}


def read(path):
    raw = path.read_bytes()
    assert raw[:2] == b"\xff\xfe"
    text = raw.decode("utf-16")
    assert "\r\n" in text
    return list(csv.reader(io.StringIO(text, newline=""), delimiter="\t"))


def test_num_swedish():
    assert export.num(1213.5) == "1213,5"
    assert export.num(-10.0) == "-10"
    assert export.num(100) == "100"
    assert export.num(0.00001) == "0,00001"
    assert export.num(None) == ""


def test_tx_row_trade_maps_columns():
    row = dict(zip(range(30), export.tx_row(TRADE)))
    h = export.TX_HEADER
    by = {f"{h[i-1]}_{h[i]}" if h.count(h[i]) > 1 else h[i]: v for i, v in row.items()}
    assert by["Id"] == "1000000001"                      # backofficeTransactionId == CSV Id
    assert by["Depå"] == "11111111"
    assert by["Transaktionstyp"] == "SÅLT"
    assert by["Antal"] == "12"                           # magnitude, type gives direction
    assert by["Kurs"] == "101,25"
    assert by["Belopp"] == "1213,5" and by["Belopp_Valuta"] == "EUR"
    assert by["Saldo"] == "1500,05"
    assert by["Courtage"] == "1,5" and by["Courtage_Valuta"] == "EUR"
    assert by["Verifikationsnummer"] == "2000000001"
    assert by["Totalt antal"] == ""


def test_tx_row_dividend_fx():
    r = export.tx_row(DIVIDEND)
    assert r[export.TX_HEADER.index("Växlingskurs")] == "9,54"
    assert r[export.TX_HEADER.index("Transaktionstext")] == "UTDELNING EXAMPLE"


def test_tx_row_missing_field_fails_without_values():
    bad = {k: v for k, v in TRADE.items() if k != "balance"}
    with pytest.raises(export.ExportError) as e:
        export.tx_row(bad)
    assert "balance" in str(e.value) and "11111111" not in str(e.value)


def test_position_row_and_lending_value():
    r = export.position_row(POSITION)
    h = export.HOLDINGS_HEADER
    assert r[h.index("ISIN")] == "US0000000002"
    assert r[h.index("Antal")] == "40"
    assert r[h.index("Värde\xa0SEK")] == "22896"
    assert r[h.index("Belåningsv.\xa0SEK")] == "16027,2"


def test_position_missing_isin_fails():
    bad = {**POSITION, "instrument": {"name": "X", "currency": "SEK"}}
    with pytest.raises(export.ExportError):
        export.position_row(bad)


def test_write_table_roundtrip(tmp_path):
    p = tmp_path / "t.csv"
    export.write_table(p, export.TX_HEADER, [export.tx_row(TRADE), export.tx_row(DIVIDEND)])
    rows = read(p)
    assert rows[0] == export.TX_HEADER and len(rows) == 3


def test_latest_booking(tmp_path):
    for name, day in (("2026-11-03", "2026-11-02"), ("2026-11-24", "2026-11-21")):
        d = tmp_path / name
        d.mkdir()
        r = dict(TRADE, accountingDate=day)
        export.write_table(d / "x.csv", export.TX_HEADER, [export.tx_row(r)])
    (tmp_path / "2026-11-30").mkdir()      # newest folder without an export is skipped
    assert export.latest_booking(tmp_path) == dt.date(2026, 11, 21)


def test_allowlist_blocks_other_calls():
    net.enforce(export.allowlist("se"))
    try:
        assert net.allowed("POST", "api.prod.nntech.io", "/transaction/transaction-and-notes/v2/transactions/page")
        assert net.allowed("GET", "public.nordnet.se", "/api/2/accounts/7/positions")
        assert not net.allowed("POST", "public.nordnet.se", "/api/2/accounts/7/orders")
        assert not net.allowed("GET", "public.nordnet.se", "/api/2/accounts/7/orders")
        assert not net.allowed("DELETE", "public.nordnet.se", "/api/2/accounts/7/orders/1")
        assert not net.allowed("GET", "www.nordnet.se", "/api/2/accounts")
        assert not net.allowed("GET", "evil.example", "/")
    finally:
        net.disable()


@pytest.mark.asyncio
async def test_blocked_request_never_sent():
    sent = []
    transport = httpx.MockTransport(lambda req: sent.append(req) or httpx.Response(200))
    net.enforce(export.allowlist("se"))
    try:
        async with net.client(transport=transport) as http:
            with pytest.raises(net.BlockedRequest):
                await http.post("https://public.nordnet.se/api/2/accounts/7/orders")
        assert sent == []
    finally:
        net.disable()


def test_refuses_inside_agent_session(monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    assert export.main(["--out", "/nonexistent", "--full"]) == 2
    assert "refuses" in capsys.readouterr().err


def test_refuses_nonempty_out(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    (tmp_path / "existing.csv").write_text("x")
    assert export.main(["--out", str(tmp_path), "--full"]) == 2


def test_window_options(tmp_path):
    with pytest.raises(SystemExit):
        export.parse_args(["--out", str(tmp_path)])                       # none given
    with pytest.raises(SystemExit):
        export.parse_args(["--out", str(tmp_path), "--full", "--from", "2026-01-01"])
    a = export.parse_args(["--out", str(tmp_path), "--from", "2026-11-01", "--to", "2026-12-01"])
    assert a.start == dt.date(2026, 11, 1)


@pytest.mark.asyncio
async def test_bankid_login_flow(monkeypatch, capsys):
    """Start -> PENDING (QR) -> PENDING (userSign) -> COMPLETE -> session -> bridge -> verify."""
    from nordnet_mcp import auth
    from nordnet_mcp.client import NordnetClient

    polls = iter([
        {"status": "PENDING", "hintCode": "outstandingTransaction", "qrData": "bankid.a.0.b"},
        {"status": "PENDING", "hintCode": "outstandingTransaction", "qrData": "bankid.a.1.c"},
        {"status": "PENDING", "hintCode": "userSign"},
        {"status": "COMPLETE"},
    ])
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.host, req.url.path))
        path = req.url.path
        if path.endswith("/authentication-orders"):
            assert req.url.params["useCase"] == "QR"
            return httpx.Response(200, json={"orderReference": "ref-1"})
        if path.endswith("/authentication-orders/ref-1"):
            return httpx.Response(200, json=next(polls))
        if path == "/next-external/csrf":
            return httpx.Response(200, headers={"set-cookie": "_csrf=x; Path=/"})
        if path == "/nnxapi/authentication/v2/sessions":
            body = __import__("json").loads(req.content)
            assert body == {"authenticationProvider": "SWEDISH_BANKID", "countryCode": "SE",
                            "swedishBankId": {"orderReference": "ref-1"}}
            return httpx.Response(200, headers={"set-cookie": "NNX_SESSION_ID=tok; Path=/"})
        if path == "/api/2/authentication/nnx-session/login":
            return httpx.Response(200, json={}, headers={"set-cookie": "BRIDGE=b; Path=/"})
        if path == "/nnxapi/authorization/v1/tokens":
            cookie = req.headers.get("cookie", "")
            if all(c in cookie for c in ("NNX_SESSION_ID=tok", "BRIDGE=b", "PAGE=p")):
                return httpx.Response(201, json={"jwt": "j"})
            return httpx.Response(400, json={"code": "MISSING_COOKIE"})
        if path == "/nnxapi/authentication/v2/sessions/verify":
            return httpx.Response(200, json={"hasOnpremSession": True})
        if path == "/loggain":
            return httpx.Response(200, text="<html></html>", headers={"set-cookie": "PAGE=p; Path=/"})
        if path == "/oversikt":
            return httpx.Response(200, text='<script>x={\\"ntag\\":\\"abc-123\\"}</script>')
        if path == "/":
            return httpx.Response(200, text="")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_client = net.client
    monkeypatch.setattr(net, "client", lambda **kw: real_client(transport=transport, **kw))
    async def no_sleep(_): return None
    monkeypatch.setattr(export.asyncio, "sleep", no_sleep)

    net.enforce(export.allowlist("se"))
    try:
        client = NordnetClient(session_token=None, host="public.nordnet.se")
        auth.configure(client, host="public.nordnet.se")
        await export.login_bankid(client, "se")
        assert await export.jwt("se", client.session_token) == "j"   # the jar carries the bridge cookie
        await client.close()
    finally:
        net.disable()
    assert client.session_token == "tok" and client.client_id == "NEXT"
    out = capsys.readouterr().out
    assert "Scanned; approve" in out and "Logged in." in out
    assert ("POST", "www.nordnet.se", "/nnxapi/authentication/v2/sessions") in seen
    assert auth._ntag == "abc-123"                                   # read from the overview page

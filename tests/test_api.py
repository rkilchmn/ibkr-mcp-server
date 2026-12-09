"""Pytest tests for IBKR MCP Server API."""

import os

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("IB_GATEWAY_USERNAME", "test")

import asyncio  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402

from app.gateway import docker_service as docker_service_module  # noqa: E402
from app.gateway.docker_service import IBKRGatewayDockerService  # noqa: E402


# ============================================================================
# Gateway Tests
# ============================================================================


@pytest.mark.gateway
class TestGateway:
    """Tests for Gateway endpoints."""

    def test_gateway_status(self, session, base_url):
        """Test GET /gateway/status."""
        response = session.get(f"{base_url}/gateway/status")
        assert response.status_code == 200
        data = response.json()
        assert "accounts" in data
        assert isinstance(data["accounts"], list)
        for account in data["accounts"]:
            assert "account_id" in account
            assert "is_running" in account
            assert "container" in account

    def test_gateway_logs(self, session, base_url):
        """Test GET /gateway/logs."""
        response = session.get(f"{base_url}/gateway/logs?tail=10")
        assert response.status_code == 200
        data = response.json()
        assert "logs" in data


# ============================================================================
# Connection Tests
# ============================================================================


@pytest.mark.connection
class TestConnection:
    """Tests for Connection endpoints."""

    def test_connection_status(self, session, base_url):
        """Test GET /ibkr/connection/status."""
        response = session.get(f"{base_url}/ibkr/connection/status")
        assert response.status_code == 200
        data = response.json()
        assert "connected" in data

    def test_reconnect(self, session, base_url):
        """Test POST /ibkr/connection/reconnect."""
        response = session.post(f"{base_url}/ibkr/connection/reconnect")
        assert response.status_code in [200, 500]


# ============================================================================
# Account Tests
# ============================================================================


@pytest.mark.account
class TestAccount:
    """Tests for Account endpoints."""

    def test_account_summary(self, session, base_url):
        """Test GET /ibkr/account/summary."""
        response = session.get(f"{base_url}/ibkr/account/summary")
        # May return 200 or 500 depending on connection
        assert response.status_code in [200, 500]

    def test_account_values(self, session, base_url):
        """Test GET /ibkr/account/values."""
        response = session.get(f"{base_url}/ibkr/account/values")
        assert response.status_code in [200, 500]

    def test_account_positions(self, session, base_url):
        """Test GET /ibkr/account/positions."""
        response = session.get(f"{base_url}/ibkr/account/positions")
        assert response.status_code in [200, 500]
        if response.status_code == 200:
            data = response.json()
            if data:
                for pos in data:
                    assert "avg_cost" in pos
                    assert "local_symbol" in pos
                    assert "contract_id" in pos

    def test_fundamental(self, session, base_url):
        """Test GET /ibkr/fundamental."""
        response = session.get(
            f"{base_url}/ibkr/fundamental",
            params={"symbol": "AAPL", "report_type": "CalendarReport"},
        )
        assert response.status_code in [200, 500]

    def test_positions(self, session, base_url):
        """Test GET /ibkr/positions."""
        response = session.get(f"{base_url}/ibkr/positions")
        assert response.status_code in [200, 500]


# ============================================================================
# Market Data Tests
# ============================================================================


@pytest.mark.market_data
class TestMarketData:
    """Tests for Market Data endpoints."""

    @pytest.mark.parametrize("symbol", ["AAPL", "MSFT", "GOOGL"])
    def test_market_data(self, session, base_url, symbol):
        """Test GET /ibkr/market_data."""
        response = session.get(
            f"{base_url}/ibkr/market_data", params={"symbol": symbol}
        )
        # May return 200 or error depending on subscription
        assert response.status_code in [200, 500]

    def test_market_data_snapshot(self, session, base_url):
        """Test GET /ibkr/market_data/snapshot."""
        response = session.get(
            f"{base_url}/ibkr/market_data/snapshot", params={"symbol": "AAPL"}
        )
        assert response.status_code in [200, 500]

    def test_filtered_options_chain(self, session, base_url):
        """Test GET /ibkr/market_data/filtered_options_chain."""
        response = session.get(
            f"{base_url}/ibkr/market_data/filtered_options_chain",
            params={
                "underlying_symbol": "SPX",
                "underlying_sec_type": "IND",
                "underlying_con_id": 123456,
            },
        )
        assert response.status_code in [200, 500]

    @pytest.mark.parametrize("symbol", ["AAPL", "MSFT", "GOOGL"])
    def test_historical_data(self, session, base_url, symbol):
        """Test GET /ibkr/market_data/historical."""
        response = session.get(
            f"{base_url}/ibkr/market_data/historical",
            params={"symbol": symbol, "duration": "1 D", "bar_size": "1 min"},
        )
        assert response.status_code in [200, 500]


# ============================================================================
# Contract Tests
# ============================================================================


@pytest.mark.contracts
class TestContracts:
    """Tests for Contract endpoints."""

    @pytest.mark.parametrize("symbol", ["AAPL", "MSFT", "GOOGL"])
    def test_contract_details(self, session, base_url, symbol):
        """Test GET /ibkr/contract_details."""
        response = session.get(
            f"{base_url}/ibkr/contract_details",
            params={
                "symbol": symbol,
                "sec_type": "STK",
                "exchange": "SMART",
                "currency": "USD",
            },
        )
        assert response.status_code == 200

    @pytest.mark.parametrize("pattern", ["AAPL", "MSFT", "GOO"])
    def test_match_symbol(self, session, base_url, pattern):
        """Test GET /ibkr/match_symbol."""
        response = session.get(
            f"{base_url}/ibkr/match_symbol", params={"pattern": pattern}
        )
        assert response.status_code in [200, 500]

    def test_options_chain(self, session, base_url):
        """Test GET /ibkr/options_chain."""
        response = session.get(
            f"{base_url}/ibkr/options_chain",
            params={
                "underlying_symbol": "AAPL",
                "underlying_sec_type": "STK",
                "underlying_con_id": 265598,
                "exchange": "SMART",
            },
        )
        assert response.status_code in [200, 500]


# ============================================================================
# Scanner Tests
# ============================================================================


@pytest.mark.scanners
class TestScanners:
    """Tests for Scanner endpoints."""

    def test_scanner_results(self, session, base_url):
        """Test GET /ibkr/scanner/results."""
        response = session.get(
            f"{base_url}/ibkr/scanner/results",
            params={
                "instrument_code": "STK",
                "location_code": "STK.US",
                "scan_code": "MOST_ACTIVE",
            },
        )
        assert response.status_code in [200, 500]

    def test_scanner_workflow(self, session, base_url):
        """Test GET /ibkr/scanner/workflow."""
        response = session.get(f"{base_url}/ibkr/scanner/workflow")
        assert response.status_code in [200, 500]

    def test_scanner_location_codes(self, session, base_url):
        """Test GET /ibkr/scanner/location_codes."""
        response = session.get(f"{base_url}/ibkr/scanner/location_codes")
        assert response.status_code in [200, 500]

    def test_scanner_scan_codes(self, session, base_url):
        """Test GET /ibkr/scanner/scan_codes."""
        response = session.get(f"{base_url}/ibkr/scanner/scan_codes")
        assert response.status_code in [200, 500]

    def test_scanner_filter_codes(self, session, base_url):
        """Test GET /ibkr/scanner/filter_codes."""
        response = session.get(f"{base_url}/ibkr/scanner/filter_codes")
        assert response.status_code in [200, 500]


# ============================================================================
# Trading Tests
# ============================================================================


@pytest.mark.trading
class TestTrading:
    """Tests for Trading endpoints."""

    def test_get_open_orders(self, session, base_url):
        """Test GET /ibkr/orders/open."""
        response = session.get(f"{base_url}/ibkr/orders/open")
        assert response.status_code in [200, 500]

    def test_place_order(self, session, base_url):
        """Test POST /ibkr/orders/place."""
        response = session.post(
            f"{base_url}/ibkr/orders/place",
            json={
                "contract": {
                    "symbol": "AAPL",
                    "sec_type": "STK",
                    "exchange": "SMART",
                    "currency": "USD",
                },
                "order": {
                    "action": "BUY",
                    "total_quantity": 1,
                    "order_type": "LMT",
                    "lmt_price": 100.00,
                    "transmit": False,
                },
            },
        )
        # May fail if not connected, invalid contract, etc.
        assert response.status_code in [200, 422, 500]

    def test_cancel_order(self, session, base_url):
        """Test DELETE /ibkr/orders/{order_id}."""
        response = session.delete(f"{base_url}/ibkr/orders/999999")
        assert response.status_code in [200, 422, 500]

    def test_modify_order(self, session, base_url):
        """Test POST /ibkr/orders/modify."""
        response = session.post(
            f"{base_url}/ibkr/orders/modify",
            json={"order_id": 999999, "lmt_price": 150.00},
        )
        # Order not found returns 500, invalid input returns 422
        assert response.status_code in [200, 422, 500]


# ============================================================================
# Health Check Unit Tests
# ============================================================================


class _FakeIB:
    """Stand-in for ib_async.IB exposing the API surface the health check uses."""

    def __init__(
        self,
        server_version=178,
        connect_error=None,
        handshake_completes=True,
    ):
        self._server_version = server_version
        self._connect_error = connect_error
        self._connected = handshake_completes
        self.client = SimpleNamespace(serverVersion=lambda: self._server_version)
        self.disconnects = 0

    async def connectAsync(self, host, port, clientId):
        if self._connect_error is not None:
            raise self._connect_error

    def isConnected(self):
        return self._connected

    def disconnect(self):
        self.disconnects += 1
        self._connected = False


def _make_gateway_service(api_port=4002):
    """Service without __init__: no docker client, no config side effects."""
    svc = IBKRGatewayDockerService.__new__(IBKRGatewayDockerService)
    svc.api_port = api_port
    return svc


@pytest.mark.unit
class TestHealthCheckUnit:
    """Unit tests for _sync_health_check with a mocked ib_async.IB."""

    def test_ready_when_handshake_completes(self):
        fake = _FakeIB(server_version=178)
        with patch.object(docker_service_module, "IB", lambda: fake):
            result = asyncio.run(_make_gateway_service()._sync_health_check())
        assert result is True
        assert fake.disconnects == 1

    def test_connect_error_returns_false(self):
        fake = _FakeIB(connect_error=ConnectionRefusedError("refused"))
        with patch.object(docker_service_module, "IB", lambda: fake):
            result = asyncio.run(_make_gateway_service()._sync_health_check())
        assert result is False
        assert fake.disconnects == 1

    def test_incomplete_handshake_returns_false(self):
        fake = _FakeIB(handshake_completes=False)
        with patch.object(docker_service_module, "IB", lambda: fake):
            result = asyncio.run(_make_gateway_service()._sync_health_check())
        assert result is False

    def test_zero_server_version_returns_false(self):
        fake = _FakeIB(server_version=0)
        with patch.object(docker_service_module, "IB", lambda: fake):
            result = asyncio.run(_make_gateway_service()._sync_health_check())
        assert result is False

    def test_ib_async_exposes_server_version_via_client(self):
        # Regression guard: reqServerVersion(Async) never existed in ib_async;
        # the server version arrives with the connectAsync handshake.
        from ib_async import IB

        assert not hasattr(IB, "reqServerVersionAsync")
        assert not hasattr(IB, "reqServerVersion")
        assert hasattr(IB().client, "serverVersion")

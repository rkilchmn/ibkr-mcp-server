from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest



@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
async def test_force_cleanup_stops_all_accounts_even_in_dev_mode(monkeypatch, stopped):
    monkeypatch.setenv("IB_GATEWAY_USERNAME", "test-user")
    from app.gateway import gateway_manager as gateways
    manager = gateways.IBKRGatewayManager.__new__(gateways.IBKRGatewayManager)
    accounts = [SimpleNamespace(account_id=name) for name in ("first", "second")]
    manager.registry = SimpleNamespace(accounts=accounts, get=lambda name: next(a for a in accounts if a.account_id == name))
    manager.is_running = {a.account_id: True for a in accounts}
    manager.docker_services = {a.account_id: Mock(stop_gateway=AsyncMock(return_value=stopped)) for a in accounts}
    monkeypatch.setattr(gateways, "config", SimpleNamespace(mode="DEV", ib_gateway_persist=True))
    if stopped:
        await manager.cleanup(force=True)
    else:
        with pytest.raises(RuntimeError):
            await manager.cleanup(force=True)
    for service in manager.docker_services.values():
        service.stop_gateway.assert_awaited_once_with(persist=False)
        service.client.close.assert_called_once()

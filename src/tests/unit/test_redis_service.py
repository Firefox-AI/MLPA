from mlpa.core.classes import TrafficContractDecision
from mlpa.core.config import env
from mlpa.core.consts import TrafficContractKeyType, TrafficContractMode
from mlpa.core.services.redis_service import (
    TRAFFIC_CONTRACT_BASKET_FIELD,
    RedisService,
)


async def test_update_contracts_increments_tpm_with_usage(mocker):
    mocker.patch.object(env, "ENABLE_TRAFFIC_CONTRACT_ENFORCEMENT", True)
    service = RedisService()
    increment = mocker.patch.object(
        service,
        "inc_traffic_contract",
        mocker.AsyncMock(),
    )

    await service.update_contracts(
        service_type="ai",
        usage={"total_tokens": 37},
    )

    increment.assert_awaited_once_with(
        key_type=TrafficContractKeyType.TPM,
        service_type="ai",
        increment_amount=37,
    )


async def test_update_contracts_noops_without_usage(mocker):
    mocker.patch.object(env, "ENABLE_TRAFFIC_CONTRACT_ENFORCEMENT", True)
    service = RedisService()
    increment = mocker.patch.object(
        service,
        "inc_traffic_contract",
        mocker.AsyncMock(),
    )

    await service.update_contracts(service_type="ai", usage=None)

    increment.assert_not_awaited()


async def test_update_contracts_noops_when_disabled(mocker):
    mocker.patch.object(env, "ENABLE_TRAFFIC_CONTRACT_ENFORCEMENT", False)
    service = RedisService()
    increment = mocker.patch.object(
        service,
        "inc_traffic_contract",
        mocker.AsyncMock(),
    )

    await service.update_contracts(
        service_type="ai",
        usage={"total_tokens": 37},
    )

    increment.assert_not_awaited()


async def test_inc_traffic_contract_noops_for_unknown_service_type(mocker):
    mocker.patch.object(env, "ENABLE_TRAFFIC_CONTRACT_ENFORCEMENT", True)
    service = RedisService()
    increment = mocker.patch.object(
        service,
        "increment_feature_traffic_contract",
        mocker.AsyncMock(),
    )

    result = await service.inc_traffic_contract(
        key_type=TrafficContractKeyType.RPM,
        service_type="unknown-service",
        increment_amount=1,
    )

    assert result is None
    increment.assert_not_awaited()


async def test_check_feature_traffic_contracts_returns_rpm_and_tpm_decisions(mocker):
    service = RedisService()
    service.redis = mocker.Mock()
    service.redis.eval = mocker.AsyncMock(
        return_value=[
            [0, 3, 3, "feature", "borrowed", "1.5"],
            [1, 2, 2, "", "normal", ""],
        ]
    )

    rpm_decision, tpm_decision = await service.check_feature_traffic_contracts(
        key_prefix="mlpa:traffic_contract",
        feature="smart-window",
        rpm_limit=2,
        tpm_limit=20,
        rpm_basket_limit=5,
        tpm_basket_limit=10,
        rpm_increment_amount=1,
        tpm_increment_amount=2,
        now=125,
    )

    assert rpm_decision == TrafficContractDecision(
        allowed=False,
        feature_count=3,
        basket_count=3,
        retry_after_seconds=55,
        limited_by="feature",
        mode=TrafficContractMode.BORROWED,
        ratio_over=1.5,
    )
    assert tpm_decision == TrafficContractDecision(
        allowed=True,
        feature_count=2,
        basket_count=2,
        retry_after_seconds=55,
    )
    service.redis.eval.assert_awaited_once_with(
        mocker.ANY,
        2,
        "mlpa:traffic_contract:rpm:120",
        "mlpa:traffic_contract:tpm:120",
        "smart-window",
        TRAFFIC_CONTRACT_BASKET_FIELD,
        2,
        5,
        1,
        20,
        10,
        2,
        "",
        1,
    )

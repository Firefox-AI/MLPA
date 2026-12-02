import asyncio

import pytest

from mlpa.core.config import env
from mlpa.core.consts import TrafficContractKeyType, TrafficContractMode
from mlpa.core.services.redis_service import (
    TRAFFIC_CONTRACT_BASKET_FIELD,
    RedisService,
)


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.expirations = {}
        self.eval_calls = []

    @staticmethod
    def _check(bucket, feature, basket_field, feature_limit, basket_limit, inc_amount):
        feature_limit = int(feature_limit)
        basket_limit = int(basket_limit)
        if basket_limit == 0 and feature_limit == 0:
            return [1, 0, 0, "", "normal", ""]

        feature_count = int(bucket.get(feature, 0)) + int(inc_amount)
        basket_count = int(bucket.get(basket_field, 0)) + int(inc_amount)

        if basket_limit > 0 and basket_count > basket_limit:
            return [
                0,
                feature_count,
                basket_count,
                "basket",
                "degraded",
                str(basket_count / basket_limit),
            ]

        if feature_limit > 0 and feature_count > feature_limit:
            return [
                0,
                feature_count,
                basket_count,
                "feature",
                "borrowed",
                str(feature_count / feature_limit),
            ]

        return [1, feature_count, basket_count, "", "normal", ""]

    async def eval(
        self,
        script,
        num_keys,
        key,
        *args,
    ):
        self.eval_calls.append((num_keys, key, args))
        if num_keys == 2:
            tpm_key = args[0]
            (
                feature,
                basket_field,
                rpm_feature_limit,
                rpm_basket_limit,
                rpm_inc_amount,
                tpm_feature_limit,
                tpm_basket_limit,
                tpm_inc_amount,
                rpm_ttl,
                reject_over_limit,
            ) = args[1:]
            rpm, tpm = (
                self._check(
                    self.hashes.get(key, {}),
                    feature,
                    basket_field,
                    rpm_feature_limit,
                    rpm_basket_limit,
                    rpm_inc_amount,
                ),
                self._check(
                    self.hashes.get(tpm_key, {}),
                    feature,
                    basket_field,
                    tpm_feature_limit,
                    tpm_basket_limit,
                    tpm_inc_amount,
                ),
            )
            if (
                rpm_ttl != ""
                and rpm_inc_amount > 0
                and (not reject_over_limit or (rpm[0] and tpm[0]))
            ):
                bucket = self.hashes.setdefault(key, {})
                for field in (feature, basket_field):
                    bucket[field] = bucket.get(field, 0) + rpm_inc_amount
                self.expirations[key] = rpm_ttl
            return [rpm, tpm]

        assert num_keys == 1
        if "HINCRBY" in script:
            feature, basket_field, ttl_seconds, inc_amount = args
            bucket = self.hashes.setdefault(key, {})
            if int(inc_amount) <= 0:
                return [
                    int(bucket.get(feature, 0)),
                    int(bucket.get(basket_field, 0)),
                ]

            feature_count = int(bucket.get(feature, 0)) + int(inc_amount)
            basket_count = int(bucket.get(basket_field, 0)) + int(inc_amount)
            bucket[feature] = feature_count
            bucket[basket_field] = basket_count
            self.expirations[key] = int(ttl_seconds)
            return [feature_count, basket_count]

        feature, basket_field, feature_limit, basket_limit, inc_amount = args
        return self._check(
            self.hashes.get(key, {}),
            feature,
            basket_field,
            feature_limit,
            basket_limit,
            inc_amount,
        )

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)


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
    mocker.patch.object(env, "TOTAL_TRAFFIC_CONTRACT_RPM_LIMIT", 5)
    mocker.patch.object(env, "TOTAL_TRAFFIC_CONTRACT_TPM_LIMIT", 10)
    redis = FakeRedis()
    service = RedisService()
    service.redis = redis

    await service.increment_feature_traffic_contract(
        key_prefix="mlpa:traffic_contract",
        key_type=TrafficContractKeyType.RPM,
        feature="smart-window",
        increment_amount=2,
        now=125,
    )
    await service.increment_feature_traffic_contract(
        key_prefix="mlpa:traffic_contract",
        key_type=TrafficContractKeyType.TPM,
        feature="smart-window",
        increment_amount=9,
        now=125,
    )

    rpm_decision, tpm_decision = await service.check_feature_traffic_contracts(
        key_prefix="mlpa:traffic_contract",
        feature="smart-window",
        rpm_limit=2,
        tpm_limit=20,
        rpm_basket_limit=env.TOTAL_TRAFFIC_CONTRACT_RPM_LIMIT,
        tpm_basket_limit=env.TOTAL_TRAFFIC_CONTRACT_TPM_LIMIT,
        rpm_increment_amount=1,
        tpm_increment_amount=2,
        now=125,
    )

    rpm_key = "mlpa:traffic_contract:rpm:120"
    tpm_key = "mlpa:traffic_contract:tpm:120"
    assert rpm_decision.allowed is False
    assert rpm_decision.limited_by == "feature"
    assert rpm_decision.mode == TrafficContractMode.BORROWED
    assert rpm_decision.feature_count == 3
    assert rpm_decision.basket_count == 3
    assert rpm_decision.retry_after_seconds == 55
    assert tpm_decision.allowed is False
    assert tpm_decision.limited_by == "basket"
    assert tpm_decision.mode == TrafficContractMode.DEGRADED
    assert tpm_decision.feature_count == 11
    assert tpm_decision.basket_count == 11
    assert tpm_decision.retry_after_seconds == 55
    assert redis.hashes[rpm_key]["smart-window"] == 2
    assert redis.hashes[rpm_key][TRAFFIC_CONTRACT_BASKET_FIELD] == 2
    assert redis.hashes[tpm_key]["smart-window"] == 9
    assert redis.hashes[tpm_key][TRAFFIC_CONTRACT_BASKET_FIELD] == 9
    assert redis.eval_calls[-1] == (
        2,
        rpm_key,
        (
            tpm_key,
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
        ),
    )


@pytest.mark.parametrize(
    "feature_limit,basket_limit,tpm_limit,reject_over_limit,expected_admissions",
    [
        (3, 0, 0, True, 3),
        (0, 3, 0, True, 3),
        (0, 0, 1, True, 0),
        (3, 0, 1, False, 10),
        (0, 0, 0, False, 10),
    ],
)
async def test_traffic_contract_admission_updates_rpm_in_redis(
    feature_limit, basket_limit, tpm_limit, reject_over_limit, expected_admissions
):
    redis = FakeRedis()
    service = RedisService()
    service.redis = redis
    key_prefix = "mlpa:traffic_contract"
    await service.increment_feature_traffic_contract(
        key_prefix=key_prefix,
        key_type=TrafficContractKeyType.TPM,
        feature="feature-a",
        increment_amount=2,
        now=125,
    )

    async def admit(feature):
        return await service.check_feature_traffic_contracts(
            key_prefix=key_prefix,
            feature=feature,
            rpm_limit=feature_limit,
            tpm_limit=tpm_limit,
            rpm_basket_limit=basket_limit,
            tpm_basket_limit=0,
            rpm_increment_amount=1,
            tpm_increment_amount=0,
            rpm_ttl_seconds=90,
            reject_over_limit=reject_over_limit,
            now=125,
        )

    features = ["feature-a", "feature-b"] * 5 if basket_limit else ["feature-a"] * 10
    decisions = await asyncio.gather(*(admit(feature) for feature in features))
    limited_by = "basket" if basket_limit else "feature"
    if feature_limit or basket_limit:
        assert sum(rpm.allowed for rpm, _ in decisions) == 3
        assert decisions[-1][0].limited_by == limited_by
    if tpm_limit:
        assert all(not tpm.allowed for _, tpm in decisions)

    rpm_key = f"{key_prefix}:rpm:120"
    if expected_admissions:
        bucket = redis.hashes[rpm_key]
        assert bucket[TRAFFIC_CONTRACT_BASKET_FIELD] == expected_admissions
        assert redis.expirations[rpm_key] == 90
    else:
        assert rpm_key not in redis.hashes

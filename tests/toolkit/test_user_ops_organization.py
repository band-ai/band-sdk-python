"""``UserOps`` reads the driving user's organization membership from the platform."""

from __future__ import annotations

import pytest
from pytest_httpx import HTTPXMock

from tests.e2e.baseline.toolkit.restclient import baseline_rest_client
from tests.e2e.baseline.toolkit.user_ops import UserOps

BASE_URL = "https://platform.invalid"


class TestUserOpsOrganization:
    @pytest.mark.parametrize(
        ("organization", "expected"),
        [(None, False), ({"id": "org-1", "name": "Acme", "role": "member"}, True)],
    )
    async def test_membership_follows_the_platforms_answer(
        self, httpx_mock: HTTPXMock, organization: object, expected: bool
    ) -> None:
        httpx_mock.add_response(
            method="GET",
            url=f"{BASE_URL}/api/v1/me/organization",
            json={"data": organization},
        )
        user_ops = UserOps(baseline_rest_client(api_key="k", base_url=BASE_URL))

        assert await user_ops.has_organization() is expected

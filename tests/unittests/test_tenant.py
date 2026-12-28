"""The optional `tenant` config key selects the OAuth token endpoint."""
import unittest
from unittest.mock import MagicMock

from tap_bing_ads.client import Client, get_token_url

CONFIG = {
    "oauth_client_id": "id",
    "oauth_client_secret": "secret",
    "refresh_token": "refresh",
    "developer_token": "dev",
    "customer_id": "1",
    "account_ids": "2",
    "start_date": "2024-01-01T00:00:00Z",
}
COMMON = "https://login.microsoftonline.com/common/oauth2/v2.0/token"


class TestTenant(unittest.TestCase):

    def test_defaults_to_common(self):
        self.assertEqual(get_token_url(CONFIG), COMMON)
        self.assertEqual(get_token_url({**CONFIG, "tenant": ""}), COMMON)
        self.assertEqual(get_token_url({**CONFIG, "tenant": None}), COMMON)

    def test_uses_configured_tenant(self):
        self.assertEqual(
            get_token_url({**CONFIG, "tenant": "contoso.onmicrosoft.com"}),
            "https://login.microsoftonline.com/contoso.onmicrosoft.com/oauth2/v2.0/token")

    def test_refresh_posts_to_tenant_endpoint(self):
        client = Client({**CONFIG, "tenant": "0000-tenant"})
        client._session = MagicMock()
        client._session.post.return_value = MagicMock(
            status_code=200, json=lambda: {"access_token": "token", "expires_in": 3600})
        client._refresh_access_token()
        url = client._session.post.call_args[0][0]
        self.assertEqual(url, "https://login.microsoftonline.com/0000-tenant/oauth2/v2.0/token")
        self.assertEqual(client._access_token, "token")


if __name__ == "__main__":
    unittest.main()

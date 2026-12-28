"""Campaigns, ad groups and ads sync for every configured account, carrying their parent ids."""
import contextlib
import io
import json
import unittest
from unittest import mock

from singer import Catalog
from singer import metadata as md

from tap_bing_ads.discover import discover
from tap_bing_ads.sync import sync

CORE_STREAMS = ("accounts", "campaigns", "ad_groups", "ads")
CONFIG = {
    "start_date": "2024-01-01T00:00:00Z",
    "end_date": "2026-12-22",
    "account_ids": "111,222",
}


def _fake_api(last_modified):
    """One campaign per account, one ad group per campaign, one ad per ad group."""
    def make_request(method, url, params=None, json_body=None, account_id=None):
        if url.endswith("Account/Query"):
            account = json_body["AccountId"]
            return {"Account": {"Id": account, "Name": account,
                                "LastModifiedTime": last_modified[account]}}
        if url.endswith("Campaigns/QueryByAccountId"):
            return {"Campaigns": [{"Id": str(int(json_body["AccountId"]) * 10), "Name": "c"}]}
        if url.endswith("AdGroups/QueryByCampaignId"):
            return {"AdGroups": [{"Id": str(int(json_body["CampaignId"]) * 10), "Name": "g"}]}
        if url.endswith("Ads/QueryByAdGroupId"):
            return {"Ads": [{"Id": str(int(json_body["AdGroupId"]) * 10),
                             "Type": "ResponsiveSearch", "Path1": "shop", "Domain": "example.com"}]}
        raise AssertionError(f"unexpected request {url}")
    return make_request


def _run(last_modified, state, streams=CORE_STREAMS):
    catalog = discover(None).to_dict()
    for entry in catalog["streams"]:
        if entry["stream"] in streams:
            for item in entry["metadata"]:
                if len(item["breadcrumb"]) == 0:
                    item["metadata"]["selected"] = True
    client = mock.MagicMock()
    client.config = dict(CONFIG)
    client.make_request.side_effect = _fake_api(last_modified)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        sync(client, dict(CONFIG), Catalog.from_dict(catalog), state)
    messages = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
    records = {}
    for message in messages:
        if message["type"] == "RECORD":
            records.setdefault(message["stream"], []).append(message["record"])
    return messages, records


def _ids(records, stream):
    return sorted(str(r["Id"]) for r in records.get(stream, []))


class TestChildStreamsSyncForEveryAccount(unittest.TestCase):

    def test_account_last_modified_before_start_date_still_syncs_its_children(self):
        last_modified = {"111": "2025-06-01T00:00:00", "222": "2023-02-01T00:00:00"}
        _, records = _run(last_modified, {})
        # The account record itself is still filtered by its bookmark ...
        self.assertEqual(_ids(records, "accounts"), ["111"])
        # ... but its campaigns, ad groups and ads are not.
        self.assertEqual(_ids(records, "campaigns"), ["1110", "2220"])
        self.assertEqual(_ids(records, "ad_groups"), ["11100", "22200"])
        self.assertEqual(_ids(records, "ads"), ["111000", "222000"])

    def test_every_account_syncs_children_on_first_and_later_runs(self):
        # Upstream skipped account 222's children here, even on the first run,
        # because the child bookmark advanced after account 111 was processed.
        last_modified = {"111": "2025-06-01T00:00:00", "222": "2024-06-01T00:00:00"}
        state = {}
        for _ in range(2):
            _, records = _run(last_modified, state)
            self.assertEqual(_ids(records, "campaigns"), ["1110", "2220"])
            self.assertEqual(_ids(records, "ad_groups"), ["11100", "22200"])
            self.assertEqual(_ids(records, "ads"), ["111000", "222000"])

    def test_children_sync_when_accounts_is_not_selected(self):
        last_modified = {"111": "2025-06-01T00:00:00", "222": "2023-02-01T00:00:00"}
        _, records = _run(last_modified, {}, streams=("campaigns", "ad_groups", "ads"))
        self.assertNotIn("accounts", records)
        self.assertEqual(_ids(records, "ads"), ["111000", "222000"])

    def test_each_schema_is_written_once(self):
        messages, _ = _run({"111": "2025-06-01T00:00:00", "222": "2024-06-01T00:00:00"}, {})
        schemas = [m["stream"] for m in messages if m["type"] == "SCHEMA"]
        self.assertEqual(sorted(schemas), sorted(CORE_STREAMS))

    def test_child_streams_are_full_table(self):
        for entry in discover(None).streams:
            if entry.stream in ("campaigns", "ad_groups", "ads"):
                root = md.to_map(entry.metadata)[()]
                self.assertEqual(root["forced-replication-method"], "FULL_TABLE", entry.stream)
                self.assertFalse(root.get("valid-replication-keys"), entry.stream)


class TestParentIds(unittest.TestCase):
    """The API omits parent ids; the tap adds them under both naming schemes."""

    @classmethod
    def setUpClass(cls):
        _, cls.records = _run({"111": "2025-06-01T00:00:00", "222": "2024-06-01T00:00:00"}, {})

    def test_ad_groups_carry_their_campaign_and_account(self):
        by_id = {str(r["Id"]): r for r in self.records["ad_groups"]}
        self.assertEqual(by_id["11100"]["CampaignId"], 1110)
        self.assertEqual(by_id["11100"]["campaign_id"], "1110")
        self.assertEqual(by_id["11100"]["account_id"], "111")
        self.assertEqual(by_id["22200"]["CampaignId"], 2220)

    def test_ads_carry_their_ad_group_campaign_and_account(self):
        by_id = {str(r["Id"]): r for r in self.records["ads"]}
        self.assertEqual(by_id["111000"]["AdGroupId"], 11100)
        self.assertEqual(by_id["111000"]["ad_group_id"], "11100")
        self.assertEqual(by_id["111000"]["campaign_id"], "1110")
        self.assertEqual(by_id["111000"]["account_id"], "111")

    def test_restored_ad_fields_survive_the_transformer(self):
        ad = self.records["ads"][0]
        self.assertEqual(ad["Path1"], "shop")
        self.assertEqual(ad["Domain"], "example.com")


if __name__ == "__main__":
    unittest.main()

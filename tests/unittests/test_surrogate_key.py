"""Report streams emit an md5 surrogate key (_sg_key) when the catalog names a natural grain."""
import csv
import hashlib
import io
import unittest
import zipfile
from unittest import mock

from singer import metadata as md

from tap_bing_ads.discover import discover
from tap_bing_ads.streams import REPORT_STREAMS
from tap_bing_ads.streams.abstracts import SURROGATE_KEY, surrogate_key

STREAM = "geographic_performance_report"

# The grain sg-data-pipelines declares for this stream in meltano.yml.
NATURAL_KEY = [
    "TimePeriod", "AccountId", "CampaignId", "AdGroupId", "Country", "State", "County",
    "City", "MetroArea", "PostalCode", "LocationId", "LocationType", "DeviceType", "DeviceOS",
    "Network", "BidMatchType", "DeliveredMatchType", "TopVsOther", "Language",
    "AdDistribution", "Goal", "GoalType",
]

# CSV rows as the Reporting API returns them, with the _sg_key the SOAP version of
# the tap (master at 465c22c) computed for each. Rows already loaded carry these
# keys, so the hash must not change or re-pulled rows stop upserting.
ROWS = [
    ({"TimePeriod": "2026-12-01", "AccountId": "2277937", "CampaignId": "412345678",
      "AdGroupId": "1234567890123", "Country": "United States", "State": "Colorado",
      "County": "", "City": "Longmont", "MetroArea": "Denver", "PostalCode": "80501",
      "LocationId": "190243", "LocationType": "Physical location", "DeviceType": "Computer",
      "DeviceOS": "Windows", "Network": "Microsoft sites and select traffic",
      "BidMatchType": "Broad", "DeliveredMatchType": "Phrase",
      "TopVsOther": "Microsoft sites and select traffic - top", "Language": "English",
      "AdDistribution": "Search", "Goal": "", "GoalType": "", "Impressions": "1,234",
      "Spend": "12.34"},
     "16fd9b9823d53f405ecc7256ba59abac"),
    ({"TimePeriod": "2026-11-30", "AccountId": "2277937", "CampaignId": "412345678",
      "AdGroupId": "1234567890123", "Country": "Canada", "State": "", "County": "",
      "City": "", "MetroArea": "", "PostalCode": "", "LocationId": "--",
      "LocationType": "Location of interest", "DeviceType": "Smartphone",
      "DeviceOS": "Android", "Network": "Audience", "BidMatchType": "Exact",
      "DeliveredMatchType": "Exact", "TopVsOther": "Audience network", "Language": "French",
      "AdDistribution": "Audience", "Goal": "Purchase", "GoalType": "Destination URL",
      "Impressions": "7", "Spend": "0.50"},
     "62b8865243030f61a537a59a40d820e5"),
]


def _catalog_entry(natural_key=None):
    entry = [e for e in discover(None).streams if e.stream == STREAM][0]
    mdata = md.to_map(entry.metadata)
    if natural_key is not None:
        mdata[()]["table-key-properties"] = natural_key
    entry.metadata = md.to_list(mdata)
    return entry


def _zipped_csv(rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("report.csv", buf.getvalue())
    return out.getvalue()


def _stream_rows(stream, rows):
    stream.client.download_file.return_value = _zipped_csv(rows)
    written = []
    with mock.patch("tap_bing_ads.streams.abstracts.write_record",
                    lambda name, record: written.append(record)):
        stream._stream_report_csv(STREAM, "https://example.com/report.zip",
                                  "2026-12-28T00:00:00+00:00", {})
    return written


class TestSurrogateKey(unittest.TestCase):

    def test_hash_is_md5_of_null_coalesced_values(self):
        row = {"a": None, "b": 1, "c": "x"}
        self.assertEqual(surrogate_key(row, ["a", "b", "c"]),
                         hashlib.md5("|1|x".encode("utf-8")).hexdigest())

    def test_rows_keep_the_keys_the_soap_tap_gave_them(self):
        stream = REPORT_STREAMS[STREAM](mock.MagicMock(), _catalog_entry(NATURAL_KEY))
        written = _stream_rows(stream, [row for row, _ in ROWS])
        self.assertEqual([r[SURROGATE_KEY] for r in written], [key for _, key in ROWS])

    def test_stream_keys_on_surrogate_when_grain_is_declared(self):
        stream = REPORT_STREAMS[STREAM](mock.MagicMock(), _catalog_entry(NATURAL_KEY))
        self.assertEqual(stream.key_properties, [SURROGATE_KEY])
        with mock.patch("tap_bing_ads.streams.abstracts.write_schema") as write_schema:
            stream.write_schema()
        _, schema, key_properties = write_schema.call_args[0]
        self.assertEqual(schema["properties"][SURROGATE_KEY], {"type": "string"})
        self.assertEqual(key_properties, [SURROGATE_KEY])
        # The catalog schema itself is left alone
        self.assertNotIn(SURROGATE_KEY, stream.schema["properties"])

    def test_no_surrogate_without_declared_grain(self):
        stream = REPORT_STREAMS[STREAM](mock.MagicMock(), _catalog_entry())
        self.assertEqual(stream.key_properties, [])
        written = _stream_rows(stream, [ROWS[0][0]])
        self.assertNotIn(SURROGATE_KEY, written[0])
        with mock.patch("tap_bing_ads.streams.abstracts.write_schema") as write_schema:
            stream.write_schema()
        _, schema, key_properties = write_schema.call_args[0]
        self.assertNotIn(SURROGATE_KEY, schema["properties"])
        self.assertEqual(key_properties, [])

    def test_surrogate_is_never_requested_from_the_api(self):
        entry = _catalog_entry(NATURAL_KEY)
        schema = entry.schema.to_dict()
        schema["properties"][SURROGATE_KEY] = {"type": "string"}
        mdata = md.to_map(entry.metadata)
        mdata[("properties", SURROGATE_KEY)] = {"inclusion": "automatic", "selected": True}
        entry.metadata = md.to_list(mdata)
        entry.schema = entry.schema.from_dict(schema)
        stream = REPORT_STREAMS[STREAM](mock.MagicMock(), entry)
        self.assertNotIn(SURROGATE_KEY, stream.get_selected_columns())

    def test_class_level_key_properties_stay_empty_for_discovery(self):
        REPORT_STREAMS[STREAM](mock.MagicMock(), _catalog_entry(NATURAL_KEY))
        self.assertEqual(REPORT_STREAMS[STREAM].key_properties, [])


if __name__ == "__main__":
    unittest.main()

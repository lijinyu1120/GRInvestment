import io
import json
import os
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from web_scraper_v2 import scraper


def quote_html(isin, mid="94.125", identity=True, related_isin=None):
    header = f'<div _nk="156Q1k">Issuer - ISIN：{isin}</div>' if identity else ''
    related = f'<div>Related ISIN：{related_isin}</div>' if related_isin else ''
    return f'''<html><body>{header}{related}
    <div _nk="156Q112">
      <div _nk="iAr156Q114"><span _nk="156Q38">价格</span>
        <span _nk="iAr156Q39">94.000</span><span _nk="iAr156Q39">{mid}</span><span _nk="iAr156Q39">94.250</span>
      </div>
      <div _nk="iAr156Q114"><span _nk="156Q38">到期收益率(YTM)</span>
        <span _nk="iAr156Q39">22.3</span><span _nk="iAr156Q39">22.2</span><span _nk="iAr156Q39">22.1</span>
      </div>
      <div _nk="iAr156Q114"><span _nk="156Q38">应付利息</span><span _nk="156Q3a">3.12</span></div>
      <div _nk="iAr156Q114"><span _nk="156Q38">涨跌额</span>
        <span _nk="iAr156Q39">+0.100</span><span _nk="iAr156Q39">-0.125</span><span _nk="iAr156Q39">--</span>
      </div>
    </div></body></html>'''


def record_for(bond, mid="94.125"):
    return scraper.build_record(BeautifulSoup(quote_html(bond["isin"], mid), "html.parser"), bond)


class S3Error(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class MemoryS3:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.reads = []
        self.writes = []

    def get_object(self, Bucket, Key):
        self.reads.append(Key)
        if Key not in self.objects:
            raise S3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, **kwargs):
        self.writes.append(kwargs)
        self.objects[kwargs["Key"]] = kwargs["Body"]


class ScraperTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.backups = patch.object(scraper, "save_local_backup")
        self.backup_mock = self.backups.start()
        self.addCleanup(self.backups.stop)

    def test_public_instruments_have_separate_verified_isins_sources_and_history_keys(self):
        old, new = scraper.bond_configs()
        self.assertEqual(old["isin"], "XS3298830434")
        self.assertEqual(old["sourceUrl"], "https://www.97caijing.com/primaryMarket/bondDetail/119108")
        self.assertEqual(old["historyKey"], "bond_values_093027.json")
        self.assertEqual(new["isin"], "XS3099012406")
        self.assertEqual(new["sourceUrl"], "https://www.97caijing.com/primaryMarket/bondDetail/112744")
        self.assertEqual(new["historyKey"], "bond_values_062628.json")
        self.assertEqual(new["issuer"], "SEAZEN GROUP LTD")
        self.assertEqual(new["couponRate"], 11.88)
        self.assertEqual(new["maturityDate"], "2028-06-26")

    def test_each_new_record_retains_compatible_price_fields_and_top_level_instrument_metadata(self):
        for bond in scraper.BONDS:
            with self.subTest(isin=bond["isin"]):
                record = record_for(bond)
                self.assertEqual(record["isin"], bond["isin"])
                self.assertEqual(record["sourceUrl"], bond["sourceUrl"])
                self.assertEqual(record["couponRate"], bond["couponRate"])
                self.assertEqual(record["maturityDate"], bond["maturityDate"])
                self.assertEqual(record["价格_中间价"], "94.125")
                self.assertEqual(record["到期收益率(YTM)_中间价"], "22.2")
                self.assertEqual(record["应付利息"], "3.12")
                self.assertEqual(record["涨跌额_买价"], "0.100")
                self.assertEqual(record["涨跌额_中间价"], "-0.125")
                self.assertIsNone(record["涨跌额_卖价"])

    def test_wrong_main_header_cannot_be_validated_by_correct_isin_in_related_bonds(self):
        old, new = scraper.BONDS
        html = quote_html(old["isin"], related_isin=new["isin"])
        with self.assertRaises(scraper.BondIdentityError):
            scraper.build_record(BeautifulSoup(html, "html.parser"), new)

    def test_missing_header_or_isin_only_in_script_cannot_publish_prices(self):
        new = scraper.BONDS[1]
        html = quote_html(new["isin"], identity=False) + f'<script>const isin="{new["isin"]}"</script>'
        with self.assertRaises(scraper.BondIdentityError):
            scraper.build_record(BeautifulSoup(html, "html.parser"), new)

    def test_missing_invalid_and_timestamp_only_quotes_are_rejected(self):
        new = scraper.BONDS[1]
        for mid in ("--", "", "NaN", "Infinity", "-1", "0"):
            with self.subTest(mid=mid), self.assertRaises(ValueError):
                record_for(new, mid)
        html = f'<div _nk="156Q1k">ISIN：{new["isin"]}</div>'
        with self.assertRaises(ValueError):
            scraper.build_record(BeautifulSoup(html, "html.parser"), new)

    def test_two_histories_are_independent_json_lists_and_s3_metadata_is_identified(self):
        s3 = MemoryS3()
        with patch.object(scraper, "s3_client", return_value=s3):
            for bond in scraper.BONDS:
                self.assertTrue(scraper.persist_record(bond, record_for(bond), 1000))
        self.assertEqual(s3.reads, ["bond_values_093027.json", "bond_values_062628.json"])
        self.assertEqual(len(s3.writes), 2)
        for bond, write in zip(scraper.BONDS, s3.writes):
            payload = json.loads(write["Body"])
            self.assertIsInstance(payload, list)
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["isin"], bond["isin"])
            self.assertEqual(write["Metadata"], {"isin": bond["isin"]})
            self.assertEqual(write["Key"], bond["historyKey"])
            self.assertEqual(write["CacheControl"], "no-cache, max-age=0, must-revalidate")

    def test_legacy_untagged_2029_records_are_retained_while_new_records_are_tagged(self):
        bond = scraper.BONDS[0]
        legacy = [{"timestamp": "2026-12-02 10:00:00", "价格_中间价": "90.00"}]
        s3 = MemoryS3({bond["historyKey"]: json.dumps(legacy).encode()})
        with patch.object(scraper, "s3_client", return_value=s3):
            scraper.persist_record(bond, record_for(bond), 1000)
        records = json.loads(s3.writes[0]["Body"])
        self.assertEqual(records[0], legacy[0])
        self.assertEqual(records[1]["isin"], bond["isin"])

    def test_untagged_or_wrong_isin_in_2028_history_is_not_overwritten(self):
        new = scraper.BONDS[1]
        for existing in ([{"价格_中间价": "94"}], [{"isin": scraper.BONDS[0]["isin"], "价格_中间价": "94"}]):
            s3 = MemoryS3({new["historyKey"]: json.dumps(existing).encode()})
            with patch.object(scraper, "s3_client", return_value=s3), self.assertRaises(scraper.BondIdentityError):
                scraper.persist_record(new, record_for(new), 1000)
            self.assertEqual(s3.writes, [])

    def test_read_failure_or_invalid_json_never_erases_an_existing_history(self):
        new = scraper.BONDS[1]
        for data in (b"not json", b'{"unexpected":"object"}'):
            s3 = MemoryS3({new["historyKey"]: data})
            with patch.object(scraper, "s3_client", return_value=s3), self.assertRaises(ValueError):
                scraper.persist_record(new, record_for(new), 1000)
            self.assertEqual(s3.writes, [])
        s3 = Mock()
        s3.get_object.side_effect = S3Error("AccessDenied")
        with patch.object(scraper, "s3_client", return_value=s3), self.assertRaises(S3Error):
            scraper.persist_record(new, record_for(new), 1000)
        s3.put_object.assert_not_called()

    def test_history_limit_is_applied_separately_without_mixing_instruments(self):
        old = scraper.BONDS[0]
        previous = [{"timestamp": "first"}, {"timestamp": "second"}]
        s3 = MemoryS3({old["historyKey"]: json.dumps(previous).encode()})
        with patch.object(scraper, "s3_client", return_value=s3):
            scraper.persist_record(old, record_for(old), 2)
        payload = json.loads(s3.writes[0]["Body"])
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0]["timestamp"], "second")
        self.assertEqual(payload[1]["isin"], old["isin"])

    def test_key_and_backup_collisions_are_rejected_before_starting_browser(self):
        for settings in ({"S3_HISTORY_KEY_2028": "bond_values_093027.json"},
                         {"LOCAL_BACKUP_JSON_2028": "bond_values_093027.json"}):
            with patch.dict(os.environ, settings), patch.object(scraper, "start_browser") as start:
                self.assertEqual(scraper.main(), 1)
                start.assert_not_called()

    def test_same_browser_logs_in_once_and_collects_both_bonds_in_one_scheduled_run(self):
        driver = Mock()
        with patch.dict(os.environ, {"SITE_PHONE": "fake-test-phone", "SITE_PASSWORD": "fake-test-password"}), \
                patch.object(scraper, "start_browser", return_value=driver) as start, \
                patch.object(scraper, "wait_for_login_modal", return_value=True), \
                patch.object(scraper, "submit_login") as login, \
                patch.object(scraper, "scrape_bond", side_effect=lambda browser, bond: record_for(bond)) as capture, \
                patch.object(scraper, "persist_record", return_value=True) as persist:
            self.assertEqual(scraper.main(), 0)
        start.assert_called_once()
        login.assert_called_once_with(driver, "fake-test-phone", "fake-test-password")
        self.assertEqual(capture.call_count, 2)
        self.assertTrue(all(call.args[0] is driver for call in capture.call_args_list))
        self.assertEqual([call.args[0]["isin"] for call in persist.call_args_list], [bond["isin"] for bond in scraper.BONDS])
        driver.quit.assert_called_once()

    def test_one_instrument_failure_does_not_write_it_or_block_the_other(self):
        driver = Mock()
        captures = [scraper.BondIdentityError("wrong page identity"), record_for(scraper.BONDS[1])]
        with patch.object(scraper, "start_browser", return_value=driver), \
                patch.object(scraper, "scrape_bond", side_effect=captures), \
                patch.object(scraper, "persist_record", return_value=True) as persist:
            self.assertEqual(scraper.main(), 2)
        persist.assert_called_once()
        self.assertEqual(persist.call_args.args[0]["isin"], "XS3099012406")
        driver.quit.assert_called_once()


if __name__ == "__main__":
    unittest.main()

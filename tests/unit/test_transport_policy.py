import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from legal_iptv.services.aggregate import run_aggregation
from legal_iptv.services.aggregation_phases import DecisionLedger
from legal_iptv.services.transport_policy import load_transport_pins, restrict_transports
from tests.unit.test_aggregate import make_config
from tests.unit.test_media_proof import NOW, channel, success_record


class TransportPolicyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.file = root / "official-transports.json"
        self.enterContext(patch("legal_iptv.services.transport_policy.POLICY_FILE", self.file))
        self.cfg = make_config(temp.name, profile="full")
        self.direct = channel(id="Orchid.br", tvg_id="Orchid.br", name="Orchid",
                              provider_id="extra")
        self.remote = replace(self.direct, id="remote", source="live_stream_catalog",
                              provider_id="script_discovered", source_type="script_discovered",
                              stream_url="https://catalog.example.test/live.m3u8", status="resolved")
        self.other = channel(id="Other.br", tvg_id="Other.br", name="Other",
                             stream_url="https://other.example.test/live.m3u8")
        self.pins = {self.direct.id: hashlib.sha256(self.direct.stream_url.encode()).hexdigest()}

    def test_absent_policy_is_neutral_and_bad_input_fails_closed(self):
        self.assertEqual(load_transport_pins(), {})
        for invalid in ("{", "[]", '{"bad":1}', '{"bad":"abc"}'):
            self.file.write_text(invalid)
            with self.assertRaises(ValueError):
                load_transport_pins()

    def test_exact_existing_route_only(self):
        ledger = DecisionLedger()
        inputs = [
            self.remote, replace(self.direct, stream_url=self.remote.stream_url),
            replace(self.direct, request_headers={"X-Example": "value"}),
            replace(self.direct, epg_id_ambiguous=True),
            replace(self.direct, source="public_catalog"),
            self.direct, self.other,
        ]
        self.assertEqual(restrict_transports(inputs, self.pins, ledger), [self.direct, self.other])
        self.assertEqual(ledger.counts["transport_policy"], 5)
        self.assertNotIn("https://", json.dumps(ledger.decisions))

    def test_pinned_route_requires_media_even_in_preview_and_has_no_unofficial_fallback(self):
        self.file.write_text(json.dumps(self.pins))
        with (
            patch("legal_iptv.services.aggregate.extra_channels.fetch_channels") as extra,
            patch("legal_iptv.services.aggregate.public_catalog.fetch_channels", return_value=[]),
            patch("legal_iptv.services.aggregate.live_stream_catalog.fetch_channels",
                  return_value=[self.remote]),
            patch("legal_iptv.services.aggregate.load_xmltv_aliases", return_value={}),
            patch("legal_iptv.services.link_validator._utc_now", return_value=NOW),
        ):
            for direct, sampled in ((True, True), (True, False), (False, True)):
                with self.subTest(direct=direct, sampled=sampled):
                    extra.return_value = [self.other] + ([self.direct] if direct else [])
                    records = {item.stream_url: success_record(item)
                               for item in (self.remote, self.other)}
                    if sampled:
                        records[self.direct.stream_url] = success_record(self.direct)
                    self.cfg.stream_status_file.write_text(json.dumps({"urls": records}))
                    run_aggregation(self.cfg)
                    playlist = self.cfg.output_path.read_text()
                    self.assertIn(self.other.stream_url, playlist)
                    self.assertEqual(self.direct.stream_url in playlist, direct and sampled)
                    self.assertNotIn(self.remote.stream_url, playlist)
                    meta = json.loads(self.cfg.meta_output_path.read_text())
                    self.assertEqual(meta["decision_counts"]["transport_policy"], 1)

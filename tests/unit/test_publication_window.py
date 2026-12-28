"""Publication must remain verifiable across the producer / verifier boundary."""

import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from legal_iptv.exporters import render_m3u
from legal_iptv.io.stream_status_store import _read_status_records
from legal_iptv.models.stream_validation import UrlValidation
from legal_iptv.services.aggregate import _required_media_proof, run_aggregation
from legal_iptv.services.link_validator import refresh_stream_status
from legal_iptv.services.validation_schedule import ValidationPolicy
from legal_iptv.services.selection_proof import (
    main as proof_cli,
    verify_selection_proof,
    write_selection_proof,
)
from tests.unit.test_aggregate import make_config
from tests.unit.test_media_proof import NOW, channel, success_record


class PublicationWindowTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = replace(
            make_config(temp.name, profile="full"), require_media_proof=True,
            selection_proof_output_path=root / "proof.json",
        )
        self.good = channel(id="sample.good", name="Good", tvg_id="Good.br")
        self.other = channel(id="sample.other", name="Other", tvg_id="Other.br",
                             stream_url="https://example.invalid/other.m3u8")
        self.clock = self.enterContext(patch("legal_iptv.services.link_validator._utc_now"))
        self.clock.return_value = NOW
        proof_time = self.enterContext(patch("legal_iptv.services.selection_proof.datetime", wraps=datetime))
        proof_time.now.side_effect = lambda *_: self.clock.return_value

    def status(self, other, age=0):
        record = success_record(other, checked_at=(NOW - timedelta(seconds=age)).isoformat())
        self.config.stream_status_file.write_text(json.dumps({"urls": {
            self.good.stream_url: success_record(self.good), other.stream_url: record,
        }}))

    def verify(self, now):
        verify_selection_proof(self.config.output_path, self.config.selection_proof_output_path,
                               self.config.stream_status_file, now=now)

    def test_replay_one_second_after_writer_can_reject_an_aged_sample(self):
        self.status(self.other, 86400)
        channels = [self.good, self.other]
        self.config.output_path.write_text(render_m3u(channels))
        write_selection_proof(channels, self.config.selection_proof_output_path,
                              self.config.stream_status_file, now=NOW)
        self.verify(NOW)
        with self.assertRaisesRegex(ValueError, "sampled media evidence"):
            self.verify(NOW + timedelta(seconds=1))
        self.assertEqual(_required_media_proof(self.config, channels), [self.good])

    def test_filter_honors_remaining_ttl_and_preserves_legacy_consumers(self):
        for remaining in (899, 900, 914, 915, 1000):
            for explicit in (True, False):
                with self.subTest(remaining=remaining, explicit=explicit):
                    other = replace(
                        self.other, resolved_at=(NOW - timedelta(seconds=1800 - remaining)).isoformat(),
                        expires_at=(NOW + timedelta(seconds=remaining)).isoformat() if explicit else None,
                        ttl_seconds=1800,
                    )
                    self.status(other)
                    selected = _required_media_proof(self.config, [other, self.good])
                    self.assertEqual(selected, [other, self.good] if remaining >= 915 else [self.good])
                    legacy = replace(self.config, selection_proof_output_path=None)
                    self.assertEqual(_required_media_proof(legacy, [other]), [other])

    def aggregate(self, inputs, elapsed=0):
        cfg = replace(self.config, ensure_guide_enabled=True)
        with (
            patch("legal_iptv.services.aggregate.extra_channels.fetch_channels", return_value=inputs),
            patch("legal_iptv.services.aggregate.public_catalog.fetch_channels", return_value=[]),
            patch("legal_iptv.services.aggregate.live_stream_catalog.fetch_channels", return_value=[]),
            patch("legal_iptv.services.aggregate.load_xmltv_aliases", return_value={}),
            patch("legal_iptv.services.aggregate.ensure_guide") as guide,
            patch("legal_iptv.services.aggregate.project_guide") as project,
        ):
            guide.side_effect = lambda *args, **kwargs: setattr(
                self.clock, "return_value", NOW + timedelta(seconds=elapsed)
            )
            run_aggregation(cfg)
            return project

    def test_guide_latency_removes_only_the_expiring_entry(self):
        self.status(self.other, 86360)
        project = self.aggregate([self.good, self.other], 41)
        self.verify(NOW + timedelta(seconds=42))
        self.assertIn(self.good.stream_url, self.config.output_path.read_text())
        self.assertNotIn(self.other.stream_url, self.config.output_path.read_text())
        self.assertEqual(len(project.call_args.args[2]), 1)
        meta = json.loads(self.config.meta_output_path.read_text())
        self.assertEqual(meta["selected_channels"], 1)
        self.assertEqual(meta["decision_counts"]["media_unconfirmed"], 1)

    def test_mixed_candidates_use_one_snapshot_and_keep_distinct_limits(self):
        curated = replace(self.other, source_type="curated_text")
        checked = (NOW - timedelta(seconds=14399)).isoformat()
        self.config.stream_status_file.write_text(json.dumps({"urls": {
            item.stream_url: success_record(item, checked_at=checked)
            for item in (self.good, curated)
        }}))
        with patch("legal_iptv.services.link_validator._read_status_records",
                   wraps=_read_status_records) as read:
            self.assertEqual(_required_media_proof(self.config, [curated, self.good]), [self.good])
        read.assert_called_once()

    def test_shortening_the_window_does_not_admit_future_evidence(self):
        self.status(self.other, -1)
        self.assertEqual(_required_media_proof(self.config, [self.other, self.good]), [self.good])

    def test_only_candidate_expires_during_guide_collection(self):
        self.status(self.other, 86360)
        self.config.output_path.write_bytes(b"previous")
        with self.assertRaisesRegex(RuntimeError, "No verified channels remain"):
            self.aggregate([self.other], 41)
        self.assertEqual(self.config.output_path.read_bytes(), b"previous")
        self.assertFalse(self.config.selection_proof_output_path.exists())

    def test_empty_proof_candidate_preserves_previous_outputs(self):
        self.status(self.other, 86399)
        paths = [self.config.output_path, self.config.meta_output_path,
                 self.config.guide_output_path, self.config.selection_proof_output_path]
        for path in paths:
            path.write_bytes(b"previous")
        with self.assertRaisesRegex(RuntimeError, "No verified channels"):
            self.aggregate([self.other])
        for path in paths:
            self.assertEqual(path.read_bytes(), b"previous")

    def test_cli_reports_only_a_stable_failure_category(self):
        self.status(self.other, 86400)
        self.config.output_path.write_text(render_m3u([self.other]))
        write_selection_proof([self.other], self.config.selection_proof_output_path,
                              self.config.stream_status_file, now=NOW)
        self.clock.return_value = NOW + timedelta(seconds=1)
        args = ["proof", "--playlist", str(self.config.output_path),
                "--status", str(self.config.stream_status_file),
                "--proof", str(self.config.selection_proof_output_path)]
        with patch.object(sys, "argv", args), patch("sys.stderr", new_callable=io.StringIO) as error:
            with self.assertRaises(SystemExit) as stopped:
                proof_cli()
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(error.getvalue(), "Selection proof verification failed [media_evidence]\n")

    def test_only_a_positive_sample_near_its_limit_is_rechecked_early(self):
        for curated, maximum in ((False, 86400), (True, 14400)):
            with self.subTest(curated=curated):
                current = replace(self.other, source_type="curated_text" if curated else None)
                self.config.stream_status_file.unlink(missing_ok=True)
                self.clock.return_value = NOW
                options = dict(
                    status_file=self.config.stream_status_file, max_workers=1, timeout=1,
                    max_age_seconds=14400, replay_seconds=15,
                    policy=ValidationPolicy(base_seconds=86400, max_success_seconds=86400),
                )
                if curated:
                    options["policy"] = ValidationPolicy(base_seconds=14400)
                with patch("legal_iptv.services.link_validator.inspect_url",
                           return_value=UrlValidation(True, 200)) as probe:
                    refresh_stream_status([current], **options)
                    self.clock.return_value = NOW + timedelta(seconds=maximum - 15)
                    refresh_stream_status([current], **options)
                    self.assertEqual(probe.call_count, 1)
                    self.clock.return_value += timedelta(seconds=1)
                    probe.return_value = UrlValidation(None, 503)
                    refresh_stream_status([current], **options)
                    self.assertEqual(probe.call_count, 2)
                    self.assertEqual(_required_media_proof(self.config, [current]), [])
                    refresh_stream_status([current], **options)
                    self.assertEqual(probe.call_count, 2)
                    data = json.loads(self.config.stream_status_file.read_text())
                    self.assertEqual(data["urls"][current.stream_url]["last_media_success_at"], NOW.isoformat())

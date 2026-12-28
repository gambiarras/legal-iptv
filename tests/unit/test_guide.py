import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from legal_iptv.services.epg_providers import EpgProvider
from legal_iptv.services.guide import (
    ensure_guide,
    merge_provider_guides,
    project_guide,
    read_xmltv_source,
    validate_guide_root,
)


def xmltv_root(channel_count: int = 1, programmes_per_channel: int = 2) -> ET.Element:
    now = datetime.now(timezone.utc)
    root = ET.Element("tv", {"generator-info-name": "upstream"})
    for index in range(channel_count):
        channel_id = f"channel-{index}"
        channel = ET.SubElement(root, "channel", {"id": channel_id})
        ET.SubElement(channel, "display-name").text = f"Channel {index}"
        windows = [
            (now - timedelta(hours=1), now + timedelta(hours=1)),
            (now + timedelta(hours=1), now + timedelta(hours=2)),
        ]
        for programme_index, (start, stop) in enumerate(windows[:programmes_per_channel]):
            programme = ET.SubElement(
                root,
                "programme",
                {
                    "channel": channel_id,
                    "start": start.strftime("%Y%m%d%H%M%S %z"),
                    "stop": stop.strftime("%Y%m%d%H%M%S %z"),
                },
            )
            ET.SubElement(programme, "title").text = f"Programme {programme_index}"
    return root


class GuideTest(unittest.TestCase):
    def test_partial_provider_inventory_cannot_create_aliases_or_inflate_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guide.xml"
            providers = [EpgProvider(name, f"https://example.test/{name}")
                         for name in ("first", "broken", "second")]

            def fetch(provider, client, **kwargs):
                broken = provider.id == "broken"
                root = xmltv_root(2 if broken else 1)
                root.find("channel/display-name").text = provider.id
                raw = ET.tostring(root)
                source = path.with_suffix(".source")
                source.write_bytes(raw[:-5] if broken else raw)
                return read_xmltv_source(source, channel_ids=kwargs["channel_ids"],
                                         inventory=kwargs["inventory"])

            with patch.object(EpgProvider, "fetch", autospec=True, side_effect=fetch):
                ensure_guide(
                    Mock(), output_path=path, diagnostics_path=path.with_suffix(".json"),
                    ttl_seconds=3600, lkg_seconds=7200, min_coverage_ratio=0.5,
                    providers=providers, selected_channel_ids={"channel-0", "channel-1"},
                )
            inventory = json.loads((path.parent / ".epg-cache/channel-inventory.json").read_text())
            self.assertEqual([row["id"] for row in inventory["channels"]], ["channel-0"])
            row = inventory["channels"][0]
            self.assertEqual(row["names"], ["first", "second"])
            self.assertEqual(row["programme_count"], 4)
            self.assertTrue(row["current"] and row["future"])

    def test_targeted_repair_uses_broad_sources_only_for_unresolved_ids(self):
        for failure in ("empty", "error", "partial", "gap"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "guide.xml"
                diagnostics = path.with_suffix(".json")
                ET.ElementTree(xmltv_root()).write(path)
                original_time = path.stat().st_mtime_ns
                selected = {"channel-0", "channel-1", "channel-2"}
                providers = [
                    EpgProvider("specific", "https://example.test/one", channel_ids=("channel-1",)),
                    EpgProvider("complete", "https://example.test/two", channel_ids=("channel-2",)),
                    EpgProvider("general", "https://example.test/general"),
                ]
                calls = []
                complete = xmltv_root(channel_count=3)

                def fetch(provider, client, **kwargs):
                    ids = kwargs["channel_ids"]
                    calls.append((provider.id, ids))
                    root = ET.Element("tv")
                    for item in complete:
                        if (item.get("id") or item.get("channel")) in ids:
                            root.append(ET.fromstring(ET.tostring(item)))
                    if provider.id == "specific":
                        if failure == "error":
                            raise RuntimeError("sensitive detail")
                        if failure == "empty":
                            return ET.Element("tv")
                        present, future = root.findall("programme")
                        present.find("title").text = "Priority schedule"
                        if failure == "partial":
                            root.remove(future)
                        if failure == "gap":
                            future.set("start", (datetime.now(timezone.utc) + timedelta(
                                minutes=90)).strftime("%Y%m%d%H%M%S %z"))
                    return root

                with patch.object(EpgProvider, "fetch", autospec=True, side_effect=fetch):
                    ensure_guide(
                        Mock(), output_path=path, diagnostics_path=diagnostics,
                        ttl_seconds=3600, lkg_seconds=7200, min_coverage_ratio=0.5,
                        providers=providers, selected_channel_ids=selected,
                        required_channel_ids=("channel-1",),
                    )
                self.assertEqual(calls, [("specific", {"channel-1"}), ("complete", {"channel-2"}),
                                         ("general", {"channel-1"})])
                project_guide(path, path, selected, diagnostics_path=diagnostics)
                self.assertEqual(path.stat().st_mtime_ns, original_time)
                payload = json.loads(diagnostics.read_text())
                self.assertEqual(payload["summary"]["status_counts"], {"current_and_future": 3})
                self.assertEqual(payload["summary"]["internal_gap_channels"], 0)
                self.assertEqual(payload["fallback_channel_count"], 1)
                self.assertNotIn("sensitive detail", diagnostics.read_text())
                self.assertNotIn("example.test", diagnostics.read_text())
                if failure in {"gap", "partial"}:
                    title = ET.parse(path).findtext("programme[@channel='channel-1']/title")
                    self.assertEqual(title, "Priority schedule")

    def test_unrelated_feed_cannot_replace_a_required_channel_on_repair(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guide.xml"
            diagnostics = path.with_suffix(".json")
            ET.ElementTree(xmltv_root()).write(path)
            original = path.read_bytes()
            providers = [
                EpgProvider("specific", "https://example.test/local", channel_ids=("channel-1",)),
                EpgProvider("general", "https://example.test/general"),
            ]
            other = xmltv_root(channel_count=2)
            other.findall("channel")[1].set("id", "channel-1-west")
            for item in other.findall("programme")[-2:]:
                item.set("channel", "channel-1-west")
            with patch.object(EpgProvider, "fetch", side_effect=[ET.Element("tv"), other]) as fetch:
                with self.assertRaisesRegex(ValueError, "Required EPG channel"):
                    ensure_guide(
                        Mock(), output_path=path, diagnostics_path=diagnostics,
                        ttl_seconds=3600, lkg_seconds=7200, min_coverage_ratio=0.5,
                        providers=providers, selected_channel_ids={"channel-0", "channel-1"},
                        required_channel_ids=("channel-1",),
                    )
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(json.loads(diagnostics.read_text())["status"], "failed")

    def test_merge_splits_a_fallback_around_multiple_priority_intervals(self):
        now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        high, low = xmltv_root(), xmltv_root()
        low.remove(low.findall("programme")[1])
        for item, start, stop in zip(high.findall("programme") + low.findall("programme"),
                                     (13, 15, 11), (14, 16, 17)):
            item.set("start", f"20261201{start}0000 +0000")
            item.set("stop", f"20261201{stop}0000 +0000")
        low.find("programme/title").text = "Fallback"
        result = merge_provider_guides([high, low], now=now)
        self.assertEqual([item.findtext("title") for item in result.findall("programme")],
                         ["Fallback", "Programme 0", "Fallback", "Programme 1", "Fallback"])
        self.assertEqual([(item.get("start")[8:10], item.get("stop")[8:10])
                          for item in result.findall("programme")],
                         [("11", "13"), ("13", "14"), ("14", "15"), ("15", "16"), ("16", "17")])

    def test_validates_present_and_future_coverage(self):
        stats = validate_guide_root(xmltv_root())

        self.assertEqual(stats.channels, 1)
        self.assertEqual(stats.programmes, 2)
        self.assertEqual(stats.present_programmes, 1)
        self.assertEqual(stats.future_programmes, 1)

    def test_merges_provider_programmes_with_neutral_generator(self):
        first = xmltv_root()
        second = xmltv_root()
        second.find("channel/display-name").text = "Lower priority name"
        second.findall("programme")[1].find("title").text = "Additional programme"

        merged = merge_provider_guides([first, second])

        self.assertEqual(merged.attrib["generator-info-name"], "local-xmltv-generator")
        self.assertEqual(merged.findtext("channel/display-name"), "Channel 0")
        self.assertEqual(len(merged.findall("programme")), 2)
        self.assertEqual(
            merged.findall("programme")[1].findtext("title"),
            "Programme 1",
        )

    def test_rejects_abnormal_drop_and_keeps_recent_last_known_good(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guide_path = root / "guide.xml"
            diagnostics_path = root / "guide-diagnostics.json"
            old_root = xmltv_root(channel_count=2)
            ET.ElementTree(old_root).write(guide_path, encoding="utf-8", xml_declaration=True)
            previous = guide_path.read_bytes()
            old_timestamp = (datetime.now(timezone.utc) - timedelta(seconds=2)).timestamp()
            os.utime(guide_path, (old_timestamp, old_timestamp))
            inventory = root / ".epg-cache/channel-inventory.json"
            inventory.parent.mkdir()
            inventory.write_text('{"version":1,"channels":[]}')
            previous_inventory = inventory.read_bytes()
            source = root / "smaller.xml"
            ET.ElementTree(xmltv_root(channel_count=1)).write(source)
            provider = EpgProvider("primary", "https://example.test/short")

            def fetch(client, **kwargs):
                return read_xmltv_source(source, inventory=kwargs["inventory"])

            with patch.object(EpgProvider, "fetch", side_effect=fetch):
                result = ensure_guide(
                    Mock(),
                    output_path=guide_path,
                    diagnostics_path=diagnostics_path,
                    ttl_seconds=1,
                    lkg_seconds=172800,
                    min_coverage_ratio=0.75,
                    providers=[provider],
                )

            self.assertEqual(result.status, "retained")
            self.assertEqual(guide_path.read_bytes(), previous)
            self.assertEqual(inventory.read_bytes(), previous_inventory)
            diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))
            self.assertEqual(diagnostics["status"], "retained")
            self.assertNotIn("url", str(diagnostics).casefold())

    def test_writes_valid_candidate_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guide_path = root / "guide.xml"
            provider = Mock()
            provider.id = "primary"
            provider.fetch.return_value = xmltv_root()

            result = ensure_guide(
                Mock(),
                output_path=guide_path,
                diagnostics_path=root / "diagnostics.json",
                ttl_seconds=18000,
                lkg_seconds=172800,
                min_coverage_ratio=0.5,
                providers=[provider],
            )

            self.assertEqual(result.status, "updated")
            self.assertEqual(ET.parse(guide_path).getroot().tag, "tv")
            self.assertEqual(
                ET.parse(guide_path).getroot().attrib["generator-info-name"],
                "local-xmltv-generator",
            )


if __name__ == "__main__":
    unittest.main()

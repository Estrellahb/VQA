"""Comprehensive offline unit tests for videoqa_sourcing_pipeline."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sourcing.bridge import bridge_to_authoring
from sourcing.config import load_playbooks, load_quotas, load_redlines
from sourcing.local_prep import enforce_gpu_single_worker_policy
from sourcing.db import SourcingDB, canonicalize_url, normalize_title
from sourcing.downloader import build_ytdlp_command
from sourcing.screening import evaluate_transcript, score_metadata, screen_and_approve
from sourcing.sources.base import parse_hms_duration, parse_iso8601_duration


class TestConfigsAndPlaybooks(unittest.TestCase):
    def test_quotas_and_playbooks_cover_all_67_subcategories(self) -> None:
        quotas = load_quotas()
        playbooks = load_playbooks()
        redlines = load_redlines()

        self.assertEqual(len(quotas["categories"]), 8)
        total = 0
        sub_count = 0
        for cat in quotas["categories"]:
            ce = cat["category_en"]
            self.assertIn(ce, playbooks, f"Missing category in playbooks: {ce}")
            cat_sum = 0
            for sub in cat["subcategories"]:
                se = sub["en"]
                self.assertIn(se, playbooks[ce], f"Missing subcategory in playbooks: {ce}/{se}")
                self.assertGreaterEqual(len(playbooks[ce][se]), 1)
                cat_sum += sub["quota"]
                sub_count += 1
            self.assertEqual(cat_sum, cat["quota"])
            total += cat_sum

        self.assertEqual(total, 1000)
        self.assertEqual(sub_count, 67)
        self.assertEqual(redlines["duration_min_sec"], 300)
        self.assertEqual(redlines["duration_max_sec"], 900)


class TestFourLayerDeduplication(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = SourcingDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_url_and_title_normalization(self) -> None:
        self.assertEqual(
            canonicalize_url("https://youtu.be/abcDEF12345?t=45&si=xyz"),
            "https://www.youtube.com/watch?v=abcDEF12345",
        )
        self.assertEqual(
            canonicalize_url("https://www.youtube.com/watch?v=abcDEF12345&feature=share"),
            "https://www.youtube.com/watch?v=abcDEF12345",
        )
        self.assertEqual(normalize_title("Making a Leather Wallet [HD].mp4"), "making a leather wallet")

    def test_4_layer_dedup_and_external_history_import(self) -> None:
        # 1. Insert first YouTube candidate
        ok, cid1, _ = self.db.register_candidate(
            {
                "platform": "youtube",
                "source_id": "vid00000001",
                "raw_url": "https://youtu.be/vid00000001?t=12",
                "title": "Making Handmade Leather Wallet Full Process",
                "category_en": "Daily Life",
                "subcategory_en": "DIY & Crafts",
                "duration_sec": 420,
            }
        )
        self.assertTrue(ok)
        self.assertIsNotNone(cid1)

        # Layer 1: Same platform + source_id blocked
        ok2, _, r2 = self.db.register_candidate(
            {
                "platform": "youtube",
                "source_id": "vid00000001",
                "raw_url": "https://www.youtube.com/watch?v=vid00000001",
                "title": "Different Title",
            }
        )
        self.assertFalse(ok2)
        self.assertIn("dup_platform_id", r2)

        # Layer 2: Different source_id but same canonical URL blocked
        ok3, _, r3 = self.db.register_candidate(
            {
                "platform": "other",
                "source_id": "alias_1",
                "raw_url": "https://www.youtube.com/watch?v=vid00000001&si=foo",
                "title": "Another Alias Title",
            }
        )
        self.assertFalse(ok3)
        self.assertIn("dup_canonical_url", r3)

        # Layer 3: Cross-platform re-upload with identical normalized title blocked
        ok4, _, r4 = self.db.register_candidate(
            {
                "platform": "peertube",
                "source_id": "pt-uuid-999",
                "raw_url": "https://pt.example.org/w/pt-uuid-999",
                "title": "Making Handmade Leather Wallet (Full Process)!",
            }
        )
        self.assertFalse(ok4)
        self.assertIn("dup_title_cross_platform", r4)

        # Layer 4: File binary SHA-256 duplicate detection
        ok5, cid5, _ = self.db.register_candidate(
            {
                "platform": "peertube",
                "source_id": "pt-uuid-888",
                "raw_url": "https://pt.example.org/w/pt-uuid-888",
                "title": "Distinct PeerTube Woodworking Build",
            }
        )
        self.assertTrue(ok5)
        f1 = Path(self.tmp.name) / "a.mp4"
        f2 = Path(self.tmp.name) / "b.mp4"
        f1.write_bytes(b"identical-video-payload-bytes")
        f2.write_bytes(b"identical-video-payload-bytes")

        u1, sha1, _ = self.db.register_file_sha256(cid1, f1)
        self.assertTrue(u1)
        u2, sha2, r_sha = self.db.register_file_sha256(cid5, f2)
        self.assertFalse(u2)
        self.assertEqual(sha1, sha2)
        self.assertIn("dup_file_sha256", r_sha)

        # External production CSV import blocks historical rejected/used items
        csv_p = Path(self.tmp.name) / "vqa_master_registry.csv"
        with csv_p.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["视频/题包名称", "当前状态", "分类", "备注/异常", "文件SHA256"])
            w.writeheader()
            w.writerow(
                {
                    "视频/题包名称": "youtube_3-I3y7TLF-c.mp4",
                    "当前状态": "已拒片",
                    "分类": "文化与政治",
                    "备注/异常": "不足10个独立考点",
                    "文件SHA256": "",
                }
            )
            w.writerow(
                {
                    "视频/题包名称": "pbs_3067293863.mp4",
                    "当前状态": "待人工审核",
                    "分类": "影视",
                    "备注/异常": "通过",
                    "文件SHA256": "",
                }
            )
        imp = self.db.import_master_registry_csv(csv_p)
        self.assertEqual(imp["rows_read"], 2)
        self.assertGreaterEqual(imp["fingerprints_added"], 4)

        ok_hist, _, r_hist = self.db.register_candidate(
            {
                "platform": "youtube",
                "source_id": "3-I3y7TLF-c",
                "raw_url": "https://www.youtube.com/watch?v=3-I3y7TLF-c",
                "title": "Some Historical Rejected Video",
            }
        )
        self.assertFalse(ok_hist)
        self.assertIn("dup_external_history", r_hist)


class TestScreeningAndTopPercent(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = SourcingDB(Path(self.tmp.name) / "screen.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_redlines_and_wpm(self) -> None:
        bad_meta = score_metadata({"title": "Call of Duty Zombies Bloody Massacre", "duration_sec": 400})
        self.assertFalse(bad_meta["pass"])
        self.assertTrue(any("VIOLENCE" in r for r in bad_meta["rejects"]))

        talk_meta = score_metadata({"title": "Off Book - The Effect of Color", "duration_sec": 420})
        self.assertFalse(talk_meta["pass"])

        # Zero-token channel & ASMR/no-talking & TV/overlay watermark blacklist
        lkg_meta = score_metadata({"title": "Making a Leather Wallet", "channel": "Little King Goods", "duration_sec": 420, "category_en": "Daily Life"})
        self.assertFalse(lkg_meta["pass"])
        self.assertTrue(any("CHANNEL_BLACKLIST" in r for r in lkg_meta["rejects"]))

        cm_meta = score_metadata({"title": "Woodworking Mortise Build", "channel": "Chisel & Mallet", "duration_sec": 420, "category_en": "Daily Life"})
        self.assertFalse(cm_meta["pass"])

        for bad_ch in (
            "The CW",
            "Inside Edition",
            "StudioBinder",
            "Lattice Training",
            "The Royal Institution",
            "Craft in America",
            "Philharmonia Orchestra",
            "Exploratorium",
            "Fermilab",
            "The National Gallery",
            "The British Museum",
            "Historic Royal Palaces",
        ):
            bm = score_metadata({"title": "Some Clean Title Process", "channel": bad_ch, "duration_sec": 420, "category_en": "Film & TV"})
            self.assertFalse(bm["pass"], f"Expected channel blacklist reject for {bad_ch}")

        # Gold verified 100%-clean museum channels (Getty / V&A / National Museums Liverpool / The Met / LAIKA) outrank end-card sponsor risk channels
        getty_meta = score_metadata({"title": "Making Manuscripts Process", "channel": "Getty Museum", "duration_sec": 420, "category_en": "Culture & Politics"})
        self.assertTrue(getty_meta["pass"])
        self.assertGreaterEqual(getty_meta["score"], 95.0)

        sp_meta = score_metadata({"title": "Restoring a Painting Behind the Scenes", "channel": "The Museum of Modern Art", "duration_sec": 560, "category_en": "Culture & Politics"})
        self.assertTrue(sp_meta["pass"])
        self.assertTrue(any("CHANNEL_ENDCARD_SPONSOR_RISK" in w for w in sp_meta["warnings"]), "Expected sponsor end-card warning for MoMA")
        self.assertLess(sp_meta["score"], getty_meta["score"])

        # Sponsor mid-roll URL overlay warning in transcript
        sp_tr = evaluate_transcript("today's sponsor is offerpad and click the link in the description " + " ".join(["scene"] * 200), 360)
        self.assertTrue(any("SPONSOR_AD_OVERLAY_RISK" in w for w in sp_tr["warnings"]))

        asmr_meta = score_metadata({"title": "Leather Craft ASMR No Talking Workshop", "channel": "Other", "duration_sec": 420, "category_en": "Daily Life"})
        self.assertFalse(asmr_meta["pass"])
        self.assertTrue(any("TITLE_ASMR_NO_TALKING" in r for r in asmr_meta["rejects"]))

        # Performance/Sketches allows silent comedy while Daily Life blocks silent
        silent_dl = score_metadata({"title": "Silent Woodworking Process", "channel": "Other", "duration_sec": 420, "category_en": "Daily Life"})
        self.assertFalse(silent_dl["pass"])
        silent_perf = score_metadata({"title": "Silent Comedy Slapstick Sketch", "channel": "Other", "duration_sec": 420, "category_en": "Performance"})
        self.assertTrue(silent_perf["pass"])

        good_meta = score_metadata({"title": "Making Handmade Leather Wallet Full Process Step by Step", "duration_sec": 420, "has_en_captions": True, "caption_type": "manual"})
        self.assertTrue(good_meta["pass"])
        self.assertGreater(good_meta["score"], 80.0)

        # Transcript redlines & extreme WPM
        sex_tr = evaluate_transcript("here is a funny joke about penis and genital anatomy", 400)
        self.assertFalse(sex_tr["pass"])

        dense_tr = evaluate_transcript(" ".join(["word"] * 2000), 300)  # 400 WPM
        self.assertFalse(dense_tr["pass"])

        sweet_tr = evaluate_transcript(" ".join(["craft"] * 600), 360)  # 100 WPM
        self.assertTrue(sweet_tr["pass"])
        self.assertGreater(sweet_tr["score_delta"], 0)

    def test_top_10_percent_approval_with_mocked_transcripts(self) -> None:
        for i in range(10):
            title = (
                f"Making Handmade Leather Build Process Step by Step Part {i}"
                if i == 7
                else f"General Craft Video {i} Workshop Demo"
            )
            self.db.register_candidate(
                {
                    "platform": "youtube",
                    "source_id": f"ytid000000{i}",
                    "raw_url": f"https://www.youtube.com/watch?v=ytid000000{i}",
                    "title": title,
                    "category_en": "Daily Life",
                    "subcategory_en": "DIY & Crafts",
                    "duration_sec": 450,
                }
            )

        fake_transcript = " ".join(["fold", "stitch", "trim", "edge", "leather"] * 120)
        with patch("sourcing.screening.fetch_youtube_transcript", return_value=(fake_transcript, "manual", "")):
            res = screen_and_approve(self.db, platform="youtube", top_percent=10.0)

        self.assertEqual(res["screened"], 10)
        self.assertEqual(res["survivors"], 10)
        self.assertEqual(res["approved_for_download"], 1)
        approved = self.db.fetch_candidates(statuses=["approved_for_download"])
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0]["source_id"], "ytid0000007")


class TestDownloaderAndParsers(unittest.TestCase):
    def test_build_ytdlp_command_includes_mihomo_proxy_and_limits(self) -> None:
        cmd = build_ytdlp_command(
            ytdlp_bin="yt-dlp",
            url="https://www.youtube.com/watch?v=abcDEF12345",
            out_template=Path("data/downloads/test.%(ext)s"),
            archive_file=Path("data/downloads/ytdlp_archive.txt"),
            proxy_url="http://127.0.0.1:7890",
            rate_limit="2M",
            sleep_min=3.0,
            sleep_max=8.0,
        )
        self.assertIn("--proxy", cmd)
        self.assertIn("http://127.0.0.1:7890", cmd)
        self.assertIn("--limit-rate", cmd)
        self.assertIn("2M", cmd)
        self.assertIn("--merge-output-format", cmd)

    def test_duration_parsers(self) -> None:
        self.assertEqual(parse_iso8601_duration("PT8M42S"), 522.0)
        self.assertEqual(parse_iso8601_duration("PT1H2M3S"), 3723.0)
        self.assertEqual(parse_hms_duration("07:30"), 450.0)
        self.assertEqual(parse_hms_duration("00:10:15"), 615.0)

    def test_gpu_single_worker_policy_enforced(self) -> None:
        p = enforce_gpu_single_worker_policy(workers=4)
        self.assertEqual(p["workers"], 1)
        self.assertEqual(p["hwaccel"], "cuda")
        self.assertEqual(p["video_encoder"], "h264_nvenc")
        self.assertTrue(p["requested_workers_clamped"])


class TestBridgeToAuthoring(unittest.TestCase):
    def test_bridge_creates_work_videos_layout_and_honest_candidate_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            db = SourcingDB(tmp_p / "sourcing.db")
            vid = tmp_p / "sample.mp4"
            vid.write_bytes(b"fake-h264-mp4-content")
            sub = tmp_p / "sample.en.vtt"
            sub.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello craft.\n", encoding="utf-8")

            ok, cid, _ = db.register_candidate(
                {
                    "platform": "peertube",
                    "source_id": "pt-demo-123",
                    "raw_url": "https://pt.example/w/pt-demo-123",
                    "title": "Making Handmade Leather Wallet Full Process",
                    "channel": "CraftLab",
                    "category_en": "Daily Life",
                    "subcategory_en": "DIY & Crafts",
                    "duration_sec": 420.0,
                }
            )
            self.assertTrue(ok)
            db.update_candidate(
                cid,
                {
                    "status": "prefilter_pass",
                    "codec": "h264",
                    "width": 1280,
                    "height": 720,
                    "local_video_path": str(vid),
                    "local_sub_path": str(sub),
                },
            )

            out_root = tmp_p / "work_videos"
            res = bridge_to_authoring(
                db=db,
                batch_name="test_batch_1",
                work_videos_root=out_root,
                catalog_script=tmp_p / "nonexistent_catalog.py",
                catalog_db=tmp_p / "nonexistent.sqlite",
                statuses=["prefilter_pass"],
                limit=5,
                transcode_h264=True,
            )
            self.assertEqual(res["bridged"], 1)
            manifest = Path(res["manifest_path"])
            self.assertTrue(manifest.is_file())
            import json as _json
            m = _json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(m["total_bridged"], 1)
            item = m["items"][0]
            self.assertTrue(Path(item["video_path"]).is_file())
            self.assertIn("日常生活", item["video_path"])
            cand = _json.loads(Path(item["candidate_json_path"]).read_text(encoding="utf-8"))
            self.assertEqual(cand["screen"]["english"], "unknown")
            self.assertEqual(cand["observation_scope"], "preview")
            db.close()


if __name__ == "__main__":
    unittest.main()

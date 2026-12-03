"""Stage, strictly verify, and atomically publish hardened VideoQA reviewer ZIPs with a progress ledger CSV."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from intake import FILES, WORK, WORKFLOW, _import_workflow_helpers

DEFAULT_OUTPUT = Path(os.environ.get("HARDENING_OUTPUT_DIR", str(WORK / "published")))
PROGRESS = "hardening_progress.csv"


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def question_map(card: dict) -> dict[str, dict]:
    questions = card["questions"] + [q for group in card["dialogues"] for q in group]
    return {q["question_id"]: q for q in questions}


def verify(path: Path, source: dict, decision: dict, *, max_mib: int = 180, min_l3: int = 7) -> str:
    english_card, rubric_digest, validate_card = _import_workflow_helpers()
    if max_mib > 0 and path.stat().st_size > max_mib * 2**20:
        raise ValueError(f'{source["package"]}: exceeds {max_mib} MiB')
    with ZipFile(path) as archive:
        entries = archive.namelist()
        if sorted(entries) != sorted("review/" + p for p in FILES) or archive.testzip() is not None:
            raise ValueError(f"{path}: incorrect ZIP layout or failed CRC")
        digest = hashlib.sha256()
        with archive.open("review/video.mp4") as video:
            while chunk := video.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest() != source["video_sha256"]:
            raise ValueError(f"{path}: video bytes changed")
        card_bytes = archive.read("review/questions.bilingual.json")
        card = json.loads(card_bytes)
        if card["video_id"] != source["video_id"]:
            raise ValueError(f"{path}: video identity changed")
        audit = json.loads(archive.read("review/audit.production.json"))
        if json.loads(archive.read("review/questions.json")) != english_card(card):
            raise ValueError(f"{path}: English projection differs")
        language = audit["language_review"]
        if (
            language["reviewed_card_sha256"] != hashlib.sha256(card_bytes).hexdigest()
            or language["reviewed_rubric_sha256"] != rubric_digest(audit)
            or language["verdict"] != "pass"
            or language["all_en_zh_checked"] is not True
        ):
            raise ValueError(f"{path}: language or rubric binding failed")
        counts = validate_card(card)
        if counts["scored"] != 10 or min(counts[k] for k in ("ordinary", "multi_time", "dialogue")) < 1:
            raise ValueError(f"{path}: expected ten questions across all three forms")
    questions = question_map(card)
    base = read(Path(source["review_dir"]) / "questions.bilingual.json")
    base_questions = question_map(base)
    if questions.keys() != base_questions.keys():
        raise ValueError(f"{path}: revision question IDs changed")
    changed = sorted(key for key, question in questions.items() if question != base_questions[key])
    if sorted(decision["modified"]) != changed or sorted(decision["kept"]) != sorted(set(questions) - set(changed)):
        raise ValueError(f"{path}: changed and kept IDs do not match content")
    by_id = {q["question_id"]: q for q in audit["questions"]}
    l3 = [key for key in questions if "l3" in by_id[key]["quality_check"]["passed"]]
    if len(l3) != decision["l3"] or len(l3) < min_l3:
        raise ValueError(f"{path}: reviewed L3 count mismatch")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stage(job: Path, target: Path, source: dict, decision: dict, work_dir: Path, max_mib: int) -> None:
    job = job.resolve(strict=True)
    if not job.is_relative_to(work_dir.resolve()):
        raise ValueError("Job must be in the local staging workspace")
    for command in (["check", "--job", str(job)], ["build", "--job", str(job), "--output", str(target)]):
        subprocess.run([sys.executable, "-X", "utf8", str(WORKFLOW / "workflow_cli.py"), *command], check=True)
    fingerprint = verify(target / "reviewer.zip", source, decision, max_mib=max_mib)
    (target / "release.sha256").write_text(fingerprint + "\n", encoding="ascii")


def publish(source_rows: list[dict], decisions: dict, work_dir: Path, output_dir: Path, max_mib: int) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for source in source_rows:
        index = source["order"]
        name = source["package"]
        decision = decisions[index]
        row = [index, name, f'{source["input_bytes"] / 2**20:.1f}']
        if decision is None:
            rows.append([*row, "待复核", "", "", "", ""])
            continue
        status = decision["status"]
        if status == "视频底子差淘汰":
            if (output_dir / name).exists():
                raise ValueError(f"{name} already has an output package")
            rows.append([*row, status, "", "", decision.get("l3", ""), decision["note"]])
            continue
        if status not in ("直接通过", "定向加难完成"):
            raise ValueError(f"Unknown output status for {index}: {status}")
        built = work_dir / "built" / f"{index:02d}"
        staged = built / "reviewer.zip"
        fingerprint = (built / "release.sha256").read_text(encoding="ascii").strip()
        dest = output_dir / name
        if dest.exists():
            if hashlib.sha256(dest.read_bytes()).hexdigest() != fingerprint:
                raise FileExistsError(dest)
        else:
            with tempfile.NamedTemporaryFile(dir=output_dir, prefix=f".{index:02d}-", suffix=".staging", delete=False) as handle:
                partial = Path(handle.name)
            try:
                shutil.copyfile(staged, partial)
                if verify(partial, source, decision, max_mib=max_mib) != fingerprint:
                    raise ValueError(f"{name}: staged and final ZIP differ")
                partial.rename(dest)
            finally:
                partial.unlink(missing_ok=True)
        rows.append([*row, status, " ".join(decision["kept"]), " ".join(decision["modified"]), decision["l3"], decision["note"]])
    with tempfile.NamedTemporaryFile(mode="w", newline="", encoding="utf-8-sig", dir=output_dir, prefix=".progress-", delete=False) as handle:
        temporary = Path(handle.name)
        csv.writer(handle).writerows([["顺序", "审核包", "原包MiB", "状态", "保留题号", "修改题号", "真实L3题数", "说明"], *rows])
    try:
        os.replace(temporary, output_dir / PROGRESS)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"{len(rows)} entries: {output_dir / PROGRESS}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage and publish verified hardened VideoQA packages.")
    parser.add_argument("--work-dir", type=Path, default=WORK)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--max-mib", type=int, default=180, help="Max reviewer ZIP size in MiB (0 = disable)")
    actions = parser.add_subparsers(dest="action", required=True)
    build = actions.add_parser("stage")
    build.add_argument("index", type=int)
    build.add_argument("job", type=Path)
    actions.add_parser("publish")
    args = parser.parse_args()
    sources = read(args.work_dir / "inventory.json")
    decisions = {}
    for source in sources:
        index = source["order"]
        decision = args.work_dir / "decisions" / f"{index:02d}.json"
        decisions[index] = read(decision) if decision.is_file() else None
    if args.action == "stage":
        source = next(source for source in sources if source["order"] == args.index)
        stage(args.job, args.work_dir / "built" / f"{args.index:02d}", source, decisions[args.index], args.work_dir, args.max_mib)
    else:
        publish(sources, decisions, args.work_dir, args.output_dir, args.max_mib)


if __name__ == "__main__":
    main()

"""Read Video QA questions and their reference annotations without scoring them."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

PROMPTS = ("question_text", "question", "prompt", "题目")
ANSWERS = ("answer_text", "answer_option", "answer", "reference_answer", "gold_answer", "correct_answer", "参考答案")
GENERIC_ANSWERS = ("ground_truth", "gold", "reference")
HINTS = ("evidence", "reference_explanation", "decisive_evidence", "evidence_requirement",
         "evidence_event_ids", "author_evidence_windows")
CONTEXT = ("video_id", "video_title", "video_file", "duration_sec", "video_category", "video_subcategory", "question_subcategory",
           "source_locator", "question_mode", "context_policy",
           "query_time_sec", "instance_id", "dialogue_id", "dialogue_turn", "depends_on_question_ids")
PLACEHOLDERS = {"-", "—", "...", "…", "tbd", "todo", "tba", "pending", "pending_annotation",
                "n/a", "待填写", "待补充", "待标注", "待定", "暂无答案", "未提供", "<answer>", "[answer]"}
TEMPLATE_INSTRUCTION = re.compile(
    r"\[(?:identify|list|state|compare|describe|provide|insert|fill in|write|explain)\s+[^\]]+[.!?]?\]",
    re.IGNORECASE)
LABEL_LINE = re.compile(r"^([A-Za-z0-9]+)[.、:：)）]\s*(.+)$")


def _read(path):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    def bad_number(token):
        raise ValueError(f"invalid JSON number {token}")

    def parse(text):
        return json.loads(text, object_pairs_hook=unique_keys, parse_constant=bad_number)

    try:
        data = Path(path).read_text(encoding="utf-8-sig")
        if Path(path).suffix.lower() in {".jsonl", ".ndjson"}:
            rows = []
            for line_no, line in enumerate(data.splitlines(), 1):
                if line.strip():
                    try:
                        rows.append(parse(line))
                    except ValueError as exc:
                        raise ValueError(f"line {line_no}: {exc}") from exc
            return rows
        return parse(data)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _provided(value):
    if value is None:
        return False
    if isinstance(value, str):
        stripped = value.strip()
        return bool(stripped) and stripped.casefold() not in PLACEHOLDERS and not TEMPLATE_INSTRUCTION.fullmatch(stripped)
    if isinstance(value, (dict, list)):
        values = value.values() if isinstance(value, dict) else value
        return any(_provided(part) for part in values)
    return True  # Numeric zero and boolean false are substantive answers.


def _select(row, keys):
    return {key: row[key] for key in keys if key in row}


def _answers(row):
    fields = _select(row, ANSWERS)
    hints = _select(row, HINTS)
    for key, value in _select(row, GENERIC_ANSWERS).items():
        if isinstance(value, dict):
            # A reference object often describes supporting sources. Only named
            # answer payloads in such envelopes belong in the presence check.
            nested = _select(value, ANSWERS)
            if not nested and len(value) == 1:
                nested = _select(value, ("text", "value"))
            fields.update({f"{key}.{k}": v for k, v in nested.items()})
            extras = {k:v for k,v in value.items() if k not in nested}
            if extras:
                hints[key] = extras
            if not value:
                fields[key] = value
        elif isinstance(value, list) and any(isinstance(part, dict) for part in value):
            hints[key] = value
        else:
            fields[key] = value
    return fields, hints


def _time_context(context, path):
    for name in ("duration_sec", "query_time_sec"):
        if name in context:
            value = context[name]
            if type(value) not in (float, int) or value < 0 or (isinstance(value, float) and not math.isfinite(value)):
                raise ValueError(f"{path}: {name} must be a finite, nonnegative number")
    if context.get("question_mode") == "timepoint" and "query_time_sec" not in context:
        raise ValueError(f"{path}: timepoint requires query_time_sec")
    duration = context.get("measured_duration_sec", context.get("duration_sec"))
    if duration is not None and "query_time_sec" in context:
        if context["query_time_sec"] > duration:
            raise ValueError(f"{path}: query_time_sec exceeds duration_sec")


def _object(row, path):
    if not isinstance(row, dict):
        raise ValueError(f"{path}: expected an object")
    return row


def _list(rows, path):
    if not isinstance(rows, list):
        raise ValueError(f"{path}: expected a list")
    return rows


def _id(row, path):
    value = row.get("question_id", row.get("id"))
    if value is None or value == "":
        return None
    if type(value) not in (str, int):
        raise ValueError(f"{path}: invalid question ID")
    return str(value)


def _options(value, path):
    """Normalize supported option representations and retain explicit correct flags."""
    if value is None:
        return {}, None
    if isinstance(value, dict):
        options = list(value.items())
        flags = None
    elif isinstance(value, (str, list)):
        rows = value.splitlines() if isinstance(value, str) else value
        options, flags = [], {}
        for idx, part in enumerate(rows):
            if isinstance(part, str):
                if not part.strip() and isinstance(value, str):
                    continue
                match = LABEL_LINE.fullmatch(part.strip())
                if match:
                    label, txt = match.groups()
                elif isinstance(value, list) and idx < 26:
                    label, txt = chr(65 + idx), part
                else:
                    raise ValueError(f"{path}: unrecognized option {part!r}")
            elif isinstance(part, dict) and "label" in part and "text" in part:
                label, txt = part["label"], part["text"]
                if "correct" in part:
                    if not isinstance(part["correct"], bool):
                        raise ValueError(f"{path}: correct flag must be boolean")
                    flags[str(label).strip().upper()] = part["correct"]
            else:
                raise ValueError(f"{path}: invalid option at index {idx}")
            options.append((label, txt))
        flags = flags or None
    else:
        raise ValueError(f"{path}: invalid options")
    result = {}
    for raw, txt in options:
        label = str(raw).strip().upper()
        if not label or label in result or not isinstance(txt, str) or not txt.strip():
            raise ValueError(f"{path}: invalid or duplicate option {label!r}")
        result[label] = txt.strip()
    return result, flags


def _units(row, path, metadata, prior, allow_gold=False):
    row = _object(row, path)
    ident = _id(row, path)
    prompts = [row[k] for k in PROMPTS if k in row]
    if prompts and any(not isinstance(p, str) or not p.strip() for p in prompts):
        raise ValueError(f"{path}: invalid or blank question text")
    if not prompts and not (allow_gold and ident is not None):
        raise ValueError(f"{path}: question text missing or unknown question schema")
    if len(set(prompts)) > 1:
        raise ValueError(f"{path}: conflicting question text fields")
    prompt = prompts[0] if prompts else ""
    context = {**metadata, **_select(row, CONTEXT)}
    if "instances" in row:
        instances = _list(row["instances"], f"{path}/instances")
        if not instances:
            raise ValueError(f"{path}/instances: no answerable instance")
    else:
        instances = None
    result = []
    for index, inst in enumerate(instances if instances is not None else [None]):
        where = path if instances is None else f"{path.rstrip('/')}/instances/{index}"
        if instances is not None:
            inst = _object(inst, where)
        record = row if inst is None else inst
        # Each cutoff has its own key. A parent answer cannot fill a missing instance.
        fields, hints = _answers(record)
        opts, flags = _options(record.get("options", row.get("options")), where)
        history = list(prior)
        ctx = {**context, **_select(record, CONTEXT)}
        _time_context(ctx, where)
        if instances is not None and ctx.get("context_policy") == "sequential_within_question":
            history.extend(_brief(item) for item in result)
            old_cutoffs = [turn["query_time_sec"] for turn in history if "query_time_sec" in turn]
            if old_cutoffs and "query_time_sec" in ctx and ctx["query_time_sec"] < max(old_cutoffs):
                raise ValueError(f"{where}: earlier turn exceeds the current time cutoff")
        if history:
            ctx["prior_turns"] = history
        result.append(dict(path=where, question_id=ident, prompt=prompt, context=ctx,
                           options=opts, flags=flags, fields=fields,
                           evidence_hints={**_select(row, HINTS), **hints},
                           structure_issues=[]))
    return result


def _brief(item):
    return dict(path=item["path"], question_id=item["question_id"], prompt=item["prompt"],
                **_select(item["context"], ("instance_id", "query_time_sec")))


def _document(data, path="", allow_gold=False, measured_duration_sec=None):
    if isinstance(data, list):
        items = []
        for idx, entry in enumerate(data):
            items.extend(_document(entry, f"{path}/{idx}", allow_gold, measured_duration_sec))
        return items
    data = _object(data, path or "/")
    if "questions" not in data and "dialogues" not in data:
        return _units(data, path or "/", {}, [], allow_gold)
    items = []
    context = _select(data, CONTEXT)
    if measured_duration_sec is not None:
        context["measured_duration_sec"] = measured_duration_sec
    if "questions" in data:
        for idx, row in enumerate(_list(data["questions"], f"{path}/questions")):
            items.extend(_units(row, f"{path}/questions/{idx}", context, [], allow_gold))
    for idx, group in enumerate(_list(data.get("dialogues", []), f"{path}/dialogues")):
        where = f"{path}/dialogues/{idx}"
        group_ctx = {**context, "dialogue_index": idx}
        if isinstance(group, dict):
            group_ctx.update(_select(group, CONTEXT))
            if "question_ids" in group and "turns" not in group and "questions" not in group:
                prior = []
                for ident in _list(group["question_ids"], f"{where}/question_ids"):
                    matches = [i for i in items if i["question_id"] == str(ident)]
                    if len(matches) != 1:
                        raise ValueError(f"{where}: missing or ambiguous dialogue question ID {ident!r}")
                    for k, v in group_ctx.items():
                        if k == "query_time_sec" and k in matches[0]["context"] and v != matches[0]["context"][k]:
                            raise ValueError(f"{where}: dialogue and instance time cutoffs differ for {ident!r}")
                        matches[0]["context"].setdefault(k, v)
                    _time_context(matches[0]["context"], where)
                    matches[0]["context"]["prior_turns"] = list(prior)
                    prior.append(_brief(matches[0]))
                continue
            key = "turns" if "turns" in group else "questions"
            if key not in group:
                raise ValueError(f"{where}: unknown dialogue format")
            group, where = group[key], f"{where}/{key}"
        prior = []
        for turn, row in enumerate(_list(group, where)):
            entries = _units(row, f"{where}/{turn}", dict(group_ctx, dialogue_turn=turn+1), prior, allow_gold)
            items.extend(entries)
            prior.extend(_brief(entry) for entry in entries)
    return items


def _identity(item):
    qid = item["question_id"]
    iid = item["context"].get("instance_id")
    return (qid, None if iid is None else str(iid))


def _join(items, keys):
    public, gold = {}, {}
    for rows, indexed, name in ((items, public, "source"), (keys, gold, "gold")):
        for item in rows:
            key = _identity(item)
            if key[0] is None or key in indexed:
                raise ValueError(f"{name}{item['path']}: missing or ambiguous join ID {key}")
            indexed[key] = item
    orphan = gold.keys() - public.keys()
    if orphan:
        raise ValueError(f"gold has unmatched question or instance: {next(iter(orphan))}")
    for key, ref in gold.items():
        item = public[key]
        differences = {}
        if ref["prompt"] and item["prompt"].strip() != ref["prompt"].strip():
            item["structure_issues"].append("Source and gold question text differ for the same ID.")
            differences["prompt"] = {"source": item["prompt"], "gold": ref["prompt"]}
        for name in ("video_id", "video_file", "duration_sec", "query_time_sec", "question_mode", "context_policy"):
            left, right = item["context"].get(name), ref["context"].get(name)
            if left is not None and right is not None and left != right:
                item["structure_issues"].append(f"Source and gold {name} differ for the same ID.")
                differences[name] = {"source": left, "gold": right}
            elif left is None and right is not None:
                item["context"][name] = right
        _time_context(item["context"], item["path"])
        if item["options"] and ref["options"] and item["options"] != ref["options"]:
            item["structure_issues"].append("Source and gold option sets differ for the same ID.")
            differences["options"] = {"source": item["options"], "gold": ref["options"]}
        if not item["options"]:
            item["options"] = ref["options"]
        if ref["flags"] is not None:
            if item["flags"] is not None and item["flags"] != ref["flags"]:
                item["structure_issues"].append("Source and gold option flags differ for the same ID.")
                differences["correct_flags"] = {"source": item["flags"], "gold": ref["flags"]}
            item["gold_flags"] = ref["flags"]
        if differences:
            item["paired_disagreements"] = differences
        item["fields"].update({"gold."+k: v for k, v in ref["fields"].items()})
        item["evidence_hints"].update({"gold."+k: v for k, v in ref["evidence_hints"].items()})


def _labels(value, options):
    if type(value) is int and str(value) in options:
        return frozenset([str(value)])
    if isinstance(value, list):
        values = [_labels(v, options) for v in value]
        if values and all(labels is not None for labels in values):
            return frozenset().union(*values)
    if isinstance(value, str):
        text = value.strip()
        label = text.upper()
        if label in options or re.fullmatch(r"[A-Za-z]", text):
            return frozenset([label])
        match = LABEL_LINE.fullmatch(text)
        if match and match[1].upper() in options:
            return frozenset([match[1].upper()])
        exact = [k for k, v in options.items() if text.casefold() == v.casefold()]
        if len(exact) == 1:
            return frozenset(exact)
    return None


def _finish(item):
    fields = item.pop("fields")
    opts = item["options"]
    issues = item["structure_issues"]
    for flags_key in ("flags", "gold_flags"):
        flags = item.pop(flags_key, None)
        if flags is not None:
            marked = [label for label, value in flags.items() if value]
            if marked:
                fields[flags_key] = marked[0] if len(marked) == 1 else marked
            elif set(flags) == set(opts):
                issues.append("Every option is explicitly marked false.")
    valid = {k:v for k,v in fields.items() if _provided(v)}
    labels = {}
    if opts:
        for k, value in valid.items():
            found = _labels(value, opts)
            if found is not None:
                labels[k] = found
                unknown = found.difference(opts)
                if unknown:
                    issues.append(f"{k} selects unavailable option(s): {', '.join(sorted(unknown))}.")
                if isinstance(value, str):
                    match = LABEL_LINE.fullmatch(value.strip())
                    if match and match[1].upper() in opts:
                        label = match[1].upper()
                        other = [key for key, txt in opts.items() if txt.casefold() == match[2].strip().casefold()]
                        if other and label not in other:
                            issues.append(f"{k} labels the text of option {other[0]} as {label}.")
            elif k.split(".")[-1] == "answer_option":
                issues.append(f"{k} does not identify an available option.")
        if len(set(labels.values())) > 1:
            issues.append("Reference fields select conflicting options.")
    values = list(valid.values())
    signatures = {json.dumps(v, ensure_ascii=False, sort_keys=True) for v in values}
    reference = None if not values else values[0] if len(signatures) == 1 else valid
    item.update(reference=reference, reference_fields=fields, has_reference=bool(valid),
                reference_state="provided" if valid else "empty_or_placeholder" if fields else "absent")
    return item


def load_items(source: Path, gold: Path | None = None, *, measured_duration_sec=None) -> list[dict]:
    """Enumerate answerable units. Paths are JSON pointers (JSONL uses row indexes)."""
    items = _document(_read(source), measured_duration_sec=measured_duration_sec)
    if not items:
        raise ValueError(f"{source}: no answerable questions")
    if gold is not None:
        keys = _document(_read(gold), allow_gold=True)
        _join(items, keys)
    return [_finish(item) for item in items]

"""Load a dataset folder, check it, and derive the relations each item does not state itself."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict
from pathlib import Path

import yaml

from metrology_atlas.code import CODE_XREF, check_code, snapshot_path, split
from metrology_atlas.model import DATASET, KINDS, REFERENCE, Dataset, Field, Kind
from metrology_atlas.formlinks import resolve_links, typed_form_copies
from metrology_atlas.values import norm_number, parse_spec, safe_load, typed_copies

XREF = re.compile(r"\[\[([a-z]+):([a-z0-9][a-z0-9-]*)(?:\|([^\]]+))?\]\]")
"""``[[kind:id]]`` or ``[[kind:id|label]]`` in prose."""
ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
CODE_SPAN = re.compile(r"`[^`\n]*`")
"""Inline code in prose: shown as written, so [[...]] inside it is not a reference."""


def record_xref(ds_or_meta) -> re.Pattern | None:
    """``[[case:1234]]`` or ``[[case:1234|label]]``, for the dataset's record word."""
    meta = getattr(ds_or_meta, "meta", ds_or_meta) or {}
    name = (meta.get("records") or {}).get("name")
    return re.compile(r"\[\[" + re.escape(name) + r":(\d+)(?:\|([^\]]+))?\]\]") if name else None


def bare(text: str) -> str:
    """Prose with inline code removed, for finding references."""
    return CODE_SPAN.sub("", text)


class AtlasError(Exception):
    """The dataset breaks a rule. ``problems`` lists every one found."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"{len(problems)} problem(s):\n" + "\n".join(f"  - {p}" for p in problems))
        self.problems = problems


def load(folder: str | Path) -> Dataset:
    """Read and check a dataset folder.

    Raises:
        AtlasError: Listing every problem: bad YAML, missing or unknown fields, wrong types, dangling references,
            and text that matches one of the dataset's forbidden patterns (such as record identifiers).
    """
    folder = Path(folder)
    problems: list[str] = []
    meta_path = folder / "dataset.yaml"
    if not meta_path.exists():
        raise AtlasError([f"{folder}: no dataset.yaml"])
    meta = safe_load(meta_path.read_text(encoding="utf-8")) or {}
    ds = Dataset(meta=meta, folder=str(folder), items={k: {} for k in KINDS} | {"reference": {}})

    for kind in KINDS.values():
        generated = sorted((folder / "_generated" / kind.folder).glob("*.yaml"))
        for path in generated + sorted((folder / kind.folder).glob("*.yaml")):
            rel = str(path.relative_to(folder)).replace("\\", "/")
            try:
                item = safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError as error:
                problems.append(f"{rel}: not valid YAML ({error})")
                continue
            if item is None and rel.startswith("_generated/"):
                continue  # emptied by its import script
            if not isinstance(item, dict):
                problems.append(f"{rel}: must be a mapping")
                continue
            if item.get("id") != path.stem:
                problems.append(f"{rel}: id '{item.get('id')}' must equal the file name '{path.stem}'")
            _store(ds, kind, item, rel, problems)
    refs_path = folder / "references.yaml"
    if refs_path.exists():
        for item in safe_load(refs_path.read_text(encoding="utf-8")) or []:
            _store(ds, REFERENCE, item, "references.yaml", problems)

    link_problems: list[str] = []
    resolve_links(ds, link_problems)  # form numbers taken from parameters, before anything reads them
    if link_problems:  # an unresolved link is not a number: stop before the checks trip over it
        raise AtlasError(problems + link_problems)
    for (kind_name, id_), rel in ds.sources.items():
        kind = KINDS.get(kind_name, REFERENCE)
        item = ds.items[kind_name][id_]
        _check_fields(ds, kind.fields, item, f"{rel}", problems)
        if kind_name == "link":
            _check_link_modes(ds, item, rel, problems)
        if kind_name == "variable":
            _check_timing(ds, item, rel, problems)
            _check_value(ds, item, rel, problems)
            _check_derivation(ds, item, rel, problems)
        if kind_name == "software":
            for k, part in enumerate(item.get("parts") or []):
                if isinstance(part, dict) and isinstance(part.get("path"), str):
                    check_code(ds, f"{id_}/{part['path']}", f"{rel}: 'parts'[{k}]", problems, ds.warnings)
        _check_figures(ds, item, rel, problems)
    _check_derivation_graph(ds, problems)
    for k, src in enumerate(meta.get("sources") or []):
        if isinstance(src, dict) and src.get("folder") and not (folder / src["folder"]).is_dir():
            problems.append(f"dataset.yaml: sources[{k}]: no folder {src['folder']}")
    for (kind_name, id_), rel in ds.sources.items():
        item = ds.items[kind_name][id_]
        if kind_name == "study":
            refs = [item.get("model")]
        elif kind_name == "variable" and isinstance(item.get("value"), dict):
            refs = [item["value"].get("model")]
            sp = item["value"].get("spread")
            if isinstance(sp, str):
                path, _, key = sp.partition("#")
                snap = snapshot_path(ds, path)
                if snap is None or not snap.is_file():
                    problems.append(f"{rel}: spread '{sp}': not in a snapshot")
                elif key not in json.loads(snap.read_text(encoding="utf-8")).get("variables", {}):
                    problems.append(f"{rel}: spread '{sp}': no entry '{key}'")
        else:
            continue
        for ref in refs:
            if isinstance(ref, str):
                check_code(ds, ref, f"{rel}: model", problems, ds.warnings)
                snap = snapshot_path(ds, ref)
                if snap is None:
                    problems.append(f"{rel}: model '{ref}': its software has no snapshot in dataset.yaml sources")
                elif not snap.is_file():
                    problems.append(f"{rel}: model '{ref}': not in the snapshot ({snap})")
    for k, pg in enumerate(meta.get("pages") or []):
        if isinstance(pg, dict) and pg.get("file"):
            f = folder / "pages" / pg["file"]
            if not f.is_file():
                problems.append(f"dataset.yaml: pages[{k}]: no file pages/{pg['file']}")
            else:
                text = f.read_text(encoding="utf-8")
                meta.setdefault("_page_text", {})[pg["id"]] = text
                for kind, ref, _ in XREF.findall(bare(text)):
                    if kind == (meta.get("records") or {}).get("name"):
                        continue
                    if kind == "value":
                        if ref not in ds.items["parameter"]:
                            problems.append(f"pages/{pg['file']}: [[value:{ref}]]: no parameter '{ref}'")
                        continue
                    if kind != "figure" and (kind not in ds.items or ref not in ds.items[kind]):
                        problems.append(f"pages/{pg['file']}: [[{kind}:{ref}]] does not exist")
                for ref, _ in CODE_XREF.findall(bare(text)):
                    check_code(ds, ref, f"pages/{pg['file']}", problems, ds.warnings)
    _check_fields(ds, DATASET, {k: v for k, v in meta.items() if not k.startswith("_")}, "dataset.yaml", problems)
    _check_figures(ds, meta, "dataset.yaml", problems)
    _check_forbidden(ds, problems)
    _check_terms(ds, problems)
    _check_typed_values(ds)
    ds.warnings.extend(typed_form_copies(ds))
    _check_form_dates(ds)
    _load_provenance(ds)
    if problems:
        raise AtlasError(problems)
    return ds


def _load_provenance(ds: Dataset) -> None:
    """Read the provenance snapshot, if any, and warn where it no longer matches the parameters' sources."""
    f = Path(ds.folder) / "_generated" / "provenance.json"
    if not f.is_file():
        return
    try:
        ds.provenance = json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        ds.warnings.append("_generated/provenance.json is not valid JSON; rebuild it (check --provenance-snapshot)")
        return
    snap = ds.provenance.get("parameters") or {}
    stale = []
    for pid, p in ds.items["parameter"].items():
        want = [(s.get("output"), s.get("key")) for s in p.get("sources") or []]
        have = [(s.get("output"), s.get("key")) for s in snap.get(pid) or []]
        if want != have:
            stale.append(pid)
    if stale:
        ds.warnings.append(f"the provenance snapshot does not match the sources of {len(stale)} parameter(s) "
                           f"({', '.join(sorted(stale)[:5])}{', ...' if len(stale) > 5 else ''}); "
                           "rebuild it: check --provenance-snapshot")


def _check_form_dates(ds: Dataset) -> None:
    """Warn where a form or chain step was last checked (``checked``) before a parameter of a study it cites."""
    for vid, v in sorted(ds.items["variable"].items()):
        for unit in [*(v.get("timing") or []), *(v.get("chain") or [])]:
            if not isinstance(unit, dict) or not isinstance(unit.get("checked"), dt.date):
                continue
            later = sorted(pid for pid, p in ds.items["parameter"].items()
                           if p.get("study") in (unit.get("studies") or []) and isinstance(p.get("date"), dt.date)
                           and p["date"] > unit["checked"])
            if later:
                ds.warnings.append(f"variable '{vid}': {unit.get('id') or unit.get('node')} was checked on "
                                   f"{unit['checked']}, before its studies' parameters " + ", ".join(later) + " changed")


def _check_typed_values(ds: Dataset) -> None:
    """Warn where a study types a number equal to one of its own parameters' values: written as [[value:id]] it
    cannot drift from the parameter when the parameter is revised."""
    own: dict[str, dict[str, dict]] = defaultdict(dict)
    for pid, p in ds.items["parameter"].items():
        if p.get("study"):
            own[p["study"]][pid] = p
    for sid, st in sorted(ds.items["study"].items()):
        params = dict(own.get(sid) or {})
        for text in _strings(st):  # and the parameters it links to: copies of another study's numbers drift too
            for kind, ref, _ in XREF.findall(bare(text)):
                if kind in {"parameter", "value"} and ref in ds.items["parameter"]:
                    params.setdefault(ref, ds.items["parameter"][ref])
        if not params:
            continue
        ok = {(e.get("parameter"), norm_number(e.get("text", ""))) for e in st.get("typed_ok") or []
              if isinstance(e, dict) and e.get("text") is not None}
        used: set = set()
        hits = typed_copies(_strings({k: v for k, v in st.items() if k not in {"id", "name", "typed_ok"}}), params,
                            ok, used)
        for pid, t in sorted(ok - used):
            ds.warnings.append(f"study '{sid}': typed_ok entry ({pid}, '{t}') matches no typed number now; remove it")
        if hits:
            ds.warnings.append(f"study '{sid}': types the value of " + ", ".join(
                f"{pid} ({n}x)" for pid, n in sorted(hits.items())) + "; write [[value:id]] instead")


QUANT_ACCURACY = re.compile(r"(?i)\baccura(?:cy|te)\b[^.\n]{0,40}?\d")
STRICT_TERMS = True
"""Since the text pass (reframe stage 5, 29 Oct 2026) a number given as 'accuracy' is an error (D1)."""


def _check_terms(ds: Dataset, problems: list[str]) -> None:
    """'Accuracy' is qualitative in the VIM (2.13): flag it next to a number in the content."""
    hits = 0
    for (kind_name, id_), rel in ds.sources.items():
        for text in _strings(ds.items[kind_name][id_]):
            if QUANT_ACCURACY.search(bare(text)):
                hits += 1
                if STRICT_TERMS:
                    problems.append(f"{rel}: 'accuracy' with a number; use bias or standard uncertainty (D1)")
                break
    if hits and not STRICT_TERMS:
        ds.warnings.append(f"{hits} items use 'accuracy' next to a number; the text pass (stage 5) rewrites them (D1)")


def _store(ds: Dataset, kind: Kind, item: dict, rel: str, problems: list[str]) -> None:
    id_ = item.get("id")
    if not isinstance(id_, str) or not ID.match(id_):
        problems.append(f"{rel}: id {id_!r} must be lower-case letters, digits and hyphens")
        return
    prior = ds.sources.get((kind.name, id_), "")
    if prior.startswith("_generated/") and not rel.startswith("_generated/"):
        # a hand-written file over a generated one: its fields win; mappings merge one level deep
        base = ds.items[kind.name][id_]
        for key, value in item.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                base[key] = {**base[key], **value}
            else:
                base[key] = value
        ds.sources[(kind.name, id_)] = rel
        return
    if id_ in ds.items[kind.name]:
        problems.append(f"{rel}: {kind.name} '{id_}' is defined twice (also in {ds.sources[(kind.name, id_)]})")
        return
    ds.items[kind.name][id_] = item
    ds.sources[(kind.name, id_)] = rel


def _kinds_of(f: Field) -> tuple[str, ...]:
    if not f.ref:
        return (*KINDS, "reference")
    return (f.ref,) if isinstance(f.ref, str) else f.ref


def _resolve(ds: Dataset, kinds: tuple[str, ...], value: object) -> bool:
    return isinstance(value, str) and any(value in ds.items.get(k, {}) for k in kinds)


BROKEN_XREF = re.compile(r"\[\[[a-z]+:[^\]\n]*\n")
ROOTED = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:[^/\\].*")


def _check_fields(ds: Dataset, fields: tuple[Field, ...], item: dict, where: str, problems: list[str]) -> None:
    known = {f.name for f in fields}
    for key in item:
        if key not in known:
            problems.append(f"{where}: unknown field '{key}'")
    for f in fields:
        value = item.get(f.name)
        if value is None:
            if f.required:
                problems.append(f"{where}: '{f.name}' is required")
            continue
        at = f"{where}: '{f.name}'"
        if f.type in {"str", "text"}:
            if not isinstance(value, str):
                problems.append(f"{at} must be text")
            elif f.name == "output" and not ROOTED.match(value):
                problems.append(f"{at}: '{value}' must be ROOT:path (a named root of the run records, e.g. 'W:x/summary.json')")
            elif f.type == "text":
                if BROKEN_XREF.search(value):
                    problems.append(f"{at}: a [[...]] reference is broken over a line; keep it on one line")
                rx = record_xref(ds)
                if rx:
                    for rid, _ in rx.findall(bare(value)):
                        mx = (ds.meta.get("records") or {}).get("max")
                        if mx and not 0 < int(rid) <= mx:
                            problems.append(f"{at}: record {rid} is out of range (1-{int(mx)})")
                for kind, ref, label in XREF.findall(bare(value)):
                    if kind == "figure" or kind == (ds.meta.get("records") or {}).get("name"):
                        continue  # figures are checked per item, against its own figures
                    if kind == "value":
                        if ref not in ds.items["parameter"]:
                            problems.append(f"{at}: [[value:{ref}]]: no parameter '{ref}'")
                        elif ds.items["parameter"][ref].get("value") is None:
                            problems.append(f"{at}: [[value:{ref}]]: the parameter has no value to show")
                        try:
                            parse_spec(label)
                        except ValueError as error:
                            problems.append(f"{at}: [[value:{ref}|{label}]]: {error}")
                        continue
                    if kind not in ds.items:
                        problems.append(f"{at}: [[{kind}:{ref}]] names an unknown kind")
                    elif ref not in ds.items[kind]:
                        problems.append(f"{at}: [[{kind}:{ref}]] does not exist")
                for ref, _ in CODE_XREF.findall(bare(value)):
                    check_code(ds, ref, at, problems, ds.warnings)
        elif f.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                problems.append(f"{at} must be a number")
        elif f.type == "bool":
            if not isinstance(value, bool):
                problems.append(f"{at} must be true or false")
        elif f.type == "range":
            ok = (isinstance(value, list) and len(value) == 2
                  and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value))
            if not ok or value[0] > value[1]:
                problems.append(f"{at} must be [low, high], two numbers with low <= high")
        elif f.type == "date":
            if not isinstance(value, dt.date):
                problems.append(f"{at} must be a date (YYYY-MM-DD)")
        elif f.type == "enum":
            if value not in f.choices:
                problems.append(f"{at} must be one of {', '.join(f.choices)}")
        elif f.type == "ref":
            if not _resolve(ds, _kinds_of(f), value):
                problems.append(f"{at}: '{value}' is not a known {' or '.join(_kinds_of(f))}")
        elif f.type == "ints":
            if not isinstance(value, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
                problems.append(f"{at} must be a list of whole numbers")
        elif f.type in {"refs", "strs"}:
            if not isinstance(value, list):
                problems.append(f"{at} must be a list")
                continue
            for v in value:
                if f.type == "refs" and not _resolve(ds, _kinds_of(f), v):
                    problems.append(f"{at}: '{v}' is not a known {' or '.join(_kinds_of(f))}")
                if f.type == "strs" and not isinstance(v, str):
                    problems.append(f"{at}: {v!r} must be text")
                elif f.name == "code" and isinstance(v, str):
                    check_code(ds, v, at, problems, ds.warnings)
        elif f.type == "obj":
            if not isinstance(value, dict):
                problems.append(f"{at} must be a mapping")
            else:
                _check_fields(ds, f.fields, value, at, problems)
        elif f.type == "objs":
            if not isinstance(value, list):
                problems.append(f"{at} must be a list")
            else:
                for i, v in enumerate(value):
                    if isinstance(v, dict):
                        _check_fields(ds, f.fields, v, f"{at}[{i}]", problems)
                    else:
                        problems.append(f"{at}[{i}] must be a mapping")


def _check_link_modes(ds: Dataset, link: dict, rel: str, problems: list[str]) -> None:
    clock = ds.get("clock", link.get("clock", ""))
    if clock is None:
        return
    modes = {m.get("id") for m in clock.get("modes") or []}
    for m in link.get("modes") or []:
        if m not in modes:
            problems.append(f"{rel}: mode '{m}' is not a mode of clock '{link['clock']}'")


LEGACY_TIMING = ("delay_s", "interval_s", "corrected_delay_s")
NEW_TIMING = ("kind", "support_s", "stamp_position", "bias_s", "removes_bias_s", "uncertainty", "uses_future",
              "look_ahead", "grid_s")


def _check_timing(ds: Dataset, signal: dict, rel: str, problems: list[str]) -> None:
    """Timing forms: domains, corrections and defaults; and the reframe's rules (framework spec 28 Oct, D3/D5/D9/D10)
    for forms written in the current fields. Legacy forms are counted and warned about until stage 3 migrates them."""
    domains = {d.get("id"): d for d in ds.meta.get("domains") or []}
    forms = [t for t in signal.get("timing") or [] if isinstance(t, dict)]
    for t in forms:
        if t.get("domain") not in domains:
            problems.append(f"{rel}: timing '{t.get('id')}': domain '{t.get('domain')}' is not in dataset.yaml domains")
        elif t.get("mode") is not None:
            clock = ds.get("clock", domains[t["domain"]].get("clock") or "")
            modes = {m.get("id") for m in (clock or {}).get("modes") or []}
            if t["mode"] not in modes:
                problems.append(f"{rel}: timing '{t.get('id')}': mode '{t['mode']}' is not a mode of the clock of "
                                f"domain '{t['domain']}'")
    ids = {t.get("id") for t in forms}
    for t in forms:
        for c in t.get("corrects") or []:
            if c not in ids or c == t.get("id"):
                problems.append(f"{rel}: timing '{t.get('id')}' corrects '{c}', which is not another form of this signal")
    if sum(1 for t in forms if t.get("default")) > 1:
        problems.append(f"{rel}: more than one timing form is marked default")
    for t in forms:
        at = f"{rel}: timing '{t.get('id')}'"
        legacy = [k for k in LEGACY_TIMING if k in t]
        if legacy:
            problems.append(f"{at}: {', '.join(legacy)} were retired in schema 0.3 (VIM/GUM reframe): write the form as "
                            "kind, support_s, stamp_position, bias_s or removes_bias_s, and uncertainty (framework spec)")
            continue
        _check_form(t, at, problems)


def _check_form(t: dict, at: str, problems: list[str]) -> None:
    from metrology_atlas.timing import bias_range
    kind = t.get("kind")
    for k in ("kind", "support_s", "stamp_position", "uncertainty"):
        if k not in t:
            problems.append(f"{at}: '{k}' is required (framework spec: every form states its kind, support, stamp "
                            "position and uncertainty)")
    if kind in ("fixed_shift", "per_recording"):
        b = t.get("bias_s")
        if b and not b.get("name"):
            problems.append(f"{at}: a corrected form has no bias (D5); a bias left after the correction needs a name")
        if not t.get("removes_bias_s"):
            problems.append(f"{at}: a correction must say what bias it removes ('removes_bias_s')")
        if kind == "per_recording" and "uses_future" not in t:
            problems.append(f"{at}: a per-recording correction must say whether it uses data after the stamp "
                            "('uses_future')")
        if kind == "fixed_shift" and t.get("uses_future"):
            problems.append(f"{at}: a fixed shift is known in advance; it cannot use future data")
    elif kind == "as_stored" and "bias_s" not in t:
        problems.append(f"{at}: an as-stored form must give its bias (0 when the stamp sits at the close)")
    if t.get("stamp_position") in ("open", "centre") and "bias_s" not in t:
        problems.append(f"{at}: a stamp at the {t['stamp_position']} of its support needs a bias giving its "
                        "displacement from the close (D10)")
    for key in ("bias_s", "removes_bias_s"):
        b = t.get(key)
        if b is None:
            continue
        if b.get("relative"):
            problems.append(f"{at}: '{key}' cannot be relative: a time bias is an amount in seconds")
        if b.get("value") is None and b.get("median") is None:
            problems.append(f"{at}: '{key}' needs a value or a median")
            continue
        if b.get("value") is not None and b.get("median") is not None:
            problems.append(f"{at}: '{key}' gives both a value and a median")
        lo, mid, hi = bias_range(b)
        if not lo <= mid <= hi:
            problems.append(f"{at}: '{key}' must have p5 <= median <= p95")
        if key == "bias_s" and lo < 0 and not t.get("look_ahead"):
            problems.append(f"{at}: the stamp can come before the close (bias down to {lo:g} s): mark 'look_ahead' "
                            "with the lead (D10)")
        if b.get("scope") == "shared" and not b.get("shared_with"):
            problems.append(f"{at}: '{key}' has scope 'shared' but no 'shared_with'")
    unc = t.get("uncertainty") or {}
    names = [c.get("name") for c in unc.get("components") or []]
    for c in unc.get("components") or []:
        cat = f"{at}: component '{c.get('name')}'"
        if isinstance(c.get("u_s"), (int, float)) and c["u_s"] < 0:
            problems.append(f"{cat}: 'u_s' cannot be negative")
        if c.get("scope") == "structured" and not c.get("length_s"):
            problems.append(f"{cat}: scope 'structured' needs a correlation length 'length_s'")
        if c.get("scope") == "shared" and not c.get("shared_with"):
            problems.append(f"{cat}: scope 'shared' needs 'shared_with'")
        if c.get("included_in") and c["included_in"] not in names:
            problems.append(f"{cat}: included_in '{c['included_in']}' is not another component of this form")
    if len(names) != len(set(names)):
        problems.append(f"{at}: component names must be unique")
    if kind in ("fixed_shift", "per_recording") and unc.get("components") and "upper_bound" not in unc:
        problems.append(f"{at}: say whether the correction's uncertainty is an upper bound (D3)")


VALUE_TYPES_EXPECTED = ("waveform", "numeric")
"""Variable types whose value side should be described: a measured waveform or numeric with no value block is
reported as a warning, so the gap stays visible."""


def _check_value(ds: Dataset, v: dict, rel: str, problems: list[str]) -> None:
    """The value side, checked as the time side is: each component's size (in the variable's unit, 'u', read from the
    retired name 'u_s' too), scope and inclusion; the bias as stored and the bias a correction removes; the value
    chain's ranges."""
    from metrology_atlas.timing import bias_range
    val = v.get("value")
    if not isinstance(val, dict):
        if v.get("type") in VALUE_TYPES_EXPECTED and "generated" not in (v.get("tags") or []):
            ds.warnings.append(f"{rel}: a measured {v['type']} with no value block: its value side is not described")
        return
    at = f"{rel}: value"
    comps = (val.get("uncertainty") or {}).get("components") or []
    names = [c.get("name") for c in comps]
    for c in comps:
        cat = f"{at}: component '{c.get('name')}'"
        if "u" in c and "u_s" in c:
            problems.append(f"{cat}: give 'u' or its retired name 'u_s', not both")
        elif "u" not in c and "u_s" in c:
            c["u"] = c["u_s"]
        if not isinstance(c.get("u"), (int, float)):
            problems.append(f"{cat}: needs a standard uncertainty 'u' in the variable's unit")
        elif c["u"] < 0:
            problems.append(f"{cat}: 'u' cannot be negative")
        if c.get("scope") == "structured" and not c.get("length_s"):
            problems.append(f"{cat}: scope 'structured' needs a correlation length 'length_s'")
        if c.get("scope") == "shared" and not c.get("shared_with"):
            problems.append(f"{cat}: scope 'shared' needs 'shared_with'")
        if c.get("included_in") and c["included_in"] not in names:
            problems.append(f"{cat}: included_in '{c['included_in']}' is not another component of this value")
    if len(names) != len(set(names)):
        problems.append(f"{at}: component names must be unique")
    for key in ("bias", "removes_bias"):
        b = val.get(key)
        if b is None:
            continue
        if b.get("value") is None and b.get("median") is None:
            problems.append(f"{at}: '{key}' needs a value or a median")
            continue
        if b.get("value") is not None and b.get("median") is not None:
            problems.append(f"{at}: '{key}' gives both a value and a median")
        lo, mid, hi = bias_range(b)
        if not lo <= mid <= hi:
            problems.append(f"{at}: '{key}' must have p5 <= median <= p95")
        if b.get("scope") == "shared" and not b.get("shared_with"):
            problems.append(f"{at}: '{key}' has scope 'shared' but no 'shared_with'")
    if val.get("removes_bias") is not None and not val.get("correction"):
        problems.append(f"{at}: 'removes_bias' needs the 'correction' that removes it")
    for k, st in enumerate(val.get("chain") or []):
        for key in ("bias", "span"):
            r = st.get(key)
            if r is not None and r[0] > r[1]:
                problems.append(f"{at}: chain[{k}] '{key}' must be [low, high]")
        if isinstance(st.get("u"), (int, float)) and st["u"] < 0:
            problems.append(f"{at}: chain[{k}] 'u' cannot be negative")


def _version_key(v: object) -> tuple:
    return tuple((0, int(x)) if x.isdigit() else (1, x) for x in re.findall(r"\d+|[a-z]+", str(v).lower()))


def _check_derivation(ds: Dataset, v: dict, rel: str, problems: list[str]) -> None:
    """Links between variables (schema 0.4): measures, estimates, derived_from, versions and propagation."""
    value = v.get("value") if isinstance(v.get("value"), dict) else {}
    if value.get("inputs"):
        problems.append(f"{rel}: value 'inputs' was retired in schema 0.4: list the inputs under 'derived_from' "
                        "(relation computed-from)")
    inputs = [d for d in v.get("derived_from") or [] if isinstance(d, dict)]
    computed = [d for d in inputs if d.get("relation") == "computed-from"]
    origin = v.get("origin") or "recorded"
    if origin == "derived" and not inputs:
        problems.append(f"{rel}: origin 'derived' needs at least one 'derived_from' entry")
    if computed and origin != "derived":
        problems.append(f"{rel}: computed from {', '.join(d['variable'] for d in computed)}, so 'origin' must be "
                        "'derived'")
    if v.get("estimates") and origin != "derived":
        problems.append(f"{rel}: a variable that estimates a measurand is derived: set 'origin: derived'")
    for key in ("algorithm", "version", "superseded_by", "propagation"):
        if v.get(key) is not None and origin != "derived":
            problems.append(f"{rel}: '{key}' is for derived variables (set 'origin: derived')")
    seen: set[tuple] = set()
    for i, d in enumerate(inputs):
        at = f"{rel}: 'derived_from'[{i}]"
        target = d.get("variable")
        if target == v.get("id"):
            problems.append(f"{at}: a variable cannot be derived from itself")
        key = (target, tuple(d.get("tracks") or ()))
        if key in seen:
            problems.append(f"{at}: '{target}' is listed twice")
        seen.add(key)
        src = ds.get("variable", target) if isinstance(target, str) else None
        if src is not None and d.get("form"):
            forms = {t.get("id") for t in src.get("timing") or [] if isinstance(t, dict)}
            if d["form"] not in forms:
                problems.append(f"{at}: form '{d['form']}' is not a timing form of '{target}'")
    symbols = [d.get("symbol") for d in inputs if d.get("symbol")]
    for dup in {x for x in symbols if symbols.count(x) > 1}:
        problems.append(f"{rel}: symbol '{dup}' is given to two inputs")
    formula = value.get("formula")
    if formula and symbols:
        for x in symbols:
            if not re.search(rf"(?<![\w-]){re.escape(x)}(?![\w-])", formula):
                problems.append(f"{rel}: symbol '{x}' does not appear in the formula '{formula}'")
    prop = v.get("propagation") if isinstance(v.get("propagation"), dict) else {}
    if prop.get("method") == "law":
        if not formula:
            problems.append(f"{rel}: propagation by the law needs the value's 'formula'")
        if not computed:
            problems.append(f"{rel}: propagation by the law needs inputs it is computed from")
    if prop.get("method") == "law" and formula and computed:
        from metrology_atlas.propagate import law
        problems.extend(f"{rel}: propagation by the law: {p}" for p in law(ds, v["id"])["problems"])
    if computed and v.get("timing"):
        from metrology_atlas.propagate import time_conflicts
        ds.warnings.extend(f"{rel}: {c}" for c in time_conflicts(ds, v["id"]))
    if prop.get("method") == "study" and not prop.get("studies"):
        problems.append(f"{rel}: propagation 'study' needs the studies that measured the uncertainty")
    measured = {m.get("measurand") for m in v.get("measures") or [] if isinstance(m, dict)}
    for i, m in enumerate(v.get("estimates") or []):
        if isinstance(m, dict) and m.get("measurand") in measured:
            problems.append(f"{rel}: 'estimates'[{i}]: '{m['measurand']}' is also listed under 'measures'")
    for key in ("measures", "estimates"):
        for i, m in enumerate(v.get(key) or []):
            if not isinstance(m, dict):
                continue
            ms = ds.get("measurand", m.get("measurand")) if isinstance(m.get("measurand"), str) else None
            unit = m.get("unit") or (v.get("unit") if not m.get("tracks") else None)
            if ms and ms.get("unit") and unit and unit != ms["unit"] and not m.get("conversion"):
                problems.append(f"{rel}: '{key}'[{i}]: unit '{unit}' differs from the measurand's '{ms['unit']}': "
                                "give the 'conversion', or the tracks' own 'unit'")
    nxt = v.get("superseded_by")
    if isinstance(nxt, str):
        later = ds.get("variable", nxt)
        if later is not None:
            if later.get("name") != v.get("name"):
                problems.append(f"{rel}: superseded by '{nxt}', which has another name ('{later.get('name')}')")
            if not v.get("version") or not later.get("version"):
                problems.append(f"{rel}: a superseded variable and its successor both need a 'version'")
            elif _version_key(later["version"]) <= _version_key(v["version"]):
                problems.append(f"{rel}: superseded by '{nxt}', whose version {later['version']} is not later "
                                f"than {v['version']}")


def _check_derivation_graph(ds: Dataset, problems: list[str]) -> None:
    """No variable may be derived, through any chain of inputs, from itself; related measurands not both ways."""
    graph = {vid: [d.get("variable") for d in v.get("derived_from") or [] if isinstance(d, dict)]
             for vid, v in ds.items["variable"].items()}
    state: dict[str, int] = {}
    reported: set[frozenset] = set()

    def visit(node: str, path: list[str]) -> None:
        state[node] = 1
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if state.get(nxt) == 1:
                cyc = path[path.index(nxt):] + [nxt]
                if frozenset(cyc) not in reported:
                    reported.add(frozenset(cyc))
                    problems.append(f"{ds.sources[('variable', cyc[0])]}: derived from itself through "
                                    + " <- ".join(cyc))
            elif not state.get(nxt):
                visit(nxt, path + [nxt])
        state[node] = 2

    for vid in graph:
        if not state.get(vid):
            visit(vid, [vid])
    pairs = {(mid, r.get("measurand")) for mid, m in ds.items["measurand"].items()
             for r in m.get("related") or [] if isinstance(r, dict)}
    for a, b in sorted(pairs):
        if a == b:
            problems.append(f"{ds.sources[('measurand', a)]}: a measurand cannot be related to itself")
        elif (b, a) in pairs and a < b:
            problems.append(f"{ds.sources[('measurand', a)]}: related to '{b}', which also lists '{a}': write the "
                            "relation once, on one side")


def _check_figures(ds: Dataset, item: dict, rel: str, problems: list[str]) -> None:
    figs = [f for f in item.get("figures") or [] if isinstance(f, dict)]
    ids = [f.get("id") for f in figs]
    for dup in {i for i in ids if ids.count(i) > 1}:
        problems.append(f"{rel}: figure id '{dup}' is used twice")
    for f in figs:
        if f.get("file") and not (Path(ds.folder) / "figures" / f["file"]).is_file():
            problems.append(f"{rel}: figure '{f.get('id')}': no file figures/{f['file']}")
    for text in _strings(item):
        for kind, ref, _ in XREF.findall(bare(text)):
            if kind == "figure" and ref not in ids:
                problems.append(f"{rel}: [[figure:{ref}]] is not one of this item's figures")


def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _check_forbidden(ds: Dataset, problems: list[str]) -> None:
    rules = [(re.compile(r["pattern"]), r.get("why", "")) for r in ds.meta.get("forbidden_patterns") or []]
    if not rules:
        return
    every = [(ds.meta, "dataset.yaml")] + [(ds.items[k][i], rel) for (k, i), rel in ds.sources.items()]
    rec = record_xref(ds)
    for item, rel in every:
        for text in _strings(item):
            if rec:
                text = rec.sub("", text)   # deliberate references are allowed
            for rule, why in rules:
                m = rule.search(text)
                if m:
                    problems.append(f"{rel}: '{m.group(0)}' matches a forbidden pattern ({why})")


def derived(ds: Dataset) -> dict[str, dict[str, dict[str, list[str]]]]:
    """Relations stated on the other side: kind -> id -> relation name -> ids."""
    out: dict[str, dict[str, dict[str, list[str]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))

    def add(kind: str, id_: str, rel: str, other: str) -> None:
        if other not in out[kind][id_][rel]:
            out[kind][id_][rel].append(other)

    for sid, s in ds.items["variable"].items():
        if s.get("device"):
            add("device", s["device"], "variables", sid)
        if s.get("stamp_clock"):
            add("clock", s["stamp_clock"], "stamps", sid)
        for st in (s.get("value") or {}).get("studies") or []:
            add("study", st, "variables", sid)
        for m in s.get("measures") or []:
            add("measurand", m["measurand"], "measured_by", sid)
        for m in s.get("estimates") or []:
            add("measurand", m["measurand"], "estimated_by", sid)
            for st in (m.get("validation") or {}).get("studies") or []:
                add("study", st, "variables", sid)
        for d in s.get("derived_from") or []:
            add("variable", d["variable"], "derived_into" if d["relation"] == "computed-from" else "same_source", sid)
            for st in d.get("studies") or []:
                add("study", st, "variables", sid)
        for st in (s.get("propagation") or {}).get("studies") or []:
            add("study", st, "variables", sid)
        if s.get("superseded_by"):
            add("variable", s["superseded_by"], "supersedes", sid)
        if s.get("sample_clock"):
            add("clock", s["sample_clock"], "spaces", sid)
    for did, d in ds.items["device"].items():
        for c in d.get("clocks") or []:
            add("clock", c, "devices", did)
    for lid, link in ds.items["link"].items():
        add("clock", link["clock"], "links", lid)
        add("clock", link["against"], "links", lid)
    for pid, p in ds.items["parameter"].items():
        if p.get("study"):
            add("study", p["study"], "parameters", pid)
        for target in p.get("about") or []:
            for kind in ("clock", "device", "variable", "link", "observation"):
                if target in ds.items[kind]:
                    add(kind, target, "parameters", pid)
    for stid, st in ds.items["study"].items():
        for m in st.get("methods") or []:
            add("method", m, "studies", stid)
        for t in st.get("techniques") or []:
            add("technique", t, "studies", stid)
        for kind, key in (("clock", "clocks"), ("device", "devices"), ("variable", "variables")):
            for x in st.get(key) or []:
                add(kind, x, "studies", stid)
        for x in st.get("supersedes") or []:
            add("study", x, "superseded_by", stid)
    for mid, m in ds.items["measurand"].items():
        for r in m.get("related") or []:
            add("measurand", r["measurand"], "related", mid)
            add("measurand", mid, "related", r["measurand"])
        for st in m.get("studies") or []:
            add("study", st, "measurands", mid)
    for oid, o in ds.items["observation"].items():
        for kind, key in (("clock", "clocks"), ("device", "devices"), ("variable", "variables"), ("study", "studies")):
            for x in o.get(key) or []:
                add(kind, x, "observations", oid)
        for x in o.get("supersedes") or []:
            add("observation", x, "superseded_by", oid)
    for eid, e in ds.items.get("example", {}).items():
        for kind, key in (("variable", "variables"), ("study", "studies"), ("observation", "observations")):
            for x in e.get(key) or []:
                add(kind, x, "examples", eid)
    for mid, m in ds.items["method"].items():
        for t in m.get("techniques") or []:
            add("technique", t, "methods", mid)
    for kind in ("study", "observation", "example", "variable"):
        for id_, item in ds.items.get(kind, {}).items():
            for ref in item.get("code") or []:
                if ref.split("/")[0] in ds.items["software"]:
                    add("software", split(ref)[0], {"study": "studies", "observation": "observations",
                                                    "example": "examples", "variable": "variables"}[kind], id_)
    for vid, ls in getattr(ds, "links", {}).items():
        for link in ls:
            add("parameter", link["parameter"], "used_in_forms", f"variable:{vid}")
    for (kind, id_) in ds.sources:
        if kind == "reference":
            continue
        for text in _strings(ds.items[kind][id_]):
            for k, ref, _ in XREF.findall(bare(text)):
                if k == "value" and ref in ds.items["parameter"]:
                    add("parameter", ref, "quoted_in", f"{kind}:{id_}")
            names = {split(r)[0] for r, _ in CODE_XREF.findall(bare(text))}
            names |= {ref for k, ref, _ in XREF.findall(bare(text)) if k == "software"}
            for n in names:
                if n in ds.items["software"] and (kind, id_) != ("software", n):
                    add("software", n, "mentioned_in", f"{kind}:{id_}")
    for kind in (*KINDS, "reference"):
        for id_, item in ds.items[kind].items():
            for r in item.get("references") or []:
                add("reference", r, "cited_by", f"{kind}:{id_}")
    for r in ds.meta.get("references") or []:
        add("reference", r, "cited_by", "dataset:")
    rx = record_xref(ds)
    if rx:
        for (kind, id_) in ds.sources:
            item = ds.items[kind][id_]
            ids = {int(r) for t in _strings(item) for r, _ in rx.findall(t)}
            ids |= {r for f in item.get("figures") or [] if isinstance(f, dict) for r in f.get("records") or []}
            for r in sorted(ids):
                add("record", str(r), "mentioned_in", f"{kind}:{id_}")
    return out

#!/usr/bin/env python3
"""US sunscreen master: ONE record per label, everything downstream reads it.

    data/master/us_master.jsonl

Inputs (all in this repo):
  data/canonical/us_sunscreens.jsonl   this week's DailyMed collection
  data/views/inactive_union.jsonl      structured SPL table ∪ printed Drug Facts list
  data/verification/ledger.jsonl       label checks, keyed by (setid, spl_version)
  data/recalls/us_drug_recalls.jsonl   FDA drug recalls (scripts/recalls_fetch.py), optional
  data/reference/flags_v31.json        frozen v3.1 ingredient -> flag map (rules v3.2 start here)
  data/reference/sunnytime_v31_products.json  display names of the 6,544 v3.1 labels
  data/master/us_master.jsonl          last week's master (labels that left DailyMed stay, as discontinued)

Decisions this encodes (Angela, 2026-10-19):
  * scope        category == sunscreen; SPF makeup and lip balm are kept out (reason recorded)
  * discontinued a label that leaves DailyMed is kept with status "discontinued" and its last_seen
  * one label = one product; identical formulas under other labels are NOT merged
  * mineral      any label whose actives include zinc oxide or titanium dioxide, hybrids included;
                 filter_type says which: mineral_only | hybrid_mineral_primary |
                 hybrid_chemical_primary | hybrid_equal | hybrid_pct_unknown (main filter = larger
                 summed w/w % on the Drug Facts panel) | chemical_only | no_uv_filter
  * baby_kids    the product name says baby / infant / toddler / kids / children / junior ...
                 (glued brand words too: Thinkkids, Kidstick), or the label's front panel does
                 (the DailyMed name is often cut: "Banana Boat Lotion" for Banana Boat Kids); any filter type
  * recalls      matched on setid or NDC = "matched"; on brand + product words only = "needs_review"

Usage: python3 scripts/us_master.py [--run-date YYYY-MM-DD]
"""
import argparse
import collections
import datetime
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import ledger as L  # noqa: E402
import scope_rules as S  # noqa: E402
import sunnytime_rules as R  # noqa: E402
import spelling as SP  # noqa: E402
import printed_strengths as PS  # noqa: E402
import functools  # noqa: E402
from inactive_union import _ACTIVE_SYN, is_active, key  # noqa: E402
from inactive_union import same_display as _same_display  # noqa: E402


@functools.lru_cache(maxsize=2_000_000)
def same_display(a, b):
    # the same pairs recur across thousands of labels; difflib is the slow part
    return _same_display(a, b)
from sunnytime_db import Engine, inactive_flags, no_preservative  # noqa: E402

CANON = os.path.join(ROOT, "data/canonical/us_sunscreens.jsonl")
UNION = os.path.join(ROOT, "data/views/inactive_union.jsonl")
RECALLS = os.path.join(ROOT, "data/recalls/us_drug_recalls.jsonl")
REF_FLAGS = os.path.join(ROOT, "data/reference/flags_v31.json")
REF_PRODUCTS = os.path.join(ROOT, "data/reference/sunnytime_v31_products.json")
MASTER = os.path.join(ROOT, "data/master/us_master.jsonl")
CORRECTIONS = os.path.join(ROOT, "data/corrections/spl_label_errors.jsonl")
SCOPE_OVERRIDES = os.path.join(ROOT, "data/reference/scope_overrides.json")

SCHEMA_VERSION = "1.0.0"
RULES_VERSION = "v3.13 · 2026-10-25"
THIN_MAX = 7
EVIDENCE_CAP = 12
MINERAL = ("ZINC OXIDE", "TITANIUM DIOXIDE")
EXCLUDED_REASON = {"makeup": "spf_makeup", "lip_balm": "spf_lip_balm", "diaper_cream": "diaper_cream",
                   "calamine": "calamine", "other": "not_a_sunscreen"}
# glued brand words count too: Thinkkids, Kawakids, Kidstick, Safe4Kidz, Thinkbaby
BABY_KIDS = re.compile(r"(BAB(?:Y|IES)|\bINFANTS?\b|NEWBORN|TODDLER|\bB[EÉ]B[EÉ]S?\b|KID(?!NEY)|"
                       r"\bCHILD(?:REN)?(?:'S)?\b|\bJUNIOR\b|LITTLE ONES|\bNI[ÑN]OS\b|\bENFANTS?\b|\bTOTS?\b)", re.I)
# words the collector read on the label's front panel; "pediatrician tested" alone is not a kids product
FRONT_PANEL_BABY = {"BABY", "BABIES", "INFANT", "INFANTS", "NEWBORN", "TODDLER", "TODDLERS", "KID", "KIDS", "KIDZ",
                    "CHILD", "CHILDREN", "JUNIOR", "TOTS"}


def baby_kids(c):
    # the product part only: the [LABELER] bracket names companies (Wild Child Laboratories,
    # BabyFace LLC), not the product
    if BABY_KIDS.search(c.get("product_name") or S.product_part(c.get("title") or "")):
        return True, "name"
    fp = {w.upper() for w in ((c.get("label_flags") or {}).get("front_panel_baby_words") or [])}
    if fp & FRONT_PANEL_BABY:
        return True, "front_panel"
    return False, None
SPRAY = re.compile(r"SPRAY|AEROSOL|\bPOWDER\b|\bMIST\b", re.I)     # "Spray150Ml" counts; the brand "Mistine" does not
WATER_RES = re.compile(r"\b(WATER|SWEAT)[ -]?RESISTANT\b", re.I)
_PCT_NAME = re.compile(r"\s*\((?:[^()]*\b(?:OXIDE|DIOXIDE|AVOBENZONE|HOMOSALATE|OCTISALATE|OCTOCRYLENE|OCTINOXATE|"
                       r"OXYBENZONE|ENSULIZOLE|SUNSCREEN)\b[^()]*)\)", re.I)


def jl(path):
    if not os.path.exists(path):
        return []
    return [json.loads(x) for x in open(path, encoding="utf-8") if x.strip()]


def engine_from_reference(path=REF_FLAGS):
    """The v3.2 Engine, built from the frozen v3.1 map instead of the old db.json."""
    ref = json.load(open(path, encoding="utf-8"))
    names = list(ref["names"])
    idx = {n: i for i, n in enumerate(names)}
    by_flag = collections.defaultdict(list)
    for n, fs in ref["names"].items():
        for f in fs:
            by_flag[f].append(n)
    pseudo = {"v3": [[f, ns, ""] for f, ns in by_flag.items()],
              "i": [idx[n] for n, k in ref["freq"].items() for _ in range(k)]}
    return Engine({"names": names, "p": [pseudo]}), ref["meta"]


def display_name(c):
    """'NEUTROGENA ... SPF 30 (TITANIUM DIOXIDE, ZINC OXIDE) LOTION' -> 'Neutrogena ... SPF 30 Lotion'."""
    n = _PCT_NAME.sub("", c.get("product_name") or c.get("title") or "")
    n = re.sub(r"\s+", " ", n).strip()
    words = []
    for w in n.split(" "):
        if re.fullmatch(r"SPF\d*|UVA|UVB|PA\+*|[A-Z]?\d+[A-Z]*", w, re.I):
            words.append(w.upper() if w.upper().startswith(("SPF", "UVA", "UVB", "PA")) else w)
        else:
            words.append(w[:1].upper() + w[1:].lower())
    return " ".join(words)


def actives(c, legacy=None):
    if not c.get("active_ingredients") and legacy and legacy.get("z"):
        # the collector fell back to openFDA for this label and got no actives: use the v3.1 db's
        return [{"name": z[0].upper(), "unii": None, "percent": z[1], "percent_basis": "v3.1_db"} for z in legacy["z"]]
    out = []
    for a in c.get("active_ingredients") or []:
        out.append({"name": (a.get("name") or "").upper(), "unii": a.get("unii"), "percent": a.get("percent_ww"),
                    "percent_basis": a.get("percent_basis")})
    return out


# organic (chemical) UV filters under US and INCI names; the canonical uv_filters_* lists use US
# names only, while many labels declare INCI names ("ETHYLHEXYL SALICYLATE" = octisalate)
UV_ORGANIC = re.compile(r"AVOBENZONE|OXYBENZONE|OCTINOXATE|OCTISALATE|HOMOSALATE|OCTOCRYLENE|ENSULIZOLE|ECAMSULE|"
                        r"MERADIMATE|SULISOBENZONE|DIOXYBENZONE|PADIMATE|CINOXATE|TROLAMINE SALICYLATE|BEMOTRIZINOL|"
                        r"BISOCTRIZOLE|ETHYLHEXYL SALICYLATE|OCTYL SALICYLATE|BUTYL METHOXYDIBENZOYLMETHANE|"
                        r"BENZOPHENONE-?[348]\b|METHOXYCINNAMATE|ETHYLHEXYL TRIAZONE|DIETHYLAMINO HYDROXYBENZOYL|"
                        r"BIS-?ETHYLHEXYLOXYPHENOL|METHYLENE BIS-?BENZOTRIAZOLYL|DROMETRIZOLE|TEREPHTHALYLIDENE|"
                        r"PHENYLBENZIMIDAZOLE|MENTHYL ANTHRANILATE|ISOAMYL P-METHOXYCINNAMATE|POLYSILICONE-15|"
                        r"\bPABA\b|AMINOBENZOIC ACID|DIGALLOYL TRIOLEATE|BENZYLIDENE CAMPHOR|ISCOTRIZINOL|"
                        r"AMILOXATE|HOMOMENTHYL")


def is_mineral_active(name):
    return any(m in name for m in MINERAL)


def filter_split(c, acts):
    mf = [a["name"] for a in acts if is_mineral_active(a["name"])]
    of = [a["name"] for a in acts if not is_mineral_active(a["name"]) and UV_ORGANIC.search(a["name"])]
    for x in c.get("uv_filters_organic") or []:          # anything the collector recognised that the regex missed
        for a in acts:
            if x.upper() in a["name"] and a["name"] not in of and not is_mineral_active(a["name"]):
                of.append(a["name"])

    def pct(names):
        vals = [a["percent"] for a in acts if a["name"] in names]
        return (None if any(v is None for v in vals) else round(sum(vals), 4)) if vals else 0.0
    mp, cp = pct(mf), pct(of)
    if mf and not of:
        ft = "mineral_only"
    elif of and not mf:
        ft = "chemical_only"
    elif not mf and not of:
        ft = "no_uv_filter"
    elif mp is None or cp is None:
        ft = "hybrid_pct_unknown"
    elif mp > cp:
        ft = "hybrid_mineral_primary"
    elif cp > mp:
        ft = "hybrid_chemical_primary"
    else:
        ft = "hybrid_equal"
    return ft, mp, cp, of


def mineral_type(acts):
    z = any("ZINC OXIDE" in a["name"] for a in acts)
    t = any("TITANIUM DIOXIDE" in a["name"] for a in acts)
    return "zinc_titanium" if z and t else "zinc" if z else "titanium" if t else "none"


# ---------------------------------------------------------------- recalls
_NDC = re.compile(r"\b(\d{4,5})-(\d{3,4})(?:-\d{1,2})?\b")
_HAZ = [("benzene", re.compile(r"benzene", re.I)),
        ("contamination", re.compile(r"contamina|microb|bacteri|mold|fung|pseudomonas|burkholderia", re.I))]
_STOPW = {"SUNSCREEN", "SPF", "BROAD", "SPECTRUM", "LOTION", "CREAM", "SPRAY", "STICK", "MINERAL", "INC", "LLC",
          "THE", "AND", "WITH", "FOR", "OZ", "ML", "ZINC", "OXIDE", "TITANIUM", "DIOXIDE", "WATER", "RESISTANT",
          "MINUTES", "FACE", "BODY", "KIDS", "BABY", "SENSITIVE", "SKIN", "COMPANY", "CORP", "CORPORATION"}


_STOPW |= {"NET", "BOTTLE", "BOTTLES", "TUBE", "TUBES", "CAN", "CANS", "UPC", "NDC", "PACKAGED", "DELIVER", "FLOZ",
           "LOT", "EXP", "DISTRIBUTED", "MANUFACTURED", "MADE", "PACK", "CARTON", "JAR", "PUMP", "SIZE", "TRAVEL",
           "COUNT", "PER", "UNITS", "LABEL", "LABELED", "PRODUCT", "PRODUCTS", "USA", "INC", "LTD", "CO",
           "AVOBENZONE", "HOMOSALATE", "OCTISALATE", "OCTOCRYLENE", "OCTINOXATE", "OXYBENZONE", "PROTECTION",
           "PROTECT", "PLUS", "DAILY", "ULTRA", "MOISTURIZER", "MOISTURIZING", "SUN", "SUNBLOCK", "CONTINUOUS",
           "AEROSOL", "OZ"}


_DISTBY = re.compile(r"(?:dist(?:ributed)?\.?|manufactured|mfd\.?|made|marketed)\s+(?:exclusively\s+)?(?:by|for)\s*:?\s*([^,;.]{3,60})", re.I)
_GENERIC_FIRM = {"DIRECT", "BRANDS", "HEALTH", "CARE", "BEAUTY", "LABS", "LABORATORIES", "GROUP", "GLOBAL", "INTERNATIONAL",
                 "COMPANY", "CORPORATION", "CORP", "HOLDINGS", "PRODUCTS", "SKIN", "SKINCARE", "COSMETICS", "PHARMA",
                 "PHARMACEUTICALS", "NATURAL", "NATURALS", "ORGANICS", "ENTERPRISES", "INDUSTRIES", "AMERICA", "USA",
                 "WORLD", "TRADING", "MANUFACTURING", "DBA", "THE", "AND", "NEW", "YORK", "PERSONAL", "CONSUMER",
                 "JOHNSON", "SONS", "NORTH", "WEST", "EAST", "SOUTH", "UNITED", "STATES", "WALMART", "TARGET", "AMAZON",
                 "WALGREENS", "WALGREEN", "KROGER", "COSTCO", "MEIJER", "PUBLIX", "HEB", "DOLLAR", "GENERAL", "FAMILY"}


def _toks(s):
    return {w for w in re.sub(r"[^A-Z]+", " ", (s or "").upper()).split() if len(w) >= 3 and w not in _STOPW}


def _hazards(text):
    hs = [h for h, rx in _HAZ if rx.search(text or "")]
    return hs or ["other"]


_KEEPW = re.compile(r"[^A-Z0-9]+")
_SPECSTOP = {"SUNSCREEN", "BROAD", "SPECTRUM", "SPF", "LOTION", "CREAM", "SPRAY", "STICK", "AEROSOL", "MIST", "CONTINUOUS",
             "WITH", "AND", "THE", "FOR", "UVA", "UVB", "PROTECTION", "WATER", "RESISTANT", "MINUTES", "PLUS", "BY",
             "SUNCREEN"}


def _spec_words(s):
    return {w for w in _KEEPW.sub(" ", (s or "").upper()).split() if len(w) >= 3 and not w.isdigit()
            and not re.match(r"^SPF\d+$", w) and w not in _SPECSTOP}


def _recall_spec(r):
    if "_spec" in r:
        return r["_spec"]
    d = r.get("product_description") or ""
    # one product per recall only (a retailer's list of many SKUs has several SPFs: not used)
    spfs = {int(x) for x in re.findall(r"\bSPF\s*(\d{1,3})\b", d, re.I)}
    if not spfs:
        spfs = {int(x) for x in re.findall(r"\bSunscreen\s+(?:Spray|Lotion)\s+(\d{2,3})\b|\b(\d{2,3})\s+Sunscreen\b", d, re.I)
                for x in x if x}
    acts = {}
    for m in re.finditer(r"([A-Za-z][A-Za-z \-]{3,40}?)\s*\(?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%", d):
        k = filter_canon(m.group(1))
        if k:
            acts.setdefault(k, float(m.group(2)))
    head = re.split(r"\(|,|\bpackaged\b|\bNET\b|\bNet\b", d, maxsplit=1)[0]
    spray = bool(re.search(r"spray|mist|aerosol|\bcan\b", d, re.I))
    r["_spec"] = (spfs, acts, _spec_words(head), spray)
    return r["_spec"]


def _spec_match(r, c, name, acts):
    spfs, racts, rwords, rspray = _recall_spec(r)
    if len(spfs) != 1 or len(racts) < 1:
        return False
    if (c.get("spf") or -1) not in spfs:
        return False
    la = {}
    for a in acts or []:
        k = filter_canon(a["name"]) or a["name"].upper()
        la[k] = a.get("percent")
    if set(la) != set(racts) or any(la[k] is None or abs(la[k] - racts[k]) > 0.051 for k in racts):
        return False
    lw = _spec_words(name)
    lw = {w for w in lw if not filter_canon(w)}
    if len(lw) < 2 or not lw <= rwords:
        return False
    # and the recalled product's own words are on this label (a filing named only "Banana Boat
    # Spray" is the Hair & Scalp spray only if its label says so)
    tw = LABEL_WORDS.get(c.get("setid"))
    if tw is not None and len({w for w in rwords if w in tw or w in lw}) < 0.8 * len(rwords):
        return False
    lspray = bool(re.search(r"SPRAY|AEROSOL|MIST", (c.get("dosage_form") or "") + " " + (name or "").upper()))
    return lspray == rspray


_MR = None


def _MANUAL_RECALLS():
    global _MR
    if _MR is None:
        _p = os.path.join(ROOT, "data/reference/recall_reviews.json")
        _MR = json.load(open(_p, encoding="utf-8"))["labels"] if os.path.exists(_p) else {}
    return _MR


class RecallIndex:
    def __init__(self, recalls):
        self.by_setid = collections.defaultdict(list)
        self.by_ndc = collections.defaultdict(list)
        self.all = recalls
        self.by_number = {r["recall_number"]: r for r in recalls}
        for r in recalls:
            for s in r.get("spl_set_id") or []:
                self.by_setid[s].append(r)
            ndcs = set(r.get("product_ndc") or [])
            for m in _NDC.finditer((r.get("product_description") or "") + " " + (r.get("code_info") or "")):
                ndcs.add(f"{m.group(1)}-{m.group(2)}")
            for n in ndcs:
                self.by_ndc[n].append(r)
            r["_toks"] = _toks(r.get("product_description")) | _toks(r.get("recalling_firm"))
            r["_firm"] = _toks(r.get("recalling_firm")) | _toks(r.get("brand"))
            r["_firm0"] = set(r["_firm"])
            # the firm on the package, where a parent company files the recall ("Johnson, S C and
            # Son" recalling "babyganics ... Dist. by KAS Direct LLC"; 2026-10-24, the owner found
            # Babyganics' 2025 recalls missing)
            for m in _DISTBY.finditer(r.get("product_description") or ""):
                r["_firm"] |= _toks(m.group(1))
            r["_desc"] = r["_toks"]

    def match(self, c, name, acts=None):
        found = {}
        for r in self.by_setid.get(c["setid"], []):
            found[r["recall_number"]] = ("matched", "setid", r)
        for n in [c.get("ndc_product")] + list(c.get("ndc_products") or []):
            for r in self.by_ndc.get(n or "", []):
                found.setdefault(r["recall_number"], ("matched", "ndc", r))
        firm = _toks(c.get("labeler")) | _toks(c.get("labeler_from_title"))
        words = _toks(name) - firm
        for r in self.all:
            if r["recall_number"] in found:
                continue
            # matched not on the recalling firm itself but on the package's distributor or brand
            _via_brand = not (firm & r["_firm0"])
            if not (firm & r["_firm"]):
                # or the label's own brand word (5+ letters, not a generic company word) is
                # printed in the recalled product's description ("Kids by babyganics")
                _bw = {w for w in firm if len(w) >= 5 and w not in _GENERIC_FIRM}
                if not (_bw & r["_desc"]):
                    continue
            # same firm AND the recalled product's own words are (mostly) this label's words
            rw = r["_toks"] - r["_firm"] - firm
            hit = words & rw
            # (or, for a parent company's recall of a brand it owns, matched by the brand word on
            # the package, two words when they are ALL of this label's own product words:
            # "Totally Tropical", "Sheer Blend"; only "needs_review" until a person checks it)
            if (len(hit) >= 3 and len(hit) >= 0.6 * min(len(rw), len(words))) or (_via_brand and len(words) >= 2 and hit >= words):
                found[r["recall_number"]] = ("needs_review", "brand_and_name", r)
        # the same product by its own description, whoever filed the recall (J&J's 2021 benzene
        # recall of Neutrogena sprays now filed under Kenvue; Beiersdorf's Coppertone Sport
        # sprays): the brand word, every word of this label's product name, the SPF, every
        # active at the same strength and the same form (spray or not) all agree
        if acts is not None:
            for r in self.all:
                if r["recall_number"] in found:
                    continue
                if _spec_match(r, c, name, acts):
                    found[r["recall_number"]] = ("matched", "name_spf_actives_form", r)
        # a recall a person matched to this label by hand (a retailer's list of SKUs, no product
        # codes: Family Dollar's 2022 storage recall), recorded in recall_reviews.json
        for rn, v in (_MANUAL_RECALLS().get(c["setid"]) or {}).items():
            r = self.by_number.get(rn)
            if r and rn not in found and v.get("verdict") == "same_product" and v.get("manual"):
                found[rn] = ("matched", "reviewed", r)
        out = []
        for rid, (st, how, r) in sorted(found.items()):
            out.append({"recall_number": rid, "status": st, "matched_on": how, "date": r.get("recall_initiation_date"),
                        "classification": r.get("classification"), "reason": (r.get("reason_for_recall") or "")[:300],
                        "hazards": _hazards(r.get("reason_for_recall")), "recall_status": r.get("status"),
                        "url": r.get("url")})
        return out


# ---------------------------------------------------------------- inactives + flags
def akeys_of(acts):
    ks = set()
    for a in acts:
        k = key(a["name"])
        ks.add(k)
        ks |= _ACTIVE_SYN.get(k, set())
    return ks


def inactives(c, u, chk, acts):
    ak = akeys_of(acts)
    if u and chk and chk.get("inactives") and chk["status"] in L.APPLIES:
        printed = list(chk["inactives"])
        extra = [x for x in u["struct"] if not any(same_display(x, t) for t in printed) and len(x.split()) <= 12]
        u = dict(u, i_union=printed + extra, i_text_n=len(printed),
                 i_src="image" if "image" in chk.get("source", "") else "both")
    names = [n for n in (u["i_union"] if u else []) if not is_active(n, ak)]
    struct = [n for n in (u["struct"] if u else []) if not is_active(n, ak)]
    return names, struct, u


def thin_reason(u, chk):
    st = (chk or {}).get("status")
    if st == "no_list_on_label_images":
        return "no_printed_list"
    if st == "image_unreadable":
        return "label_image_unreadable"
    if not u or u["i_text_n"] == 0:
        return "no_printed_list"
    if u["i_union_n"] <= 3 and any(R.WATER.search(x.upper()) for x in u["i_union"]):
        return "label_prints_too_little"
    return "short_list"


# the package artwork as a person read it (data/corrections/artwork_reads.jsonl, baby and kids
# labels, 2026-10-23): where the filed label text and the artwork disagree on a warning, the
# artwork matched the product on sale more often (15 of 23 settled against retailers), so its
# list is used, unless a retailer check showed the filed text is the product sold now
ARTWORK = {}
_AP = os.path.join(ROOT, "data/corrections/artwork_reads.jsonl")
if os.path.exists(_AP):
    for _x in open(_AP, encoding="utf-8"):
        _d = json.loads(_x)
        ARTWORK[_d["setid"]] = _d
NOT_WW = ("w/w_from_mass_per_volume", "v/v")
# every product of a multi-product filing as a person read it from the artwork
# (data/corrections/kit_reads.jsonl, 2026-10-24): the filing often lists one product only
KIT_READS = {}
_KRP = os.path.join(ROOT, "data/corrections/kit_reads.jsonl")
if os.path.exists(_KRP):
    for _x in open(_KRP, encoding="utf-8"):
        _d = json.loads(_x)
        KIT_READS[_d["setid"]] = _d
# the package's full ingredient list (a Korean or international carton prints one beside the
# Drug Facts), read twice; only names both reads give (data/corrections/full_lists.jsonl)
FULL_LISTS = {}
_FLP = os.path.join(ROOT, "data/corrections/full_lists.jsonl")
if os.path.exists(_FLP):
    for _x in open(_FLP, encoding="utf-8"):
        _d = json.loads(_x)
        FULL_LISTS[_d["setid"]] = _d
# a second, independent reader's check of a record read once (data/corrections/confirm_reads.jsonl,
# 2026-10-24): "confirmed" makes the evidence two agreeing reads
def confirm_sure(d):
    """A second read counts only when its reader was sure: no field "unclear", and no note of a
    low-resolution, cut-off or unreadable image (2026-10-24)."""
    _d = d
    return not (_d.get("spf") == "unclear" or _d.get("broad_spectrum") == "unclear"
            or any(isinstance(a, (list, tuple)) and len(a) > 1 and isinstance(a[1], str)
                   for a in (_d.get("actives") or []))
            or re.search(r"low[- ]?res|blurr|partly|partial(ly)? (visible|legible)|cut off|cropped|roughly|"
                         r"can'?t vouch|not (fully |clearly )?legible|illegible|uncertain|not sure|unclear|too small|no inactive (ingredient )?list|could ?n.?t (be )?(check|read|verif)|not (be )?(checked|verified)|unverifi",
                         _d.get("notes") or "", re.I))


CONFIRM = {}
_CFP = os.path.join(ROOT, "data/corrections/confirm_reads.jsonl")
if os.path.exists(_CFP):
    for _x in open(_CFP, encoding="utf-8"):
        _d = json.loads(_x)
        if not _d.get("wrong_product") and (_d.get("variants") or 1) <= 1:
            # a confirmation the reader was not sure of (a field "unclear", a low-resolution or
            # cut-off image) does not make a second agreeing read (2026-10-24)
            _d["sure"] = confirm_sure(_d)
            CONFIRM[_d["setid"]] = _d
CONFIRM_ALL = {}
if os.path.exists(_CFP):
    for _x in open(_CFP, encoding="utf-8"):
        _d = json.loads(_x)
        CONFIRM_ALL[_d["setid"]] = _d


def _cf_disputed(sid, ver, rec):
    """The second reader of this version saw another product, or (single product, sure) another
    SPF or other actives / strengths than the record shows."""
    d = CONFIRM_ALL.get(sid)
    if not d or str(d.get("spl_version")) != str(ver):
        return False
    if d.get("wrong_product"):
        return True
    if d.get("decision") != "differs" or (d.get("variants") or 1) > 1 or not confirm_sure(d):
        return False
    if isinstance(d.get("spf"), (int, float)) and isinstance(rec.get("spf"), (int, float)) and d["spf"] != rec["spf"] \
            and not rec.get("spf_range"):
        return True
    ra = {}
    for a in rec.get("actives") or []:
        if a.get("percent_withheld"):
            return False
        ra[filter_canon(a["name"]) or a["name"].upper()] = a.get("percent")
    ca = {}
    for it in d.get("actives") or []:
        n, p = (it.get("name"), it.get("percent")) if isinstance(it, dict) else (list(it) + [None, None])[:2]
        if not n or not isinstance(p, (int, float)):
            return False
        ca[filter_canon(n) or n.upper()] = p
    if ca and ra and (ca.keys() != ra.keys() or any(isinstance(ra[k], (int, float)) and abs(ra[k] - ca[k]) > 0.051 for k in ca)):
        return True
    return False


# a third independent reader of what the first two disagreed on (data/corrections/third_reads.jsonl,
# 2026-10-24), told neither earlier answer: a fact two of the three readers saw is used
THIRD = {}
_TRP = os.path.join(ROOT, "data/corrections/third_reads.jsonl")
if os.path.exists(_TRP):
    for _x in open(_TRP, encoding="utf-8"):
        _d = json.loads(_x)
        if not _d.get("wrong_product") and (_d.get("variants") or 1) <= 1:
            THIRD[_d["setid"]] = _d
# a filed name neither earlier reader saw, put to a third reader as "is it printed in any list on
# the package?" (data/corrections/absent_reads.jsonl, 2026-10-24)
ABSENT = {}
_ABP = os.path.join(ROOT, "data/corrections/absent_reads.jsonl")
if os.path.exists(_ABP):
    for _x in open(_ABP, encoding="utf-8"):
        _d = json.loads(_x)
        if not _d.get("wrong_product") and (_d.get("variants") or 1) <= 1:
            ABSENT[_d["setid"]] = _d
# a third, blind read of the SPF where the package reads and the label text disagreed
# (data/corrections/spf_reads.jsonl, 2026-10-24): it agreed with the package in 25 of 26; where it
# could not tell, the lower of the two printed values is shown (never more protection than printed)
# a reviewer's settlement of a disagreement between the site and the label text (fullcheck,
# data/corrections/text_review.jsonl, 2026-10-24): the printed actives and printed names it found
TEXT_REVIEW = {}
_TRP2 = os.path.join(ROOT, "data/corrections/text_review.jsonl")
if os.path.exists(_TRP2):
    for _x in open(_TRP2, encoding="utf-8"):
        _d = json.loads(_x)
        TEXT_REVIEW[_d["setid"]] = _d
# facts printed only on the package (not in the label text) that two independent readers both
# read: its form, an age limit, an allergen named as an ingredient (data/corrections/package_facts.jsonl,
# 2026-10-25 final audit + second read)
PKG_FACTS = {}
_PFP = os.path.join(ROOT, "data/corrections/package_facts.jsonl")
if os.path.exists(_PFP):
    for _x in open(_PFP, encoding="utf-8"):
        _d = json.loads(_x)
        PKG_FACTS[_d["setid"]] = _d
BS_READS = {}
_BSP = os.path.join(ROOT, "data/corrections/bs_reads.jsonl")
if os.path.exists(_BSP):
    for _x in open(_BSP, encoding="utf-8"):
        _d = json.loads(_x)
        BS_READS[_d["setid"]] = _d
SPF_READS = {}
_SPP = os.path.join(ROOT, "data/corrections/spf_reads.jsonl")
if os.path.exists(_SPP):
    for _x in open(_SPP, encoding="utf-8"):
        _d = json.loads(_x)
        SPF_READS[_d["setid"]] = _d
NAME_READS = {}
_NRP = os.path.join(ROOT, "data/corrections/name_reads.jsonl")
if os.path.exists(_NRP):
    for _x in open(_NRP, encoding="utf-8"):
        _d = json.loads(_x)
        if _d.get("readable") and _d.get("product_name") and not _d.get("wrong_product") and (_d.get("variants") or 1) == 1:
            NAME_READS[_d["setid"]] = _d
ANALGESIC = {"TROLAMINE SALICYLATE", "MENTHOL", "CAMPHOR", "METHYL SALICYLATE", "LIDOCAINE", "LIDOCAINE HCL",
             "LIDOCAINE HYDROCHLORIDE", "CAPSAICIN", "HISTAMINE DIHYDROCHLORIDE"}
LABEL_CLAIMS_PATH = os.path.join(ROOT, "data/views/label_claims.jsonl")
LABEL_CLAIMS = ({json.loads(x)["setid"]: json.loads(x) for x in open(LABEL_CLAIMS_PATH, encoding="utf-8") if x.strip()}
                if os.path.exists(LABEL_CLAIMS_PATH) else {})
# label_claims.jsonl carries no label version, so image reads are matched to the label
# version in the canonical file (an image read of an older version is not used)
_CANON_PATH = os.path.join(ROOT, "data/canonical/us_sunscreens.jsonl")
_CANVER = ({json.loads(x)["setid"]: str(json.loads(x).get("spl_version")) for x in open(_CANON_PATH, encoding="utf-8") if x.strip()}
           if os.path.exists(_CANON_PATH) else {})
# The SPF the label text prints, read again from the full label text with the stricter
# pattern now in label_claims.py ("30 SPF 100% MINERAL" is SPF 30, not 100)
_LT = os.path.join(ROOT, "data/views/label_text_all.jsonl.gz")
# "This product is not for use in the prevention of sunburn": a label that says it is no sunscreen
_NOT_SUN = re.compile(r"not\s+(?:for\s+(?:use\s+(?:in|for)\s+)?(?:the\s+)?prevent(?:ion|ing)?\s+(?:of\s+)?sunburn|"
                      r"intended\s+(?:to|for)\s+(?:prevent|protect)[a-z]*\s+(?:against\s+)?sunburn)|"
                      r"(?:does|will)\s+not\s+protect\s+(?:you\s+)?(?:from|against)\s+sunburn", re.I)
NOT_SUN = set()
# an age limit the label itself prints beyond the standard "children under 6 months: ask a
# doctor" ("not for use on children under 12", "for adult use only"; 2026-10-24 audit: No7, Boots,
# Perricone showed none). The phrase is shown as the label prints it.
AGE_LIMIT = {}
_AGE_RX = re.compile(
    r"(?:do\s+not\s+use|not\s+(?:to\s+be\s+used|for\s+use|intended|recommended|suitable)(?:\s+for\s+use)?)\s+"
    r"(?:on|in|for|by)\s+(?:children|kids|babies|infants|a\s+child)"
    r"(?:\s+(?:under|below|younger\s+than|less\s+than)\s+(?:the\s+age\s+of\s+)?"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)(?:\s*(?:years?|yrs?|months?))?(?:\s+of\s+age|\s+old)?)?"
    r"|for\s+adults?\s+(?:use\s+)?only|adults\s+only"
    # "CHOKING HAZARD. Has removable cap. Not for children under 3 years." (Blistex; 2026-12-02 audit)
    r"|not\s+for\s+(?:children|kids|babies|infants)\s+(?:under|below|younger\s+than|less\s+than)\s+(?:the\s+age\s+of\s+)?"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)(?:\s*(?:years?|yrs?|months?))?(?:\s+of\s+age|\s+old)?"
    r"|not\s+formulated\s+(?:to\s+be\s+(?:applied|used)\s+)?(?:to|for|on)\s+children"
    r"|suitable\s+for\s+children\s*\(?\s*(?:[1-9]|1[0-7])\s*\+?\s*(?:years?|yrs?)?\s*(?:old|and\s+(?:up|older))?\s*\)?"
    r"|adults?\s+(?:1[2-9]|2[01])\s*(?:years?\s+)?(?:of\s+age\s+)?(?:and|or)\s+(?:older|over)"
    r"|for\s+ages?\s+(?:1[0-7]|[1-9])\s*(?:years?\s+)?(?:and\s+(?:up|older|over)|\+)"
    # "Children under 3 years of age: Ask a doctor" (Naked Sundays; 2026-10-25 final audit): any age
    # other than the standard 6 months; a bare "under 6" with no unit is read as that standard line
    r"|(?:children|kids)\s+under\s+(?:the\s+age\s+of\s+)?(?:(?:[1-57-9]|1[0-7]|one|two|three|four|five|seven|eight|nine|ten|eleven|twelve)"
    r"(?:\s*(?:years?|yrs?))?|(?:6|six)\s*(?:years?|yrs?))(?:\s+of\s+age|\s+old)?\s*[:.,-]?\s*(?:ask|consult)\s+(?:a\s+)?(?:doctor|physician)", re.I)


_WR_RX = re.compile(
    r"(?<!not )(?<!non-)(?<!non )\bwater\s*(?:[/&,-]|and)?\s*(?:sweat\s*)?[- ]?resistan(?:t|ce)\b[^.;\n]{0,25}?\(?\s*(40|80)\s*(?:mins?|minutes)\b"
    r"|\b(40|80)\s*(?:min|minutes)\.?\s*water\s*(?:[/&-]|and)?\s*(?:sweat\s*)?[- ]?resistan"
    r"|retains?\s+(?:its\s+)?spf\s+(?:after|for)\s+(40|80)\s+minutes\s+of\s+activity\s+in\s+(?:the\s+)?water"
    r"|\b(very)\s+water(?:\s*/\s*sweat)?[- ]?resistant"
    # the monograph's direction for a water-resistant product only (21 CFR 201.327(e)): "reapply
    # after 40 (80) minutes of swimming or sweating"; a product that is not water resistant says
    # "use a water resistant sunscreen if swimming or sweating" instead
    r"|after\s+(40|80)\s+minutes\s+of\s+swimming", re.I)


def water_resistant_claim(text):
    """The minutes of a water-resistance claim the label prints, or None."""
    best = None
    for m in _WR_RX.finditer(text or ""):
        v = 80 if m.group(4) else int(next(g for g in m.groups()[:3] + m.groups()[4:] if g))
        best = max(best or 0, v)
    return best


# what a reader's note says about water resistance that is NOT a claim: "Not labeled water
# resistant", "water resistant not claimed", "Directions mention (using) a water resistant sunscreen",
# "use a water resistant product if swimming", a line that only "appears to" say it (2026-11-02 audit:
# Sheglam Dew & Done shown "Labelled water resistant" from "not water resistant (directions tell
# user to use a water resistant sunscreen)")
_WR_NOT_CLAIM = re.compile(
    r"\b(?:not|never|no)\b[^.;()'\"]{0,25}?\bwater[- ]resistan\w*"
    r"|['\"]?\bwater[- ]resistant['\"]?\s+(?:is\s+|was\s+)?not\s+claimed"
    r"|\b(?:use|uses|using)\s+(?:of\s+)?(?:a\s+|another\s+)?water[- ]resistant[- ]\w+"
    r"|\bdirections?\b[^.;()]{0,50}?water[- ]resistant[- ]\w+"
    r"|\bwater[- ]resistant[- ]sunscreen[- ]direction"
    r"|\bappears?\s+to\b[^.;()]{0,30}?water[- ]resistant", re.I)
_WR_ANY = re.compile(r"(?i)(?<!not )(?<!non-)\bwater[- ]resistant\b(?! sunscreen if)|resistente al agua")


def package_says_water_resistant(note):
    """A package reader's note claims water resistance (minutes or not), once its
    statements that the package does NOT claim it are taken out."""
    return bool(_WR_ANY.search(_WR_NOT_CLAIM.sub(" ", note or "")))


def age_limit(text):
    """The first age limit the label text prints, or None."""
    for m in _AGE_RX.finditer(text or ""):
        ph = re.sub(r"\s+", " ", m.group(0)).strip()
        if re.search(r"\b(?:6|six)\s*months?\b", ph, re.I):
            continue                     # the standard direction (under 6 months: ask a doctor), not a limit
        return ph[0].upper() + ph[1:]
    return None


_INACTIVES_HEAD = re.compile(r"\bINACTIVES\s*:", re.I)
_INACTIVES_STOP = re.compile(r"\b(?:DIRECTIONS|WARNINGS?|ACTIVES?\s*(?:INGREDIENTS?)?\s*:|QUESTIONS|OTHER INFORMATION|"
                             r"EACH (?:GRAM|ML)|NDC|DESCRIPTION|CLINICAL PHARMACOLOGY|INDICATIONS|INACTIVES\s*:)|\b\d{5}-\d{3,4}-\d{1,2}\b", re.I)


def inactives_blocks(text):
    """The lists a kit's prescribing information prints under "Inactives:" for each of its
    products (Obagi-C Rx kits: the serum's fragrance; 2026-11-02 audit). Each block runs to
    the next heading or product code."""
    out = []
    for m in _INACTIVES_HEAD.finditer(text or ""):
        rest = text[m.end():m.end() + 800]
        k = _INACTIVES_STOP.search(rest)
        out.append((rest[:k.start()] if k else rest).upper())
    return out


INACTIVES_BLOCKS = {}  # the "Inactives:" lists a kit's prescribing information prints, current label only
FRAGRANCE_COMPANY = {}  # words before "Fragrance" that name a company on the label, not a scent
_FRAG_CO = re.compile(r"\b((?:[A-Z][A-Za-z]+\s){1,3})(?:Fragrance|FRAGRANCE)\s*,?\s*(?:Manufactur\w*|Inc\b|INC\b|LLC\b|Ltd\b|LTD\b|Corp\w*|CORP\w*|Co\.|CO\.|Company|COMPANY|Laborator\w*|LABORATOR\w*)")
LABEL_WORDS = {}     # every word of the current label text, for matching a recall's product words
if os.path.exists(_LT):
    import gzip as _gz0
    sys.path.insert(0, HERE)
    from label_claims import SPF as _SPFRX, BOILER as _BOILRX, BS as _BSRX, strip_boiler as _strip  # noqa: E402
    for _x in _gz0.open(_LT, "rt", encoding="utf-8"):
        _d = json.loads(_x)
        _c = LABEL_CLAIMS.get(_d["setid"])
        if _CANVER.get(_d["setid"]) == str(_d.get("spl_version")):
            # the label's own age limit, whether or not its claims were read (2026-10-25 audit)
            _al0 = age_limit(_d.get("text") or "")
            if _al0:
                AGE_LIMIT[_d["setid"]] = (_al0, str(_d.get("spl_version")))
            _ib = inactives_blocks(_d.get("text") or "")
            if _ib:
                INACTIVES_BLOCKS[_d["setid"]] = _ib
            # a company named "<X> Fragrance Manufacturing, Inc." among the label's firms, not a scent
            # ("Custom Analytics Fragrance Manufacturing INC"; 2026-12-02 audit)
            _fc = {m.group(1).upper() for m in _FRAG_CO.finditer(_d.get("text") or "")}
            if _fc:
                FRAGRANCE_COMPANY[_d["setid"]] = _fc
        if not _c or _CANVER.get(_d["setid"]) != str(_d.get("spl_version")):
            continue
        _v = sorted({int(m.group(1) or m.group(2)) for m in _SPFRX.finditer(_BOILRX.sub(" ", _d.get("text") or ""))
                     if 2 <= int(m.group(1) or m.group(2)) <= 100})
        # Broad Spectrum from the text only when it is more than the directions sentence
        _bs = _c.get("broad_spectrum") and bool(_BSRX.search(_strip(_d.get("text") or "")))
        LABEL_CLAIMS[_d["setid"]] = dict(_c, spf=max(_v) if _v else None, spfs=_v, broad_spectrum=_bs)
        # the Skin Cancer/Skin Aging Alert printed in Spanish ("Alerta de cáncer de piel /
        # envejecimiento de la piel"; Cyzone, 2026-10-25 final audit)
        # also "Skin Ageing Alert" (British spelling) and the alert's own sentence "has been shown only
        # to help prevent sunburn, not skin cancer" (By Nature; 2026-10-25 final audit)
        if not _bs and re.search(r"(?i)alerta\s+(?:de\s+)?c[aá]ncer[^.]{0,40}envejecimiento|skin\s+cancer\s*/\s*skin\s+ag(?:e)?ing\s+alert|"
                                 r"shown\s+only\s+to\s+(?:help\s+)?prevent\s+sunburn", _d.get("text") or ""):
            LABEL_CLAIMS[_d["setid"]]["aging_alert"] = True
        # water resistance where the label claims it ("Water Resistant (80 minutes)", "very water
        # resistant", "water & sweat resistance (80 minutes)", "retains SPF after 80 minutes of activity
        # in the water") or gives the water-resistant product's reapply direction (2026-10-25 final audit)
        LABEL_CLAIMS[_d["setid"]]["water_resistant_minutes"] = water_resistant_claim(_d.get("text") or "")
        if _NOT_SUN.search(_d.get("text") or ""):
            NOT_SUN.add(_d["setid"])
        LABEL_WORDS[_d["setid"]] = frozenset(_KEEPW.sub(" ", (_d.get("text") or "").upper()).split())
        _al = age_limit(_d.get("text") or "")
        if _al:
            AGE_LIMIT[_d["setid"]] = (_al, str(_d.get("spl_version")))


# The label images, for what the label text does not print. A person's reading of the
# artwork (data/corrections/claims_reads.jsonl) comes first; OCR is used only where it is
# unambiguous, because a 2026-10-23 check against person reads found OCR wrong on 1 in 30
# Broad Spectrum calls and 2 in 40 SPFs when taken at face value. Same label version only.
_OCR_TEXT = {}
_OCR_TEXT_DIR = os.path.join(ROOT, "data/views/label_ocr_text")
if os.path.isdir(_OCR_TEXT_DIR):
    import gzip as _gz
    for _f in sorted(os.listdir(_OCR_TEXT_DIR)):
        if _f.endswith(".gz"):
            for _x in _gz.open(os.path.join(_OCR_TEXT_DIR, _f), "rt", encoding="utf-8"):
                _d = json.loads(_x)
                if _d.get("text") and _CANVER.get(_d["setid"]) == str(_d.get("spl_version")):
                    _OCR_TEXT[_d["setid"]] = _d["text"]
_BOIL = re.compile(r"broad[\s-]*spectrum\s+SPF\s+(?:value\s+)?(?:of\s+)?15\s+(?:or\s+)?(?:higher|more|greater)", re.I)
# "Broad Spectrum SPF 50", "SPF 30 Broad Spectrum", "Broad Spectrum protection": the claim
# itself, not the boilerplate
_BS_STRONG = re.compile(r"broad[\s-]*spectrum\s*(?:uva\s*/\s*uvb\s*)?(?:sunscreen\s*)?(?:spf|sun\s*protection)|"
                        r"spf\s*\d{1,3}\+?\s*(?:/\s*pa\+*\s*)?broad[\s-]*spectrum|broad[\s-]*spectrum\s+(?:protection|sunscreen)", re.I)
_STD_SPF = {15, 20, 25, 30, 32, 35, 36, 40, 42, 43, 45, 46, 50, 55, 60, 65, 70, 75, 80, 85, 90, 100}


def _ocr_spf(t):
    """One SPF the OCR text prints at least twice (a standard value), or None."""
    t = _BOIL.sub(" ", t)
    v = [int(m.group(1)) for m in re.finditer(r"\bSPF\s*-?\s*(\d{1,3})\b", t, re.I)]
    v += [int(m.group(1)) for m in re.finditer(r"\b(\d{2,3})\s*\+?\s*SPF\b", t, re.I)]
    c = collections.Counter(x for x in v if 2 <= x <= 100)
    if not c or len({x for x in c if x > 15}) > 1:
        return None
    top, n = c.most_common(1)[0]
    if len(c) > 1 and top <= 15:
        return None
    return top if n >= 2 and top in _STD_SPF else None


_OCR_DIR = os.path.join(ROOT, "data/views/label_claims_ocr")
if os.path.isdir(_OCR_DIR):
    for _f in sorted(os.listdir(_OCR_DIR)):
        for _x in open(os.path.join(_OCR_DIR, _f), encoding="utf-8"):
            _d = json.loads(_x)
            _c = LABEL_CLAIMS.get(_d["setid"])
            if _d.get("error") or not _c or _CANVER.get(_d["setid"]) != str(_d.get("spl_version")):
                continue
            if not (_c.get("broad_spectrum") or _c.get("aging_alert")):
                _t = _BOIL.sub(" ", _OCR_TEXT.get(_d["setid"], ""))
                _bs = bool(_d["broad_spectrum"] and _BS_STRONG.search(_t))
                if _bs or _d["aging_alert"]:
                    LABEL_CLAIMS[_d["setid"]] = dict(_c, broad_spectrum=_bs, aging_alert=_d["aging_alert"],
                                                     source="label_image_ocr")

_OCR_SPF = os.path.join(ROOT, "data/views/label_claims_ocr_spf")
if os.path.isdir(_OCR_SPF):
    for _f in sorted(os.listdir(_OCR_SPF)):
        for _x in open(os.path.join(_OCR_SPF, _f), encoding="utf-8"):
            _d = json.loads(_x)
            _c = LABEL_CLAIMS.get(_d["setid"])
            if _d.get("error") or not _c or _CANVER.get(_d["setid"]) != str(_d.get("spl_version")):
                continue
            _u = dict(_c)
            _v = _ocr_spf(_OCR_TEXT.get(_d["setid"], ""))
            if not _c.get("spf") and _v and _v == _d.get("spf"):
                _u.update(spf=_v, spf_source="label_image_ocr")
            _u["spray"] = _c.get("spray") or _d.get("spray")
            _u["powder"] = _c.get("powder") or _d.get("powder")
            LABEL_CLAIMS[_d["setid"]] = _u

# a person's reading of the label artwork for SPF, Broad Spectrum, the aging alert, the
# form, and whether the product is a sunscreen at all
CLAIMS_READS = {}
_CR = os.path.join(ROOT, "data/corrections/claims_reads.jsonl")
if os.path.exists(_CR):
    for _x in open(_CR, encoding="utf-8"):
        _d = json.loads(_x)
        if _CANVER.get(_d["setid"]) != str(_d.get("spl_version")) or not _d.get("readable", True):
            continue
        CLAIMS_READS[_d["setid"]] = _d
        _c = dict(LABEL_CLAIMS.get(_d["setid"]) or {"setid": _d["setid"]})
        if not _c.get("spf") and _d.get("spf"):
            _c.update(spf=_d["spf"], spf_source="label_image_person")
        if _d.get("spfs"):
            _c["spfs"] = sorted(set((_c.get("spfs") or []) + _d["spfs"]))
        if not (_c.get("broad_spectrum") or _c.get("aging_alert")) or _c.get("source") == "label_image_ocr":
            _c.update(broad_spectrum=bool(_d.get("broad_spectrum")), aging_alert=bool(_d.get("aging_alert")),
                      source="label_image_person")
        if re.search(r"spray", _d.get("form") or ""):
            _c["spray"] = True
        if re.search(r"powder", _d.get("form") or ""):
            _c["powder"] = True
        LABEL_CLAIMS[_d["setid"]] = _c

# the front panel's "Broad Spectrum" as a person read it from the artwork (artwork_reads.jsonl),
# where the label text prints only the directions sentence; a read of "no" is not used here
# (an unseen front panel reads as "no"), so such a label shows nothing rather than a claim
def _cfb(sid, d):
    """The second reader's Broad Spectrum answer for the same label version (None if none)."""
    _f = CONFIRM.get(sid) or {}
    return _f.get("broad_spectrum") if str(_f.get("spl_version")) == str(d.get("spl_version")) else None


for _sid, _d in ARTWORK.items():
    _c = LABEL_CLAIMS.get(_sid)
    if (_c and not _c.get("broad_spectrum") and _d.get("readable") and _d.get("broad_spectrum") is True
            and (_d.get("variants") or 1) == 1 and _CANVER.get(_sid) == str(_d.get("spl_version"))
            and _sid not in CLAIMS_READS
            # a second reader of the same version did not say no or unclear (Hawaiian Tropic Dry
            # SPF 6 showed the claim on one read the second contradicted; 2026-10-24 review), and
            # a read from the weekly job counts only once a second reader agreed
            and (_cfb(_sid, _d) not in (False, "unclear"))
            and (_d.get("source") != "weekly" or _d.get("second_read") or _cfb(_sid, _d) is True)):
        LABEL_CLAIMS[_sid] = dict(_c, broad_spectrum=True, source=_c.get("source") or "label_image_person")


US_MAX = {"AVOBENZONE": 3, "HOMOSALATE": 15, "OCTINOXATE": 7.5, "OCTISALATE": 5, "OCTOCRYLENE": 10, "OXYBENZONE": 6,
          "ENSULIZOLE": 4, "ZINC OXIDE": 25, "TITANIUM DIOXIDE": 25, "MERADIMATE": 5, "SULISOBENZONE": 10,
          "DIOXYBENZONE": 3, "CINOXATE": 3, "PADIMATE O": 8, "TROLAMINE SALICYLATE": 12, "BEMOTRIZINOL": 6}   # 21 CFR 352.10 / 2025 order
_ACTIVE_WORDS = re.compile(r"%|OXIDE|AVOBENZONE|HOMOSALATE|OCTI|OCTOCRYLENE|OXYBENZONE|ENSULIZOLE|SALICYLATE|MENTHOL|"
                           r"CAMPHOR|DIMETHICONE|ALLANTOIN|PETROLATUM|BEMOTRIZINOL", re.I)


def clean_name(n):
    """Drop parenthetical lists of actives from a product name ('... (Homosalate 5%, ...)')."""
    n0 = n or ""
    out, depth, start, buf = [], 0, 0, ""
    for i, ch in enumerate(n0):            # outermost bracket groups, nested ones included
        if ch == "(":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0:
                grp = n0[start:i + 1]
                if not _ACTIVE_WORDS.search(grp):
                    out.append(grp)
                continue
        if depth == 0:
            out.append(ch)
    if depth:                              # unbalanced: leave the name as it was
        return re.sub(r"\s+", " ", n0).strip() or n
    return re.sub(r"\s+", " ", "".join(out)).strip() or n


def title_spf(*names):
    """The SPF printed in the product name or title ("SPF 50+", "SPF-30")."""
    for n in names:
        m = re.search(r"\bSPF\s*-?\s*(\d{1,3})", n or "", re.I)
        if m and 2 <= int(m.group(1)) <= 100:
            return int(m.group(1))
    return None


_DICT = {}


def _dict_job(name):
    """Main job of a label name in the ingredient dictionary (scripts/cosing)."""
    if not _DICT:
        sys.path.insert(0, os.path.join(HERE, "cosing"))
        import dictionary as DICT
        _DICT["names"] = sorted({n for line in open(UNION, encoding="utf-8") for n in
                                 (json.loads(line).get("i_union") or [])})
        _DICT["cache"] = DICT.build(_DICT["names"])          # one pass over every name
        _DICT["build"] = DICT.build
    if name not in _DICT["cache"]:
        _DICT["cache"].update(_DICT["build"]([name]))
    return (_DICT["cache"].get(name) or {}).get("job")


SOURCE_WORDS = {"SOYBEAN", "SOY", "EGG", "GLYCINE", "SOJA", "MAX"}
# flags about what an ingredient is made from (the same in any form of it)
SOURCE_FLAGS = {"soy", "egg", "milk", "wheat", "peanut", "tree_nut", "sesame", "fish_shellfish", "coconut", "shea",
                "oat", "asteraceae", "lanolin", "propolis_beeswax", "animal_derived", "botanical_count", "latex"}


def source_twins(printed, filed):
    """Filed names that are a printed ingredient plus its source: printed "Lecithin",
    filed "LECITHIN, SOYBEAN"; printed "Phospholipids", filed "EGG PHOSPHOLIPIDS". The
    filing says what the printed name does not (the soy or egg in it), so these still
    give their allergen flag when only the printed list is shown."""
    out = []
    for f in filed:
        F = set(re.findall(r"[A-Z]+", f.upper()))
        if not F & SOURCE_WORDS:
            continue
        for p in printed:
            P = set(re.findall(r"[A-Z]+", p.upper()))
            if P and P <= F and (F - P) <= SOURCE_WORDS:
                out.append((p, f))
                break
    return out


_FORMW = re.compile(r"\b(OIL|WATER|EXTRACT|BUTTER|WAX|JUICE|POWDER|ACID)\b")


def strict_twin(f, p):
    """Filed name f is printed name p under another name: related by same_display and
    of the same form (a rose OIL is not a rose flower WATER)."""
    if not (same_display(f, p) or same_display(p, f)):
        return False
    # and the same numbers: Polysilicone-11 is not Polysilicone-15, PEG-8 is not PEG-100
    nf, np_ = set(re.findall(r"\d+", f)), set(re.findall(r"\d+", p))
    if nf and np_ and nf != np_:
        return False
    return set(_FORMW.findall(f.upper())) == set(_FORMW.findall(p.upper()))


_FILTER_INCI = [  # INCI / EU names of the US monograph actives -> the filed active name
    (r"BUTYL METHOXYDIBENZOYLMETHANE|AVOBENZONE", "AVOBENZONE"),
    (r"PHENYLBENZIMIDAZOLE SULFONIC ACID|ENSULIZOLE", "ENSULIZOLE"),
    (r"(ETHYLHEXYL|OCTYL) METHOXYCINNAMATE|OCTINOXATE", "OCTINOXATE"),
    (r"(ETHYLHEXYL|OCTYL) SALICYLATE|OCTISALATE", "OCTISALATE"),
    (r"BENZOPHENONE-?3|OXYBENZONE", "OXYBENZONE"),
    (r"HOMOSALATE", "HOMOSALATE"), (r"OCTOCRYLENE", "OCTOCRYLENE"),
    (r"ZINC OXIDE", "ZINC OXIDE"), (r"TITANIUM DIOXIDE", "TITANIUM DIOXIDE"),
    (r"BENZOPHENONE-?4|SULISOBENZONE", "SULISOBENZONE"), (r"BENZOPHENONE-?8|DIOXYBENZONE", "DIOXYBENZONE"),
    (r"MENTHYL ANTHRANILATE|MERADIMATE", "MERADIMATE"), (r"\bPABA\b|AMINOBENZOIC ACID", "AMINOBENZOIC ACID"),
    (r"\bPADIMATE|ETHYLHEXYL DIMETHYL PABA", "PADIMATE O"), (r"TROLAMINE SALICYLATE", "TROLAMINE SALICYLATE"),
    (r"CINOXATE", "CINOXATE"),
]


def filter_canon(n):
    u = (n or "").upper()
    for rx, canon in _FILTER_INCI:
        if re.search(rx, u):
            return canon
    return None


def flags(eng, meta, shown, struct, acts, organic, c, thin, treason, twins=()):
    fl = collections.OrderedDict()

    def cite(n, f):
        """The evidence names the ingredient as the printed label does, once: a filed
        name for a printed ingredient ("PROPYLENE GLYCOL" / "Propylene Glycol",
        "ALOE VERA LEAF" / "Aloe Barbadensis Leaf Extract") is cited by its printed name,
        but only by a printed name that itself gives the flag (a filed rose OIL is never
        cited as the printed rose flower WATER)."""
        if n in shown:
            return n
        hit = next((x for x in shown if same_display(n, x) and f in eng.flags(x)[0]), None)
        if hit:
            return hit
        tw = next((x for x in shown if strict_twin(n, x)), None)
        if tw is None:
            return n
        if f in eng.flags(tw)[0] or f in SOURCE_FLAGS:
            return tw
        # the printed name does not itself give the flag (printed "Polyethylene", filed as a
        # PEG; 2026-10-24 post-fix audit): say where the flag comes from
        return f"{tw} (filed with the FDA as {n.lower()})"

    def add(f, ev, raw=False):
        if f not in fl:
            fl[f] = []
        out, seen = [], set()
        # raw: evidence that already says where it comes from ("Lecithin (filed with the FDA
        # as soybean lecithin)"), kept as written rather than mapped to a printed name
        for n in fl[f] + [x if raw else cite(x, f) for x in ev]:
            k = key(n) or n.upper()
            if k not in seen:
                seen.add(k)
                out.append(n)
        # every declared chemical active is listed; other flags cite up to EVIDENCE_CAP names
        fl[f] = out if f == "chemical_filter_active" else out[:EVIDENCE_CAP]
    # a filed raw-material grade ("DIMETHICONE CROSSPOLYMER (450000 MPA.S AT 12% IN
    # CYCLOPENTASILOXANE)") names the supplier's carrier, not an ingredient the label lists
    struct = [re.sub(r"\s*\([^()]*(?:\bIN\b|MPA\.S|\bMW\b)[^()]*\)", "", x).strip() for x in struct]
    _decl = {a["name"].upper() for a in acts}
    for f, ev in inactive_flags(eng, list(dict.fromkeys(shown + struct))).items():
        if f == "chemical_filter_in_inactives":
            # a declared active printed again under its INCI name (avobenzone as butyl
            # methoxydibenzoylmethane) is not a filter hidden among the inactives
            ev = [e for e in ev if filter_canon(e) not in _decl]
            if not ev:
                continue
        add(f, ev)
    # a misspelled ingredient ("Phenoxyethenol", "Butyloctly Salicylate") is read by its
    # corrected spelling; the evidence keeps the name as printed
    fixes = {}
    for n in shown:
        k = SP.corrected(n)
        if k:
            fixes.setdefault(k, n)
    if fixes:
        for f, ev in inactive_flags(eng, list(fixes)).items():
            add(f, [fixes.get(e, e) for e in ev])
    for p, f in twins:
        for g in eng.flags(f)[0] & SOURCE_FLAGS:
            if g not in fl:
                add(g, [p if g == "botanical_count" else f"{p} (filed with the FDA as {f.lower()})"], raw=True)
    # non-UV actives (skin protectants such as dimethicone) read like inactives
    # every non-mineral active is read like an inactive too (dimethicone as a skin protectant gives
    # "silicone", drometrizole trisiloxane too); a declared UV active is never a HIDDEN booster
    non_min = [a["name"] for a in acts if not is_mineral_active(a["name"])]
    for f, ev in inactive_flags(eng, non_min).items():
        if f in ("hidden_uv_booster", "chemical_filter_in_inactives") and all(x in organic for x in ev):
            continue
        add(f, ev)
    if organic:
        add("chemical_filter_active", list(organic))
    # an aroma chemical the dictionary reads as added for scent (ethylene brassylate, ...)
    # that no fragrance pattern names: still a fragrance
    scent = [n for n in shown if _dict_job(n) == "fragrance"]
    # (an EU-listed allergen among them does not make the others any less a fragrance)
    _eu = {key(n) or n.upper() for n in fl.get("eu_fragrance_allergen", [])}
    # (an essential oil elsewhere on the list does not account for synthetic aroma chemicals:
    # COOLA's hexyl acetate, ionone and lactones; 2026-10-24 final audit)
    # only the synthetic aroma chemicals themselves are cited: an essential oil keeps its own
    # warning, an EU-listed allergen its own; an undisclosed "Flavor" is a fragrance either way
    # (Glo Skin's stick; 2026-10-24 gate)
    _eo = {key(n) or n.upper() for n in fl.get("essential_oil", [])}
    _syn = [n for n in scent if (key(n) or n.upper()) not in _eu | _eo and not re.search(r"(?i)\b(OIL|OLEUM|EXTRACT)\b", n)
            and not R.RX["eu_fragrance_allergen"].search(n.upper())]
    if "fragrance" not in fl and "essential_oil" not in fl and any((key(n) or n.upper()) not in _eu for n in scent):
        add("fragrance", scent)
    elif _syn and "fragrance" not in fl:
        add("fragrance", _syn)
    # the title's [labeler] is the company, not the product ("[EMPACK SPRAYTECH]" on a lotion)
    form = " ".join([c.get("dosage_form") or "", re.sub(r"\[[^\]]*\]", " ", c.get("title") or ""),
                     re.sub(r"\[[^\]]*\]", " ", c.get("product_name") or "")])
    lc = LABEL_CLAIMS.get(c.get("setid"))
    # a roll-on is not sprayed, whatever form the filing chose; a stick or cream whose
    # filed text borrows spray directions is not a spray either (2026-10-22 label audit)
    U = form.upper()
    claim = bool(lc and (lc.get("spray") or lc.get("powder")))
    applied = bool(re.search(r"\bSTICK\b", U)) or (c.get("dosage_form") or "").upper() in (
        "STICK", "CREAM", "GEL", "PASTE", "OINTMENT", "BALM")
    rollon = re.search(r"ROLL[ -]?ON|ROLLER ?BALL", U)
    # the artwork, as a person read it, says what the product is (a pump lotion filed as a
    # spray; a loose powder filed as a cream)
    art = ARTWORK.get(c.get("setid"))
    art_form = (art.get("form") or "") if art and art.get("readable") and (art.get("variants") or 1) == 1 and str(
        art.get("spl_version")) == str(c.get("spl_version")) else ""
    _cf2 = CONFIRM.get(c.get("setid")) or {}
    _twice = bool(art and (art.get("second_read") or (_cf2.get("decision") == "confirmed" and _cf2.get("sure")
                                                      and str(_cf2.get("spl_version")) == str(c.get("spl_version")))))
    # (or one read that agrees with the product's own name: "Sunscreen Lotion SPF 15" filed as a
    # spray; Panama Jack, H-E-B Baby, No-Ad oil; 2026-10-25 final audit)
    _named = re.search(r"(?i)\b(LOTION|CREAM|OIL|STICK|BALM|GEL)\b", (c.get("product_name") or "") + " " + re.sub(r"\[[^\]]*\]", " ", c.get("title") or "")) \
        and not re.search(r"(?i)SPRAY|MIST|AEROSOL|POWDER", (c.get("product_name") or "") + " " + re.sub(r"\[[^\]]*\]", " ", c.get("title") or ""))
    _pf = PKG_FACTS.get(c.get("setid")) or {}
    if _pf.get("form") and str(_pf.get("spl_version")) == str(c.get("spl_version")) and not re.search(r"spray|powder|aerosol|mist", _pf["form"], re.I):
        rollon = True                      # two readers: the package is a lotion/cream/oil, not sprayed
    if art_form and not re.search(r"spray|powder", art_form) and (_twice or _named or not (SPRAY.search(form) or claim)):
        # a spray filing is taken as not a spray only on two agreeing reads of the package
        # (Glow Baby's one read said lotion; 2026-10-24 consistency audit)
        rollon = True
    # (not from a single weekly read: there a form that disagreed with the filing was left blank
    # on purpose, to wait for a second reader, and its notes must not decide it; 2026-10-24 review)
    _an = (art.get("notes") or "") if art_form == "" and art and art.get("readable") and (art.get("variants") or 1) == 1 and str(
        art.get("spl_version")) == str(c.get("spl_version")) and (art.get("source") != "weekly" or art.get("second_read")) else None
    if _an is not None:
        if re.search(r"(?i)oil spray|spray oil|easy-to-apply spray|continuous spray|sunscreen spray|spray sunscreen", _an) and not re.search(
                r"(?i)not (a |an )?spray|mousse|foam", _an):
            # the package front says it is sprayed ("SUNSCREEN OIL SPRAY"), where the filing says oil
            claim, applied = True, False
        elif claim and not SPRAY.search(form) and not re.search(r"(?i)spray|aerosol|pressur|propellant|\bmist\b|pump|powder", _an):
            # a spray word only in the label text, on a package a person read that shows no spray
            # (TiZO's lotion; 2026-10-24 final audit)
            claim = False
    if re.search(r"spray|powder", art_form):
        claim = True
        applied = False
    if _pf.get("form") and str(_pf.get("spl_version")) == str(c.get("spl_version")) and re.search(r"spray|powder", _pf["form"], re.I):
        # two readers: the package says it is sprayed ("Shake before spraying. Spray into hands"),
        # where the filing says lotion (Spa de Soleil; 2026-12-02 audit)
        claim, applied, rollon = True, False, None
    if not rollon and (SPRAY.search(form) or (claim and not applied)):
        add("spray_powder", [])
        if "talc" in fl:
            add("talc_inhalable", fl["talc"])
    # what the label itself says outside the ingredient list: a named scent ("Fun Melon
    # Fragrance") is a fragrance; an "Allergens: soybeans (glycerin)" statement is that allergen
    _a = ARTWORK.get(c.get("setid"))
    for sc in ([] if _a and _a.get("use_list") else (lc or {}).get("scent_claims") or []):
        if re.search(r"(?i)\b(artificial|synthetic|added|no|zero)\s*$", sc.strip() + " "):
            continue
        # the labeler's own name ("Tru Fragrance & Beauty LLC"), not a scent (Solar Dew; 2026-10-25 final audit)
        _lab = re.search(r"\[([^\]]*)\]\s*$", c.get("title") or "")
        if _lab and re.search(r"(?i)FRAGRANCE", _lab.group(1)) and (sc.strip().split() or [""])[-1].upper() in _lab.group(1).upper():
            continue
        if any(sc.strip().upper() == f.strip() or f.strip().endswith(" " + sc.strip().upper()) or sc.strip().upper().endswith(f.strip())
               for f in FRAGRANCE_COMPANY.get(c.get("setid"), ())):
            continue      # a company on the label ("Custom Analytics Fragrance Manufacturing INC"; 2026-12-02 audit)      # "NO Artificial Fragrance" is not a named scent (Earth Mama; 2026-10-24 final audit)
        if not any(f in fl for f in ("fragrance", "essential_oil")) and not (c.get("product_count") or 1) > 1:
            # quote the scent only when it reads as one ("Fun Melon"), not as list words
            inci = re.search(r"(?i)ATE\b|ENE\b|OL\b|ICONE|ACID|EXTRACT|WAX|GLYCOL|SALICYLATE|SUNSCREEN|SPRAY|"
                             r"INGREDIENT|ANALYTIC|SOLUTION|\bMEN\b|\bTHE\b|DERMATOLOG|RECOMMENDED|ESSENTIAL|ARTIFICIAL", sc)
            add("fragrance", ["a fragrance named on the label" if inci else f"\u201c{sc} fragrance\u201d on the label"], raw=True)
    # an insect repellent printed among the label's actives (IR3535 7.5%) that the filing's
    # ingredient table leaves out
    _at = (lc or {}).get("actives_text") or ""
    if "insect_repellent" not in fl and R.RX["insect_repellent"].search(_at.upper()):
        add("insect_repellent", [f"the label's active ingredients: “{_at[:60]}”"], raw=True)
    # an EPA-registered repellent (IR3535, picaridin) is often not in the FDA filing at all; the
    # product's own name says it ("Sunscreen With Insect Repellent", "Bug Guard Plus IR3535");
    # none of 13 such products carried the flag (2026-10-24 random audit, Avon Bug Guard)
    _nm = " ".join([c.get("title") or "", c.get("product_name") or ""]).upper()
    _acts = " ".join(a.get("name") or "" for a in c.get("active_ingredients") or []).upper()
    if "insect_repellent" not in fl:
        if R.RX["insect_repellent"].search(_acts):
            add("insect_repellent", ["a filed active ingredient"], raw=True)
        elif re.search(r"INSECT[ -]REPELLENT(?![- ]?FREE)|\bIR ?3535\b|\bBUG GUARD\b|MOSQUITO COAST", _nm):
            add("insect_repellent", ["the product name"], raw=True)
    st = ((lc or {}).get("allergen_statement") or "").upper()
    for g, rx in (("soy", r"\bSOY"), ("milk", r"\bMILK\b"), ("wheat", r"\bWHEAT|\bGLUTEN"), ("tree_nut", r"\bTREE NUTS?\b|\bALMOND|\bMACADAMIA|\bCASHEW|\bWALNUT"),
                  ("peanut", r"\bPEANUT"), ("sesame", r"\bSESAME"), ("egg", r"\bEGGS?\b"),
                  ("fish_shellfish", r"\bFISH\b|\bSHELLFISH|\bCRUSTACEAN")):
        if st and re.search(rx, st) and g not in fl:
            add(g, [f"the label's allergen statement: \u201c{lc['allergen_statement'][:80]}\u201d"], raw=True)
    # plain "Lecithin" does not say where it comes from (soy, sunflower or egg): the soy flag
    # it gives says so, unless the filing or the label names the source
    if "soy" in fl:
        fl["soy"] = [e if re.search(r"(?i)SOY|GLYCINE|SOJA|filed with|allergen statement", e) or not re.search(
            r"(?i)LECITHIN|PHOSPHATIDYLCHOLINE", e) else f"{e} (source not stated; lecithin is most often from soy)"
                     for e in fl["soy"]]
        # a package that says it is soy-free: lecithin of unstated source is then not from soy
        # (Derma E prints a crossed-out SOY; 2026-10-24 post-fix audit)
        _sf = " ".join(str(x) for x in ((art or {}).get("notes"), (lc or {}).get("allergen_statement"),
                                         (lc or {}).get("free_from"), (lc or {}).get("claims")) if x)
        pass
    # a lecithin printed without its source that the FDA filing names as soybean lecithin
    # (Eminence's "plant-derived lecithin"; 2026-10-25 final audit): soy
    if "soy" not in fl and any(re.search(r"(?i)LECITHIN", x or "") and not re.search(r"(?i)SUNFLOWER|HELIANTHUS|EGG|RAPESEED|CANOLA", x or "")
                               for x in shown or []) and any(re.search(r"(?i)SOY[A-Z]*[^,]*LECITHIN|LECITHIN(?:[^,]*|,\s*)SOY|GLYCINE[^,]*LECITHIN", x or "")
                                                             for x in (struct or []) + list(c.get("_filed_all") or [])):
        add("soy", [next(x for x in shown if re.search(r"(?i)LECITHIN", x or "")) + " (filed as soybean lecithin)"])
    _pf2 = PKG_FACTS.get(c.get("setid")) or {}
    if str(_pf2.get("spl_version")) == str(c.get("spl_version")):
        for g, words in (_pf2.get("allergens") or {}).items():
            if g not in fl and words:
                add(g, [f"the package: \u201c{w}\u201d" for w in words], raw=True)
    _sf = " ".join(str(x) for x in ((art or {}).get("notes"), (lc or {}).get("allergen_statement"),
                                     (lc or {}).get("free_from"), (lc or {}).get("claims")) if x)
    if "soy" in fl:
        # the FDA filing names the lecithin's source as sunflower (Particle's "Lecithin" is filed
        # as sunflower lecithin; 2026-10-24 final audit): not soy
        _sun = any(re.search(r"(?i)(SUNFLOWER|HELIANTHUS|EGG)[^,]*(LECITHIN|PHOSPHOLIPID)|LECITHIN(?:[^,]*|,\s*)(SUNFLOWER|HELIANTHUS|EGG)", x or "")
                   for x in (struct or []) + list(c.get("_filed_all") or []) + list(shown or []))
        # an egg lecithin (Jafra, Dermalogica; 2026-10-25 final audit) is an egg ingredient
        _egg = next((x for x in (struct or []) + list(c.get("_filed_all") or []) if re.search(r"(?i)EGG[^,]*(LECITHIN|PHOSPHOLIPID)|LECITHIN(?:[^,]*|,\s*)EGG", x or "")), None)
        if _egg and "egg" not in fl:
            _pl = next((x for x in shown or [] if re.search(r"(?i)LECITHIN", x or "")), None)
            add("egg", [(_pl + " (filed as egg lecithin)") if _pl else _egg])
        if _sun or re.search(r"(?i)\bsoy[- ]?free\b|\bno soy\b|free (of|from)[^.]{0,40}\bsoy\b|crossed[- ]out soy|soy crossed", _sf):
            fl["soy"] = [e for e in fl["soy"] if "source not stated" not in e]
            if not fl["soy"]:
                del fl["soy"]
    # a fragrance-free claim on one product of a multi-product filing says nothing of the others
    if lc and lc.get("fragrance_free_claim") and any(f in fl for f in ("fragrance", "essential_oil")) and not (
            int(c.get("product_count") or 1) > 1 or len([x for x in lc.get("spfs") or [] if x > 15]) >= 2):
        add("fragrance_free_conflict", list(fl.get("fragrance") or fl.get("essential_oil") or []))
    _spf = c.get("spf") or (lc or {}).get("spf")
    if _spf and _spf < 15:
        # SPF 2-14: not shown to lower skin cancer risk, whatever else the label claims
        add("not_broad_spectrum", [])
    if lc and lc.get("aging_alert") and not lc.get("broad_spectrum"):
        # the FDA Skin Cancer/Skin Aging Alert is printed only by sunscreens that are not
        # broad spectrum (or are SPF 2-14): 21 CFR 201.327(d)
        add("not_broad_spectrum", [])
    wr = (c.get("label_flags") or {}).get("water_resistant_minutes") or (lc or {}).get("water_resistant_minutes")
    # the package read too: a front-panel claim the filed label text does not carry (2026-10-26 random
    # audit: 11 of 100 cards said "not labelled water resistant" for a package that says it)
    _pk = " ".join(str(x) for x in ((art or {}).get("notes"), (CLAIMS_READS.get(c.get("setid")) or {}).get("notes")) if x)
    _pk_wr = water_resistant_claim(_pk)
    _m = re.search(r"(?i)(?:resistente al agua|\bWR)\W{0,3}\(?\s*(40|80)\s*min", _pk)
    _pk_wr = _pk_wr or (int(_m.group(1)) if _m else None)
    _pk_any = package_says_water_resistant(_pk)
    if wr or _pk_wr or _pk_any or WATER_RES.search(form):
        _min = _pk_wr or wr                     # the package decides the minutes (Inde Wild: package 40, directions 80)
        add("water_resistant", [f"{_min} minutes"] if _min else [], raw=True)
    if no_preservative(list(dict.fromkeys(shown + struct))) and not (thin and treason != "short_list"):
        add("no_preservative_water_base", [])
    order = list(meta)
    return [[f, fl[f], meta.get(f, {}).get("l", f)] for f in sorted(fl, key=lambda f: order.index(f) if f in order else 999)]


# ---------------------------------------------------------------- build
BABY_DECISIONS = os.path.join(ROOT, "claims/baby_decisions.csv")


def baby_decisions():
    """The reviewed baby/kids decisions (claims/baby_decisions.csv, kept by
    scripts/baby_track.py and the hand reviews). The evidence pages count this
    population, so the site's baby/kids list and the evidence use the same one."""
    import csv
    if not os.path.exists(BABY_DECISIONS):
        return {}
    return {r["setid"]: r for r in csv.DictReader(open(BABY_DECISIONS, encoding="utf-8"))}


def baby_kids_final(c, dec):
    """Reviewed decision first; the rule only for labels nobody has decided yet."""
    d = dec.get(c["setid"])
    if d and d["decision"] in ("include", "exclude"):
        return d["decision"] == "include", f"reviewed: {d['reason']}"[:200]
    yes, basis = baby_kids(c)
    return yes, (f"rule_unreviewed: {basis}" if yes else None)


HISTORY = os.path.join(ROOT, "data/history/us_formulation_history.jsonl")
STATE = os.path.join(ROOT, "data/history/_state.json")


def delisted_records(live):
    """Canonical-shaped records for labels the snapshot logged as delisted and that
    are not back on DailyMed: label fields from the snapshot state, formula from the
    last history entry that carried one."""
    from classify import classify
    if not (os.path.exists(HISTORY) and os.path.exists(STATE)):
        return {}
    state = json.load(open(STATE, encoding="utf-8"))["setids"]
    last, when = {}, {}
    for line in open(HISTORY, encoding="utf-8"):
        h = json.loads(line)
        if h["setid"] in live:
            continue
        if h["change"] == "delisted":
            when[h["setid"]] = h["observed_on"]
        elif h.get("active_ingredients"):
            last[h["setid"]] = h
    out = {}
    for sid, d in when.items():
        st, h = state.get(sid) or {}, last.get(sid)
        if not h:
            continue
        meta = st.get("meta") or {}
        c = {"setid": sid, "title": meta.get("title") or h.get("product_name"),
             "product_name": meta.get("product_name") or h.get("product_name"),
             "dosage_form": meta.get("dosage_form") or h.get("dosage_form"),
             "labeler": meta.get("labeler") or (re.search(r"\[([^\]]*)\]\s*$", meta.get("title") or "") or [None, None])[1],
             "spf": h.get("spf"), "active_ingredients": h["active_ingredients"],
             "inactive_ingredients": h.get("inactive_ingredients") or [], "first_seen": st.get("first_seen"),
             "last_seen": st.get("last_seen"), "formulation_hash": st.get("formulation_hash"),
             "dailymed_url": f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={sid}", "_delisted_on": d}
        c.update(classify(c))
        out[sid] = c
    return out


RECALL_REVIEWS = os.path.join(ROOT, "data/reference/recall_reviews.json")


def recall_reviews():
    if not os.path.exists(RECALL_REVIEWS):
        return {}
    return json.load(open(RECALL_REVIEWS, encoding="utf-8"))["labels"]


def apply_recall_reviews(sid, recs, reviews):
    """A brand+name match (needs_review) that a person checked against the recall's
    product description becomes `matched` (same product) or is dropped (another product)."""
    rv = reviews.get(sid) or {}
    out = []
    for x in recs:
        v = rv.get(x.get("recall_number"))
        if x.get("status") == "needs_review" and v:
            if v["verdict"] != "same_product":
                continue
            x = dict(x, status="matched", matched_on="reviewed: " + v["why"][:200])
        out.append(x)
    return out


_STEREO = re.compile(r"^\((?:\+/-|\+|-|R|S|Z|E|RS|\d)\)-?$")
_CODE = re.compile(r"^[A-Z]\d{3,}[A-Z]?$")
_CJK = re.compile(r"[\u3131-\uD7A3\u4E00-\u9FFF\u3040-\u30FF]")


_NOTE = re.compile(r"\s*(?:\*+\s*=?\s*(?:certified\s+)?organic(?:\s+ingredients?)?|(?:certified\s+)?organic\s+ingredients?(?:\s*unless\s+otherwise\s+specified)?"
                   r"|unless\s+otherwise\s+specified|may\s+contain(?:\s+one\s+or\s+more\s+of\s+(?:these|the\s+following)\s+ingredients)?\s*:?"
                   r"|\(?\+/-\)?\s*:?\s*$|^with\s+1%\s+or\s+less\s+concentration\s*:|[|]|\s*º\s*organic"
                   # the section header glued onto the first name ("Inactives Dimethicone",
                   # "Inactive lngredlents Aqua", "SECTION Water")
                   r"|^(?:inactives?|other)(?:\s*\(non-medicinal\))?(?:\s+[A-Za-z]{3,10}(?:ients?|ents|ents?))?\s*:?\s+(?=[A-Za-z])"
                   r"|^section\s+(?=[A-Za-z]))", re.I)


_HTMLENT = re.compile(r"&[A-Za-z]+;|&#\d+;")
_LABEL_CODE = re.compile(r"\s*\[[A-Z]{1,4}\d{3,7}[A-Z]?\]", re.I)
_MAY = re.compile(r"^\s*\[?\(?\s*(?:may\s+contain|\+/-)\s*(?:\(?\s*\+/-\s*\)?)?\s*[:\]]?\s*(?:/?\s*peut\s+contenir\s*(?:\[?\+/-\]?)?\s*:?)?\s*", re.I)


def _unent(t):
    """HTML entities, also double-escaped ('&amp;Eacute;') or mis-cased ('&Rsquo;')."""
    for _ in range(3):
        if not _HTMLENT.search(t or ""):
            break
        t = html.unescape(t)
        t = re.sub(r"&([A-Za-z]+);", lambda m: html.unescape("&" + m.group(1).lower() + ";")
                   if html.unescape("&" + m.group(1).lower() + ";") != "&" + m.group(1).lower() + ";" else m.group(0), t)
    return t


def _spf_lower(sid, ver, art, c):
    """The lower SPF where a third reader could not settle the package read against the label."""
    r = SPF_READS.get(sid)
    if not r or str(r.get("spl_version")) != str(ver) or r.get("spf") != "unclear" or not art or not art.get("spf"):
        return None
    other = c.get("spf") or (LABEL_CLAIMS.get(sid) or {}).get("spf") or title_spf(c.get("name"), c.get("title"))
    return min(x for x in (art["spf"], other) if x) if other else None


def _dedupe_actives(acts):
    """One active once, by its US name ("ETHYLHEXYL METHOXYCINNAMATE" filed beside, or for,
    OCTINOXATE; 2026-10-25): the US name is shown, with the first strength given."""
    out, seen = [], {}
    for a in acts:
        k = filter_canon(a["name"]) or a["name"]
        if k in seen:
            if out[seen[k]].get("percent") is None and a.get("percent") is not None:
                out[seen[k]] = dict(out[seen[k]], percent=a["percent"], percent_basis=a.get("percent_basis"))
            continue
        seen[k] = len(out)
        out.append(dict(a, name=k) if k in US_MAX else a)
    return out


def polish_names(items):
    """Clean printed names without changing what they name (2026-10-24 audits): HTML entities
    ('D&AMP;C Red No. 30'), a lot or formula code stuck on ('Citronellol. [S1762A]'),
    '1' + '2-Hexanediol' split at its comma, and a 'May contain' colorant kept as a possible
    ingredient ('Titanium Dioxide (CI 77891) (may contain)'). Returns (list, changed)."""
    # a filer's placeholder in the ingredient field ("Please kindly refer to artwork", "Refer to
    # list provided to customer"; 2026-10-24 second reads) names no ingredient
    _ph = re.compile(r"^\s*(please\b|refer to\b|see (the )?(artwork|label|package|carton)\b|scan (for|the)\b)", re.I)
    _n0 = len(items or [])
    items = [x for x in (items or []) if not _ph.search(x or "")]
    out, changed = [], len(items) != _n0
    # a printed list whose bracket never closes ("Citrullus Lanatus (Watermelon Extract, Daucus
    # Carota ...") was rejoined into one long name: the bracket is closed at its first comma and
    # the rest split back into names (2026-10-24 self-check: Mirabella, Vshell, Phytogenic)
    _fixed = []
    for x in items:
        if x and x.count("(") > x.count(")") and len(x) > 120 and "," in x:
            head, _, rest = x.partition(",")
            _fixed.append(head.strip() + (")" if head.count("(") > head.count(")") else ""))
            _fixed += [y.strip() for y in re.split(r",\s*(?![^()]*\))", rest) if y.strip()]
            changed = True
        elif x and x.count(")") > x.count("(") and len(x) > 100 and "," in x:
            # its opening bracket lost ("IRON OXIDES, TITANIUM DIOXIDE, ... FERROCYANIDE) (may
            # contain)"): the colorants are split back out, each one still "may contain"
            _may = bool(re.search(r"\(\s*may contain\s*\)\s*$", x, re.I))
            body = re.sub(r"\s*\(\s*may contain\s*\)\s*$", "", x, flags=re.I)
            while body.count(")") > body.count("(") and body.rstrip().endswith(")"):
                body = body.rstrip()[:-1]
            for y in re.split(r",\s*(?![^()]*\))", body):
                y = y.strip()
                if y.count(")") > y.count("("):
                    y = re.sub(r"\)\s*$", "", y).strip()
                if y:
                    _fixed.append(y + (" (may contain)" if _may else ""))
            changed = True
        else:
            _fixed.append(x)
    items = _fixed
    i = 0
    while i < len(items):
        x = items[i]
        y = x
        y = _unent(y)
        y = _LABEL_CODE.sub("", y).strip()
        # a label footnote stuck to the last name ("Tridecyl Salicylate. *Denotes ...")
        y = re.sub(r"\.?\s*\*+\s*(Denotes|Certified|Organic\b|Ingredient).*$", "", y, flags=re.I).strip() or y
        if y.count("]") > y.count("["):
            y = re.sub(r"\s*\]+\s*$", "", y)
        # a locant list split at its commas: '1' + '2-Hexanediol', 'Trans-1' + '3' + '3,3-Tetra...'
        joined = False
        while i + 1 < len(items):
            nx = items[i + 1].strip()
            lone_here = re.fullmatch(r"\d", y.strip()) and re.match(r"\d(?:[-,\s])", nx)
            lone_next = re.fullmatch(r"\d", nx) and re.search(r"[-,]\d$", y.strip())
            cont = joined and re.search(r"[-,]\d$", y.strip()) and re.match(r"\d,\d", nx)
            # 'Diethylhexyl 2' + '6-Naphthalate' (USRx; 2026-10-24 post-fix audit)
            named = re.search(r"[A-Za-z]\s\d$", y.strip()) and re.match(r"\d-[A-Za-z]+ate\b", nx, re.I)
            if named:
                y, i = f"{y.strip()},{nx}", i + 1
                break
            if not (lone_here or lone_next or cont):
                break
            y, i, joined = f"{y.strip()},{nx}", i + 1, True
        y = re.sub(r"^(1,2)\s+(Hexanediol|Pentanediol|Butanediol)", r"\1-\2", y, flags=re.I)
        may = False
        while True:
            m = _MAY.match(y)
            if not (m and m.end() > 0 and re.search(r"may\s+contain|\+/-|peut", y[:m.end()], re.I) and y[m.end():].strip()):
                break
            y, may = y[m.end():].strip().rstrip("]").strip(), True
        if may or re.search(r"\(may contain\)$", y):
            y = re.sub(r"\s*\(may contain\)$", "", y) + " (may contain)"
        y = y.strip().rstrip(".").strip() if y.endswith(".") and not y.endswith("..") else y.strip()
        # a misspelling (filed or printed) of one known ingredient is shown spelled right
        # ("Methyparaben", "Proplyene Glycol"; 2026-10-24 audit); blends and qualified names stay
        _sp = SP.corrected(y) if not re.search(r"[()/,.;&]|\band\b|\d", y, re.I) else None
        if _sp and _sp.lower() != y.lower() and len(_sp.split()) == len(y.split()):
            y = _sp.upper() if y.isupper() else " ".join(w if w.isupper() and len(w) <= 3 else w.capitalize() for w in _sp.split())
        if y != x:
            changed = True
        # a section heading glued to the first name ("Inactive indredients Water", "Actives
        # ingredients Octyldodecanol"; 2026-10-25 final audit)
        _hd = re.sub(r"(?i)^(?:in)?actives?\s+in[a-z]{0,6}ients?\s*[:\-]?\s*", "", y).strip()
        if _hd and _hd != y:
            y, changed = _hd, True
        if y:
            out.append(y)
        i += 1
    # a name split at a stray comma ("Psidium Guajava Fruit" + "Extract", "Bis-Ethylhexyloxyphenol
    # Methoxyphenyl" + "Triazine"), or its last word left over beside the whole name ("Neopentyl
    # Glycol Diheptanoate" + "Diheptanoate"; 2026-10-25 final audit): one name, once
    _FRAG = re.compile(r"(?i)^(extract|juice|oil|copolymer|crosspolymer|diheptanoate|distearate|methylglucose|triazine|"
                       r"esters?|benzoate|stearate|glucoside|hydroxide|polymer)$")
    res = []
    for k, x in enumerate(out):
        if _FRAG.match(x.strip()):
            w = x.strip().lower()
            _nz = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())  # noqa: E731
            whole = (res[-1].rstrip(" ,") + " " + x.strip()) if res else None
            if whole and any(_nz(o) == _nz(whole) for o in out):
                changed = True              # the whole name is listed too: the split pieces go
                if res:
                    res.pop()
                continue
            ends = [o for o in out if o is not x and _nz(o) != _nz(w) and re.search(
                r"\b" + re.escape(w) + (r"\W*$" if w in ("extract", "juice", "oil") else r"\b"), o.lower())]
            # a plant part left without its "Extract"/"Juice"/"Oil" ("... Fruit"): joined back;
            # after a name that is already whole ("... Juice", "... Glycerin") it is a leftover
            _whole_prev = bool(res) and (re.search(r"\b" + re.escape(w) + r"\W*$", res[-1].lower()) or (
                w in ("extract", "juice", "oil") and re.search(
                    r"(?i)(extract|juice|oil|water|butter|powder|wax|gel|acid|ate|ide|ol|ene|one|ine|ium|in)\W*$", res[-1])))
            if ends and (_whole_prev or w not in ("extract", "juice", "oil")):
                changed = True              # its whole name is already listed
                continue
            if res and not _whole_prev:
                res[-1] = res[-1].rstrip(" ,") + " " + x.strip()
                changed = True
                continue
        res.append(x)
    return res, changed


_NAME_TYPO = {r"\bB(?:oa|ora|rao)d\b": "Broad", r"\bBrozer\b": "Bronzer", r"\bInfinte\b": "Infinite"}
_FORM_WORD = r"Cream|Lotion|Stick|Spray|Gel|Oil|Powder|Balm|Serum|Sunscreen|Fluid|Mist|Cushion|Essence"


def polish_display(n):
    """A display name: entities decoded, known typos fixed, a form word printed twice
    ('Cream Cream', 'Stick Stick') once (2026-10-24 audits)."""
    n = _unent(n or "")
    for a, b in _NAME_TYPO.items():
        n = re.sub(a, b, n or "")
    n = re.sub(rf"\b({_FORM_WORD})(\s+\1\b)+", r"\1", n or "", flags=re.I)
    return re.sub(r"\s+", " ", n).strip()


def tidy_inactives(items):
    """Repair list-splitting leftovers in a printed list (2026-10-20 audit, 41 labels):
    a lone ',' or '(' ; a stereo qualifier split off its ingredient ('(+/-)-');
    a formula code ('S014'); a footnote marker ('(2)'); 'C12-15' + 'Alkyl Benzoate';
    'Panthenol (Vit' + 'B5)' (a parenthesis split open); OCR 'C1 77491' for CI.
    Returns (list, changed)."""
    out, i, changed = [], 0, False
    items = list(items or [])
    while i < len(items):
        x = items[i].strip()
        nxt = items[i + 1].strip() if i + 1 < len(items) else ""
        if not re.sub(r"[^\w]", "", x) or _STEREO.match(x) or _CODE.match(x):
            changed = True
            i += 1
            continue
        if x.startswith(")"):
            x, changed = x.lstrip(") ").strip(), True
        if re.fullmatch(r"[Cc]\d{1,2}(?:-\d{1,2})?", x) and nxt and nxt[0].isalpha():
            x, i, changed = f"{x.upper()} {nxt}", i + 1, True
        elif re.fullmatch(r"[Cc]\d{1,2}", x) and re.match(r"\d{1,2}\s+\w", nxt):
            x, i, changed = f"{x.upper()}-{nxt}", i + 1, True
        if x.count("(") > x.count(")"):
            # rejoin only when the next 1-3 short pieces close the parenthesis; a label
            # that simply forgot its ')' is left exactly as printed
            y, j = x, i
            while y.count("(") > y.count(")") and j + 1 < len(items) and j - i < 3 and len(items[j + 1]) <= 12:
                frag = items[j + 1].strip()
                y = y + (" " if re.search(r"\bVit\.?$", y, re.I) else ", ") + frag
                j += 1
            if y.count("(") == y.count(")") and j > i:
                x, i, changed = y, j, True
        if x.count("(") > x.count(")") and ", " in x:
            # a label that forgot its ')' glued the next ingredients on: close it after the
            # CI numbers and give the rest back as their own items
            parts = x.split(", ")
            head, k = parts[0], 1
            while k < len(parts) and re.match(r"(?:CI|ci|C\.I\.)\s?\d{5}", parts[k]):
                head, k = head + ", " + parts[k], k + 1
            head += ")" * (head.count("(") - head.count(")"))
            rest = [q for q in parts[k:] if q and not re.fullmatch(r"[A-Z]{2}\d+[A-Z]+\d+", q)]
            out.append(head)
            out.extend(rest)
            changed = True
            i += 1
            continue
        # "(St" + "Paul's Wort) Extract", "Lecithin (Syn" + ...: a parenthesis opened on a
        # short abbreviation that the list split at its full stop
        if re.search(r"\((?:St|Syn|Vit|Ext|Org)\.?$", x, re.I) and nxt and nxt.count(")") > nxt.count("("):
            x, i, changed = x.rstrip(".") + ". " + nxt, i + 1, True
        # footnotes, notes and headers glued onto a name
        y = _NOTE.sub("", x).strip(" .,;|*º°†‡")
        if y != x:
            x, changed = y, True
            if not re.sub(r"[^\w]", "", x):
                i += 1
                continue
        if x == "I" and nxt.lower().startswith("hexanedio"):
            changed = True
            i += 1
            continue
        if re.fullmatch(r"(?:1,2-)?HexanedioI", x):
            x, changed = "1,2-Hexanediol", True
        if "[?" in x or x.endswith("[") :
            x, changed = x.replace("[?", "").rstrip("[ ").strip(), True
        if re.match(r"^C1 \d{5}", x):
            x, changed = "CI " + x[3:], True
        out.append(x)
        i += 1
    return out, changed


_PAREN_HEAD = re.compile(r"^\((?![-+±]|\d+\)|Z\)|E\)|R\)|S\)|Other\b|Organic\)|C\d+-C?\d+\))[^()]{2,80}\)")
_PAREN_TAIL = re.compile(r"(?i)^(?:\s+(?:(?:flower|root|seed|fruit|leaf|leaves|peel|bark|stem|kernel|nut|berry|rhizome|callus|cell|sprout|herb|whole plant)\s+)*"
                         r"(?:extract|oil|water|juice|powder|butter|wax|culture extract|ferment(?: filtrate)?))?"
                         r"(?:\s*\((?:CI|C\.I\.|Cl)[^()]*\))*(?:\s*\(may contain\))?\s*$")


def join_paren_fragments(items):
    """A printed name split at its parenthesis: "Tocopherol" + "(Vitamin E)", "Glycyrrhiza Glabra" +
    "(Licorice) Root Extract", "Iron Oxides" + "(CI 77499)" (2026-10-26: Blue Lizard Baby showed 31
    for 30). Only a piece that is a parenthesis plus at most a plant part and Extract/Oil/Water, after a
    name with no open parenthesis of its own. Also "Tocopheryl Acetate Vitamin E)" -> "(Vitamin E)".
    Returns (list, changed)."""
    out, changed = [], False
    for x in items or []:
        y = x.strip()
        # a footnote marker, a header or a note in brackets ("(2)", "(Other minor components:)",
        # "(SPF 30 moisturizing sunscreen lotion) water", "(Toutes les couleurs peuvent contenir): CI77891")
        y2 = re.sub(r"(?i)^\((?:\d{1,2}|[ZE]|other minor components:?|[^()]*\b(?:SPF \d+|contenir|may contain|all shades)\b[^()]*)\)\s*[:\-]?\s*", "", y).strip()
        if y2 != y:
            y, changed = y2, True
        # a heading, a footnote, marketing or company text read into the list (2026-10-26 random audit)
        y2 = re.sub(r"(?i)^(?:ina[a-z]{2,6}|inactive|other)\s+in?gr[a-z]{0,8}\s*[:\-]\s*", "", y)
        y2 = re.sub(r"\s*(?:\(\d\)|\*+|†|‡)$", "", y2)
        y2 = re.sub(r"(?i)^((?:natural\s+)?(?:fragrance|parfum))\W*(?:product|formulated|plant|natural|derived|essential)\b.*$", r"\1", y2)
        y2 = y2.strip(" ,;")
        if y2 != y:
            y, changed = y2, True
        # a lone counter-ion left by a cut-off list ("... Phenoxyethanol, Sodium" for Sodium
        # Hydroxymethylglycinate; 2026-10-26 live audit): not an ingredient, and it hid the real name
        if re.fullmatch(r"(?i)(?:di|tri)?(?:sodium|potassium|calcium|magnesium|zinc|ammonium)", y.strip()):
            changed = True
            continue
        # a placeholder where a list should be ("HYDRATING INACTIVES INACTIVES", "See package"): not an ingredient
        if re.fullmatch(r"(?i)(?:[a-z]+\s+)?(?:inactives?(?:\s+ingredients?)?\s*){1,3}|see (?:the )?(?:package|label|carton|box)\b.*|n/?a|none", y.strip()):
            changed = True
            continue
        if re.search(r"(?i)\b(?:ltd|l\.l\.c|llc|made in (?:usa|china|korea)|distributed by|manufactured (?:for|by|exclusively))\b", y) \
                or re.fullmatch(r"[A-Z]?\d{3}[A-Za-z]{2}\d{2}", y):
            changed = True
            continue
        if out and re.sub(r"[^a-z0-9]", "", y.lower()) in {re.sub(r"[^a-z0-9]", "", o.lower()) for o in out}:
            changed = True                      # the same name twice in one list
            continue
        m = _PAREN_HEAD.match(y)
        if m and out and _PAREN_TAIL.match(y[m.end():]) and out[-1].count("(") == out[-1].count(")") \
                and not out[-1].rstrip().endswith((",", "/")):
            out[-1] = out[-1].rstrip() + " " + y
            changed = True
            continue
        # leftovers of a "May contain (+/-): ..." split: the leading ")" / "(+/-):" goes
        y2 = re.sub(r"^(?:\)\s*[:\-]?\s*|\((?:\+\s*[/\\]?\s*-|\+|-|±)\)\s*[:\-]?\s*)+", "", y).strip()
        if y2 != y:
            y, changed = y2, True
        if not re.sub(r"(?i)\(may contain\)|[\W_]", "", y):
            changed = True
            continue
        z = re.sub(r"^(.*\S)\s+((?:Vitamin|Vit\.?|CI|C\.I\.)\s?[^()]*)\)$", r"\1 (\2)", y) if y.count(")") > y.count("(") else y
        if z == y and z.count(")") > z.count("("):
            if "(" not in z and z.endswith(")"):
                z = z[:-1].strip()                                 # "Zinc Oxide/CI 77947)"
            elif "(" not in z:
                z = re.sub(r"(\S+)\)", r"(\1)", z, count=1)       # "Carthamus Tinctorius Safflower) Seed Oil"
            else:
                d_, o_ = 0, []                                     # "Butyrospermum Parkii (Shea) Butter)": the extra ")" goes
                for ch_ in z:
                    if ch_ == ")" and d_ == 0:
                        continue
                    d_ += (ch_ == "(") - (ch_ == ")")
                    o_.append(ch_)
                z = re.sub(r"\s+", " ", "".join(o_)).strip()
        if z != y:
            y, changed = z, True
        out.append(y)
    return out, changed


SYNONYMS = os.path.join(ROOT, "data/reference/inactive_synonyms.json")


def synonym_map():
    if not os.path.exists(SYNONYMS):
        return {}
    out = collections.defaultdict(set)
    for k in json.load(open(SYNONYMS, encoding="utf-8"))["pairs"]:
        pk, u = k.rsplit("|", 1)
        out[pk].add(u)
    return out


def drop_filed_synonyms(shown, printed_n, c, syn):
    """A filed-only item whose UNII is a known other name of a printed item on the
    same label is the same ingredient: it is not shown twice (scripts/synonyms.py)."""
    if not printed_n or not syn:
        return shown, 0
    import synonyms as Y
    printed, extras = shown[:printed_n], shown[printed_n:]
    uni = {(i.get("name") or "").upper(): i.get("unii") for i in c.get("inactive_ingredients") or []
           if isinstance(i, dict)}
    keep, dropped = [], 0
    for e in extras:
        u = uni.get(e.upper())
        if u and any(u in syn.get(key(p), ()) and Y.related(p, e) for p in printed):
            dropped += 1
            continue
        keep.append(e)
    return printed + keep, dropped


def corrections():
    """Reviewed corrections: labels whose SPL active table contradicts their own
    printed Drug Facts (each entry carries its evidence). Same file the evidence
    pages use, so the site and the evidence count the same actives."""
    return {c["setid"]: c for c in jl(CORRECTIONS)} if os.path.exists(CORRECTIONS) else {}


def scope_overrides():
    """Reviewed scope decisions for labels the classifier gets wrong
    (data/reference/scope_overrides.json: setid -> {in_scope, reason, why})."""
    if not os.path.exists(SCOPE_OVERRIDES):
        return {}
    return json.load(open(SCOPE_OVERRIDES, encoding="utf-8"))["labels"]


_TITLE_ACTS = re.compile(r"\(([^()]*(?:OXIDE|BENZONE|SALATE|OCTINOXATE|CRYLENE|ENSULIZOLE|MERADIMATE)[^()]*)\)", re.I)


def title_actives(c):
    """Last resort when no read of the label ever gave its actives: DailyMed titles
    name them in brackets ('... SPF 20 (AVOBENZONE, HOMOSALATE, OCTISALATE) CREAM').
    Names only, no percentages."""
    m = _TITLE_ACTS.search(c.get("title") or "")
    if not m:
        return []
    parts = re.split(r",|\bAND\b", m.group(1), flags=re.I)
    return [{"name": p.strip().upper(), "unii": None, "percent_ww": None, "percent_basis": "title"}
            for p in parts if p.strip()]


_LT = None


def drop_repeated_extras(shown, printed_n):
    """A filed extra already named earlier in the list ("TOCOPHEROL" after printed
    "Tocopherol", the same filed substance listed for two parts of a kit) is shown once.
    The printed list itself is never changed: a label may print a name twice."""
    out, seen, n = list(shown[:printed_n]), {key(x) or x.upper() for x in shown[:printed_n]}, 0
    for x in shown[printed_n:]:
        k = key(x) or x.upper()
        if k in seen:
            n += 1
            continue
        seen.add(k)
        out.append(x)
    return out, n


def label_text_fragrance(sid, shown):
    """Fragrance the label prints that the parsed list lost: glued to the next
    sentence ('CITRIC ACID, FRAGRANCEPRODUCT FORMULATED ...') or in a footnote
    under an image-transcribed list ('*Fragrance (Parfum)'). Uses the evidence
    pages' label-text reader, so both read the label the same way."""
    global _LT
    if _LT is None:
        sys.path.insert(0, os.path.join(ROOT, "claims"))
        import registry_stats as RS
        _LT = RS
    if any(_LT.FRAGRANCE.search(x.upper()) for x in shown):
        return None
    sec = _LT.printed_section(sid)
    text = sec + " | " + _LT._FOOT.get(sid, "") + " | " + " | ".join(INACTIVES_BLOCKS.get(sid, []))
    m = _LT.FRAGRANCE.search(text)
    if not m:
        return None
    return "Fragrance (Parfum)" if "PARFUM" in text else "Fragrance"


def _mkt_end(sid, run_date):
    m = (LABEL_CLAIMS.get(sid) or {}).get("marketing") or []
    day = str(run_date).replace("-", "")
    if m and all(x[0] == "completed" and x[2] and x[2] < day for x in m):
        e = max(x[2] for x in m)
        return f"{e[:4]}-{e[4:6]}-{e[6:8]}"
    return None


def build(run_date):
    canon = jl(CANON)
    fixes = corrections()
    syn = synonym_map()
    rreviews = recall_reviews()
    bdec = baby_decisions()
    overrides = scope_overrides()
    from classify import classify
    union = {r["setid"]: r for r in jl(UNION)}
    led = L.load()
    recalls = RecallIndex(jl(RECALLS))
    legacy = json.load(open(REF_PRODUCTS, encoding="utf-8")) if os.path.exists(REF_PRODUCTS) else {}
    prev = {r["setid"]: r for r in jl(MASTER)}
    eng, meta = engine_from_reference()
    out = {}
    # labels that left DailyMed since tracking began (history `delisted`): rebuilt from
    # their last full read so they keep actives, inactives, flags and filter type
    gone = delisted_records({c["setid"] for c in canon})
    for c in canon + list(gone.values()):
        sid = c["setid"]
        if sid in fixes:
            c = dict(c)
            c.update(fixes[sid]["use"])
            c.update(classify(c))                 # category, filters, mineral follow the corrected actives
            c["_actives_corrected"] = fixes[sid].get("error", "")[:300]
        elif not c.get("active_ingredients"):
            # no read of this label gave its actives: the v3.1 db's, else the title's names
            z = (legacy.get(sid) or {}).get("z")
            # first the Drug Facts "Active ingredients" line of the label text itself (Tonymoly's
            # spray filed none; the old db had 2 of its 4; 2026-10-24 independent audit)
            _txt = ((LABEL_CLAIMS.get(sid) or {}).get("actives_text") or "").split("||")[0]
            _ta = {}
            for _m in re.finditer(r"([A-Za-z][A-Za-z \-]{3,45}?)\s*\(?\s*(\d{1,2}(?:\.\d{1,3})?)\s*%", _txt):
                _k = filter_canon(_m.group(1))
                if _k and _k not in _ta:
                    _ta[_k] = float(_m.group(2))
            got = ([{"name": k, "unii": None, "percent_ww": v, "percent_basis": "label_text"} for k, v in _ta.items()]
                   if _ta else [{"name": a[0].upper(), "unii": None, "percent_ww": a[1], "percent_basis": "v3.1_db"} for a in z]
                   if z else title_actives(c))
            if got:
                c = dict(c, active_ingredients=got)
                c.update(classify(c))
        ver = c.get("spl_version")
        chk = L.current(led, sid, ver) if ver is not None else (
            max((led.get(sid) or {}).values(), key=lambda r: r.get("checked", ""), default=None))
        acts = actives(c, legacy.get(sid))
        # the strengths the label prints (Drug Facts text), where the structured filing gave
        # none or gave a converted / filed-unit number (agrees with the panel read on
        # 15,176 of 15,177 actives where both exist: scripts/printed_strengths.py)
        _pr = PS.read((LABEL_CLAIMS.get(sid) or {}).get("actives_text"), [a["name"] for a in acts])
        if _pr and int(c.get("product_count") or 1) == 1:
            acts = [dict(a, percent=_pr[a["name"]], percent_basis="label_text")
                    if a["name"] in _pr and (a.get("percent") is None or a.get("percent_basis") != "drug_facts_panel")
                    else a for a in acts]
        _art = ARTWORK.get(sid) if str((ARTWORK.get(sid) or {}).get("spl_version")) == str(ver) else None
        # a kit or several products under one filing (decided again below as `multi`): the package
        # reads never take a filed active away there, and an active that is no sunscreen filter
        # (a kit's hydroquinone, an acne gel's salicylic acid) is never taken away at all: its
        # warning must stay (2026-10-24 independent review)
        _spfs0 = [x for x in (LABEL_CLAIMS.get(sid) or {}).get("spfs") or [] if x > 15]
        _kitlike = (int(c.get("product_count") or 1) > 1 or "KIT" in (c.get("dosage_form") or "").upper()
                    or len(_spfs0) >= 2)
        _nonuv = [a for a in acts if (filter_canon(a["name"]) or a["name"]) not in US_MAX]
        if _art and _art.get("readable") and (_art.get("variants") or 1) == 1 and _art.get("actives"):
            _ap = PS.read(" ".join(f"{n} {p}%" for n, p in _art["actives"] if p is not None), [a["name"] for a in acts])
            acts = [dict(a, percent=_ap[a["name"]], percent_basis="label_artwork")
                    if a["name"] in _ap and _ap[a["name"]] <= US_MAX.get(a["name"], 100) else a for a in acts]
            # two reads agree on the package's actives and each one matched a filed active: a
            # filed active neither read found is not on this package (Islander SPF 6 showed an
            # oxybenzone the artwork does not print; 2026-10-24 random audit)
            _hit = PS.read(" ".join(f"{n} 1%" for n, _p in _art["actives"]), [a["name"] for a in acts])
            if (_art.get("actives_confirmed") and not _kitlike
                    and len(_hit) == len(_art["actives"]) and 0 < len(_hit) < len(acts)):
                c = dict(c, _actives_not_on_artwork=[a["name"] for a in acts if a["name"] not in _hit and (filter_canon(a["name"]) or a["name"]) in US_MAX])
                acts = [a for a in acts if a["name"] in _hit or (filter_canon(a["name"]) or a["name"]) not in US_MAX]
            # ... and when the package prints actives the filing lacks (Mizon's titanium dioxide
            # 18.7%) or other actives altogether (TiZO filed with three chemical filters, the
            # tube prints zinc oxide 20%; 2026-10-24 final audit), the package's are shown
            _ac = [(filter_canon(n), p) for n, p in _art["actives"]]
            _fk = {(filter_canon(a["name"]) or a["name"].upper()): a for a in acts}
            if (_art.get("actives_confirmed") and not _kitlike and _ac
                    and all(k for k, _ in _ac) and len({k for k, _ in _ac}) == len(_ac)
                    and {k for k, _ in _ac} != {k for k, a in _fk.items() if a["name"] in US_MAX}):
                _new = []
                for k, p in _ac:
                    a = _fk.get(k) or {"name": k, "unii": None, "percent": None, "percent_basis": None}
                    if p is not None and p <= US_MAX.get(k, 100):
                        a = dict(a, percent=p, percent_basis="label_artwork")
                    _new.append(a)
                _new += [a for a in _nonuv if a not in _new and (filter_canon(a["name"]) or a["name"]) not in {x["name"] for x in _new}]
                c = dict(c, _actives_not_on_artwork=[a["name"] for k, a in _fk.items()
                                                     if k not in {x for x, _ in _ac} and a["name"] in US_MAX],
                         _actives_from_artwork=[k for k, _ in _ac if k not in _fk])
                acts = _new
        _tr = TEXT_REVIEW.get(sid) if str((TEXT_REVIEW.get(sid) or {}).get("spl_version")) == str(ver) else None
        if _tr and _tr.get("actives") and not _kitlike:
            # the label's printed actives, as a reviewer read them where the site had them wrong
            _new = []
            for n, pc in _tr["actives"]:
                k = filter_canon(n) or (n or "").upper()
                if k and not any(a["name"] == k for a in _new):
                    _new.append({"name": k, "unii": None, "percent": pc, "percent_basis": "label_text_review"})
            _keep = [a for a in acts if a["name"] not in US_MAX and not any(a["name"] == b["name"] for b in _new)]
            if _new:
                c = dict(c, _actives_text_review=[a["name"] for a in _new])
                acts = _new + _keep
        ft, mp, cp, organic = filter_split(c, acts)
        # strengths that cannot give the printed SPF (all actives together under 5% w/w for
        # SPF 15+): the filing used the wrong unit or scale (e.g. 3 mg per 1 g for 3%), so the
        # percentages are withheld rather than shown wrong
        _spf = c.get("spf") or (LABEL_CLAIMS.get(sid) or {}).get("spf") or title_spf(c.get("title"), c.get("product_name"))
        _pct = [a.get("percent") for a in acts]
        pct_withheld = bool(acts and _spf and _spf >= 15 and None not in _pct and sum(_pct) < 5) or any(
            # no sunscreen active works below 0.5% (9.5 mg filed per 19 g for a printed 9.5%)
            a.get("percent") is not None and 0 < a["percent"] < 0.5 and a["name"] in US_MAX for a in acts) or any(
            a.get("percent") is not None and a["percent"] > US_MAX.get(a["name"], 100) * 1.01 for a in acts)
        if c.get("_actives_text_review") and not any(
                a.get("percent") is not None and a["percent"] > US_MAX.get(a["name"], 100) * 1.01 for a in acts):
            pct_withheld = False     # the strengths the label prints, read by a reviewer: shown as printed
        # one filing for several products (a kit, a set of scents, a brand's whole line): the
        # filed strengths are of one product or a mix, and a non-sunscreen active (a nasal
        # spray's, an acne serum's) is not this sunscreen's (2026-10-22 label audit)
        n_products = int(c.get("product_count") or 1)
        # one filing whose label text prints two or more different SPFs (not the boilerplate 15)
        # is several products under one listing (Stream2Sea's line, a stick + lip balm set)
        _spfs = [x for x in (LABEL_CLAIMS.get(sid) or {}).get("spfs") or [] if x > 15]
        if n_products == 1 and len(_spfs) >= 2:
            n_products = len(_spfs)
        art = ARTWORK.get(sid) if str((ARTWORK.get(sid) or {}).get("spl_version")) == str(ver) else None
        if art and art.get("readable") and (art.get("variants") or 1) > n_products and not art.get("filing_text_verified_current"):
            n_products = art["variants"]
        multi = n_products > 1 or "KIT" in (c.get("dosage_form") or "").upper()
        acts_all = acts      # a kit's other products (an acne gel's salicylic acid) still give their flags
        if multi:
            uv = [a for a in acts if a["name"].upper() not in {x.upper() for x in c.get("non_uv_actives") or []}]
            acts = uv or acts
            pct_withheld = True
        # a strength computed from mass per volume (g per 100 mL) or volume per volume is not the
        # w/w percentage the label prints (13.2 shown for a printed 12%): withheld, not converted
        acts = [dict(a, percent=None, percent_withheld="not_w_w")
                if a.get("percent") is not None and str(a.get("percent_basis")) in NOT_WW else a for a in acts]
        some_withheld = any(a.get("percent_withheld") for a in acts)
        if pct_withheld:
            acts = [dict(a, percent=None) for a in acts]
        if pct_withheld or some_withheld:
            mp = cp = None
            pct_withheld = True
        # a pain-relief cream (trolamine salicylate, menthol...) with no SPF is not a sunscreen
        analgesic = bool(acts) and all(a["name"].upper() in ANALGESIC for a in acts) and not _spf
        # scope: the classifier says sunscreen drug, then scripts/scope_rules.py takes out
        # SPF makeup / lip / diaper products the classifier let through, and lets back in
        # makeup-format products whose name calls them a sunscreen ("Sunscreen Setting Spritz")
        why = S.scope_reason(c.get("title") or c.get("product_name"))
        back_in = c.get("category") == "makeup" and why is None and S.named_sunscreen(c.get("title"))
        if analgesic and why is None:
            why = "topical_analgesic"
        # not sold as a sunscreen at all: a hand gel or wipe whose titanium dioxide is not there
        # for the sun, a skin lightener with no SPF. Read from the Drug Facts "Purpose", or from
        # a person's reading of the artwork; a label with any SPF stays in
        _lc0 = LABEL_CLAIMS.get(sid) or {}
        _pur = (_lc0.get("purpose") or "") + " " + (_lc0.get("uses") or "")
        _cr = CLAIMS_READS.get(sid)
        if why is None and acts and any(a["name"].upper() == "HYDROQUINONE" for a in acts):
            why = "skin_lightener"       # a hydroquinone skin lightener, sunscreen actives or not
        if why is None and sid in NOT_SUN:
            why = "not_a_sunscreen"
        if why is None and not (_spf or _lc0.get("spf")) and (
                (_cr and _cr.get("is_sunscreen") is False) or
                (re.search(r"(?i)skin\s+lighten|bleach|antisep|disinfect|antimicrob|antibacter|hand\s+saniti|"
                           r"analgesic|pain\s+reli|acne|skin\s+protectant|anti-?itch|antifungal", _lc0.get("purpose") or "")
                 and not re.search(r"(?i)sunscreen|sun\s*burn|\bspf\b|sun\s+protect", _pur))):
            why = "not_a_sunscreen"
        in_scope = (c.get("category") == "sunscreen" or back_in) and why is None
        if in_scope:
            excluded = None
        elif why:
            excluded = why
        elif c.get("product_type") == "unresolved_zinc":
            excluded = "zinc_only_no_sun_claim"     # zinc oxide alone, no SPF or sunscreen wording
        else:
            excluded = EXCLUDED_REASON.get(c.get("category"), c.get("category"))
        ov = overrides.get(sid)
        if ov:
            in_scope, excluded = ov["in_scope"], (None if ov["in_scope"] else ov["reason"])
        name = clean_name((legacy.get(sid) or {}).get("n") or display_name(c))
        # the name the package front prints, where the filing gives only "Cream" or "Powder"
        # (data/corrections/name_reads.jsonl; same label version only)
        _nr = NAME_READS.get(sid)
        _nr = _nr if _nr and str(_nr.get("spl_version")) == str(ver) else None
        if _nr and _nr.get("product_name"):
            name = " ".join(x for x in (_nr.get("brand"), _nr.get("product_name")) if x)
        elif _nr and _nr.get("brand") and _nr["brand"].lower() not in name.lower():
            name = f"{_nr['brand']} {name}"     # only the brand was printed legibly
        name = polish_display(name)
        u = union.get(sid)
        if u is None and c.get("_delisted_on"):
            filed = [(i.get("name") if isinstance(i, dict) else str(i)) for i in c.get("inactive_ingredients") or []]
            u = {"i_union": filed, "struct": filed, "i_src": "structured", "i_struct_n": len(filed), "i_text_n": 0}
        shown, struct, u2 = inactives(c, u, chk, acts)
        tidied = False
        if shown and sum(bool(_CJK.search(x)) for x in shown) > 0.3 * len(shown):
            shown, tidied = list(struct), True       # a Korean-only reading: the English filed list is shown
        shown, ch = tidy_inactives(shown)
        tidied = tidied or ch
        # (joined within the printed part only, so the count of printed names stays right)
        _pn0 = (u2 or {}).get("i_text_n") or 0
        if _pn0:
            _pj, ch = join_paren_fragments(shown[:_pn0])
            if ch:
                shown, u2 = _pj + shown[_pn0:], dict(u2, i_text_n=len(_pj))
        else:
            shown, ch = join_paren_fragments(shown)
        tidied = tidied or ch
        shown, n_syn = drop_filed_synonyms(shown, (u2 or {}).get("i_text_n") or 0, c, syn)
        shown, n_rep = drop_repeated_extras(shown, (u2 or {}).get("i_text_n") or 0)
        n_syn += n_rep
        # the printed label is what a parent holds: when its list was read (5+ names), names
        # only the FDA filing has (often another variant or an older formula; 2026-10-22 label
        # audit) are not shown and give no flags
        pn = (u2 or {}).get("i_text_n") or 0
        # one package's printed list does not stand for a filing of several products: the site
        # tells the parent the list is for all of them together (Supergoop's 4-product mini set
        # showed only its Zincscreen's list; 2026-10-24 random audit)
        art_list = bool(art and art.get("use_list") and art.get("inactives") and not multi)
        if art_list:
            shown, pn = [x for x in art["inactives"] if not is_active(x, akeys_of(acts))], len(art["inactives"])
            _n0 = len(shown)
            shown, _jp = join_paren_fragments(shown)
            pn -= _n0 - len(shown)
            tidied = tidied or _jp
            # what the filed label TEXT prints for this same version is a printed name too: kept
            # when the package read lacks it (Walgreens Kids SPF 50: "Fragrance" in the text list,
            # not in the package read; 2026-10-24 independent audit). Lists only gain names.
            _pt = ((u2 or {}).get("i_union") or [])[:(u2 or {}).get("i_text_n") or 0]
            _have = list(shown)
            for x in _pt:
                if x and not is_active(x, akeys_of(acts)) and not any(
                        x == y or _same_display(x, y) or _same_display(y, x) for y in _have):
                    _have.append(x)
            # (tried 2026-10-26: dropping text-only names lost an insect repellent and salicylic acid that
            # the package read had missed; the quality gate stopped it. Lists only gain names.)
            if len(_have) > len(shown):
                c = dict(c, _text_names_kept=len(_have) - len(shown))
                shown, pn = _have, len(_have)
        elif art and art.get("use_list") and art.get("inactives") and multi:
            # the filing's list for all its products, plus what this one package prints that the
            # filing lacks (a kit filed with one product's list; Jafra's set lost its booster)
            _have = list(shown)
            for x in art["inactives"]:
                if not is_active(x, akeys_of(acts)) and not any(
                        x == y or _same_display(x, y) or _same_display(y, x) for y in _have):
                    _have.append(x)
            shown, pn = _have, 0          # a combined list: no single printed list to trim it to
        _kr = KIT_READS.get(sid)
        if multi and _kr and str(_kr.get("spl_version")) == str(ver):
            # the filing's text list is one product's; the names past it are the other products'
            # (Attitude's kit showed only its lip balm; 2026-10-24 final audit): not trimmed
            pn = 0
            # the site says the list is for all of the filing's products together: add what each
            # other product prints (a set's lip balm, a kit's second cream)
            _have, _added = list(shown), 0
            for _pr in _kr.get("products") or []:
                for x in _pr.get("inactives") or []:
                    x = (x or "").strip()
                    if x and not is_active(x, akeys_of(acts)) and not any(
                            x == y or _same_display(x, y) or _same_display(y, x) for y in _have):
                        _have.append(x); _added += 1
            if _added:
                shown, pn = _have, 0
                c = dict(c, _kit_names_added=_added)
        _cf = CONFIRM.get(sid) if str((CONFIRM.get(sid) or {}).get("spl_version")) == str(ver) else None
        _t3 = THIRD.get(sid) if _cf and str((THIRD.get(sid) or {}).get("spl_version")) == str(ver) else None
        _t3names = {k for k, v in ((_t3 or {}).get("names") or {}).items() if v == "printed"}
        if _cf and art and art.get("inactives") and _cf.get("decision") == "differs" and False:
            # OFF (2026-10-24 rebuild check): a rename is a removal, and a package can print a
            # Drug Facts list and a different full list (Face It: ethylparaben only in the full
            # list, methylparaben would have been dropped; Equate: a merged "lauryl laurate
            # bis-PEG-12 dimethicone beeswax" lost lauryl laurate). The printed name is added
            # instead (below), the filed one stays. Was:
            # a filed name both readers found NOT printed, where both found a close variant printed
            # instead (filed "Squalene" for a printed Squalane, "Methyl Lactate" for Menthyl
            # Lactate, "Gingko Biloba Root" for Ginkgo Biloba Leaf; 2026-10-24 second reads): the
            # printed name is shown in its place. Dissimilar extras are not removed.
            import difflib
            _nz = lambda s: re.sub(r"[^A-Z0-9]", "", (s or "").upper())  # noqa: E731
            _ai = {_nz(x) for x in art["inactives"]}
            _xs = [x for x in _cf.get("shown_not_on_artwork") or [] if _nz(x) not in _ai]
            _ys = [re.sub(r"\s*\(.*?(duplicate|listed|appears|missing|not shown).*?\)\s*$", "", y or "", flags=re.I).strip()
                   for y in _cf.get("on_artwork_not_shown") or []]
            _ys = [y for y in _ys if y and _nz(y) in _ai and not is_active(y, akeys_of(acts))]
            _pairs = sorted(((difflib.SequenceMatcher(None, _nz(x), _nz(y)).ratio(), x, y) for x in _xs for y in _ys), reverse=True)
            _usedx, _usedy, _ren = set(), set(), 0
            for _r, x, y in _pairs:
                if _r < 0.7 or x in _usedx or y in _usedy:
                    continue
                _ix = next((i for i, s in enumerate(shown) if _nz(s) == _nz(x)), None)
                if _ix is None or any(_nz(s) == _nz(y) for s in shown):
                    continue
                shown = shown[:_ix] + [y] + shown[_ix + 1:]
                _usedx.add(x); _usedy.add(y); _ren += 1
            if _ren:
                c = dict(c, _confirm_renamed=_ren)
        _ab = ABSENT.get(sid) if _cf and str((ABSENT.get(sid) or {}).get("spl_version")) == str(ver) else None
        if _ab and art and art.get("inactives") and not multi:
            # three readers agree a filed name is printed in no list on the package: it is taken
            # out, but only a name that gives no warning (a filed misspelling or a duplicate; a
            # warning is never removed on reads alone)
            _nz2 = lambda x: re.sub(r"[^A-Z0-9]", "", (x or "").upper())  # noqa: E731
            _first = {_nz2(x) for x in art["inactives"]}
            _gone = {_nz2(k) for k, v in (_ab.get("names") or {}).items() if v == "not_printed"}
            # and only when nothing is lost: another name in the list is the printed form of it (a
            # filed duplicate or misspelling), or it is not an ingredient at all (a footnote). A
            # filed name with no printed twin stays: it may be the real formula (2026-10-24 review)
            import difflib as _dl
            _junk = re.compile(r"\b(not labeled|labeled as|certified|organic ingredient|product)\b", re.I)

            def _twin(x):
                # the printed form of the same ingredient: alike, and no different number in it (a
                # colorant's CI number, a PEG's chain length) - "Iron Oxides (CI 77491)" is no twin
                # of a printed "Iron Oxides (CI 77492)" (2026-10-24 gate)
                return any(_nz2(s) != _nz2(x) and re.findall(r"\d+", _nz2(s)) == re.findall(r"\d+", _nz2(x))
                           and _dl.SequenceMatcher(None, _nz2(s), _nz2(x)).ratio() >= 0.8 for s in shown)
            _keep = [x for x in shown if not (_nz2(x) in _gone and _nz2(x) not in _first and not eng.flags(x)[0]
                                              and (_twin(x) or _junk.search(x)))]
            if len(_keep) < len(shown):
                c = dict(c, _absent_removed=len(shown) - len(_keep))
                shown = _keep
        if _cf and art and (art.get("inactives") or _t3names):
            # a name the second reader found on the package that the first reader also listed,
            # or that the third reader found printed
            _have, _added = list(shown), 0
            for x in _cf.get("on_artwork_not_shown") or []:
                x = re.sub(r"\s*\(.*?(duplicate|listed|appears|missing|not shown).*?\)\s*$", "", (x or "").strip(), flags=re.I)
                if x and (x in _t3names or any(x == y or _same_display(x, y) or _same_display(y, x) for y in art.get("inactives") or [])) and not is_active(
                        x, akeys_of(acts)) and not any(x == y or _same_display(x, y) or _same_display(y, x) for y in _have):
                    _have.append(x); _added += 1
            if _added:
                if pn:
                    # with the printed names, so the cut to the printed count keeps them
                    shown = shown[:pn] + _have[len(shown):] + shown[pn:]
                    pn += _added
                else:
                    shown = _have
                c = dict(c, _confirm_added=_added)
        _fl = FULL_LISTS.get(sid)
        if _fl and str(_fl.get("spl_version")) == str(ver) and False:   # replacement off: a carton can print a US Drug Facts list AND a different Korean list
            # (The Cellin, Rendrevie); both are on the package, so the full list only adds (2026-10-24)
            # one product, its package's full list read twice: that list is what the parent holds
            # (GZE's carton prints another formula than the filing; 2026-10-24 audit)
            shown = [x for x in _fl["names"] if not is_active(x, akeys_of(acts))]
            pn = len(shown)
            c = dict(c, _full_list_added=len(shown), _full_list_replaced=True)
        elif _fl and str(_fl.get("spl_version")) == str(ver):
            # what the package's full list adds to the Drug Facts list (Dermafirm's fragrance and
            # D5, Face It's parabens; 2026-10-24 audit): added, nothing taken away
            _have, _added = list(shown), 0
            for x in _fl.get("names") or []:
                x = (x or "").strip()
                if x and not is_active(x, akeys_of(acts)) and not any(
                        x == y or _same_display(x, y) or _same_display(y, x) for y in _have):
                    _have.append(x); _added += 1
            if _added:
                shown, pn = _have, 0
                c = dict(c, _full_list_added=_added)
        if _tr and _tr.get("add_inactives"):
            # names the label prints that the site lacked (lists only gain names)
            _have, _added = list(shown), 0
            for x in _tr["add_inactives"]:
                x = (x or "").strip()
                if x and not is_active(x, akeys_of(acts)) and not any(
                        x.upper() == y.upper() or _same_display(x, y) or _same_display(y, x) for y in _have):
                    _have.append(x); _added += 1
            if _added:
                if pn:
                    # placed with the printed names, so the cut to the printed count keeps them
                    _new = _have[len(shown):]
                    shown = shown[:pn] + _new + shown[pn:]
                    pn += _added
                else:
                    shown = _have
                c = dict(c, _text_review_added=_added)
        # printed names the label text runs together with a bullet operator ("WATER∙ DIMETHICONE∙
        # GLYCERIN"; Cle de Peau Body N, 2026-11-23): split back into the names it prints, which
        # stay printed names (nothing renamed or removed)
        if pn and any("∙" in x for x in shown[:pn]):
            _pp = []
            for x in shown[:pn]:
                _pp += [y.strip(" .") for y in x.split("∙") if y.strip(" .")] if "∙" in x else [x]
            shown, pn, tidied = _pp + shown[pn:], len(_pp), True
        _n_before = len(shown)
        shown, _pol = polish_names(shown)
        if any(len(x) > 100 and x.count(")") > x.count("(") for x in shown):
            # a "may contain" group whose opening bracket the first pass took away: once more
            shown, _p2 = polish_names(shown)
            _pol = _pol or _p2
        tidied = tidied or _pol
        # one ingredient once (a name added from the label text that polishing made equal to one
        # already shown: "1,2-Hexanediol" twice; 2026-10-24 consistency audit)
        _seen, _dd = set(), []
        for x in shown:
            if x.upper() not in _seen:
                _seen.add(x.upper()); _dd.append(x)
        shown = _dd
        if pn and len(shown) > _n_before:
            # names split back out of one run-together name are printed names: the printed count
            # grows with them (else the cut to the printed count below drops them again)
            pn += len(shown) - _n_before
        # one product filed with hundreds of inactives (Orgaplus Sun Stick EX: 547, its carton
        # prints none; 2026-10-24 second reads) is a filer's whole ingredient catalogue, not this
        # formula: the list is not shown, and no warning is drawn from it
        _implausible_list = not multi and len(shown) > 150
        if _implausible_list:
            shown, struct, pn = [], [], 0
        extras_dropped = 0
        if pn >= 5 and len(shown) > pn and _cf and art and art.get("inactives"):
            # a filed name both package readers saw printed (the first read lists it, the second
            # found it missing from what we show) is a printed name: it is kept with the printed
            # names, not cut as a filed extra (lists only gain names two readers saw; Cle de Peau
            # Body N, whose label text prints part of the carton's list; 2026-11-23)
            _two = [re.sub(r"\s*\(.*?(duplicate|listed|appears|missing|not shown).*?\)\s*$", "", (x or "").strip(), flags=re.I)
                    for x in _cf.get("on_artwork_not_shown") or []]
            _two = [x for x in _two if x and any(x == y or _same_display(x, y) or _same_display(y, x)
                                                 for y in art.get("inactives") or [])]
            _mv = [s for s in shown[pn:] if any(s == x or _same_display(s, x) or _same_display(x, s) for x in _two)]
            if _mv:
                shown = shown[:pn] + _mv + [s for s in shown[pn:] if s not in _mv]
                pn += len(_mv)
        if pn >= 5 and len(shown) > pn:
            extras_dropped, shown = len(shown) - pn, shown[:pn]
        flag_struct = [] if pn >= 5 else struct
        twins = source_twins(shown, struct) if pn >= 5 else []
        if pn >= 5:
            # a filed name that is a printed ingredient under its other name ("BUTYLATED
            # HYDROXYTOLUENE" for a printed "BHT", "PHENOXYETHANOL" for a misprinted
            # "Phenixyethanol") still gives its flags, cited by the printed name
            flag_struct = [f for f in struct if f not in shown and any(strict_twin(f, x) for x in shown)]
            # what an ingredient comes from does not depend on its form: a filed "HAMAMELIS
            # VIRGINIANA LEAF" for a printed witch hazel extract is still a plant, a filed
            # "COLLAGEN, SOLUBLE, FISH SKIN" for a printed "Collagen Extract" still fish
            for f in struct:
                if f in shown or f in flag_struct:
                    continue
                x = next((x for x in shown if (same_display(f, x) or same_display(x, f))
                          and not (re.findall(r"\d+", f) and re.findall(r"\d+", x)
                                   and set(re.findall(r"\d+", f)) != set(re.findall(r"\d+", x)))), None)
                if x is not None:
                    twins = twins + [(x, f)]
        # the final list, as shown: a name split at its parenthesis, or a "May contain (+/-):" leftover, repaired
        _n0 = len(shown)
        shown, _jf = join_paren_fragments(shown)
        if _jf:
            tidied = True
            pn = max(0, (pn or 0) - (_n0 - len(shown))) if pn else pn
        # a package read that says fragrance-free and prints no fragrance: a fragrance or fragrance
        # allergen that only the filed text lists belongs to another version (Coppertone Water Babies,
        # Sol Mate Baby, Fenty Hydra Vizor; 2026-10-26 random audit)
        _ffc_pkg = bool(art and art.get("readable") and art.get("fragrance_free_claim") and len(art.get("inactives") or []) >= 5)
        if _ffc_pkg:
            _FR3 = {"fragrance", "eu_fragrance_allergen", "essential_oil"}
            _al = list(art["inactives"])
            # a kit's other products print their own lists (Obagi Nu-Derm's cleanser and toner print
            # fragrance; the fragrance-free claim is the sunscreen's; 2026-12-02 audit)
            _krf = KIT_READS.get(sid)
            if _krf and str(_krf.get("spl_version")) == str(ver):
                _al += [x for _pr in _krf.get("products") or [] for x in _pr.get("inactives") or [] if x]
            _in_pkg = lambda x: any(x == y or _same_display(x, y) or _same_display(y, x) for y in _al)  # noqa: E731
            if not any(_FR3 & set(eng.flags(y)[0]) for y in _al):
                _sh = [x for x in shown if _in_pkg(x) or not (_FR3 & set(eng.flags(x)[0]))]
                if len(_sh) < len(shown):
                    c = dict(c, _fragrance_text_only_dropped=[x for x in shown if x not in _sh])
                    pn = max(0, (pn or 0) - (len(shown) - len(_sh))) if pn else pn
                    shown, tidied = _sh, True
                    flag_struct = [f for f in flag_struct if not (_FR3 & set(eng.flags(f)[0]))]
                    twins = [t for t in twins if t[0] in shown]
        fr = None if (art_list or _ffc_pkg) else label_text_fragrance(sid, shown)
        if fr:
            shown = shown + [fr]
        thin = len(shown) <= THIN_MAX
        treason = thin_reason(u2, chk) if thin else None
        rec = {
            "setid": sid, "spl_version": ver, "status": "active", "first_seen": c.get("first_seen"),
            "last_seen": c.get("last_seen"), "in_scope": in_scope,
            # the brand told the FDA it stopped marketing every product on this label (the SPL's
            # marketing end date has passed); the label itself stays on DailyMed
            "marketing_ended_on": _mkt_end(sid, run_date),
            "excluded_reason": excluded,
            "category": c.get("category"), "name": name, "title": c.get("title"),
            "brand": polish_display((_nr or {}).get("brand") or (legacy.get(sid) or {}).get("b") or c.get("labeler") or ""), "labeler": c.get("labeler"),
            "spf": _spf_lower(sid, ver, art, c) or (art.get("spf") if art and art.get("readable") and (art.get("variants") or 1) == 1 and art.get("spf")
                    and not art.get("filing_text_verified_current") else None)
                   or c.get("spf") or (LABEL_CLAIMS.get(sid) or {}).get("spf") or title_spf(name, c.get("title"))
                   or (art.get("spf") if art and art.get("readable") else None),
            "dosage_form": c.get("dosage_form"), "ndc_product": c.get("ndc_product"),
            "broad_spectrum": (None if sid not in LABEL_CLAIMS else
                               # both on one label (a kit, or a label error): unknown
                               None if LABEL_CLAIMS[sid].get("aging_alert") and LABEL_CLAIMS[sid].get("broad_spectrum") else
                               False if LABEL_CLAIMS[sid].get("aging_alert") else
                               True if LABEL_CLAIMS[sid].get("broad_spectrum") else None),
            "dailymed_url": c.get("dailymed_url"), "effective_date": c.get("effective_date"),
            # a kit's other actives too (Obagi's hydroquinone 4%; 2026-10-25 final audit), with no %
            "actives": _dedupe_actives(acts + [dict(a, percent=None, percent_withheld="multi_product") for a in acts_all
                                               if multi and a["name"] not in {b["name"] for b in acts}]),
            # why strengths are not shown: several products in one filing, a filed amount that is
            # not w/w, or filed strengths that cannot give the printed SPF
            "actives_percent_withheld": ("multi_product" if multi else "not_w_w" if some_withheld
                                         else "implausible" if pct_withheld else None),
            "mineral_type": mineral_type(acts), "filter_type": ft,
            "mineral_pct": mp, "chemical_pct": cp,
            "is_mineral": ft not in ("chemical_only", "no_uv_filter"),
            "is_baby_kids": baby_kids_final(c, bdec)[0], "baby_kids_basis": baby_kids_final(c, bdec)[1],
            "inactives": shown, "inactive_source": "artwork" if art_list else (u2 or {}).get("i_src", "structured"),
            "kit_names_added": c.get("_kit_names_added") or 0,
            "full_list_names_added": c.get("_full_list_added") or 0,
            "full_list_replaced": bool(c.get("_full_list_replaced")),
            # how this label's data was checked against the package: A the artwork read twice by
            # independent readers who agreed; B read once and it matched the filed label text;
            # C the filed label text only (no readable artwork, or readers disagreed)
            "evidence_tier": ("A" if art and art.get("readable") and (art.get("variants") or 1) == 1 and (art.get("second_read") or (_cf and _cf.get("decision") == "confirmed" and _cf.get("sure"))) else
                              "B" if art and art.get("readable") else "C"),
            "artwork_list_withheld": "multi_product" if (art and art.get("use_list") and art.get("inactives") and multi) else (art or {}).get("list_withheld"),
            "inactives_filed_n": (u2 or {}).get("i_struct_n", 0), "inactives_printed_n": (u2 or {}).get("i_text_n", 0),
            "label_check": (chk or {}).get("status"), "label_check_date": (chk or {}).get("checked"),
            "label_check_stale": bool(L.stale(led, sid, ver)) and chk is None,
            "thin": thin, "thin_reason": treason,
            "flags": flags(eng, meta, shown, flag_struct, acts_all if multi else acts, organic, dict(c, _filed_all=list(struct or [])), thin, treason, twins),
            "filed_extras_dropped": extras_dropped or None,
            "multi_product": (n_products if n_products > 1 else "kit") if multi else None,
            "recalls": recalls.match(c, c.get("product_name") or name, acts=acts_all) if recalls.all else [],
            "recall_checked": bool(recalls.all),
            "formulation_hash": c.get("formulation_hash"),
            "fetch_status": c.get("fetch_status"),
        }
        if c.get("_actives_corrected"):
            rec["actives_corrected"] = c["_actives_corrected"]
        if _implausible_list:
            rec["inactives_withheld"] = "implausible_length"
        if _cf and _cf.get("broad_spectrum") is True and ((art or {}).get("broad_spectrum") is True
                                                            or (_t3 or {}).get("broad_spectrum") is True) and not rec.get("broad_spectrum"):
            rec["broad_spectrum"] = True       # two readers each read "Broad Spectrum" on the package front
        if c.get("_confirm_added"):
            rec["confirm_names_added"] = c["_confirm_added"]
        _agl = AGE_LIMIT.get(sid)
        _pfa = PKG_FACTS.get(sid) or {}
        if not (_agl and _agl[1] == str(ver)) and _pfa.get("age_limit") and str(_pfa.get("spl_version")) == str(ver):
            _agl = (_pfa["age_limit"], str(ver))     # printed on the package, read by two readers
        if str(_pfa.get("spl_version")) == str(ver):
            # the SPF two readers saw printed on the package where the filing's own fields disagree
            # (Australian Gold Instant Bronzer: package 50, name field 30; 2026-10-25 final audit)
            if isinstance(_pfa.get("spf"), int):
                rec["spf"] = _pfa["spf"]
            # strengths the package contradicts (Lanemay: front "ZINC OXIDE 20%", filing 5%): withheld,
            # never shown wrong
            if _pfa.get("withhold_percent"):
                rec["actives"] = [dict(a, percent=None) for a in rec.get("actives") or []]
                rec["actives_percent_withheld"] = "package_conflict"
        if not (_agl and _agl[1] == str(ver)) and (art or {}).get("age_limit") and (_cf or {}).get("age_limit"):
            # both package readers saw an age limit (the standard "under 6 months" is no limit)
            _agl = (art["age_limit"], str(ver)) if age_limit(art["age_limit"]) or not re.search(
                r"\b(?:6|six)\s*months?\b", art["age_limit"], re.I) else None
        if _agl and _agl[1] == str(ver) and not any(f[0] == "age_limit" for f in rec["flags"]):
            rec["flags"] = rec["flags"] + [["age_limit", [_agl[0]], meta.get("age_limit", {}).get("l", "age_limit")]]
        if c.get("_absent_removed"):
            rec["absent_names_removed"] = c["_absent_removed"]
        if c.get("_confirm_renamed"):
            rec["confirm_names_renamed"] = c["_confirm_renamed"]
        # Broad Spectrum and SPF 15+ as the record shows them: the alert-based warning, read from
        # a filing field the package contradicts, does not stand (Avasol; 2026-10-24 audit)
        # a second, blind read of "Broad Spectrum" where the claim rested on one read of the package
        # (data/corrections/bs_reads.jsonl, 2026-10-24): kept only when the second reader saw it too;
        # a disagreement or an unclear answer shows "not stated", never a claim
        _bsr = BS_READS.get(sid)
        if (_bsr and str(_bsr.get("spl_version")) == str(ver) and rec.get("broad_spectrum")
                and _bsr.get("broad_spectrum") is not True):
            rec["broad_spectrum"] = None
            rec["broad_spectrum_unconfirmed"] = True
        # one package read is "B" only while a second reader of the same version did not find the
        # images to show another product, another SPF or other actives; then it is "C" (2026-10-25)
        # a filed name printing another SPF than the one shown (OLITA "Baby Mineral Sunscreen, SPF 30",
        # package SPF 50 read three times; 2026-10-25 final audit): the conflicting number leaves the name
        _nm = rec.get("name") or ""
        _ns = [int(x) for x in re.findall(r"(?i)\bSPF\s*(\d{1,3})\b", _nm)]
        if isinstance(rec.get("spf"), (int, float)) and _ns and rec["spf"] not in _ns and not rec.get("spf_range") \
                and not rec.get("multi_product"):
            rec["name"] = re.sub(r"\s{2,}", " ", re.sub(r"(?i),?\s*\bSPF\s*\d{1,3}\b\+?", "", _nm)).strip(" ,-")
            rec["name_spf_removed"] = _ns
        # when the package was last read for this version (the first read or a confirming one)
        _rds = [x.get("read") for x in (art, _cf) if x and str(x.get("spl_version")) == str(ver) and x.get("read")]
        if _rds and rec.get("evidence_tier") in ("A", "B"):
            rec["package_read"] = max(_rds)
        if rec.get("evidence_tier") == "B" and _cf_disputed(sid, ver, rec):
            rec["evidence_tier"] = "C"
            rec["evidence_disputed"] = True
        if rec.get("broad_spectrum") and isinstance(rec.get("spf"), (int, float)) and rec["spf"] >= 15:
            rec["flags"] = [f for f in rec["flags"] if f[0] != "not_broad_spectrum"]
        # SPF 2-14 read from the package or the name (not the filing's field): the same warning
        if isinstance(rec.get("spf"), (int, float)) and 0 < rec["spf"] < 15 and not any(
                f[0] == "not_broad_spectrum" for f in rec["flags"]):
            rec["flags"] = rec["flags"] + [["not_broad_spectrum", [], meta.get("not_broad_spectrum", {}).get("l", "not_broad_spectrum")]]
        # a kit whose products print different SPFs (Kopari: mist 50, elixir 40, lip balm 30): the
        # lowest is shown, so no product is taken to protect more than it does
        if multi and _kr and str(_kr.get("spl_version")) == str(ver):
            _ks = sorted({p.get("spf") for p in _kr.get("products") or []
                          if p.get("is_sunscreen") is not False and isinstance(p.get("spf"), (int, float)) and p.get("spf") > 0})
            if len(_ks) > 1:
                rec["spf"], rec["spf_range"] = _ks[0], [_ks[0], _ks[-1]]
            # a kit with a mist or spray among its products (Supergoop's sets): the spray warning
            _sp = [p.get("name") for p in _kr.get("products") or [] if re.search(r"(?i)\b(mist|spray|aerosol)\b", p.get("name") or "")]
            if _sp and not any(f[0] == "spray_powder" for f in rec["flags"]):
                rec["flags"] = rec["flags"] + [["spray_powder", [], meta.get("spray_powder", {}).get("l", "spray_powder")]]
        if c.get("_actives_not_on_artwork") or c.get("_actives_from_artwork"):
            # the package's actives, read twice and agreeing, where the filing differs
            rec["actives_from_artwork"] = c.get("_actives_from_artwork") or []
            rec["actives_not_on_artwork"] = c.get("_actives_not_on_artwork") or []
            rec.setdefault("actives_corrected", "package artwork (two agreeing reads) differs from the filing")
        if ov:
            rec["scope_override"] = ov["why"]
        if fr:
            rec["inactives_added_from_label_text"] = [fr]
        if tidied:
            rec["inactives_tidied"] = True
        if n_syn:
            rec["filed_synonyms_dropped"] = n_syn
        if not recalls.all and (legacy.get(sid) or {}).get("r"):
            rec["recalls"] = [{"recall_number": None, "status": "matched", "matched_on": "v3.1_db",
                               "hazards": legacy[sid]["r"]}]
        rec["recalls"] = apply_recall_reviews(sid, rec["recalls"], rreviews)
        if sid in gone:
            rec.update(status="discontinued", discontinued_on=c["_delisted_on"], last_seen=c.get("last_seen"),
                       note="no longer on FDA DailyMed; last full read kept")
        out[sid] = rec
    # labels that left DailyMed: keep them, marked discontinued
    for sid, r in prev.items():
        if sid not in out:
            out[sid] = dict(r, status="discontinued", discontinued_on=r.get("discontinued_on") or run_date)
    seedp = os.path.join(ROOT, "data/reference/discontinued_seed_2026-10-19.json")
    seed = json.load(open(seedp, encoding="utf-8"))["labels"] if os.path.exists(seedp) else {}
    for sid, lp in legacy.items():
        if sid not in out:
            out[sid] = dict(seed.get(sid) or {"thin": False})
            out[sid].update({"setid": sid, "status": "discontinued", "discontinued_on": "2026-10-19", "in_scope": True,
                        "excluded_reason": None, "name": lp["n"], "brand": lp["b"], "spf": lp["s"],
                        "mineral_type": lp["m"], "actives": [{"name": z[0], "percent": z[1]} for z in lp["z"]],
                        "filter_type": None, "is_mineral": lp["m"] != "none",
                        "recalls": [{"recall_number": None, "status": "matched", "matched_on": "v3.1_db",
                                     "hazards": lp["r"]}] if lp.get("r") else [],
                        "note": "in the 2026-10-19 site db, no longer on DailyMed; last verified record kept"})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-date", default=datetime.date.today().isoformat())
    a = ap.parse_args()
    out = build(a.run_date)
    os.makedirs(os.path.dirname(MASTER), exist_ok=True)
    with open(MASTER, "w", encoding="utf-8") as f:
        for sid in sorted(out):
            f.write(json.dumps(out[sid], ensure_ascii=False, separators=(",", ":")) + "\n")
    c = collections.Counter()
    for r in out.values():
        if r.get("in_scope"):
            c["in_scope"] += 1
            c["status:" + r["status"]] += 1
            c["mineral"] += bool(r.get("is_mineral"))
            c["baby_kids"] += bool(r.get("is_baby_kids"))
    print(f"wrote {len(out)} labels -> {MASTER}", dict(c))


if __name__ == "__main__":
    main()

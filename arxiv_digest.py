#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
arxiv_digest.py — daily arXiv listing → keyword pre-filter → your final pick → per-date email digest

Commands
  fetch    fetch an arXiv listing, score it and pick candidates (today: RSS, past dates: -d / --week, file: -f)
  review   go through candidates one by one (y/n; l = title list view) or as a numbered list and decide what to keep
  show     list one date's papers by score (read-only)
  add      add a paper that was not in a listing by its arXiv ID (marked 'keep')
  rescore  recompute scores with the current config
  remove   delete a date that was stored by mistake (moved to trash)
  status   progress per date
  config   which scoring config each date used, and how it differs
  digest   group kept papers by date into an email body (.md / .html / .eml)
  send     send the digest via SMTP (preview and confirmation first)
  setup-mail  set up the email account once: addresses, password, and a test login

Standard library only (Python 3.11+), no third-party packages. See README.md for usage.
"""
from __future__ import annotations

import argparse
import datetime as dt
import email
import email.policy
import email.utils
import getpass
import hashlib
import html
import json
import math
from collections import Counter
import os
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import textwrap
import time
import unicodedata
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None

USER_AGENT = "arxiv-digest/1.0 (personal reading-list script)"
WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
ID_RE = re.compile(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?")
ATOM = "{http://www.w3.org/2005/Atom}"

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

_TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def bold(s: str) -> str:
    return f"\033[1m{s}\033[0m" if _TTY else s


def dim(s: str) -> str:
    return f"\033[2m{s}\033[0m" if _TTY else s


def hl(s: str) -> str:
    return f"\033[33;1m{s}\033[0m" if _TTY else s


def cyan(s: str) -> str:
    return f"\033[36m{s}\033[0m" if _TTY else s


def green(s: str) -> str:
    return f"\033[32m{s}\033[0m" if _TTY else s


def red(s: str) -> str:
    return f"\033[31m{s}\033[0m" if _TTY else s


# ───────────────────────────── config ─────────────────────────────

def find_config(arg: Path | None) -> Path:
    if arg:
        return arg
    env = os.environ.get("ARXIV_DIGEST_CONFIG")
    if env:
        return Path(env)
    here = Path("config.toml")
    if here.exists():
        return here
    return Path(__file__).resolve().parent / "config.toml"


def load_config(path: Path) -> dict:
    if tomllib is None:
        sys.exit("Reading TOML needs Python 3.11+ (or `pip install tomli`).")
    if not path.exists():
        sys.exit(f"Config file not found: {path}\n"
                 f"  Copy config.example.toml to config.toml and edit it.")
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    data_dir = Path(os.path.expanduser(cfg.get("data_dir", "arxiv_data")))
    if not data_dir.is_absolute():
        data_dir = path.resolve().parent / data_dir
    cfg["_data_dir"] = data_dir
    cfg["_path"] = str(path.resolve())
    return cfg


# ───────────────────── per-date scoring config record ─────────────────────
# Only the sections that affect scoring are snapshotted ([mail] and [review] are not).
SCORING_KEYS = ("filter", "keywords", "exclude", "authors")


def config_snapshot(cfg: dict) -> dict:
    return {k: cfg.get(k, {}) for k in SCORING_KEYS}


def snapshot_id(snap: dict) -> str:
    raw = json.dumps(snap, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:8]


def snapshot_path(cfg, cid: str) -> Path:
    return cfg["_data_dir"] / "configs" / f"{cid}.json"


def load_snapshot(cfg, cid: str) -> dict | None:
    p = snapshot_path(cfg, cid)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def record_config(cfg: dict, day: dict, action: str) -> str:
    """Save the current config as a snapshot (only if new) and record it on the given day."""
    snap = config_snapshot(cfg)
    cid = snapshot_id(snap)
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    p = snapshot_path(cfg, cid)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"id": cid, "created": now, "source": cfg.get("_path", ""),
                                 "config": snap}, ensure_ascii=False, indent=1), encoding="utf-8")
    day["config"] = cid
    day.setdefault("history", []).append({"at": now, "action": action, "config": cid})
    return cid


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def term_pattern(term: str) -> re.Pattern:
    """Keyword → regex. 'galax' matches galaxy/galaxies, 'dwarf galax' also matches dwarf-galaxy.
    Terms starting with 're:' are used as regular expressions as-is (case-sensitive)."""
    if term.startswith("re:"):
        return re.compile(term[3:])
    parts = [re.escape(p) for p in strip_accents(term).split()]
    return re.compile(r"(?<![A-Za-z0-9])" + r"[\s\-]+".join(parts), re.I)


def build_rules(cfg: dict) -> dict:
    f = cfg.get("filter", {})

    def terms(section):
        return [(t, float(w), term_pattern(t)) for t, w in cfg.get(section, {}).items()]

    authors = [(n, float(w),
                re.compile(r"(?<![A-Za-z])" + re.escape(strip_accents(n)) + r"(?![A-Za-z])", re.I))
               for n, w in cfg.get("authors", {}).items()]
    return {
        "keywords": terms("keywords"),
        "exclude": terms("exclude"),
        "authors": authors,
        "title_weight": float(f.get("title_weight", 2.0)),
        "threshold": float(f.get("threshold", 3.0)),
    }


def score_paper(p: dict, rules: dict) -> tuple[float, list[str]]:
    title = strip_accents(p["title"])
    abstract = strip_accents(p.get("abstract", ""))
    authors = strip_accents("; ".join(p.get("authors", [])))
    score, hits = 0.0, []
    for term, w, pat in rules["keywords"]:
        if pat.search(title):
            score += w * rules["title_weight"]
            hits.append(term + "*")          # * = found in the title
        elif pat.search(abstract):
            score += w
            hits.append(term)
    for term, w, pat in rules["exclude"]:
        if pat.search(title) or pat.search(abstract):
            score -= w
            hits.append("-" + term)
    for name, w, pat in rules["authors"]:
        if pat.search(authors):
            score += w
            hits.append("@" + name)
    return round(score, 2), hits


# ─────────────────────────── text cleanup ───────────────────────────

_ACCENTS = {"'": "\u0301", "`": "\u0300", '"': "\u0308", "^": "\u0302", "~": "\u0303",
            "=": "\u0304", ".": "\u0307", "c": "\u0327", "v": "\u030c", "u": "\u0306",
            "H": "\u030b", "k": "\u0328", "r": "\u030a"}
_SPECIAL = {"o": "ø", "O": "Ø", "l": "ł", "L": "Ł", "ss": "ß", "aa": "å", "AA": "Å",
            "ae": "æ", "AE": "Æ", "oe": "œ", "OE": "Œ", "i": "ı"}
_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "phi": "φ", "varphi": "φ",
    "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ",
    "Lambda": "Λ", "Sigma": "Σ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    "sim": "~", "simeq": "≃", "approx": "≈", "lesssim": "≲", "gtrsim": "≳", "leq": "≤",
    "le": "≤", "geq": "≥", "ge": "≥", "times": "×", "pm": "±", "odot": "⊙", "sun": "☉",
    "infty": "∞", "prime": "′", "circ": "°", "deg": "°", "rightarrow": "→", "to": "→",
    "propto": "∝", "cdot": "·", "ell": "ℓ", "AA": "Å", "langle": "⟨", "rangle": "⟩",
}
_SUP = str.maketrans("0123456789+-−", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻")
_SUB = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")


def clean_tex(s: str) -> str:
    """Turn common LaTeX in titles/authors into readable Unicode: H$\\alpha$ → Hα, Mi\\'ci\\'c → Mićić."""
    if not s:
        return ""
    s = re.sub(r"\s+", " ", s)

    def acc(m):
        ch = {"\\i": "i", "\\j": "j"}.get(m.group(2), m.group(2))
        return unicodedata.normalize("NFC", ch + _ACCENTS[m.group(1)])

    s = re.sub(r"\{\\(['`\"^~=.])\s*\{?(\\[ij]|[A-Za-z])\}?\}", acc, s)
    s = re.sub(r"\\(['`\"^~=.])\s*\{?(\\[ij]|[A-Za-z])\}?", acc, s)
    s = re.sub(r"\\([cvuHkr])\{(\\[ij]|[A-Za-z])\}", acc, s)
    s = re.sub(r"\\([cvuHkr])\s+([A-Za-z])", acc, s)
    s = re.sub(r"\\(ss|aa|AA|ae|AE|oe|OE|o|O|l|L|i)(?![A-Za-z])\s?",
               lambda m: _SPECIAL[m.group(1)], s)
    s = re.sub(r"\\(?:mathrm|textrm|rm|mathit|textit|it|mathbf|textbf|bf|boldsymbol|emph|"
               r"text|mathcal|mathsf|textsc|operatorname)(?![A-Za-z])\s*", "", s)
    s = re.sub(r"\\([%&_#$])", r"\1", s)
    s = re.sub(r"\\[,;:! ]", " ", s)
    s = re.sub(r"\\([A-Za-z]+)", lambda m: _SYMBOLS.get(m.group(1), m.group(0)), s)
    s = s.replace("$", "")
    s = re.sub(r"\^\{?([0-9+\-−]+)\}?", lambda m: m.group(1).translate(_SUP), s)
    s = re.sub(r"_\{?([0-9]+)\}?", lambda m: m.group(1).translate(_SUB), s)
    s = re.sub(r"_(?=[{\w⊙☉])", "", s)
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", s).strip()


# Only real HTML tags: "$5 < z < 30$ ... $z>8$" in an abstract is maths, not a tag.
_TAG_RE = re.compile(
    r"<!--.*?-->|</?(?:a|abbr|b|blockquote|br|code|dd|div|dl|dt|em|h[1-6]|hr|i|img|input|label|li|math|ol|p|pre|"
    r"small|span|strong|sub|sup|svg|table|tbody|td|th|tr|tt|u|ul)"
    r"(?:\s+[\w:-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'<>]+))*\s*/?>", re.S | re.I)


def plain(s: str) -> str:
    """Strip HTML tags/entities and normalise whitespace."""
    s = _TAG_RE.sub(" ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


_PARTICLES = {"van", "von", "der", "den", "de", "del", "della", "di", "da", "dos", "das",
              "du", "le", "la", "ter", "ten", "el", "al", "bin", "zu", "st."}


def split_authors(s: str, tex: bool = True) -> list[str]:
    s = clean_tex(s) if tex else plain(s)
    s = re.sub(r"\s*\(\(\d+\).*$", "", s, flags=re.S)        # trailing affiliation list ((1) Univ ..., (2) ...)
    s = re.sub(r"\s*\(\d+(?:\s*,\s*\d+)*\)", "", s)          # (1), (1,2)
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", s)
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p.strip()]


def last_name(full: str) -> str:
    full = re.sub(r"\s*\(.*?\)", "", full).strip()
    low = full.lower()
    if "collaboration" in low or low.endswith(" team") or low.endswith(" consortium"):
        return full
    if "," in full:                                   # "Last, First" form
        return full.split(",")[0].strip()
    toks = full.split()
    if len(toks) > 1 and toks[-1].rstrip(".").lower() in {"jr", "sr", "ii", "iii", "iv"}:
        toks = toks[:-1]
    if not toks:
        return full
    i = len(toks) - 1
    while i > 1 and toks[i - 1] in _PARTICLES:       # van der Berg, de Jong ...
        i -= 1
    return " ".join(toks[i:])


def fmt_authors(authors: list[str]) -> str:
    names = [last_name(a) for a in authors if a.strip()]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} & {names[1]}"
    return f"{names[0]} et al."


# ───────────────────────────── input parsing ─────────────────────────────

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def parse_rss(data: bytes, tex: bool) -> tuple[list[dict], dt.date | None]:
    """RSS from rss.arxiv.org (2024+ format; the older format mostly works too)."""
    root = ET.fromstring(data)
    papers, dates = [], []
    for item in root.iter():
        if _local(item.tag) != "item":
            continue
        fields, cats = {}, []
        for ch in item:
            name = _local(ch.tag)
            if name == "category":
                cats.append((ch.text or "").strip())
            else:
                fields[name] = (ch.text or "").strip()
        desc = fields.get("description", "")
        m = ID_RE.search(fields.get("guid", "")) or ID_RE.search(desc) or ID_RE.search(fields.get("link", ""))
        if not m:
            continue
        version = m.group(2)
        if not version:
            vm = re.search(re.escape(m.group(1)) + r"(v\d+)", desc)
            version = vm.group(1) if vm else "v1"
        atype = fields.get("announce_type")
        if not atype:
            am = re.search(r"Announce Type:\s*([\w\-]+)", desc)
            atype = am.group(1) if am else "new"
        abstract = re.split(r"Abstract:\s*", desc, maxsplit=1)[-1]
        title = re.sub(r"\s*\(arXiv:[^)]*\)\s*$", "", plain(fields.get("title", "")))
        creator = fields.get("creator", "")
        if fields.get("pubDate"):
            try:
                dates.append(email.utils.parsedate_to_datetime(fields["pubDate"]).date())
            except Exception:
                pass
        papers.append({
            "id": m.group(1), "version": version,
            "title": clean_tex(title) if tex else title,
            "authors": split_authors(plain(creator), tex),
            "abstract": plain(abstract),
            "categories": cats, "announce_type": atype.lower(),
        })
    date = max(set(dates), key=dates.count) if dates else None
    return papers, date


def parse_mail_digest(text: str, tex: bool) -> list[dict]:
    """The daily arXiv mailing-list email, saved as text."""
    text = text.replace("\r\n", "\n")
    papers = []
    for block in re.split(r"\n-{30,}\n", text):
        m = re.search(r"^arXiv:(\S+)(.*)$", block, re.M)
        if not m:
            continue
        idm = ID_RE.search(m.group(1))
        if not idm:
            continue
        after = block[m.end():]
        parts = re.split(r"^\\\\\s*$", after, maxsplit=1, flags=re.M)
        header = parts[0]
        abstract = re.split(r"^\\\\ \(", parts[1], flags=re.M)[0] if len(parts) > 1 else ""
        fields, key = {}, None
        for line in header.split("\n"):
            hm = re.match(r"^([A-Za-z][A-Za-z\- ()0-9]*):\s?(.*)$", line)
            if hm and not line[:1].isspace():
                key = hm.group(1).strip()
                fields[key] = hm.group(2).strip()
            elif key and line.strip():
                fields[key] += " " + line.strip()
        revised = [k for k in fields if k.startswith("Date (revised")]
        replaced = bool(revised) or "replaced with revised version" in block
        cross = "cross-list" in m.group(2)
        version = idm.group(2) or "v1"
        if revised:
            vm = re.search(r"v\d+", revised[-1])
            version = vm.group(0) if vm else version
        atype = ("replace-cross" if cross else "replace") if replaced else ("cross" if cross else "new")
        title = fields.get("Title", "")
        papers.append({
            "id": idm.group(1), "version": version,
            "title": clean_tex(title) if tex else re.sub(r"\s+", " ", title).strip(),
            "authors": split_authors(fields.get("Authors", ""), tex),
            "abstract": re.sub(r"\s+", " ", abstract).strip(),
            "categories": fields.get("Categories", "").split(),
            "announce_type": atype,
        })
    return papers


def parse_file(path: Path, tex: bool) -> tuple[list[dict], dt.date | None]:
    raw = path.read_bytes()
    head = raw[:2000].lstrip()
    if head.startswith(b"<?xml") or b"<rss" in head or b"<feed" in head:
        if b"<feed" in head and b"<rss" not in head:
            return parse_atom(raw, tex), None
        return parse_rss(raw, tex)
    text = raw.decode("utf-8", errors="replace")
    # if saved as a raw .eml, extract the plain-text body
    if re.search(r"^(Content-Type|Received|Return-Path|MIME-Version):", text[:5000], re.M | re.I):
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        body = msg.get_body(preferencelist=("plain",))
        if body is not None:
            text = body.get_content()
    papers = parse_mail_digest(text, tex)
    if not papers:
        sys.exit(f"No papers found in {path}. (Supported: arXiv RSS/Atom XML, arXiv mailing text/.eml)")
    return papers, None


def parse_atom(data: bytes, tex: bool) -> list[dict]:
    """export.arxiv.org API response (Atom)."""
    root = ET.fromstring(data)
    papers = []
    for e in root.findall(f"{ATOM}entry"):
        m = ID_RE.search(e.findtext(f"{ATOM}id", ""))
        if not m:
            continue
        title = re.sub(r"\s+", " ", e.findtext(f"{ATOM}title", "")).strip()
        authors = [re.sub(r"\s+", " ", a.findtext(f"{ATOM}name", "")).strip()
                   for a in e.findall(f"{ATOM}author")]
        papers.append({
            "id": m.group(1), "version": m.group(2) or "v1",
            "title": clean_tex(title) if tex else title,
            "authors": [clean_tex(a) if tex else a for a in authors],
            "abstract": re.sub(r"\s+", " ", e.findtext(f"{ATOM}summary", "")).strip(),
            "categories": [c.get("term", "") for c in e.findall(f"{ATOM}category")],
            "announce_type": "manual",
        })
    return papers


# ───────────────────────────── storage ─────────────────────────────

def parse_date(s: str | None) -> dt.date:
    today = dt.date.today()
    if not s or s == "today":
        return today
    if s == "yesterday":
        return today - dt.timedelta(days=1)
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%m/%d", "%m-%d"):
        try:
            if "%Y" in fmt:
                return dt.datetime.strptime(s, fmt).date()
            return dt.datetime.strptime(f"{today.year}/{s}", "%Y/" + fmt).date()
        except ValueError:
            pass
    sys.exit(f"Unrecognised date: {s}  (e.g. 2026-10-26, 10/26, today, yesterday)")


def day_path(cfg, d: dt.date) -> Path:
    return cfg["_data_dir"] / "days" / f"{d.isoformat()}.json"


def load_day(cfg, d: dt.date) -> dict:
    p = day_path(cfg, d)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"date": d.isoformat(), "papers": []}


def save_day(cfg, day: dict) -> None:
    p = day_path(cfg, dt.date.fromisoformat(day["date"]))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(day, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def all_days(cfg) -> list[dt.date]:
    d = cfg["_data_dir"] / "days"
    if not d.exists():
        return []
    out = []
    for f in d.glob("*.json"):
        try:
            out.append(dt.date.fromisoformat(f.stem))
        except ValueError:
            pass
    return sorted(out)


def merge_papers(day: dict, new: list[dict], rules: dict, force_status: str | None = None) -> int:
    existing = {p["id"]: p for p in day["papers"]}
    added = 0
    for p in new:
        p["score"], p["hits"] = score_paper(p, rules)
        auto = "candidate" if p["score"] >= rules["threshold"] else "low"
        if p["id"] in existing:
            old = existing[p["id"]]
            prev = old.get("status")
            old.update({k: v for k, v in p.items() if k not in ("status", "sent")})
            old["status"] = force_status or (prev if prev in ("keep", "drop") else auto)
        else:
            p["status"] = force_status or auto
            day["papers"].append(p)
            added += 1
    day["papers"].sort(key=lambda p: p["id"])
    return added


def abs_url(p):
    return f"https://arxiv.org/abs/{p['id']}{p.get('version', '')}"


def pdf_url(p):
    return f"https://arxiv.org/pdf/{p['id']}{p.get('version', '')}"


def date_label(d: dt.date) -> str:
    return f"{d.month:02d}/{d.day:02d}/{WEEKDAYS[d.weekday()]}"


# ───────────────────────────── commands: fetch / add / rescore ─────────────────────────────

LIST_BASE = "https://arxiv.org"
API_BASE = "https://export.arxiv.org/api/query"
REQUEST_GAP = 3.0          # seconds between requests to arXiv (as arXiv asks)
_last_request = [0.0]


def polite_get(url: str) -> bytes:
    wait = REQUEST_GAP - (time.monotonic() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    try:
        return http_get(url)
    finally:
        _last_request[0] = time.monotonic()


_DAY_RE = re.compile(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+(\d{1,2})\s+([A-Z][a-z]{2})[a-z]*\s+(\d{4})")


def find_date(text: str) -> dt.date | None:
    m = _DAY_RE.search(text)
    if not m:
        return None
    try:
        return dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y").date()
    except ValueError:
        return None


def parse_listing_html(page: str, tex: bool, default_date: dt.date | None = None):
    """arXiv listing page (/list/<cat>/pastweek, /catchup/...) → [(announcement date, paper)], warnings.
    Reads the <dt>/<dd> entries under each <h3> date heading. Abstracts only if the page has them."""
    results, warnings = [], []
    cur_date, sect = default_date, None
    for part in re.split(r"(<h3[^>]*>.*?</h3>)", page, flags=re.S | re.I):
        if re.match(r"<h3", part, re.I):
            head = plain(part)
            d = find_date(head)
            if d:
                cur_date = d
            low = head.lower()
            if "cross" in low:
                sect = "cross"
            elif "replac" in low:
                sect = "replace"
            elif "new submission" in low or d:
                sect = None
            m = re.search(r"showing (?:first )?(\d+) of (\d+)", low)
            if m and int(m.group(1)) < int(m.group(2)):
                warnings.append(f"'{head}' — only partly shown")
            continue
        for m in re.finditer(r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", part, re.S | re.I):
            dt_html, dd_html = m.groups()
            idm = re.search(r"/abs/([^\"'\s>?#]+)", dt_html)
            idm = ID_RE.search(idm.group(1)) if idm else None
            if not idm:
                continue
            dt_txt = plain(dt_html).lower()
            cross = "cross-list" in dt_txt or sect == "cross"
            repl = "replaced" in dt_txt or sect == "replace"
            atype = ("replace-cross" if cross else "replace") if repl else ("cross" if cross else "new")

            def div(cls):
                mm = re.search(r"<div[^>]*class=['\"][^'\"]*" + cls + r"[^'\"]*['\"][^>]*>(.*?)</div>",
                               dd_html, re.S | re.I)
                return mm.group(1) if mm else ""
            title = re.sub(r"^Title:\s*", "", plain(div("list-title")))
            au_html = div("list-authors")
            authors = [plain(a) for a in re.findall(r"<a[^>]*>(.*?)</a>", au_html, re.S)] \
                or split_authors(re.sub(r"^Authors?:\s*", "", plain(au_html)), tex)
            cats = re.findall(r"\(([a-z\-]+(?:\.[A-Za-z\-]+)?)\)", plain(div("list-subjects")))
            ab = re.search(r"<p[^>]*class=['\"][^'\"]*mathjax[^'\"]*['\"][^>]*>(.*?)</p>", dd_html, re.S | re.I)
            results.append((cur_date, {
                "id": idm.group(1), "version": idm.group(2) or "",
                "title": clean_tex(title) if tex else title,
                "authors": [clean_tex(a) if tex else a for a in authors],
                "abstract": plain(ab.group(1)) if ab else "",
                "categories": cats, "announce_type": atype,
            }))
    return results, warnings


def fill_from_api(papers: list[dict], tex: bool) -> int:
    """Fill title/authors/abstract from the arXiv API for papers whose listing has no abstract.
    Returns how many could not be filled."""
    need = [p for p in papers if not p.get("abstract")]
    got = {}
    for i in range(0, len(need), 100):
        ids = [p["id"] for p in need[i:i + 100]]
        url = API_BASE + "?" + urllib.parse.urlencode({"id_list": ",".join(ids), "max_results": len(ids)})
        print(dim(f"  fetching abstracts (arXiv API) {i + 1}–{i + len(ids)} / {len(need)}"))
        try:
            for q in parse_atom(polite_get(url), tex):
                got[q["id"]] = q
        except Exception as e:
            print(dim(f"  API request failed: {e}"))
    for p in need:
        q = got.get(p["id"])
        if q:
            p["abstract"] = q["abstract"]
            p["title"] = q["title"] or p["title"]
            p["authors"] = q["authors"] or p["authors"]
            if not p["categories"]:
                p["categories"] = q["categories"]
            if not p.get("version"):
                p["version"] = "v1" if p["announce_type"] == "new" else q["version"]
    for p in papers:
        p["version"] = p.get("version") or "v1"
    return sum(1 for p in need if p["id"] not in got)


def fetch_pastweek(cats: list[str], tex: bool) -> dict[dt.date, list[dict]]:
    """Past-week listing (5 announcement days), fetched per category and merged by date."""
    by_date: dict[dt.date, dict[str, dict]] = {}
    for c in cats:
        url = f"{LIST_BASE}/list/{c}/pastweek?skip=0&show=2000"
        print(dim(f"fetching: {url}"))
        try:
            page = polite_get(url).decode("utf-8", errors="replace")
        except Exception as e:
            sys.exit(f"Could not fetch the listing page: {e}")
        rows, warns = parse_listing_html(page, tex)
        for w in warns:
            print(dim("  ※ " + w))
        for d, p in rows:
            if d is None:
                continue
            slot = by_date.setdefault(d, {})
            old = slot.get(p["id"])
            if old is None or (old["announce_type"] != "new" and p["announce_type"] == "new"):
                slot[p["id"]] = p
    return {d: list(v.values()) for d, v in sorted(by_date.items())}


def fetch_catchup(cats: list[str], d: dt.date, tex: bool) -> tuple[list[dict], list[dt.date]]:
    """Dates older than a week: read that day's announcements from the arXiv catchup page.
    Returns (papers of that day, other dates found on the page)."""
    found: dict[str, dict] = {}
    other_dates: set[dt.date] = set()
    for c in cats:
        url = f"{LIST_BASE}/catchup/{c}/{d.isoformat()}?abs=True"
        print(dim(f"fetching: {url}"))
        try:
            page = polite_get(url).decode("utf-8", errors="replace")
        except Exception as e:
            sys.exit(f"Could not fetch the catchup page: {e}\n"
                     f"  arXiv may not serve dates that old. "
                     f"If you have that day's arXiv mailing, pass it with -f.")
        # default to the date in the page heading, else the requested date
        top = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S | re.I)
        page_date = find_date(plain(top.group(1))) if top else None
        rows, warns = parse_listing_html(page, tex, default_date=page_date or d)
        for w in warns:
            print(dim("  ※ " + w))
        for rd, p in rows:
            if rd == d:
                old = found.get(p["id"])
                if old is None or (old["announce_type"] != "new" and p["announce_type"] == "new"):
                    found[p["id"]] = p
            elif rd:
                other_dates.add(rd)
    return list(found.values()), sorted(other_dates)


def allowed_types(f: dict) -> set[str]:
    allowed = {"new"}
    if f.get("include_cross_lists", True):
        allowed.add("cross")
    if f.get("include_replacements", False):
        allowed.add("replace")
        if f.get("include_cross_lists", True):
            allowed.add("replace-cross")
    return allowed


def warn_duplicate_day(cfg, d: dt.date, papers: list[dict]) -> None:
    """Warn if most of the incoming listing (new entries) is already stored under another date within a week."""
    ids = {p["id"] for p in papers if p["announce_type"] == "new"}
    if len(ids) < 3:
        return
    for other in all_days(cfg):
        if other == d or abs((other - d).days) > 7:
            continue
        theirs = {p["id"] for p in load_day(cfg, other)["papers"]}
        overlap = len(ids & theirs) / len(ids)
        if overlap >= 0.5:
            print(hl(f"※ {overlap:.0%} of this listing is already stored under {date_label(other)}. "
                     f"Check whether the date is wrong (to delete a wrong date: remove -d DATE)."))


def ingest_day(cfg, rules, d: dt.date, papers: list[dict], n_all: int, args, source: str) -> None:
    """Store and score one day's listing and print a summary."""
    day = load_day(cfg, d)
    if args.reset and day["papers"]:
        n_dec = sum(p["status"] in ("keep", "drop") for p in day["papers"])
        n_sent = sum(bool(p.get("sent")) for p in day["papers"])
        msg = f"{date_label(d)}: deleting {len(day['papers'])} stored papers ({n_dec} decided"
        msg += f", {n_sent} marked sent" if n_sent else ""
        print(msg + ") and starting over.")
        day = {"date": d.isoformat(), "papers": [], "history": day.get("history", [])}
    warn_duplicate_day(cfg, d, papers)
    added = merge_papers(day, papers, rules)
    action = "fetch" + (" --reset" if args.reset else "") + f" [{source}]"
    cid = record_config(cfg, day, action)
    save_day(cfg, day)

    cands = sorted((p for p in day["papers"] if p["status"] == "candidate"), key=lambda p: -p["score"])
    print(f"{bold(date_label(d))}  ({d.isoformat()}, {source})  read {n_all} → in scope {len(papers)}"
          f" (newly stored {added}) → candidates {bold(str(len(cands)))}  "
          f"[threshold {rules['threshold']:g}, config {cid}]")
    for p in cands:
        print(f"  {p['score']:>5g}  {p['title']} ({fmt_authors(p['authors'])})")
        print(dim(f"         {', '.join(p['hits'])}"))


def cmd_fetch(args, cfg):
    rules = build_rules(cfg)
    f = cfg.get("filter", {})
    tex = f.get("clean_latex", True)
    cats = [c.strip() for c in (args.cats.split(",") if args.cats else f.get("categories", ["astro-ph.GA"]))]
    allowed = allowed_types(f)
    want = parse_date(args.date) if args.date else None
    jobs: list[tuple[dt.date, list[dict], str]] = []      # (date, papers, source)

    if args.file:
        papers, hint = parse_file(Path(args.file), tex)
        jobs.append((want or hint or dt.date.today(), papers, Path(args.file).name))
    elif args.week:
        days = fetch_pastweek(cats, tex)
        if want:
            days = {k: v for k, v in days.items() if k == want}
        if not days:
            sys.exit("That date is not in the past-week listing." if want
                     else "The past-week listing is empty.")
        jobs += [(k, v, "pastweek") for k, v in days.items()]
    else:
        # 1) today's RSS  2) past-week listing if the date differs from the RSS  3) catchup if older
        url = "https://rss.arxiv.org/rss/" + "+".join(cats)
        print(dim(f"fetching: {url}"))
        try:
            papers, hint = parse_rss(polite_get(url), tex)
        except Exception as e:
            sys.exit(f"Could not fetch the arXiv RSS: {e}")
        if want is None or want == hint:
            jobs.append((hint or dt.date.today(), papers, "rss"))
        else:
            days = fetch_pastweek(cats, tex)
            if want in days:
                jobs.append((want, days[want], "pastweek"))
            elif days and want > min(days):
                msg = (f"arXiv has no listing for {date_label(want)} "
                       f"(weekend/holiday, or today's listing is not out yet — the RSS switches at midnight US Eastern). "
                       f"Recent announcement days: {', '.join(date_label(x) for x in sorted(days, reverse=True))}")
                stored = load_day(cfg, want)["papers"]
                if stored:
                    msg += (f"\n  ※ {len(stored)} papers are stored under {date_label(want)}. If they were stored by mistake:"
                            f"\n     python {Path(sys.argv[0]).name} remove -d {want.isoformat()}")
                sys.exit(msg)
            else:
                papers, others = fetch_catchup(cats, want, tex)
                if not papers:
                    hint_txt = (f" Dates on the page: {', '.join(date_label(x) for x in others[:5])}"
                                if others else "")
                    sys.exit(f"No listing found for {date_label(want)} (weekend/holiday, "
                             f"or arXiv does not serve that date).{hint_txt}\n"
                             f"  If you have that day's arXiv mailing, pass it with -f.")
                jobs.append((want, papers, "catchup"))

    for d, papers, source in jobs:
        n_all = len(papers)
        papers = [p for p in papers if p["announce_type"] in allowed]
        if not papers:
            print(f"{date_label(d)}: no papers in scope (arXiv does not announce on weekends/holidays).")
            continue
        if source in ("pastweek", "catchup"):
            missing = fill_from_api(papers, tex)
            if missing:
                print(dim(f"  ※ no abstract from the API for {missing} papers; they are scored on title/authors only."))
        ingest_day(cfg, rules, d, papers, n_all, args, source)
    if jobs:
        print(dim(f"\nnext: python {Path(sys.argv[0]).name} review"))


def cmd_add(args, cfg):
    rules = build_rules(cfg)
    tex = cfg.get("filter", {}).get("clean_latex", True)
    ids = []
    for s in args.ids:
        m = ID_RE.search(s)
        if not m:
            sys.exit(f"Not an arXiv ID: {s}")
        ids.append(m.group(0))
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"id_list": ",".join(ids), "max_results": len(ids)})
    try:
        papers = parse_atom(http_get(url), tex)
    except Exception as e:
        sys.exit(f"arXiv API lookup failed: {e}")
    if not papers:
        sys.exit("No paper found for that ID.")
    d = parse_date(args.date)
    day = load_day(cfg, d)
    merge_papers(day, papers, rules, force_status="keep")
    record_config(cfg, day, "add " + " ".join(ids))
    save_day(cfg, day)
    for p in papers:
        print(f"added as kept [{date_label(d)}]: {p['title']} ({fmt_authors(p['authors'])})")


def cmd_rescore(args, cfg):
    """Recompute every paper's score with the current config.
    Default: keep/drop decisions stay; only undecided papers are re-split into candidate/below.
    --reset-decisions: also clear keep/drop and re-split everything by the new scores."""
    rules = build_rules(cfg)
    dates = [parse_date(args.date)] if args.date else all_days(cfg)
    if args.reset_decisions:
        n_dec = n_sent = 0
        for d in dates:
            for p in load_day(cfg, d)["papers"]:
                if p["status"] in ("keep", "drop"):
                    n_dec += 1
                    n_sent += bool(p.get("sent"))
        if n_dec == 0:
            print("No keep/drop decisions to clear; recomputing scores only.")
        else:
            span = date_label(dates[0]) if len(dates) == 1 else f"{len(dates)} days"
            print(f"Clearing {n_dec} keep/drop decisions for {span} and re-splitting by the new scores."
                  + (f" ({n_sent} of them were already emailed — their sent marks are kept)" if n_sent else ""))
            if not args.yes:
                try:
                    ok = input("Continue? [y/N] ").strip().lower() == "y"
                except EOFError:
                    ok = False
                if not ok:
                    print("Nothing changed.")
                    return
    for d in dates:
        day = load_day(cfg, d)
        before = sum(p["status"] == "candidate" for p in day["papers"])
        for p in day["papers"]:
            p["score"], p["hits"] = score_paper(p, rules)
            if args.reset_decisions or p["status"] in ("candidate", "low"):
                p["status"] = "candidate" if p["score"] >= rules["threshold"] else "low"
        old = day.get("config", "-")
        cid = record_config(cfg, day, "rescore" + (" --reset-decisions" if args.reset_decisions else ""))
        save_day(cfg, day)
        after = sum(p["status"] == "candidate" for p in day["papers"])
        kept = sum(p["status"] == "keep" for p in day["papers"])
        dropped = sum(p["status"] == "drop" for p in day["papers"])
        print(f"{date_label(d)}  candidates {before} → {after}   (kept {kept}, dropped {dropped})   config {old} → {cid}")


def cmd_remove(args, cfg):
    """Delete a date stored by mistake. The file is moved to arxiv_data/trash/ so it can be restored."""
    d = parse_date(args.date)
    path = day_path(cfg, d)
    if not path.exists():
        print(f"{date_label(d)}: nothing stored.")
        return
    ps = load_day(cfg, d)["papers"]
    n_keep = sum(p["status"] == "keep" for p in ps)
    n_drop = sum(p["status"] == "drop" for p in ps)
    n_sent = sum(bool(p.get("sent")) for p in ps)
    print(f"{date_label(d)} ({d.isoformat()}): {len(ps)} papers (kept {n_keep}, dropped {n_drop}, marked sent {n_sent})")
    if not args.yes:
        try:
            ok = input("Delete this date's data? [y/N] ").strip().lower() == "y"
        except EOFError:
            ok = False
        if not ok:
            print("Not deleted.")
            return
    trash = cfg["_data_dir"] / "trash"
    trash.mkdir(parents=True, exist_ok=True)
    dest = trash / f"{d.isoformat()}_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.replace(dest)
    print(f"Deleted. (To restore, move {dest} back to {path})")


# ───────────────────────────── command: review ─────────────────────────────

# ── automatic key phrases: TF-IDF against all stored papers ──
_STOP = set("""
a an the and or of in on at to for from by with as is are was were be been being this that these those it its
we our us they their them which who whom whose what when where how than then there here such into onto over under
between among within without via per both each either neither not no nor only also however thus therefore hence
while whereas although though because since if so can could may might will would should must shall do does did
done has have had having find finds found show shows shown showing present presents presented study studies studied
use uses used using result results resulting based new two three four one first second third paper work here well
most more less much many several various different same other others further recent recently large larger largest
small smaller high higher highest low lower lowest suggest suggests suggesting indicate indicates indicating
consistent compared order provide provides providing allow allows significant significantly respectively al etc
data model models observed observation observations measure measured measurement measurements analysis method
methods approach investigate investigated explore explored examine examined report reported find finding findings
total range ranges value values case cases effect effects role roles evidence properties property sample samples
time times due along around across up down out about above below toward towards among upon each per still yet even
""".split())


class AutoKeys:
    """Pick 1–3 word phrases that are frequent in this abstract but rare in other stored papers."""

    def __init__(self, docs: list[str]):
        self.n = len(docs)
        self.df = Counter()
        for t in docs:
            self.df.update(set(self.ngrams(t)))

    @staticmethod
    def ngrams(text: str) -> list[str]:
        text = re.sub(r"\$[^$]*\$", " , ", text or "")
        text = re.sub(r"\\[A-Za-z]+", " ", text)
        out = []
        for clause in re.split(r"[.,;:!?()\[\]{}\"]", text):
            toks = []
            for t in re.findall(r"[A-Za-z][A-Za-z0-9]*(?:[-'][A-Za-z0-9]+)*|\S", clause):
                ok = (len(t) >= 3 or (len(t) == 2 and t.isupper())) and t.lower() not in _STOP \
                    and t[0].isalpha()
                toks.append(t.lower() if ok else None)
            for i in range(len(toks)):
                for k in (1, 2, 3):
                    g = toks[i:i + k]
                    if len(g) == k and all(g):
                        out.append(" ".join(g))
        return out

    @staticmethod
    def mask(text: str, skip: list) -> str:
        """Blank out spans matched by my keywords (to the end of the word) so their pieces are not picked."""
        spans = []
        for pat in skip:
            for m in pat.finditer(text):
                a, b = m.span()
                while b < len(text) and text[b].isalnum():
                    b += 1
                spans.append((a, b))
        for a, b in sorted(spans, reverse=True):
            text = text[:a] + " , " + text[b:]
        return text

    def top(self, p: dict, k: int, skip: list) -> list[str]:
        if k <= 0 or self.n == 0:
            return []
        title = self.mask(p.get("title", ""), skip)
        abstract = self.mask(p.get("abstract", ""), skip)
        tf = Counter(self.ngrams(abstract))
        for g in set(self.ngrams(title)):
            tf[g] += 2
        scored = []
        for g, c in tf.items():
            if c < 2:                                   # skip if it appears once and not in the title
                continue
            df = self.df.get(g, 0)
            if " " not in g and self.n >= 30 and df / self.n > 0.08:
                continue                                # common single words (galaxy, gas, simulation …)
            idf = math.log((self.n + 1) / (df + 1)) + 0.1
            scored.append((c * idf * (1.0, 1.7, 2.2)[g.count(" ")], g))
        chosen: list[str] = []
        for _, g in sorted(scored, reverse=True):
            w = set(g.split())
            if any(w & set(c.split()) for c in chosen):     # skip if it shares a word with a phrase already chosen
                continue
            chosen.append(g)
            if len(chosen) >= k:
                break
        # display each phrase as it appears in the text (original case)
        src = p.get("title", "") + " " + p.get("abstract", "")
        shown = []
        for g in chosen:
            m = phrase_pattern(g).search(src)
            shown.append(m.group(0) if m else g)
        return shown


def build_auto(cfg) -> AutoKeys | None:
    n = int(cfg.get("review", {}).get("auto_keywords", 5))
    if n <= 0:
        return None
    docs = [p.get("title", "") + " . " + p.get("abstract", "")
            for d in all_days(cfg) for p in load_day(cfg, d)["papers"]]
    ak = AutoKeys(docs)
    ak.k = n
    return ak


def phrase_pattern(g: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])" + r"[\s\-]+".join(re.escape(w) for w in g.split())
                      + r"(?![A-Za-z0-9])", re.I)


def highlight(text: str, rules: dict, base: str = "", extra: list | None = None) -> str:
    """Highlight my keywords in yellow and `extra` patterns in cyan.
    `base` is the surrounding style (e.g. bold), re-applied after each highlight
    (the \\033[0m that ends a highlight would otherwise turn it off too)."""
    if not _TTY:
        return text
    spans = []
    for _, _, pat in rules["keywords"]:
        for m in pat.finditer(text):
            a, b = m.span()
            while b < len(text) and text[b].isalnum():     # extend to the end of the word (galax → galaxies)
                b += 1
            spans.append((a, b, hl))
    for pat in extra or []:
        for m in pat.finditer(text):
            spans.append((*m.span(), cyan))
    # on overlap: earliest start wins; ties go to my keywords (yellow)
    spans.sort(key=lambda x: (x[0], x[2] is not hl, -x[1]))
    out, last = [], 0
    for a, b, style in spans:
        if a < last or a == b:
            continue
        out += [text[last:a], style(text[a:b]), base]
        last = b
    out.append(text[last:])
    return "".join(out)


def format_author_line(authors: list[str], rules: dict, shown: int = 8) -> str:
    """Author line: highlight watched authors; if one is beyond the first 8, append them."""
    def watched(name):
        plain_name = strip_accents(name)
        return any(pat.search(plain_name) for _, _, pat in rules["authors"])

    def fmt(i, name):
        if not watched(name):
            return name
        tag = f"{name} (author #{i + 1})" if i > 0 else name
        return hl(tag) if _TTY else f"[{tag}]"

    head = [fmt(i, a) for i, a in enumerate(authors[:shown])]
    line = ", ".join(head)
    if len(authors) > shown:
        line += f" +{len(authors) - shown} more"
        extra = [fmt(i, a) for i, a in enumerate(authors) if i >= shown and watched(a)]
        if extra:
            line += "  · watched: " + ", ".join(extra)
    return line


def show_paper(p, idx, total, rules, full=False):
    width = min(100, shutil.get_terminal_size((100, 20)).columns) - 2
    mark = {"keep": " [kept]", "drop": " [dropped]"}.get(p["status"], "")
    print()
    print(dim(f"[{idx}/{total}]") + f"  score {p['score']:g}{mark}  " + dim(", ".join(p.get("hits", []))))
    auto = rules.get("auto")
    terms = auto.top(p, auto.k, [pat for _, _, pat in rules["keywords"]]) if auto else []
    print(bold(highlight(p["title"], rules, base="\033[1m")))
    print(format_author_line(p["authors"], rules))
    print(dim(f"{p['id']}{p.get('version', '')} · {' '.join(p.get('categories', []))} · {p.get('announce_type', '')}"))
    if terms:
        print(cyan("key phrases: " + ", ".join(terms)))
    ab = p.get("abstract", "")
    if not full and len(ab) > 700:
        ab = ab[:700].rsplit(" ", 1)[0] + " …"
    for line in textwrap.wrap(ab, width - 2):
        print("  " + highlight(line, rules))


PROMPT = "[y] keep  [n] drop  [a] full abstract  [o] open  [l] list  [Enter] skip  [b] back  [q] quit > "


# ── list view (curses): browse the queue as titles, jump to a paper, decide many at once ──

LIST_KEYS = ["[↑↓] move", "[Enter] review page", "[y] keep", "[n] drop", "[u] undo", "[Space] select",
             "[Y/N] rest → keep/drop", "[h] hide decided", "[o] open", "[q] back", "[Q] quit"]


def _pack_keys(items: list[str], width: int) -> list[str]:
    """Join key hints with two spaces, wrapping only between hints."""
    lines, cur = [], ""
    for it in items:
        cand = f"{cur}  {it}" if cur else it
        if cur and len(cand) > width:
            lines.append(cur)
            cand = it
        cur = cand
    return lines + [cur]


def _clip(s: str, width: int) -> str:
    """Cut s to `width` terminal columns (wide CJK characters count as two)."""
    out, w = [], 0
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if w + cw > width:
            while out and w > width - 1:
                w -= 2 if unicodedata.east_asian_width(out.pop()) in "WF" else 1
            return "".join(out) + "…"
        out.append(ch)
        w += cw
    return "".join(out)


def list_view(cfg, day, queue, rules, start: int, orig: dict) -> tuple[str, int]:
    """Full-screen title list. Returns ("goto", i) to open paper i, ("back", start) or ("quit", start).
    y/n/u/Y/N change statuses and save immediately, like the one-by-one review."""
    try:
        import curses
        import locale
    except ImportError:
        print("The list view needs the curses module (not available on this system).")
        return "back", start
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("The list view needs an interactive terminal.")
        return "back", start
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")          # Esc reacts at once instead of after 1 s
    title = f"{date_label(dt.date.fromisoformat(day['date']))} ({day['date']})"
    th = rules["threshold"]

    def loop(scr):
        curses.curs_set(0)
        try:
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_GREEN, -1)
            curses.init_pair(2, curses.COLOR_RED, -1)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            green, red, yellow = (curses.color_pair(k) for k in (1, 2, 3))
        except curses.error:
            green = red = yellow = 0
        cur, top, hide, msg = start, 0, False, ""
        sel: set[int] = set()
        pending = None                                   # "Y"/"N" waiting for a second press

        def decided(i):
            return queue[i]["status"] in ("keep", "drop")

        def mark(idxs, status):
            for i in idxs:
                queue[i]["status"] = status if status else orig[queue[i]["id"]]
            save_day(cfg, day)

        while True:
            rows = [i for i in range(len(queue)) if not (hide and decided(i)) or i == cur]
            pos = rows.index(cur) if cur in rows else 0
            h, w = scr.getmaxyx()
            help_lines = _pack_keys(LIST_KEYS, w - 1)
            body = max(1, h - 2 - len(help_lines))
            top = min(max(top, pos - body + 1), pos)
            scr.erase()
            n_left = sum(not decided(i) for i in range(len(queue)))
            head = (f" {title}   {n_left} undecided / {len(queue)}   threshold {th:g}"
                    + ("   [decided hidden]" if hide else "") + (f"   {len(sel)} selected" if sel else ""))
            scr.addstr(0, 0, _clip(head, w - 1), curses.A_BOLD)
            for r, i in enumerate(rows[top:top + body]):
                p = queue[i]
                st = p["status"]
                sym = {"keep": "✓", "drop": "✗", "candidate": "·"}.get(st, " ")
                line = (f"{'▶' if i == cur else ' '}{'●' if i in sel else ' '}{sym} {p.get('score', 0):>5g}  "
                        f"{' '.join(p['title'].split())} ({fmt_authors(p['authors'])})")
                attr = green if st == "keep" else red if st == "drop" else (
                    curses.A_DIM if p.get("score", 0) < th else 0)
                if i == cur:
                    attr |= curses.A_REVERSE
                try:
                    scr.addstr(1 + r, 0, _clip(line, w - 1), attr)
                except curses.error:
                    pass
            try:
                scr.addstr(h - 1 - len(help_lines), 0, _clip(msg, w - 1), yellow | curses.A_BOLD)
                for r, hl_line in enumerate(help_lines):
                    scr.addstr(h - len(help_lines) + r, 0, _clip(hl_line, w - 1), curses.A_DIM)
            except curses.error:
                pass
            scr.refresh()

            k = scr.get_wch()
            msg = ""
            if pending and k != pending[0]:
                pending = None
            if k in (curses.KEY_UP, "k"):
                cur = rows[max(0, pos - 1)]
            elif k in (curses.KEY_DOWN, "j"):
                cur = rows[min(len(rows) - 1, pos + 1)]
            elif k == curses.KEY_PPAGE:
                cur = rows[max(0, pos - body)]
            elif k == curses.KEY_NPAGE:
                cur = rows[min(len(rows) - 1, pos + body)]
            elif k in (curses.KEY_HOME, "g"):
                cur = rows[0]
            elif k in (curses.KEY_END, "G"):
                cur = rows[-1]
            elif k in ("\n", "\r", curses.KEY_ENTER):
                return "goto", cur
            elif k == " ":
                sel ^= {cur}
                cur = rows[min(len(rows) - 1, pos + 1)]
            elif k in ("y", "n", "u"):
                targets = sorted(sel) or [cur]
                mark(targets, {"y": "keep", "n": "drop", "u": None}[k])
                msg = f"{len(targets)} → {queue[targets[0]]['status']}" if len(targets) > 1 else ""
                if not sel:
                    cur = rows[min(len(rows) - 1, pos + 1)]
                sel.clear()
            elif k in ("Y", "N"):
                rest = [i for i in range(cur, len(queue)) if not decided(i)]
                status = "keep" if k == "Y" else "drop"
                if not rest:
                    msg = "No undecided papers from here down."
                elif pending == (k, len(rest)):
                    mark(rest, status)
                    msg, pending = f"{len(rest)} papers → {status}  (u on a line to undo)", None
                else:
                    pending = (k, len(rest))
                    msg = f"Press {k} again: all {len(rest)} undecided papers from here down → {status}"
            elif k == "h":
                hide = not hide
            elif k == "o":
                webbrowser.open(abs_url(queue[cur]))
            elif k in ("q", "l", "\x1b"):
                return "back", start
            elif k == "Q":
                return "quit", start

    return curses.wrapper(loop)


def review_interactive(cfg, day, queue, rules) -> bool:
    orig = {p["id"]: p["status"] for p in queue}   # for undo in the list view
    touched: set[str] = set()                      # decided in the list view → skipped when moving on

    def next_from(j):
        while j < len(queue) and queue[j]["id"] in touched:
            j += 1
        return j

    i = 0
    while 0 <= i < len(queue):
        p = queue[i]
        show_paper(p, i + 1, len(queue), rules)
        while True:
            try:
                ans = input(PROMPT).strip().lower()
            except EOFError:
                return False
            if ans in ("y", "k"):
                p["status"] = "keep"; save_day(cfg, day); i = next_from(i + 1); break
            if ans in ("n", "d", "x"):
                p["status"] = "drop"; save_day(cfg, day); i = next_from(i + 1); break
            if ans in ("", "s"):
                i = next_from(i + 1); break
            if ans == "b":
                i = max(0, i - 1); break
            if ans == "q":
                return False
            if ans == "l":
                before = {q["id"]: q["status"] for q in queue}
                act, j = list_view(cfg, day, queue, rules, i, orig)
                touched |= {q["id"] for q in queue if q["status"] != before[q["id"]]}
                if act == "quit":
                    return False
                i = j if act == "goto" else next_from(i)
                break
            if ans == "a":
                show_paper(p, i + 1, len(queue), rules, full=True)
            elif ans == "o":
                webbrowser.open(abs_url(p))
            else:
                print("Type one of y / n / a / o / l / Enter / b / q.")
    return True


def parse_selection(s: str, n: int) -> set[int]:
    s = s.strip().lower()
    if s == "all":
        return set(range(1, n + 1))
    if s in ("none", "0", "-"):
        return set()
    out = set()
    for tok in re.split(r"[,\s]+", s):
        if not tok:
            continue
        m = re.fullmatch(r"(\d+)-(\d+)", tok)
        if m:
            out |= set(range(int(m.group(1)), int(m.group(2)) + 1))
        elif tok.isdigit():
            out.add(int(tok))
        else:
            raise ValueError(tok)
    return {k for k in out if 1 <= k <= n}


def review_list(cfg, day, queue, rules) -> bool:
    for n, p in enumerate(queue, 1):
        mark = {"keep": " ✓", "drop": " ✗"}.get(p["status"], "")
        print(f"{n:>3}. [{p['score']:g}]{mark} {bold(p['title'])} ({fmt_authors(p['authors'])})")
        print(dim(f"      {abs_url(p)}   {', '.join(p['hits'])}"))
    while True:
        try:
            ans = input("\nNumbers to keep (e.g. 1 3 5-7 / all / none; the rest are dropped. Enter = skip, q = quit) > ")
        except EOFError:
            return False
        if ans.strip().lower() == "q":
            return False
        if not ans.strip():
            return True
        try:
            sel = parse_selection(ans, len(queue))
            break
        except ValueError as e:
            print(f"Could not understand: {e}")
    for n, p in enumerate(queue, 1):
        p["status"] = "keep" if n in sel else "drop"
    save_day(cfg, day)
    print(f"Saved: {len(sel)} kept, {len(queue) - len(sel)} dropped.")
    return True


def cmd_review(args, cfg):
    rules = build_rules(cfg)
    if args.auto is not None:
        cfg.setdefault("review", {})["auto_keywords"] = args.auto
    rules["auto"] = build_auto(cfg)
    want = {"candidate"} | ({"low"} if args.all else set()) | ({"keep", "drop"} if args.redo else set())
    if args.low:
        want = {"low"} | ({"keep", "drop"} if args.redo else set())
    if args.date:
        dates = [parse_date(args.date)]
    else:
        dates = [d for d in all_days(cfg)
                 if any(p["status"] in want for p in load_day(cfg, d)["papers"])]
    if not dates:
        print("Nothing to review. (`fetch` first, or use --all / --low / --redo)")
        return
    for d in dates:
        day = load_day(cfg, d)
        order = {"candidate": 0, "keep": 1, "drop": 1, "low": 2}
        queue = sorted((p for p in day["papers"] if p["status"] in want),
                       key=lambda p: (order[p["status"]], -p["score"]))
        if not queue:
            continue
        print("\n" + bold(f"═══ {date_label(d)}  ({d.isoformat()})  {len(queue)} papers ═══"))
        go_on = (review_list if args.list else review_interactive)(cfg, day, queue, rules)
        if not go_on:
            break
    kept = sum(p["status"] == "keep" for d in dates for p in load_day(cfg, d)["papers"])
    print(f"\nSaved. Kept papers on these dates: {kept}")


# ───────────────────────────── command: show ─────────────────────────────

def cmd_show(args, cfg):
    """List papers by score, one date (default: the most recent) or the last --days N days. Read-only."""
    rules = build_rules(cfg)
    days = all_days(cfg)
    if args.date:
        dates = [parse_date(args.date)]
    elif args.days:
        start = dt.date.today() - dt.timedelta(days=args.days - 1)
        dates = [d for d in days if d >= start]
    elif days:
        dates = [days[-1]]
    else:
        dates = []
    if not dates:
        print("No dates stored." if not days else f"No stored dates in the last {args.days} days.")
        return
    shown = sum(show_day(cfg, d, args, rules, single=len(dates) == 1) for d in dates)
    if args.kept and len(dates) > 1:
        print(("\n" if shown else "") + dim(f"{shown} kept papers on {len(dates)} stored dates "
                                             f"({dates[0].isoformat()} … {dates[-1].isoformat()})"))


def show_day(cfg, d: dt.date, args, rules, single: bool = True) -> int:
    """Print one date's list. Returns the number of papers printed."""
    day = load_day(cfg, d)
    ps = sorted(day["papers"], key=lambda p: (-p.get("score", 0), p["id"]))
    if not ps:
        if single:
            print(f"{date_label(d)}: no papers stored.")
        return 0
    th = rules["threshold"]
    if args.kept:
        ps = [p for p in ps if p["status"] == "keep"]
    if args.low:
        ps = [p for p in ps if p.get("score", 0) < th]
    if args.min is not None:
        ps = [p for p in ps if p.get("score", 0) >= args.min]
    if args.top:
        ps = ps[:args.top]
    if args.kept and not ps:
        if single:
            print(f"{date_label(d)} ({d.isoformat()}): no kept papers.")
        return 0
    if not single:
        print()
    compact = not args.verbose                       # one line per paper; -v adds score, keywords, links
    mark = {"keep": "✓", "drop": "✗", "candidate": "·", "low": " "}
    head = bold(f"{date_label(d)} ({d.isoformat()})")
    if args.kept:
        print(head + dim(f"  {len(ps)} kept" if compact else f"  {len(ps)} kept papers by score  [threshold {th:g}]"))
    else:
        print(head + dim(f"  {len(ps)} papers by score  [threshold {th:g}]   ") + green("✓ kept") + "  " +
              red("✗ dropped") + dim("  · candidate (undecided)"))
    width = shutil.get_terminal_size((100, 20)).columns - 1
    divider_done = args.low or (args.kept and compact)
    for n, p in enumerate(ps, 1):
        if not divider_done and p.get("score", 0) < th:
            print(dim(f"  {'─' * 28} below threshold {th:g} {'─' * 28}"))
            divider_done = True
        paint = {"keep": green, "drop": red}.get(p["status"]) or (dim if p.get("score", 0) < th else str)
        sent = "  · sent" if p.get("sent") else ""
        if compact:
            num = f"{n:>4}. " + ("" if args.kept else f"{mark.get(p['status'], '?')} ")
            title, who = " ".join(p["title"].split()), f" ({fmt_authors(p['authors'])})"
            if _TTY:                                   # shorten the title, keep the authors visible
                title = _clip(title, max(20, width - len(num) - len(who) - len(sent)))
            print(paint(f"{num}{title}{who}") + dim(sent))
            continue
        line = (f"{n:>4}. {mark.get(p['status'], '?')} {p.get('score', 0):>5g}  {p['title']} "
                f"({fmt_authors(p['authors'])})")
        print(paint(line) + dim(sent))
        print(dim(f"              {abs_url(p)}   {', '.join(p.get('hits', [])) or '(no keywords)'}"))
    if not compact and day.get("config") and day["config"] != snapshot_id(config_snapshot(cfg)):
        print(dim(f"\n※ This date was scored with a different config ({day['config']}). "
                  f"To rescore with the current one: rescore -d {d.isoformat()}"))
    if single and not args.kept:
        print(dim(f"\nTo keep any of the below-threshold ones: review --low -d {d.isoformat()}  "
                  f"(or by number: review --low -l -d {d.isoformat()})"))
    return len(ps)


# ───────────────────────────── command: status ─────────────────────────────

def cmd_status(args, cfg):
    days = all_days(cfg)[-args.days:]
    if not days:
        print("No dates stored yet.")
        return
    def rj(s, w):  # wide (CJK) characters take two columns
        return " " * max(0, w - sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)) + s
    current = snapshot_id(config_snapshot(cfg))
    cols = (("total", 7), ("pending", 9), ("below", 7), ("kept", 6), ("dropped", 9), ("unsent", 8))
    print("date" + " " * 8 + "".join(rj(h, w) for h, w in cols) + rj("config", 12))

    def row(label, ps, tail=""):
        c = lambda s: sum(p["status"] == s for p in ps)
        unsent = sum(p["status"] == "keep" and not p.get("sent") for p in ps)
        vals = (len(ps), c("candidate"), c("low"), c("keep"), c("drop"), unsent)
        width = sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in label)
        print(label + " " * max(0, 12 - width) + "".join(f"{v:>{w}}" for v, (_, w) in zip(vals, cols)) + tail)

    differs, everything = False, []
    for d in days:
        day = load_day(cfg, d)
        cid = day.get("config", "-")
        mark = "" if cid in (current, "-") else " *"
        differs |= bool(mark)
        everything += day["papers"]
        row(date_label(d), day["papers"], f"    {cid}{mark}")
    if len(days) > 1:
        print(dim("─" * 70))
        row("all", everything)
    print(dim("\ntotal = pending + below + kept + dropped.  pending: at/above threshold, undecided (review);"
              "  below: under threshold, undecided (review --low / show --low)"))
    print(dim(f"current config: {current}" +
              ("   (* = scored with a different config; see: config -d DATE)" if differs else "")))


# ───────────────────────────── command: config ─────────────────────────────

def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k, ensure_ascii=False)


def _toml_val(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_val(x) for x in v) + "]"
    return json.dumps(v, ensure_ascii=False)   # JSON strings are valid TOML basic strings


def snapshot_to_toml(snap: dict) -> str:
    out = []
    for sec in SCORING_KEYS:
        out.append(f"[{sec}]")
        for k, v in snap.get(sec, {}).items():
            out.append(f"{_toml_key(k)} = {_toml_val(v)}")
        out.append("")
    return "\n".join(out)


def diff_snapshots(old: dict, new: dict) -> list[str]:
    lines = []
    for sec in SCORING_KEYS:
        o, n = old.get(sec, {}), new.get(sec, {})
        for k in list(o) + [k for k in n if k not in o]:
            if k not in n:
                lines.append(f"  - [{sec}] {k} = {_toml_val(o[k])}")
            elif k not in o:
                lines.append(f"  + [{sec}] {k} = {_toml_val(n[k])}")
            elif o[k] != n[k]:
                lines.append(f"  ~ [{sec}] {k}: {_toml_val(o[k])} → {_toml_val(n[k])}")
    return lines


def cmd_config(args, cfg):
    cur_snap = config_snapshot(cfg)
    current = snapshot_id(cur_snap)
    if args.show:
        s = load_snapshot(cfg, args.show)
        if not s:
            sys.exit(f"Config snapshot {args.show} not found.")
        print(f"# config {s['id']} (first saved {s['created']})\n")
        print(snapshot_to_toml(s["config"]))
        return
    if args.date:
        d = parse_date(args.date)
        day = load_day(cfg, d)
        cid = day.get("config")
        if not cid:
            print(f"{date_label(d)}: no config record (scored before this feature existed).")
            return
        print(bold(f"{date_label(d)}  config used: {cid}") + ("  (same as current)" if cid == current else ""))
        print(dim("history:"))
        for h in day.get("history", []):
            print(dim(f"  {h['at']}  {h['action']:<28} config {h['config']}"))
        if cid != current:
            s = load_snapshot(cfg, cid)
            if s:
                diff = diff_snapshots(s["config"], cur_snap)
                print(f"\n{cid} → current ({current}) differences:")
                print("\n".join(diff) if diff else "  (none)")
                print(dim(f"\nTo rescore this date with the current config: rescore -d {d.isoformat()}"))
        return
    # list
    used: dict[str, list[dt.date]] = {}
    for d in all_days(cfg):
        cid = load_day(cfg, d).get("config")
        if cid:
            used.setdefault(cid, []).append(d)
    snaps = sorted((json.loads(p.read_text(encoding="utf-8"))
                    for p in (cfg["_data_dir"] / "configs").glob("*.json")),
                   key=lambda s: s["created"]) if (cfg["_data_dir"] / "configs").exists() else []
    if not snaps:
        print(f"No config snapshots yet. Current config: {current}")
        return
    print(f"{'config':<10}{'first saved':<27}{'keywords':>9}{'thresh':>8}   dates used")
    for s in snaps:
        c = s["config"]
        ds = used.get(s["id"], [])
        span = (f"{date_label(ds[0])} – {date_label(ds[-1])} ({len(ds)} days)" if len(ds) > 1
                else (date_label(ds[0]) if ds else "-"))
        mark = " ← current" if s["id"] == current else ""
        print(f"{s['id']:<10}{s['created']:<27}{len(c.get('keywords', {})):>9}"
              f"{c.get('filter', {}).get('threshold', '-'):>8}   {span}{mark}")
    if current not in {s["id"] for s in snaps}:
        print(dim(f"\nThe current config ({current}) has not been used for any date yet."))


# ───────────────────────────── commands: digest / send ─────────────────────────────

def collect(args, cfg) -> list[tuple[dt.date, list[dict]]]:
    days = all_days(cfg)
    ranged = bool(args.date_from or args.date_to or args.days or args.week)
    if args.week:
        if args.date_from or args.date_to or args.days:
            sys.exit("Use --week on its own, not with --from / --to / --days.")
        ref = parse_date(args.week) if args.week != "latest" else (days[-1] if days else dt.date.today())
        monday = ref - dt.timedelta(days=ref.weekday())
        friday = monday + dt.timedelta(days=4)
        print(dim(f"week: {date_label(monday)} – {date_label(friday)}"), file=sys.stderr)
        days = [d for d in days if monday <= d <= friday]
    elif ranged:
        end = parse_date(args.date_to) if args.date_to else dt.date.today()
        if args.date_from:
            start = parse_date(args.date_from)
        elif args.days:
            start = end - dt.timedelta(days=args.days - 1)
        else:
            start = dt.date.min
        days = [d for d in days if start <= d <= end]
    unsent_only = (not ranged) or args.unsent_only
    groups, pending = [], []
    for d in days:
        ps = load_day(cfg, d)["papers"]
        n_pending = sum(p["status"] == "candidate" for p in ps)
        if n_pending:
            pending.append(f"{date_label(d)} {n_pending}")
        keep = [p for p in ps if p["status"] == "keep" and not (unsent_only and p.get("sent"))]
        if keep:
            groups.append((d, sorted(keep, key=lambda p: p["id"])))
    if pending:
        print(dim("※ candidates not reviewed yet: " + ", ".join(pending) + "  (see: review)"),
              file=sys.stderr)
    return groups


def paper_md(p) -> str:
    return (f"* [[abs]({abs_url(p)})][[pdf]({pdf_url(p)})] "
            f"{p['title']} ({fmt_authors(p['authors'])})")


def paper_html(p) -> str:
    e = html.escape
    return (f'<li>[<a href="{e(abs_url(p))}">abs</a>][<a href="{e(pdf_url(p))}">pdf</a>] '
            f"{e(p['title'])} ({e(fmt_authors(p['authors']))})</li>")


def render(cfg, groups) -> tuple[str, str, str]:
    mail = cfg.get("mail", {})
    intro, sig = mail.get("intro", "").strip(), mail.get("signature", "").strip()
    md, hb = [], []
    if intro:
        md += [intro, ""]
        hb.append(f"<p>{html.escape(intro).replace(chr(10), '<br>')}</p>")
    for d, ps in groups:
        md += [date_label(d), ""] + [paper_md(p) for p in ps] + [""]
        hb.append(f'<p style="margin:18px 0 6px"><b>{date_label(d)}</b></p>')
        hb.append('<ul style="margin:0;padding-left:22px">' + "".join(paper_html(p) for p in ps) + "</ul>")
    if sig:
        md += ["--", sig]
        hb.append(f"<p>--<br>{html.escape(sig).replace(chr(10), '<br>')}</p>")
    body_md = "\n".join(md).rstrip() + "\n"
    body_html = ('<!DOCTYPE html><html><body style="font-family:-apple-system,Segoe UI,Helvetica,'
                 'Arial,sans-serif;font-size:14px;line-height:1.5">' + "\n".join(hb) + "</body></html>")
    n = sum(len(ps) for _, ps in groups)
    s, e = groups[0][0], groups[-1][0]
    subject = mail.get("subject", "[arXiv] {start} – {end} ({count} papers)").format(
        start=f"{s.month:02d}/{s.day:02d}", end=f"{e.month:02d}/{e.day:02d}", count=n)
    return subject, body_md, body_html


def build_message(cfg, subject, body_md, body_html, draft=False) -> EmailMessage:
    mail = cfg.get("mail", {})
    msg = EmailMessage()
    msg["Subject"] = subject
    if mail.get("from"):
        msg["From"] = mail["from"]
    to = mail.get("to", [])
    if isinstance(to, str):
        to = [to]
    if to:
        msg["To"] = ", ".join(to)
    if mail.get("bcc") and not draft:
        msg["Bcc"] = ", ".join(mail["bcc"] if isinstance(mail["bcc"], list) else [mail["bcc"]])
    msg["Date"] = email.utils.formatdate(localtime=True)
    if draft:
        msg["X-Unsent"] = "1"   # makes Outlook etc. open the .eml as an editable draft
    msg.set_content(body_md)
    msg.add_alternative(body_html, subtype="html")
    return msg


def mark_sent(cfg, groups):
    today = dt.date.today().isoformat()
    for d, ps in groups:
        ids = {p["id"] for p in ps}
        day = load_day(cfg, d)
        for p in day["papers"]:
            if p["id"] in ids:
                p["sent"] = today
        save_day(cfg, day)


def cmd_digest(args, cfg):
    groups = collect(args, cfg)
    if not groups:
        print("No papers for the email (nothing kept, or all already sent — for a date range use --from/--to/--days).")
        return
    subject, body_md, body_html = render(cfg, groups)
    out = Path(args.out) if args.out else cfg["_data_dir"] / "out"
    out.mkdir(parents=True, exist_ok=True)
    stem = f"digest_{groups[0][0]:%Y%m%d}-{groups[-1][0]:%Y%m%d}"
    (out / f"{stem}.md").write_text(body_md, encoding="utf-8")
    (out / f"{stem}.html").write_text(body_html, encoding="utf-8")
    (out / f"{stem}.eml").write_bytes(bytes(build_message(cfg, subject, body_md, body_html, draft=True)))
    print(f"Subject: {subject}\n")
    print(body_md)
    print(dim(f"saved: {out / stem}.md / .html / .eml"))
    if args.mark_sent:
        mark_sent(cfg, groups)
        print(dim("Marked as sent (they will not be in the next default digest)."))


KEYCHAIN_SERVICE = "arxiv-digest-smtp"


def keychain_password() -> str | None:
    """SMTP password from the macOS keychain, or None if there is none (or this is not a Mac)."""
    if sys.platform != "darwin":
        return None
    try:
        r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True)
    except OSError:
        return None
    return r.stdout.strip() or None if r.returncode == 0 else None


def save_keychain_password(account: str, pw: str) -> bool:
    """Replace the stored password. Goes through stdin, so it never shows up in the process list."""
    if sys.platform != "darwin":
        return False
    sec = "/usr/bin/security"
    try:
        while subprocess.run([sec, "delete-generic-password", "-s", KEYCHAIN_SERVICE],
                             capture_output=True).returncode == 0:
            pass                                     # old entries, whatever account they were saved under
        subprocess.run([sec, "-i"], capture_output=True, text=True,
                       input=f"add-generic-password -U -a {account} -s {KEYCHAIN_SERVICE} -X {pw.encode().hex()}\n")
    except OSError:
        return False
    return keychain_password() == pw


def smtp_connect(host: str, port: int, starttls: bool = True, timeout: float = 60) -> smtplib.SMTP:
    ctx = ssl.create_default_context()
    if port == 465:
        return smtplib.SMTP_SSL(host, port, context=ctx, timeout=timeout)
    server = smtplib.SMTP(host, port, timeout=timeout)
    if starttls:
        try:
            server.starttls(context=ctx)
        except Exception:
            server.close()
            raise
    return server


def set_mail_values(text: str, new: dict) -> str | None:
    """Set keys under [mail] in the config text, keeping comments and everything else.
    Returns None if the result would not read back exactly as intended."""
    want = tomllib.loads(text)
    want["mail"] = {**want.get("mail", {}), **new}
    lines = text.split("\n")
    start = next((i for i, l in enumerate(lines) if re.match(r"\s*\[mail\]", l)), None)
    if start is None:
        lines += ["[mail]"]
        start = len(lines) - 1
    for key, val in new.items():
        end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*\[[^\]]+\]\s*(#.*)?$", lines[i])), len(lines))
        for i in range(start + 1, end):
            m = re.match(rf"\s*{key}\s*=\s*(?:\"[^\"]*\"|'[^']*'|\[[^\]]*\]|[\w.+-]+)(\s*#.*)?\s*$", lines[i])
            if m:
                lines[i] = f"{key} = {_toml_val(val)}{m.group(1) or ''}"
                break
        else:
            lines.insert(start + 1, f"{key} = {_toml_val(val)}")
    out = "\n".join(lines)
    try:
        return out if tomllib.loads(out) == want else None
    except tomllib.TOMLDecodeError:
        return None


ADDR_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
GMAIL_HOST = "smtp.gmail.com"


def cmd_setup_mail(args, cfg):
    """Ask for the mail settings, test the login, and only then save them. Sends nothing."""
    mail = cfg.get("mail", {})
    real = lambda a: a if ADDR_RE.fullmatch(a or "") and not a.lower().endswith("@example.com") else ""

    def ask(label, default="", check=None, hint=""):
        while True:
            ans = input(f"{label}{f' [{default}]' if default else ''}: ").strip() or default
            if check is None or check(ans):
                return ans
            print(f"  {hint}")

    try:
        old_name, old_from = email.utils.parseaddr(mail.get("from", ""))
        old_from = real(old_from)
        addr = ask("Your email address", old_from, ADDR_RE.fullmatch, "That is not an email address.")
        name = ask("Your name (shown as the sender)", old_name if old_from else "")
        old_to = mail.get("to", [])
        old_to = [a for a in ([old_to] if isinstance(old_to, str) else old_to)
                  if real(email.utils.parseaddr(a)[1])]
        split = lambda s: [x.strip() for x in s.split(",") if x.strip()]
        to = split(ask("Send to (comma-separated)", ", ".join(old_to) or addr,
                       lambda s: split(s) and all(ADDR_RE.fullmatch(email.utils.parseaddr(x)[1]) for x in split(s)),
                       "Not an email address (separate several with commas)."))
        if addr.lower().endswith(("@gmail.com", "@googlemail.com")):
            host = GMAIL_HOST
        else:
            host = ask("SMTP server of your mail provider", mail.get("smtp_host", ""),
                       lambda s: re.fullmatch(r"[A-Za-z0-9.-]+", s), "e.g. smtp.gmail.com")
        gmail = host == GMAIL_HOST

        print(f"\nconnecting to {host} ...")
        port, errors = None, []
        ports = [465, 587]
        if host == mail.get("smtp_host") and mail.get("smtp_port") not in (None, *ports):
            ports.insert(0, int(mail["smtp_port"]))
        for p in ports:
            try:
                smtp_connect(host, p, timeout=10).close()
                port = p
                break
            except Exception as e:
                errors.append(f"  port {p}: {e}")
        if port is None:
            sys.exit("Could not connect. Nothing was saved.\n" + "\n".join(errors))
        print(green(f"✓ connected (port {port})"))

        def login_ok(pw):
            try:
                server = smtp_connect(host, port, timeout=20)
                try:
                    server.login(addr, pw)
                finally:
                    server.close()
                return True
            except (smtplib.SMTPAuthenticationError, smtplib.SMTPServerDisconnected):
                return False
            except Exception as e:
                sys.exit(f"Login test failed: {e}\nNothing was saved.")

        # same account as before: reuse the saved password (it belongs to the sender, not the recipients)
        same = addr.lower() == str(mail.get("smtp_user", "")).lower() and host == mail.get("smtp_host")
        pw = keychain_password() if same and not args.new_password else None
        reused = bool(pw) and login_ok(pw)
        if pw and not reused:
            print("The saved password no longer works; please enter a new one.")
        if not reused:
            if gmail:
                print("\nGmail needs an app password (16 letters), not your account password.\n"
                      "Create one here (any app name will do): https://myaccount.google.com/apppasswords")
            for attempt in range(3):
                pw = getpass.getpass("App password (nothing is shown while you paste): " if gmail
                                     else "Password (nothing is shown while you type): ")
                if gmail:
                    pw = "".join(pw.split())         # Google shows it in groups of four
                    if not re.fullmatch(r"[A-Za-z]{16}", pw):
                        print(f"  That is not an app password: expected 16 letters, got {len(pw)} characters.")
                        continue
                if login_ok(pw):
                    break
                print("  The server did not accept this address and password.")
            else:
                sys.exit("Nothing was saved. Run setup-mail again when you have the password.")
        print(green("✓ login works" + (" (saved password)" if reused else "")))
    except EOFError:
        sys.exit("\nNothing was saved. (setup-mail needs an interactive terminal.)")

    new = {"from": email.utils.formataddr((name, addr), charset="utf-8") if name.isascii() else f"{name} <{addr}>",
           "to": to, "smtp_host": host, "smtp_port": port, "smtp_user": addr}
    if port != 465:
        new["starttls"] = True
    path = Path(cfg["_path"])
    text = set_mail_values(path.read_text(encoding="utf-8"), new)
    if text is None:
        print(f"Could not edit {path} safely. Put these lines under [mail] yourself:")
        print("\n".join(f"  {k} = {_toml_val(v)}" for k, v in new.items()))
    else:
        path.write_text(text, encoding="utf-8")
        print(green(f"✓ settings saved in {path.name}"))
    env = mail.get("password_env", "ARXIV_DIGEST_SMTP_PASSWORD")
    if reused:
        pass                                         # already in the keychain
    elif save_keychain_password(addr, pw):
        print(green("✓ password saved in the macOS keychain"))
    else:
        print(f"The password was not stored: send will ask for it each time (or set {env}).")
    if os.environ.get(env):
        print(f"※ {env} is set in this shell and takes priority over the keychain.")
    print(f"\nReady. Emails go to: {', '.join(to)}" + ("  (+ bcc in config.toml)" if mail.get("bcc") else ""))
    print(dim(f"next: python {Path(sys.argv[0]).name} send --week"))


def cmd_send(args, cfg):
    mail = cfg.get("mail", {})
    if args.test:                                    # same email, but only to yourself and not marked as sent
        mail = {**mail, "to": [email.utils.parseaddr(mail.get("from", ""))[1]], "bcc": []}
        cfg = {**cfg, "mail": mail}
    for k in ("from", "to", "smtp_host"):
        if not mail.get(k):
            sys.exit(f"Set `{k}` under [mail] in config.toml.")
    ranged = args.date_from or args.date_to or args.days or args.week
    groups = collect(args, cfg)
    if not groups and args.test and not ranged and not args.unsent_only:
        print(dim("Everything is already sent; testing with the most recent week."))
        args.week = "latest"
        groups = collect(args, cfg)
    if not groups:
        print("Nothing to send." if ranged or args.test else
              "Nothing to send: no unsent kept papers. To send a week again: send --week")
        return
    subject, body_md, body_html = render(cfg, groups)
    if args.test:
        subject = "[TEST] " + subject
    msg = build_message(cfg, subject, body_md, body_html)
    print(f"From:    {msg['From']}\nTo:      {msg['To']}" + (f"\nBcc:     {msg['Bcc']}" if msg["Bcc"] else ""))
    print(f"Subject: {subject}\n")
    print(body_md)
    try:
        ok = input("Send this test email to yourself? [y/N] " if args.test
                   else "Send this email? [y/N] ").strip().lower() == "y"
    except EOFError:
        ok = False
    if not ok:
        print("Not sent.")
        return
    env = mail.get("password_env", "ARXIV_DIGEST_SMTP_PASSWORD")
    user = mail.get("smtp_user")
    pw = None
    if user:
        pw = os.environ.get(env) or keychain_password() or getpass.getpass(f"SMTP password ({user}): ")
    port = int(mail.get("smtp_port", 587))
    step = "connecting"
    try:
        with smtp_connect(mail["smtp_host"], port, mail.get("starttls", True)) as server:
            if user:
                step = "logging in"
                server.login(user, pw or "")
            step = "sending"
            server.send_message(msg)
    except Exception as e:
        sys.exit(f"Sending failed while {step}: {e}"
                 + ("" if step == "sending" else "\nTo check the mail settings and password: setup-mail"))
    if args.test:
        print(f"Test email sent to {msg['To']}. Nothing was marked as sent.")
        return
    mark_sent(cfg, groups)
    print(f"Sent: {sum(len(ps) for _, ps in groups)} papers over {len(groups)} day{'s' if len(groups) != 1 else ''}.")


# ───────────────────────────── main ─────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="arxiv_digest.py",
        description="Filter the daily arXiv listing by your interests, pick papers yourself, and send them as a per-date email digest.",
        epilog="Typical flow: fetch → review → digest (or send).  Options per command: <command> -h")
    ap.add_argument("-c", "--config", type=Path, help="config file (default: ./config.toml, else next to the script)")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    p = sub.add_parser("fetch", help="fetch a listing and pre-filter it (today / -d DATE / --week / -f FILE)")
    p.add_argument("-f", "--file", help="read from a saved RSS XML or arXiv mailing (text/.eml) file")
    p.add_argument("-d", "--date", help="date to fetch; if not today, it is looked up in the past-week listing or the catchup page (with -f: the date to store under)")
    p.add_argument("--cats", help="override categories, comma-separated (e.g. astro-ph.GA,astro-ph.CO)")
    p.add_argument("-w", "--week", action="store_true",
                   help="fetch every day of the past-week listing (5 announcement days); with -d, only that day")
    p.add_argument("--reset", action="store_true",
                   help="delete that date's stored data (including keep/drop decisions) and start over")

    p = sub.add_parser("review", help="go through candidates and decide what to keep")
    p.add_argument("-d", "--date", help="only this date (default: every date with something left to review)")
    p.add_argument("-l", "--list", action="store_true", help="pick from a numbered list in one go")
    p.add_argument("--all", action="store_true", help="also include papers below the threshold")
    p.add_argument("--low", action="store_true", help="only papers below the threshold, by score")
    p.add_argument("--redo", action="store_true", help="include papers already decided")
    p.add_argument("--auto", type=int, metavar="N",
                   help="show N automatic key phrases per abstract (0 = off; default: [review] auto_keywords in config, else 5)")

    p = sub.add_parser("add", help="add papers by arXiv ID (marked kept)")
    p.add_argument("ids", nargs="+", help="e.g. 2610.02583 or an abs link")
    p.add_argument("-d", "--date", help="date to add them under (default: today)")

    p = sub.add_parser("remove", help="delete a date stored by mistake (moved to the trash folder)")
    p.add_argument("-d", "--date", required=True, help="date to delete")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")

    p = sub.add_parser("rescore", help="recompute all scores with the current config (keep/drop decisions are kept by default)")
    p.add_argument("-d", "--date", help="only this date (default: every stored date)")
    p.add_argument("--reset-decisions", action="store_true",
                   help="also clear keep/drop decisions and re-split everything by the new scores")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask before --reset-decisions")

    p = sub.add_parser("show", help="list one date's papers by score (read-only)")
    p.add_argument("-d", "--date", help="date (default: the most recent one)")
    p.add_argument("--days", type=int, metavar="N", help="every stored date in the last N days (instead of one date)")
    p.add_argument("-k", "--kept", action="store_true", help="only papers you kept (y)")
    p.add_argument("--low", action="store_true", help="only below the threshold")
    p.add_argument("--min", type=float, help="only papers scoring at least this")
    p.add_argument("-n", "--top", type=int, help="only the top N")
    p.add_argument("-v", "--verbose", action="store_true", help="also show score, keywords and abs links")

    p = sub.add_parser("status", help="progress per date")
    p.add_argument("--days", type=int, default=14, help="how many recent dates (default 14)")

    p = sub.add_parser("config", help="show which scoring config each date used")
    p.add_argument("-d", "--date", help="config used on this date, its history, and the difference from the current config")
    p.add_argument("--show", metavar="ID", help="print a config snapshot as TOML")

    for name, hlp in (("digest", "build the email body: kept papers grouped by date"),
                      ("send", "send the email (after a preview and confirmation)")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("--from", dest="date_from", help="start date")
        p.add_argument("--to", dest="date_to", help="end date (default: today)")
        p.add_argument("--days", type=int, help="the last N days")
        p.add_argument("-w", "--week", nargs="?", const="latest", metavar="DATE",
                       help="Monday-Friday of the most recent stored week, or of the week containing DATE")
        p.add_argument("--unsent-only", action="store_true", help="with a date range, still only unsent papers")
        if name == "send":
            p.add_argument("-t", "--test", action="store_true",
                           help="send it only to yourself (the from address), without marking papers as sent")
        if name == "digest":
            p.add_argument("-o", "--out", help="output folder (default: data_dir/out)")
            p.add_argument("--mark-sent", action="store_true",
                           help="if you send it from your own mail client: mark these papers as sent")

    p = sub.add_parser("setup-mail", help="set up the email account: addresses, password, test login")
    p.add_argument("--new-password", action="store_true", help="ask for the password even if a saved one works")

    args = ap.parse_args(argv)
    cfg = load_config(find_config(args.config))
    {"fetch": cmd_fetch, "review": cmd_review, "add": cmd_add, "rescore": cmd_rescore,
     "status": cmd_status, "show": cmd_show, "config": cmd_config, "remove": cmd_remove, "digest": cmd_digest,
     "send": cmd_send, "setup-mail": cmd_setup_mail}[args.cmd](args, cfg)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted (decisions so far are saved).")
    except BrokenPipeError:      # output closed early, e.g. `... | head`
        try:
            sys.stdout = open(os.devnull, "w")
        except Exception:
            pass

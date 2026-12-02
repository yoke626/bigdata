"""从 OpenAlex 采集 CCF-A 刊会论文，保存当日的语料快照。"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import time
import unicodedata
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent
DIRECTORY = "https://www.ccf.org.cn/Academic_Evaluation/By_category/2026-03-31/870181.shtml"
AREA = "https://www.ccf.org.cn/Academic_Evaluation/"
# 每个刊会配置为（OpenAlex 来源 ID、显示名称、来源类型、CCF 分类页面）。
VENUES = {
    "机器学习": {
        "ICML": ("S4306419644", "International Conference on Machine Learning", "conference", "AI"),
        "NeurIPS": ("S4363606243", "Neural Information Processing Systems", "conference", "AI"),
        "JMLR": ("S118988714", "Journal of Machine Learning Research", "journal", "AI"),
    },
    "自然语言处理": {
        "ACL": ("S4393915740", "Annual Meeting of the Association for Computational Linguistics", "conference", "AI"),
    },
    "计算机视觉": {
        "CVPR": ("S4210176548", "IEEE/CVF Conference on Computer Vision and Pattern Recognition", "conference", "AI"),
        "ICCV": ("S4363607764", "IEEE/CVF International Conference on Computer Vision", "conference", "AI"),
        "TPAMI": ("S199944782", "IEEE Transactions on Pattern Analysis and Machine Intelligence", "journal", "AI"),
        "IJCV": ("S25538012", "International Journal of Computer Vision", "journal", "AI"),
    },
    "系统与数据库": {
        "PVLDB": ("S4210226185", "Proceedings of the VLDB Endowment", "conference", "DM_CS"),
        "VLDBJ": ("S78926909", "The VLDB Journal", "journal", "DM_CS"),
        "TKDE": ("S30698027", "IEEE Transactions on Knowledge and Data Engineering", "journal", "DM_CS"),
        "TPDS": ("S97130795", "IEEE Transactions on Parallel and Distributed Systems", "journal", "ARCH_DCP_SS"),
    },
}
# 这是每个方向的配额，四个方向合起来共 1,000 篇。
QUOTAS = {2026: 75, 2025: 65, 2024: 60, 2023: 24, 2022: 26}
ICML_VOLUMES = {2021: 139, 2022: 162, 2023: 202, 2024: 235, 2025: 267, 2026: 306}
SELECT = ",".join((
    "id", "doi", "title", "publication_date", "publication_year", "primary_location",
    "cited_by_count", "abstract_inverted_index", "authorships", "type", "biblio",
    "language", "citation_normalized_percentile", "is_retracted",
))
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def normalize_title(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def abstract_text(index):
    """OpenAlex 按词保存其出现位置，按位置排序就能还原摘要。"""
    words = {}
    for word, positions in (index or {}).items():
        for position in positions:
            words[position] = word
    return " ".join(word for _, word in sorted(words.items()))


def regular_work(work, venue, kind, year):
    location = work.get("primary_location") or {}
    url = (location.get("landing_page_url") or "").lower()
    source = (location.get("raw_source_name") or "").lower()
    title = (work.get("title") or "").strip()
    if (len(title) < 12 or work.get("is_retracted")
            or re.search(r"^(editorial|preface|erratum|corrigendum|foreword|retraction notice)\b", title, re.I)):
        return False
    if kind == "journal":
        return work["type"] == "article"
    if re.search(r"workshop|demonstration|short papers|findings of|student research", source) and venue != "PVLDB":
        return False
    if venue == "ACL":
        return f"/{year}.acl-long." in url
    if venue == "ICML":
        return f"proceedings.mlr.press/v{ICML_VOLUMES[year]}/" in url
    if venue == "NeurIPS":
        return (bool(re.search(rf"systems\s+{year - 1987}\b", source))
                or f"/paper/{year}/" in url)
    if venue in {"CVPR", "ICCV"}:
        short = venue.lower()
        return (f"/{short}{year}/html/" in url or
                bool(re.search(rf"/10\.1109/{short}\d+\.{year}\.", url)))
    if venue == "PVLDB":
        first = work["biblio"].get("first_page") or ""
        last = work["biblio"].get("last_page") or ""
        return (first.isdigit() and last.isdigit() and int(last) - int(first) >= 7
                and not re.search(r"^(demo|tutorial|workshop|panel)\b", title, re.I))
    return venue.lower() in source and work["type"] == "conference-paper"


def fetch(field, venue, entry, year, quota, as_of):
    sid, full_name, kind, ccf_field = entry
    filters = [f"primary_location.source.id:{sid}", f"publication_year:{year}",
               f"to_publication_date:{as_of}", "has_abstract:true", "language:en"]
    params = {
        "filter": ",".join(filters), "sort": "cited_by_count:desc",
        "per_page": min(200, max(30, quota * 2)), "select": SELECT,
    }
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "VectorAtlasPapers/1.0 (academic coursework snapshot)"})
    for attempt in range(3):
        try:
            with OPENER.open(req, timeout=25) as response:
                page = json.load(response)
            break
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    rows = []
    for work in page["results"]:
        if not regular_work(work, venue, kind, year):
            continue
        abstract = abstract_text(work.get("abstract_inverted_index"))
        location = work["primary_location"]
        normalized = work.get("citation_normalized_percentile") or {}
        if len(abstract) < 160 or (abstract.startswith("http") and len(abstract) < 270):
            continue
        title = work["title"].strip()
        link = location.get("landing_page_url") or work["doi"] or work["id"]
        if not link.startswith("https://"):
            link = work["doi"] or work["id"]
        if venue == "ACL":
            link = "https://aclanthology.org/" + link.rstrip("/").split("/")[-1] + "/"
        rows.append(dict(
            title=title, abstract=abstract, authors=[a["author"]["display_name"] for a in work["authorships"]
                                                      if a.get("author") and a["author"].get("display_name")],
            year=year, publication_date=work["publication_date"], field=field,
            venue=venue, venue_name=full_name, venue_type=kind, ccf="A",
            ccf_source=f"{AREA}{ccf_field}/", openalex=work["id"], doi=work["doi"], url=link,
            cited_by=work["cited_by_count"], citation_normalized_percentile=normalized.get("value"),
            citations_as_of=as_of,
        ))
    print(f"{year} {venue:<8} {len(rows):>3} usable / {len(page['results']):>3} returned", flush=True)
    return field, venue, year, rows, url


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "papers.jsonl")
    args = parser.parse_args()
    as_of = str(args.as_of)
    jobs = [(field, venue, entry, year, quota, as_of)
            for year, quota in QUOTAS.items() for field, entries in VENUES.items()
            for venue, entry in entries.items()]
    buckets = defaultdict(dict)
    with ThreadPoolExecutor(max_workers=5) as pool:
        pulled = [job.result() for job in [pool.submit(fetch, *job) for job in jobs]]
    for field, venue, year, rows, _ in pulled:
        buckets[field, year][venue] = iter(rows)
    seen = set()
    selected = []
    for year, quota in QUOTAS.items():
        for field in VENUES:
            accepted = 0
            venues = buckets[field, year]
            while accepted < quota:
                progressed = False
                for venue in tuple(venues):
                    for row in venues[venue]:
                        key = normalize_title(row["title"])
                        identities = {key, row["openalex"], row["doi"]} - {None, ""}
                        if not seen.isdisjoint(identities):
                            continue
                        seen.update(identities)
                        selected.append(row)
                        accepted += 1
                        progressed = True
                        break
                    else:
                        del venues[venue]
                    if accepted == quota:
                        break
                if not progressed:
                    raise RuntimeError(f"{field} {year}: only {accepted} usable papers; quota {quota}")
    target = args.output
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = "".join(json.dumps({"id": ident, **row}, ensure_ascii=False) + "\n"
                         for ident, row in enumerate(selected, 1))
    target.write_text(serialized, encoding="utf-8")
    manifest = {
        "rows": len(selected), "openalex_as_of": as_of, "ccf_directory": DIRECTORY,
        "selection": ("2026 年 300 篇、2024–2025 年 500 篇、2021–2023 年 200 篇。"
                      "每个领域每年按来源轮流取样，每个来源内部按 OpenAlex 引用量降序。"
                      "长文按出版记录及可用的会务字段筛选，PVLDB 使用页数和标题启发式。"),
        "years": dict(Counter(row["year"] for row in selected)),
        "fields": dict(Counter(row["field"] for row in selected)),
        "venues": dict(Counter(row["venue"] for row in selected)),
        "venue_types": dict(Counter(row["venue_type"] for row in selected)),
        "queries": [url for *_, url in pulled],
        "sha256": hashlib.sha256(serialized.encode()).hexdigest(),
    }
    target.with_name("manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(f"Saved {len(selected)} records to {target}: {manifest['venues']}", flush=True)


if __name__ == "__main__":
    main()

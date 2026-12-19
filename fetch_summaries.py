#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Add Ganjoor poemSummary (with AI flag) to existing corpora and drop tafsir."""
import concurrent.futures as cf
import json
import os
import re
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
HDRS = {"User-Agent": "Mozilla/5.0 (hafez-bot summary fetcher)"}
AI_PREFIX = re.compile(r"^هوش مصنوعی\s*[:：]\s*")
FILES = [os.path.join(BASE, "corpus.json"), os.path.join(BASE, "corpus_molana.json")]


def parse_summary(raw):
    raw = (raw or "").strip()
    m = AI_PREFIX.match(raw)
    if m:
        return raw[m.end():].strip(), True
    return raw, False


def fetch_summary(item):
    pid, fname = item
    url = (
        f"https://api.ganjoor.net/api/ganjoor/poem/{pid}"
        "?catInfo=false&rhymes=false&recitations=false&images=false"
        "&songs=false&comments=false&verseDetails=false"
    )
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=HDRS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                r = json.load(resp)
            return pid, fname, parse_summary(r.get("poemSummary"))
        except Exception as e:
            if attempt == 2:
                print(f"ERR {pid}: {e}", flush=True)
                return pid, fname, ("", False)
            time.sleep(1.5 * (attempt + 1))


def main():
    corpora = {}
    by_id = {}
    missing = []
    for path in FILES:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        corpora[path] = data
        by_id[path] = {p["id"]: p for p in data}
        for p in data:
            if "summary" not in p:
                missing.append((p["id"], path))
    print("missing summaries:", len(missing), flush=True)
    if missing:
        done = 0
        with cf.ThreadPoolExecutor(max_workers=12) as ex:
            for pid, path, (summary, is_ai) in ex.map(fetch_summary, missing):
                p = by_id[path][pid]
                p["summary"] = summary
                p["summary_ai"] = is_ai
                done += 1
                if done % 250 == 0:
                    print("fetched", done, "/", len(missing), flush=True)
        for path, data in corpora.items():
            for p in data:
                p.pop("tafsir", None)
                p.setdefault("summary", "")
                p.setdefault("summary_ai", False)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=0)
            os.replace(tmp, path)
    print("done", flush=True)


if __name__ == "__main__":
    main()

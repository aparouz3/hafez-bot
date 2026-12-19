#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rebuild corpus.json from Ganjoor API (Hafez ghazals, cat id 24)."""
import concurrent.futures as cf
import json
import os
import re
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
AI_PREFIX = re.compile(r"^هوش مصنوعی\s*[:：]\s*")


def parse_summary(raw):
    raw = (raw or "").strip()
    m = AI_PREFIX.match(raw)
    if m:
        return raw[m.end():].strip(), True
    return raw, False


HDRS = {"User-Agent": "Mozilla/5.0 (hafez-bot corpus fetcher)"}


def get(url):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=HDRS), timeout=30))


def fetch_poem(item):
    pid, title, slug = item
    for attempt in range(3):
        try:
            r = get(
                f"https://api.ganjoor.net/api/ganjoor/poem/{pid}"
                "?catInfo=false&rhymes=false&recitations=false&images=false"
                "&songs=false&comments=false&verseDetails=false"
            )
            text = (r.get("plainText") or "").replace("\r\n", "\n").strip()
            if not text:
                raise ValueError("empty text")
            summary, summary_ai = parse_summary(r.get("poemSummary"))
            return {
                "id": pid,
                "title": r.get("title") or title,
                "slug": slug,
                "text": text,
                "url": "https://ganjoor.net" + (r.get("fullUrl") or f"/hafez/ghazal/{slug}"),
                "summary": summary,
                "summary_ai": summary_ai,
            }
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def main():
    meta = get("https://api.ganjoor.net/api/ganjoor/cat/24?poems=true")["cat"]["poems"]
    ids = [(p["id"], p["title"], p["urlSlug"]) for p in meta]
    print("ghazals:", len(ids))
    with cf.ThreadPoolExecutor(max_workers=12) as ex:
        poems = list(ex.map(fetch_poem, ids))
    with open(os.path.join(BASE, "corpus.json"), "w", encoding="utf-8") as f:
        json.dump(poems, f, ensure_ascii=False, indent=0)
    print("saved", len(poems), "poems")


if __name__ == "__main__":
    main()

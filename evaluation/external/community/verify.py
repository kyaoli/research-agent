"""Verify frozen local files and, optionally, recover the public first revisions and official reference locators."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urlsplit
from urllib.request import Request, urlopen

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[2]


def check(condition, message):
    if not condition:
        raise ValueError(message)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


class SourcePage(HTMLParser):
    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.anchors = set()
        self.words = []
        self.pre = []
        self.inside_pre = False
        self.pre_count = 0
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if attributes.get("id"):
            self.anchors.add(attributes["id"])
        if tag == "pre":
            self.inside_pre = True
            self.pre_count += 1

    def handle_endtag(self, tag):
        if tag == "pre":
            self.inside_pre = False

    def handle_data(self, text):
        self.words.append(text)
        if self.inside_pre:
            self.pre.append(text)


def get(url):
    req = Request(url, headers={"User-Agent": "research-agent-community-evaluation/1.0"})
    for attempt in range(3):
        try:
            with urlopen(req, timeout=15) as response:
                return response.read().decode("utf-8")
        except (HTTPError, URLError, TimeoutError) as error:
            if attempt == 2 or (isinstance(error, HTTPError) and error.code < 500 and error.code != 429):
                raise
            time.sleep(2 ** attempt)


def verify_split(name, online):
    folder = BASE / name
    frozen = load(folder / "freeze.json")
    files = frozen["sha256"]
    expected = {"cases.json", "gold.json"}
    cases = load(folder / "cases.json")
    gold = load(folder / "gold.json")
    ids = [case["id"] for case in cases]
    check(len(ids) == len(set(ids)) and ids == [item["id"] for item in gold], "question/gold ID mismatch")
    pages = {}
    remote_revisions = {}
    if online:
        guids = ";".join(case["revision_guid"] for case in cases)
        url = "https://api.stackexchange.com/2.3/revisions/" + guids + "?site=stackoverflow&filter=withbody"
        result = json.loads(get(url))
        remote_revisions = {item["revision_guid"]: item for item in result["items"]}
        check(len(remote_revisions) == len(cases), "incomplete Stack Exchange revision response")

    total_points = 0
    for case, reference in zip(cases, gold):
        ident = case["id"]
        check(case["split"] == name and case["track"] == "community", ident + ": wrong split or track")
        check(case["revision"] == 1 and len(case["documents"]) == 1, ident + ": first revision body required")
        disk_path = ROOT / case["documents"][0]
        expected.add(str(disk_path.relative_to(folder)))
        body = disk_path.read_bytes()
        check(digest(body) == case["body_sha256"], ident + ": original body hash differs")
        check(all(forbidden not in body.lower() for forbidden in (b"stackoverflow.com", b"stackexchange.com")),
              ident + ": forum URL in submitted body")
        check(set(case["web_domains"]) == {urlsplit(url).hostname for url in case["web_urls"]},
              ident + ": website scope differs from supplied pages")
        if online:
            saved = remote_revisions[case["revision_guid"]]
            date = datetime.fromtimestamp(saved["creation_date"], timezone.utc).isoformat()
            actual = (saved.get("revision_number"), saved["post_id"], html.unescape(saved["title"]),
                      html.unescape(saved["user"]["display_name"]), saved["content_license"], date)
            wanted = (1, case["question_id"], case["question"], case["author"], case["license"], case["posted_at"])
            check(actual == wanted, ident + ": public first-revision metadata differs")
            source = SourcePage(get(case["revision_source_url"]))
            check(source.pre_count == 1, ident + ": unable to locate original Markdown")
            original = "".join(source.pre).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
            check(original.encode() == body, ident + ": public first revision and uploaded body differ")

        points = reference["points"]
        check(2 <= len(points) <= 3 and len({p["id"] for p in points}) == len(points), ident + ": invalid points")
        for point in points:
            check(point["criterion"] and point["sources"], point["id"] + ": score anchors missing")
            for source in point["sources"]:
                url, fragment = urldefrag(source["url"])
                check(url in case["web_urls"] and fragment and source["locator"] and source["match"],
                      point["id"] + ": invalid source locator")
                if online:
                    if url not in pages:
                        parsed = SourcePage(get(url))
                        words = " ".join(" ".join(parsed.words).split()).casefold()
                        pages[url] = (parsed.anchors, words)
                    anchors, words = pages[url]
                    check(fragment in anchors and source["match"].casefold() in words,
                          point["id"] + ": check the current official document at " + source["url"])
        total_points += len(points)
    check(expected == set(files), "frozen file list differs")
    for filename, sha in files.items():
        check(digest((folder / filename).read_bytes()) == sha, filename + ": frozen file differs")
    return {
        "split": name,
        "questions": len(cases),
        "gold_points": total_points,
        "frozen_at_utc": frozen["frozen_at_utc"],
        "file_set_sha256": digest(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()),
        "online_checked": online,
        "first_revisions_checked_online": len(remote_revisions),
        "official_pages_checked_online": len(pages),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", required=True, choices=["diagnostic", "holdout"])
    parser.add_argument("--online", action="store_true", help="re-read attributable first revisions and official pages")
    args = parser.parse_args()
    try:
        print(json.dumps(verify_split(args.split, args.online), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)

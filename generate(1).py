#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wikipedia Pageviews ranking: fetch and store daily pageviews."""

from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, quote, urlparse

import requests

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
SETTINGS_FILE = BASE_DIR / "settings.json"
PAGEVIEWS_DIR = BASE_DIR / "pageviews"
API_BASE = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article"
USER_AGENT = (
    "WikipediaPageviewsRanking/2.0 "
    "(https://www.mediawiki.org/wiki/API:REST_API)"
)
REQUEST_TIMEOUT_SECONDS = 45
REQUEST_INTERVAL_SECONDS = 0.5
# Leave time for GitHub Actions to finish writing files and committing changes.
MAX_RUNTIME_SECONDS = 5 * 60 * 60

ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
LANG_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")


class ConfigurationError(Exception):
    pass


def load_json(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as file:
            value = json.load(file)
    except FileNotFoundError as exc:
        raise ConfigurationError(f"必要なファイルがありません: {path.name}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            f"{path.name} のJSON形式が不正です（{exc.lineno}行目）"
        ) from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"{path.name} の最上位はJSONオブジェクトにしてください")
    return value


def validate_settings(settings: dict) -> tuple[int, int]:
    retention = settings.get("retention_days")
    delay = settings.get("data_delay_days")
    if not isinstance(retention, int) or isinstance(retention, bool) or retention < 1:
        raise ConfigurationError("settings.json の retention_days は1以上の整数にしてください")
    if not isinstance(delay, int) or isinstance(delay, bool) or delay < 1:
        raise ConfigurationError("settings.json の data_delay_days は1以上の整数にしてください")
    periods = settings.get("periods")
    if not isinstance(periods, list) or not periods or any(
        not isinstance(x, int) or isinstance(x, bool) or x < 1 for x in periods
    ):
        raise ConfigurationError("settings.json の periods は1以上の整数の配列にしてください")
    return retention, delay


def parse_wikipedia_url(language: str, url: str, article_id: str) -> tuple[str, str]:
    """Validate a full Wikipedia URL and return (project, decoded article title)."""
    if not isinstance(language, str) or not LANG_PATTERN.fullmatch(language):
        raise ConfigurationError(f"記事ID {article_id}: 言語コードが不正です: {language!r}")
    if not isinstance(url, str) or not url:
        raise ConfigurationError(f"記事ID {article_id} / {language}: URLが空です")

    parsed = urlparse(url)
    expected_host = f"{language}.wikipedia.org"
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != expected_host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/wiki/")
    ):
        raise ConfigurationError(
            f"記事ID {article_id} / {language}: Wikipedia URLが不正です: {url}"
        )

    title = unquote(parsed.path[len("/wiki/"):]).replace(" ", "_")
    if not title or title.startswith("/"):
        raise ConfigurationError(f"記事ID {article_id} / {language}: 記事名をURLから取得できません")
    return expected_host, title


def validate_data(data: dict) -> list[dict]:
    articles = data.get("articles")
    categories = data.get("categories")
    if not isinstance(articles, list) or not isinstance(categories, list):
        raise ConfigurationError("data.json に articles と categories の配列が必要です")

    article_by_id = {}
    for article in articles:
        if not isinstance(article, dict):
            raise ConfigurationError("articles の各要素はオブジェクトにしてください")
        article_id = article.get("id")
        if not isinstance(article_id, str) or not ID_PATTERN.fullmatch(article_id):
            raise ConfigurationError(f"記事IDが不正です: {article_id!r}")
        if article_id in article_by_id:
            raise ConfigurationError(f"記事IDが重複しています: {article_id}")
        if not isinstance(article.get("name"), str) or not article["name"].strip():
            raise ConfigurationError(f"記事ID {article_id}: name が空です")
        pages = article.get("pages")
        if not isinstance(pages, dict):
            raise ConfigurationError(f"記事ID {article_id}: pages はオブジェクトにしてください")
        for language, url in pages.items():
            parse_wikipedia_url(language, url, article_id)
        article_by_id[article_id] = article

    category_ids = set()
    referenced_article_ids = set()

    def walk(items, location):
        if not isinstance(items, list):
            raise ConfigurationError(f"{location}: items は配列にしてください")
        for item in items:
            if not isinstance(item, dict):
                raise ConfigurationError(f"{location}: 分類項目はオブジェクトにしてください")
            category_id = item.get("id")
            if not isinstance(category_id, str) or not ID_PATTERN.fullmatch(category_id):
                raise ConfigurationError(f"分類IDが不正です: {category_id!r}")
            if category_id in category_ids:
                raise ConfigurationError(f"分類IDが重複しています: {category_id}")
            category_ids.add(category_id)
            ids = item.get("article_ids")
            if not isinstance(ids, list):
                raise ConfigurationError(f"分類ID {category_id}: article_ids は配列にしてください")
            for article_id in ids:
                if article_id not in article_by_id:
                    raise ConfigurationError(
                        f"分類ID {category_id}: 存在しない記事IDを参照しています: {article_id}"
                    )
                referenced_article_ids.add(article_id)
            walk(item.get("items", []), f"分類ID {category_id}")

    walk(categories, "categories")

    # The articles list is the single source of truth. Keep tracking an article
    # even if it is temporarily not assigned to a category.
    return list(article_by_id.values())


def date_range(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def read_existing_records() -> dict[date, dict[tuple[str, str], int]]:
    records: dict[date, dict[tuple[str, str], int]] = defaultdict(dict)
    if not PAGEVIEWS_DIR.exists():
        return records

    for path in sorted(PAGEVIEWS_DIR.glob("????-??-??.csv")):
        try:
            file_date = date.fromisoformat(path.stem)
        except ValueError:
            print(f"警告: ファイル名の日付が不正なため読み飛ばします: {path.name}")
            continue
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as file:
                reader = csv.DictReader(file)
                if reader.fieldnames != ["article_id", "lang", "views"]:
                    raise ValueError("CSVの列名が article_id,lang,views ではありません")
                for row in reader:
                    article_id = row["article_id"]
                    language = row["lang"]
                    views = int(row["views"])
                    if not article_id or not language or views < 0:
                        raise ValueError("不正なデータ行があります")
                    key = (article_id, language)
                    if key in records[file_date]:
                        raise ValueError(f"同じ記事・言語が重複しています: {key}")
                    records[file_date][key] = views
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ConfigurationError(f"{path.name} を読み込めません: {exc}") from exc
    return records


def save_date_file(file_date: date, day_records: dict[tuple[str, str], int]) -> None:
    PAGEVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    path = PAGEVIEWS_DIR / f"{file_date.isoformat()}.csv"
    temp_path = path.with_suffix(".csv.tmp")
    with temp_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["article_id", "lang", "views"])
        for (article_id, language), views in sorted(day_records.items()):
            writer.writerow([article_id, language, views])
    os.replace(temp_path, path)


def missing_ranges(
    days: list[date], records: dict[date, dict], article_id: str, language: str
) -> list[tuple[date, date]]:
    key = (article_id, language)
    missing = [day for day in days if key not in records.get(day, {})]
    if not missing:
        return []
    ranges = []
    first = previous = missing[0]
    for current in missing[1:]:
        if current == previous + timedelta(days=1):
            previous = current
        else:
            ranges.append((first, previous))
            first = previous = current
    ranges.append((first, previous))
    return ranges


def fetch_range(session: requests.Session, project: str, title: str,
                start: date, end: date) -> dict[date, int] | None:
    encoded_title = quote(title, safe="()!$&'*,;=:@-._~")
    url = (
        f"{API_BASE}/{project}/all-access/all-agents/"
        f"{encoded_title}/daily/{start:%Y%m%d}/{end:%Y%m%d}"
    )
    try:
        response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        print(f"  通信エラー: {exc}")
        return None

    if response.status_code == 404:
        # Wikimedia documents that 404 can mean either zero views or data not
        # loaded yet. Do not convert it to zero; retry it on a later run.
        print("  HTTP 404: 0閲覧数か未反映か判別できないため、未取得として残します")
        return None
    if response.status_code != 200:
        print(f"  HTTPエラー: {response.status_code} {response.reason}")
        return None

    try:
        payload = response.json()
        items = payload["items"]
        if not isinstance(items, list):
            raise ValueError("items が配列ではありません")
        values = {}
        for item in items:
            timestamp = item["timestamp"]
            item_date = datetime.strptime(timestamp[:8], "%Y%m%d").date()
            views = item["views"]
            if not isinstance(views, int) or isinstance(views, bool) or views < 0:
                raise ValueError(f"閲覧数が不正です: {views!r}")
            if start <= item_date <= end:
                values[item_date] = views
        # The API omits zero-view days from a successful (200) time series.
        # Therefore absent dates in a valid 200 response are recorded as zero.
        return {day: values.get(day, 0) for day in date_range(start, end)}
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        print(f"  API応答の解析エラー: {exc}")
        return None


def main() -> int:
    started = time.monotonic()
    try:
        data = load_json(DATA_FILE)
        settings = load_json(SETTINGS_FILE)
        retention_days, delay_days = validate_settings(settings)
        articles = validate_data(data)
    except ConfigurationError as exc:
        print(f"設定エラー: {exc}", file=sys.stderr)
        return 1

    now_jst = datetime.now(timezone(timedelta(hours=9)))
    target_date = now_jst.date() - timedelta(days=delay_days)
    first_date = target_date - timedelta(days=retention_days - 1)
    all_days = list(date_range(first_date, target_date))

    try:
        records = read_existing_records()
    except ConfigurationError as exc:
        print(f"データエラー: {exc}", file=sys.stderr)
        return 1

    PAGEVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    })

    print(f"対象期間: {first_date} ～ {target_date}（{len(all_days)}日）")
    print(f"記事数: {len(articles)}")
    print("取得済みデータは再取得せず、未取得日だけを補完します。")

    request_count = 0
    success_count = 0
    failure_count = 0
    stopped_by_time = False

    for article in articles:
        article_id = article["id"]
        for language, page_url in article["pages"].items():
            project, title = parse_wikipedia_url(language, page_url, article_id)
            article_missing = [
                day for day in all_days
                if (article_id, language) not in records.get(day, {})
            ]
            if not article_missing:
                continue

            ranges = missing_ranges(article_missing, records, article_id, language)
            for range_start, range_end in ranges:
                if time.monotonic() - started >= MAX_RUNTIME_SECONDS:
                    stopped_by_time = True
                    break

                print(
                    f"取得: {article['name']} [{language}] "
                    f"{range_start} ～ {range_end}"
                )
                result = fetch_range(session, project, title, range_start, range_end)
                request_count += 1
                if result is None:
                    failure_count += 1
                else:
                    success_count += 1
                    for day, views in result.items():
                        records.setdefault(day, {})[(article_id, language)] = views
                        # Persist each successful response immediately so a
                        # later timeout does not discard completed work.
                        save_date_file(day, records[day])
                time.sleep(REQUEST_INTERVAL_SECONDS)

            if stopped_by_time:
                break
        if stopped_by_time:
            break

    # Remove files older than the configured retention window.
    removed_count = 0
    cutoff = target_date - timedelta(days=retention_days - 1)
    for path in PAGEVIEWS_DIR.glob("????-??-??.csv"):
        try:
            file_date = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if file_date < cutoff:
            path.unlink()
            removed_count += 1

    print("\n処理結果")
    print(f"APIリクエスト数: {request_count}")
    print(f"成功: {success_count}")
    print(f"未取得・失敗: {failure_count}")
    print(f"古いCSV削除: {removed_count}件")
    if stopped_by_time:
        print("実行時間の安全上限に達したため中断しました。残りは次回実行時に取得します。")
    elif failure_count:
        print("失敗したデータは削除・0件化せず、次回以降に再取得します。")
    else:
        print("今回の対象データの取得処理が完了しました。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

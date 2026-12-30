#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wikipedia Pageviews ranking: aggregate daily CSV files into index.html."""

from __future__ import annotations

import csv
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
SETTINGS_FILE = BASE_DIR / "settings.json"
PAGEVIEWS_DIR = BASE_DIR / "pageviews"
INDEX_FILE = BASE_DIR / "index.html"

START_MARKER = "<!-- RANKING_DATA_START -->"
END_MARKER = "<!-- RANKING_DATA_END -->"
JST = timezone(timedelta(hours=9))


class ConfigurationError(Exception):
    """Raised when project configuration or source data is invalid."""


def load_json(path: Path) -> dict[str, Any]:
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


def validate_settings(settings: dict[str, Any]) -> tuple[int, list[int]]:
    retention = settings.get("retention_days")
    periods = settings.get("periods")

    if not isinstance(retention, int) or isinstance(retention, bool) or retention < 1:
        raise ConfigurationError("settings.json の retention_days は1以上の整数にしてください")
    if not isinstance(periods, list) or not periods:
        raise ConfigurationError("settings.json の periods は1つ以上の整数の配列にしてください")
    if any(not isinstance(x, int) or isinstance(x, bool) or x < 1 for x in periods):
        raise ConfigurationError("settings.json の periods は1以上の整数だけにしてください")
    if len(set(periods)) != len(periods):
        raise ConfigurationError("settings.json の periods に重複があります")
    if any(x > retention for x in periods):
        raise ConfigurationError(
            "settings.json の periods に retention_days を超える期間があります"
        )
    return retention, sorted(periods)


def validate_data(data: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    articles = data.get("articles")
    categories = data.get("categories")
    if not isinstance(articles, list) or not isinstance(categories, list):
        raise ConfigurationError("data.json に articles と categories の配列が必要です")

    article_by_id: dict[str, dict[str, Any]] = {}
    for article in articles:
        if not isinstance(article, dict):
            raise ConfigurationError("articles の各要素はオブジェクトにしてください")
        article_id = article.get("id")
        name = article.get("name")
        pages = article.get("pages")
        if not isinstance(article_id, str) or not article_id:
            raise ConfigurationError(f"記事IDが不正です: {article_id!r}")
        if article_id in article_by_id:
            raise ConfigurationError(f"記事IDが重複しています: {article_id}")
        if not isinstance(name, str) or not name.strip():
            raise ConfigurationError(f"記事ID {article_id}: name が空です")
        if not isinstance(pages, dict) or not pages:
            raise ConfigurationError(f"記事ID {article_id}: pages が空か不正です")
        if any(not isinstance(lang, str) or not isinstance(url, str) for lang, url in pages.items()):
            raise ConfigurationError(f"記事ID {article_id}: pages の内容が不正です")
        article_by_id[article_id] = {
            "id": article_id,
            "name": name,
            "pages": pages,
        }

    category_ids: set[str] = set()

    def validate_items(items: Any, location: str) -> None:
        if not isinstance(items, list):
            raise ConfigurationError(f"{location}: items は配列にしてください")
        for item in items:
            if not isinstance(item, dict):
                raise ConfigurationError(f"{location}: 分類項目はオブジェクトにしてください")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                raise ConfigurationError(f"分類IDが不正です: {item_id!r}")
            if item_id in category_ids:
                raise ConfigurationError(f"分類IDが重複しています: {item_id}")
            category_ids.add(item_id)
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ConfigurationError(f"分類ID {item_id}: name が空です")
            ids = item.get("article_ids", [])
            if not isinstance(ids, list):
                raise ConfigurationError(f"分類ID {item_id}: article_ids は配列にしてください")
            for article_id in ids:
                if article_id not in article_by_id:
                    raise ConfigurationError(
                        f"分類ID {item_id}: 存在しない記事IDを参照しています: {article_id}"
                    )
            validate_items(item.get("items", []), f"分類ID {item_id}")

    validate_items(categories, "categories")
    return article_by_id, categories


def load_daily_csvs(
    start_date: date,
    end_date: date,
    article_by_id: dict[str, dict[str, Any]],
) -> tuple[dict[date, dict[tuple[str, str], int]], list[date], list[str]]:
    """Load CSVs and return records, available dates, and warnings."""
    records: dict[date, dict[tuple[str, str], int]] = {}
    available_dates: list[date] = []
    warnings: list[str] = []

    expected_files = []
    current = start_date
    while current <= end_date:
        expected_files.append((current, PAGEVIEWS_DIR / f"{current.isoformat()}.csv"))
        current += timedelta(days=1)

    for file_date, path in expected_files:
        if not path.exists():
            continue

        day_records: dict[tuple[str, str], int] = {}
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as file:
                reader = csv.DictReader(file)
                if reader.fieldnames != ["article_id", "lang", "views"]:
                    raise ValueError("CSVの列名が article_id,lang,views ではありません")
                for line_number, row in enumerate(reader, start=2):
                    article_id = (row.get("article_id") or "").strip()
                    language = (row.get("lang") or "").strip()
                    raw_views = (row.get("views") or "").strip()
                    if not article_id or not language:
                        raise ValueError(f"{line_number}行目: article_id または lang が空です")
                    if article_id not in article_by_id:
                        warnings.append(
                            f"{path.name} {line_number}行目: data.jsonにない記事IDを読み飛ばしました: {article_id}"
                        )
                        continue
                    try:
                        views = int(raw_views)
                    except ValueError as exc:
                        raise ValueError(f"{line_number}行目: views が整数ではありません") from exc
                    if views < 0:
                        raise ValueError(f"{line_number}行目: views が負数です")
                    key = (article_id, language)
                    if key in day_records:
                        raise ValueError(
                            f"{line_number}行目: 同じ記事ID・言語が重複しています: {key}"
                        )
                    day_records[key] = views
        except (OSError, UnicodeError, csv.Error, ValueError) as exc:
            raise ConfigurationError(f"{path.name} を読み込めません: {exc}") from exc

        records[file_date] = day_records
        available_dates.append(file_date)

    return records, available_dates, warnings


def collect_article_ids(items: list[dict[str, Any]]) -> list[str]:
    result: list[str] = []

    def walk(nodes: list[dict[str, Any]]) -> None:
        for node in nodes:
            for article_id in node.get("article_ids", []):
                if article_id not in result:
                    result.append(article_id)
            walk(node.get("items", []))

    walk(items)
    return result


def build_rankings(
    article_by_id: dict[str, dict[str, Any]],
    categories: list[dict[str, Any]],
    records: dict[date, dict[tuple[str, str], int]],
    periods: list[int],
    target_date: date,
) -> dict[str, Any]:
    all_languages = sorted({
        language
        for article in article_by_id.values()
        for language in article["pages"].keys()
    })

    result: dict[str, Any] = {
        "target_date": target_date.isoformat(),
        "periods": {},
        "languages": all_languages,
        "articles": [
            {"id": article_id, "name": article["name"], "pages": article["pages"]}
            for article_id, article in article_by_id.items()
        ],
        "categories": categories,
    }

    for period in periods:
        first_date = target_date - timedelta(days=period - 1)
        expected_dates = [
            first_date + timedelta(days=offset) for offset in range(period)
        ]
        expected_keys = {
            (article_id, language)
            for article_id, article in article_by_id.items()
            for language in article["pages"]
        }
        # A day is complete only when every configured article/language pair
        # is present. generate.py may write a partial daily CSV after API errors.
        complete_dates = [
            day for day in expected_dates
            if day in records and expected_keys.issubset(records[day].keys())
        ]
        present_dates = [day for day in expected_dates if day in records]
        missing_dates = [
            day.isoformat() for day in expected_dates
            if day not in records or not expected_keys.issubset(records[day].keys())
        ]
        is_complete = len(complete_dates) == period

        totals: dict[str, dict[str, int]] = {
            article_id: {language: 0 for language in all_languages}
            for article_id in article_by_id
        }

        for day in present_dates:
            for (article_id, language), views in records[day].items():
                if article_id in totals and language in totals[article_id]:
                    totals[article_id][language] += views

        article_rows = []
        for article_id, article in article_by_id.items():
            language_views = totals[article_id]
            total_views = sum(language_views.values())
            article_rows.append({
                "id": article_id,
                "name": article["name"],
                "total_views": total_views,
                "language_views": language_views,
                "pages": article["pages"],
            })

        def sort_key(row: dict[str, Any]) -> tuple[int, str]:
            return (-row["total_views"], row["name"].casefold())

        article_rows.sort(key=sort_key)
        for index, row in enumerate(article_rows):
            if index == 0 or row["total_views"] != article_rows[index - 1]["total_views"]:
                row["rank"] = index + 1
            else:
                row["rank"] = article_rows[index - 1]["rank"]

        language_rankings: dict[str, list[dict[str, Any]]] = {}
        for language in all_languages:
            rows = [{
                "id": row["id"],
                "name": row["name"],
                "views": row["language_views"].get(language, 0),
                "page": row["pages"].get(language),
            } for row in article_rows if language in row["pages"]]
            rows.sort(key=lambda row: (-row["views"], row["name"].casefold()))
            for index, row in enumerate(rows):
                row["rank"] = (
                    index + 1 if index == 0 or row["views"] != rows[index - 1]["views"]
                    else rows[index - 1]["rank"]
                )
            language_rankings[language] = rows

        def build_category_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
            built = []
            for node in nodes:
                ids = collect_article_ids([node])
                rows = [row for row in article_rows if row["id"] in ids]
                built.append({
                    "id": node["id"],
                    "name": node["name"],
                    "children_label": node.get("children_label"),
                    "article_ids": node.get("article_ids", []),
                    "items": build_category_nodes(node.get("items", [])),
                    "ranking": rows,
                })
            return built

        result["periods"][str(period)] = {
            "days": period,
            "start_date": first_date.isoformat(),
            "end_date": target_date.isoformat(),
            "complete": is_complete,
            "available_days": len(complete_dates),
            "csv_days_present": len(present_dates),
            "missing_dates": missing_dates,
            "overall": article_rows,
            "languages": language_rankings,
            "categories": build_category_nodes(categories),
        }

    return result


def embed_data(index_path: Path, payload: dict[str, Any]) -> None:
    if not index_path.exists():
        raise ConfigurationError(
            "index.html がありません。先にindex.htmlを用意してください。"
        )

    html = index_path.read_text(encoding="utf-8")
    if html.count(START_MARKER) != 1 or html.count(END_MARKER) != 1:
        raise ConfigurationError(
            "index.html にランキングデータ用マーカーが各1つ必要です。\n"
            f"{START_MARKER}\n"
            f"{END_MARKER}"
        )
    start = html.index(START_MARKER) + len(START_MARKER)
    end = html.index(END_MARKER)
    if end < start:
        raise ConfigurationError("index.html のマーカー順序が不正です")

    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Prevent a string inside JSON from accidentally closing the script element.
    json_text = json_text.replace("</", "<\\/")
    replacement = (
        "\n<script id=\"ranking-data\" type=\"application/json\">\n"
        + json_text
        + "\n</script>\n"
    )
    updated = html[:start] + replacement + html[end:]

    temp_path = index_path.with_suffix(index_path.suffix + ".tmp")
    temp_path.write_text(updated, encoding="utf-8")
    temp_path.replace(index_path)


def main() -> int:
    try:
        data = load_json(DATA_FILE)
        settings = load_json(SETTINGS_FILE)
        retention_days, periods = validate_settings(settings)
        article_by_id, categories = validate_data(data)

        now_jst = datetime.now(JST).date()
        delay_days = settings.get("data_delay_days", 2)
        if not isinstance(delay_days, int) or isinstance(delay_days, bool) or delay_days < 1:
            raise ConfigurationError(
                "settings.json の data_delay_days は1以上の整数にしてください"
            )
        target_date = now_jst - timedelta(days=delay_days)
        first_date = target_date - timedelta(days=retention_days - 1)

        if not PAGEVIEWS_DIR.exists():
            raise ConfigurationError(
                "pageviews フォルダがありません。先に generate.py を実行してください。"
            )

        records, available_dates, warnings = load_daily_csvs(
            first_date, target_date, article_by_id
        )
        payload = build_rankings(
            article_by_id, categories, records, periods, target_date
        )
        embed_data(INDEX_FILE, payload)

    except ConfigurationError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1

    print("ランキングデータの集計が完了しました。")
    print(f"対象期間: {first_date} ～ {target_date}（最大{retention_days}日）")
    print(f"記事数: {len(article_by_id)}")
    print(f"読み込んだ日別CSV: {len(available_dates)}日")
    print(f"設定期間: {', '.join(str(x) for x in periods)}日")
    for period in periods:
        item = payload["periods"][str(period)]
        status = "完全" if item["complete"] else "データ不足"
        print(
            f"{period}日間: {status} "
            f"（取得済み {item['available_days']}/{period}日）"
        )
    for warning in warnings:
        print(f"警告: {warning}")
    print(f"更新ファイル: {INDEX_FILE.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

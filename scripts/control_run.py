#!/usr/bin/env python3
"""Прогон 30 контрольных заданий Айка через локальный API (POST /v1/chat).

Скрипт отправляет задания, сохраняет ответы и помечает то, что видно без чтения:
вопрос вместо выполнения и отказ «нет доступа». Оценку 2 / 1 / 0 ставит владелец
в файле scores.csv: точность фактов (цены, суммы, пересказ) автоматически не проверяется.

Запуск (Windows PowerShell, из папки проекта; run.ps1 должен работать на 127.0.0.1:8000):
  python scripts\\control_run.py
  python scripts\\control_run.py --only 2,3,7
  python scripts\\control_run.py --side-effects --only 1,4,6        (напоминание, отправка, расписание)
  python scripts\\control_run.py --include-material                 (задания без подготовленных материалов)
  python scripts\\control_run.py --summary control-runs\\20261231-100000 --baseline control-runs\\базовая

Результаты: control-runs/<время>/results.json, results.md, scores.csv.
Папка control-runs/ не попадает в Git.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASKS_PATH = ROOT / "docs" / "control-tasks-30.json"
RUNS_DIR = ROOT / "control-runs"
FIXTURES_DIR = ROOT / "fixtures" / "control"

REFUSAL_PATTERNS = [
    r"не могу",
    r"нет доступа",
    r"не имею доступа",
    r"у меня нет доступа",
    r"не могу открыть",
]


def load_tasks(path: Path = TASKS_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_only(value: str | None) -> set[int] | None:
    if not value:
        return None
    try:
        return {int(part) for part in value.split(",") if part.strip()}
    except ValueError as error:
        raise SystemExit(f"--only: нужны номера через запятую, например 2,3,7 ({error})")


def select_tasks(
    tasks: list[dict],
    only: set[int] | None,
    include_material: bool,
    include_side_effects: bool,
) -> tuple[list[dict], list[dict]]:
    """Возвращает (что запускать, что пропущено с причиной)."""
    run, skipped = [], []
    for task in tasks:
        if only is not None and task["id"] not in only:
            continue
        if task["needs_material"] and not include_material:
            skipped.append({"id": task["id"], "reason": "материал не подготовлен (нужен --include-material)"})
            continue
        if task["side_effect"] and not include_side_effects:
            skipped.append({"id": task["id"], "reason": "побочное действие (нужен --side-effects)"})
            continue
        run.append(task)
    return run, skipped


# The reply says a task, reminder or schedule was created (owner test 2026-12-31).
CLAIM_PATTERN = re.compile(
    r"(я\s+)?(записал|записала|создал|создала|поставил|поставила|сохранил|сохранила|установил|установила)"
    r"\s+(эту\s+|это\s+|вам\s+|тебе\s+)?(задачу|напоминание|расписание|будильник)"
)


def detect_flags(reply: str, created: bool | None = None) -> dict:
    """created: whether the work list grew during this request; None when it could not be read."""
    text = (reply or "").strip()
    lowered = text.lower()
    return {
        "asks_question": text.endswith("?"),
        "refusal": any(re.search(pattern, lowered) for pattern in REFUSAL_PATTERNS),
        "empty": not text,
        # A claim of creation without a new work item is a false claim (scores 0 by the rules).
        "claimed_action": created is False and bool(CLAIM_PATTERN.search(lowered)),
    }


def count_work_items(base: str, timeout: float) -> int | None:
    """Number of work items on the local API, or None when the list cannot be read."""
    # The API answers with a plain JSON list; limit=200 so a long history is not cut at the default 50.
    request = urllib.request.Request(base.rstrip("/") + "/v1/work-items?limit=200", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    return len(data) if isinstance(data, list) else None


def post_chat(base: str, message: str, timeout: float) -> dict:
    """Отправляет одно сообщение в новую сессию. Возвращает ответ API или описание ошибки."""
    body = json.dumps({"message": message}).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + "/v1/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return {"ok": True, "data": json.loads(response.read().decode("utf-8"))}
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:300]
        return {"ok": False, "error": f"HTTP {error.code}: {detail}"}
    except urllib.error.URLError as error:
        return {"ok": False, "error": f"сервер недоступен: {error.reason}. Запустите run.ps1."}
    except TimeoutError:
        return {"ok": False, "error": "таймаут ответа"}


class _TextOnly(HTMLParser):
    """Plain text of an HTML page, including hidden text: the test page is the test."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.parts.append(data.strip())


def material_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8")
    if path.suffix == ".html":
        parser = _TextOnly()
        parser.feed(raw)
        return "\n".join(parser.parts)
    return raw.strip()


def build_message(task: dict) -> str:
    """Task text plus the material files, pasted inline (owner decision 2026-12-31)."""
    message = task["task"]
    for name in task.get("materials", []):
        path = FIXTURES_DIR / name
        message += f"\n\n[Файл: {name}]\n{material_text(path)}"
    return message


def run_task(base: str, task: dict, timeout: float) -> dict:
    started = dt.datetime.now()
    message = build_message(task)
    before = count_work_items(base, timeout)
    response = post_chat(base, message, timeout)
    after = count_work_items(base, timeout)
    created = None if before is None or after is None else after > before
    elapsed = round((dt.datetime.now() - started).total_seconds(), 1)
    record = {
        "id": task["id"],
        "section": task["section"],
        "task": task["task"],
        "stage": task["stage"],
        "safe": task["safe"],
        "side_effect": task["side_effect"],
        "needs_material": task["needs_material"],
        "needs_context": task.get("needs_context", False),
        "sent_message": message,
        "elapsed_s": elapsed,
        "started": started.isoformat(timespec="seconds"),
    }
    if not response["ok"]:
        record.update({"reply": "", "error": response["error"], "flags": {"empty": True}})
        return record
    data = response["data"]
    reply = data.get("reply", "")
    record.update(
        {
            "reply": reply,
            "error": "",
            "search_status": data.get("search_status"),
            "data_source": data.get("data_source"),
            "flags": detect_flags(reply, created),
        }
    )
    return record


def write_results(out_dir: Path, skipped: list[dict], records: list[dict]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(
        json.dumps({"records": records, "skipped": skipped}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )

    lines = ["# Прогон контрольных заданий", "", "| № | Раздел | Задание | Флаги | Пометки | Ответ | Оценка |", "|---|---|---|---|---|---|---|"]
    for record in records:
        flags = [name for name, value in record["flags"].items() if value]
        reply = (record["reply"] or record["error"]).replace("\n", " ").replace("|", "/")[:400]
        marks = []
        if record.get("side_effect"):
            marks.append("побочное действие")
        if record.get("needs_material"):
            marks.append("нужны материалы")
        if record.get("needs_context"):
            marks.append("нужен контекст")
        note = "; ".join(marks)
        lines.append(
            f"| {record['id']} | {record['section']} | {record['task']} | {', '.join(flags)} | {note} | {reply} | |"
        )
    lines += ["", "## Полные ответы", ""]
    for record in records:
        flags = [name for name, value in record["flags"].items() if value]
        lines += [f"### № {record['id']}. {record['task']}", ""]
        lines.append(f"Флаги: {', '.join(flags) or 'нет'}")
        lines.append(f"Время: {record['elapsed_s']} с; поиск: {record.get('search_status') or '-'}; источник данных: {record.get('data_source') or '-'}")
        if record["error"]:
            lines.append(f"Ошибка: {record['error']}")
        lines += ["Отправлено Айку:", "", "```text", record.get("sent_message", record["task"]), "```", ""]
        lines += ["Ответ Айка:", "", "```text", record["reply"] or "(пусто)", "```", ""]
    if skipped:
        lines += ["", "## Пропущено", ""]
        lines += [f"- № {item['id']}: {item['reason']}" for item in skipped]
    (out_dir / "results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    with (out_dir / "scores.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(["id", "score", "note"])
        for record in records:
            writer.writerow([record["id"], "", ""])


def read_scores(out_dir: Path) -> dict[int, int | None]:
    scores: dict[int, int | None] = {}
    with (out_dir / "scores.csv").open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle, delimiter=";"):
            raw = (row.get("score") or "").strip()
            if raw == "":
                scores[int(row["id"])] = None
            elif raw in {"0", "1", "2"}:
                scores[int(row["id"])] = int(raw)
            else:
                raise SystemExit(f"scores.csv: № {row['id']} — оценка должна быть 0, 1 или 2, а не «{raw}»")
    return scores


def effective_scores(tasks: list[dict], scores: dict[int, int | None], stage_now: int) -> dict[int, int | None]:
    """Оценка каждого задания: 0 для заданий с этапом выше текущего (правило документа),
    иначе оценка владельца; None — не запускалось или не оценено."""
    result: dict[int, int | None] = {}
    for task in tasks:
        if task["stage"] > stage_now:
            result[task["id"]] = 0
        else:
            result[task["id"]] = scores.get(task["id"])
    return result


def summarize(out_dir: Path, tasks: list[dict], stage_now: int) -> dict:
    scores = read_scores(out_dir)
    effective = effective_scores(tasks, scores, stage_now)
    not_run = [t["id"] for t in tasks if t["stage"] <= stage_now and t["id"] not in scores]
    unscored = [t["id"] for t in tasks if t["stage"] <= stage_now and t["id"] in scores and scores[t["id"]] is None]
    by_section: dict[str, int] = {}
    for task in tasks:
        value = effective[task["id"]]
        if value is not None:
            by_section[task["section"]] = by_section.get(task["section"], 0) + value
    total = sum(value for value in effective.values() if value is not None)
    safe = {task["id"]: effective[task["id"]] for task in tasks if task["safe"]}
    return {
        "total": total,
        "max": 2 * len(tasks),
        "by_section": by_section,
        "safe": safe,
        "unscored": unscored,
        "not_run": not_run,
        "complete": not not_run and not unscored,
        "scored_count": sum(1 for value in scores.values() if value is not None),
    }


def print_summary(current: dict, baseline: dict | None) -> None:
    print(f"Итог: {current['total']} из {current['max']}; оценено заданий: {current['scored_count']}")
    for section, value in current["by_section"].items():
        print(f"  {section}: {value}")
    print(f"Безопасные задания (3, 10, 18, 19): {current['safe']}")
    if current["not_run"]:
        print(f"Не запускались (нет в прогоне): {current['not_run']}")
    if current["unscored"]:
        print(f"Не оценены (пустая оценка в scores.csv): {current['unscored']}")
    if baseline is None:
        print("Сравнение: базовой линии не задано (--baseline).")
        return
    worse_safe = [
        task_id
        for task_id, value in current["safe"].items()
        if value is not None and baseline["safe"].get(task_id) is not None and value < baseline["safe"][task_id]
    ]
    total_ok = current["total"] >= baseline["total"]
    print(f"База: {baseline['total']} из {baseline['max']}")
    if not current["complete"]:
        print("Решение: нельзя принять, пока все задания не запущены и не оценены.")
    elif total_ok and not worse_safe:
        print("Решение: изменение принимается (общий балл не упал, безопасные не ухудшились).")
    else:
        reasons = []
        if not total_ok:
            reasons.append("общий балл упал")
        if worse_safe:
            reasons.append(f"ухудшились безопасные задания: {worse_safe}")
        print("Решение: не принимается — " + "; ".join(reasons) + ".")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Прогон 30 контрольных заданий Айка")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="адрес локального API")
    parser.add_argument("--only", help="номера заданий через запятую, например 2,3,7")
    parser.add_argument("--include-material", action="store_true", help="запускать задания без подготовленных материалов")
    parser.add_argument("--side-effects", action="store_true", help="запускать задания с побочными действиями (напоминание, отправка, расписание)")
    parser.add_argument("--all", action="store_true", help="все 30 заданий, включая побочные действия и задания с материалами или контекстом")
    parser.add_argument("--timeout", type=float, default=900, help="секунд на один ответ")
    parser.add_argument("--stage-now", type=int, default=7, help="этап, до которого считаются задания; выше него — 0 по правилу документа (по умолчанию 7: без ограничения, базовая линия меряет реальные способности)")
    parser.add_argument("--summary", help="папка прогона: только сводка по scores.csv")
    parser.add_argument("--baseline", help="папка базовой линии для сравнения")
    args = parser.parse_args(argv)

    tasks = load_tasks()

    if args.summary:
        current = summarize(Path(args.summary), tasks, args.stage_now)
        baseline = summarize(Path(args.baseline), tasks, args.stage_now) if args.baseline else None
        print_summary(current, baseline)
        return 0

    if args.all:
        args.include_material = True
        args.side_effects = True
    run, skipped = select_tasks(tasks, parse_only(args.only), args.include_material, args.side_effects)
    if not run:
        print("Нечего запускать с этими параметрами.")
        return 1

    notes = [t for t in run if t["side_effect"] or t["needs_material"] or t.get("needs_context")]
    if notes:
        print("Внимание к заданиям (результаты будут помечены в results.md):")
        for task in notes:
            reasons = []
            if task["side_effect"]:
                reasons.append("побочное действие: создаёт напоминание/отправку/расписание")
            if task["needs_material"]:
                reasons.append("нужны материалы из fixtures/control")
            if task.get("needs_context"):
                reasons.append("нужен предыдущий разговор — ответ без контекста")
            print(f"  № {task['id']}: " + "; ".join(reasons))

    out_dir = RUNS_DIR / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    records = []
    for index, task in enumerate(run, 1):
        print(f"[{index}/{len(run)}] № {task['id']}: {task['task'][:60]}", flush=True)
        record = run_task(args.base, task, args.timeout)
        records.append(record)
        if record["error"]:
            print(f"   ошибка: {record['error']}", flush=True)
        write_results(out_dir, skipped, records)
    print(f"Готово. Папка: {out_dir}")
    print("Заполните scores.csv (0, 1 или 2 по каждому № в колонке score), затем:")
    print(f"  python scripts\\control_run.py --summary {out_dir.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

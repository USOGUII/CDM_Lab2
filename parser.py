#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ЛР2 — Парсер данных ЧПУ (цифровой цех).

Периодически запрашивает JSON с данными станка по адресу
https://karasevv.com/test/mt_data.json, разбирает его, проверяет
корректность значений (выход осей за рабочие диапазоны и пр.) и
выводит сводку. Каждый результат пишется в лог data_log.jsonl.

Режимы запуска:
    python parser.py --once            # один запрос и выход
    python parser.py                   # опрос каждые 60 секунд
    python parser.py --interval 30     # опрос каждые 30 секунд
    python parser.py --at 09:00 13:00  # запросы в указанные часы (каждый день)
    python parser.py --interval 5 --duration 60   # тест: работать 60 секунд
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_URL = "https://karasevv.com/test/mt_data.json"
AXES = ("x", "y", "z", "a", "c")
LOG_PATH = Path(__file__).with_name("data_log.jsonl")


def now_str() -> str:
    return datetime.now().strftime("%d.%m.%Y %H:%M:%S")


def fetch_json(url: str, timeout: int = 15, retries: int = 2):
    """Запрашивает URL с повторными попытками; бросает исключение, если не вышло."""
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LR2-CNC-parser/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                raw = resp.read().decode("utf-8")
            return json.loads(raw)
        except Exception as err:
            last_err = err
            if attempt < retries:
                time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"Не удалось получить данные: {last_err}") from last_err


def validate(machine: dict) -> list:
    """Проверяет данные станка; возвращает список найденных аномалий."""
    problems = []
    axes = machine.get("axes") or {}
    for ax in AXES:
        entry = axes.get(ax)
        if not isinstance(entry, dict):
            problems.append(f"ось {ax.upper()}: блок с данными отсутствует")
            continue
        cur = entry.get("current_position")
        lo = entry.get("min_position")
        hi = entry.get("max_position")
        units = entry.get("units", "")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (cur, lo, hi)):
            problems.append(f"ось {ax.upper()}: некорректные поля (cur={cur}, min={lo}, max={hi})")
            continue
        if cur < lo or cur > hi:
            problems.append(
                f"ось {ax.upper()}: текущая позиция {cur} {units} вне диапазона [{lo}; {hi}] {units}"
            )
    if not machine.get("machine_id"):
        problems.append("не указан machine_id")
    status = machine.get("status")
    if status not in ("running", "stopped", "idle", "error", "maintenance"):
        problems.append(f"неизвестный статус станка: {status!r}")
    return problems


def report(machine: dict, problems: list) -> None:
    """Печатает человекочитаемую сводку по данным станка."""
    axes = machine.get("axes") or {}
    spindle = machine.get("spindle") or {}
    tool = machine.get("tool_changer") or {}
    zero = machine.get("workpiece_zero") or {}
    print(f"==== {machine.get('machine_id', '?')} | {machine.get('model', '?')} | {now_str()} ====")
    print(f"Статус: {machine.get('status', '?')}   данные от: {machine.get('timestamp', '?')}")
    print("Оси:")
    for ax in AXES:
        entry = axes.get(ax) or {}
        cur, lo, hi = entry.get("current_position"), entry.get("min_position"), entry.get("max_position")
        bad = ""
        if isinstance(cur, (int, float)) and isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            if cur < lo or cur > hi:
                bad = "  <-- ВНЕ ДИАПАЗОНА"
        print(f"  {ax.upper()}: {cur} {entry.get('units', '')}  (допустимо [{lo}; {hi}]){bad}")
    print(f"Шпиндель: {spindle.get('speed', '?')} {spindle.get('units', '')}, позиция: {spindle.get('position', '?')}")
    print(f"Инструмент: номер {tool.get('current_tool', '?')}, позиция: {tool.get('position', '?')}")
    print(f"Нулевая точка детали: X={zero.get('x', '?')} Y={zero.get('y', '?')} Z={zero.get('z', '?')}")
    if problems:
        print(f"Аномалии ({len(problems)}):")
        for p in problems:
            print(f"  ! {p}")
    else:
        print("Аномалии: не обнаружены")
    print()


def log_entry(machine, problems: list, error) -> None:
    """Дописывает результат опроса в JSONL-лог."""
    rec = {
        "received_at": datetime.now().isoformat(timespec="seconds"),
        "ok": error is None,
        "anomalies": problems,
    }
    if error:
        rec["error"] = error
    if machine is not None:
        rec["data"] = machine
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def run_once(url: str) -> None:
    """Один цикл: запрос -> парсинг -> валидация -> вывод -> лог."""
    try:
        payload = fetch_json(url)
        machine = payload["cnc_machine"]
    except Exception as err:
        print(f"[{now_str()}] ОШИБКА: {err}")
        log_entry(None, [], str(err))
        return
    problems = validate(machine)
    report(machine, problems)
    log_entry(machine, problems, None)


def parse_hhmm(value: str) -> timedelta:
    hh, mm = value.split(":")
    return timedelta(hours=int(hh), minutes=int(mm))


def run_schedule(url: str, mode: str, interval: int, at_times: list, duration) -> None:
    started = time.time()

    def expired() -> bool:
        return duration is not None and (time.time() - started) >= duration

    if mode == "interval":
        print(f"[{now_str()}] Режим опроса каждые {interval} с (остановка: Ctrl+C)")
        while not expired():
            run_once(url)
            time.sleep(interval)
        return

    # Режим фиксированных часов: запросы в заданные HH:MM каждый день.
    targets = [parse_hhmm(t) for t in at_times]
    print(f"[{now_str()}] Режим запросов в {', '.join(at_times)} (местное время)")
    while not expired():
        now = datetime.now()
        today = now.replace(second=0, microsecond=0)
        candidates = [today + t for t in targets]
        nxt = min(candidates, key=lambda dt: dt if dt > now else dt + timedelta(days=1))
        wait = (nxt - datetime.now()).total_seconds()
        print(f"[{now_str()}] Следующий запрос: {nxt:%H:%M} (через {wait:.0f} с)")
        while wait > 0 and not expired():
            time.sleep(min(wait, 60))
            wait = (nxt - datetime.now()).total_seconds()
        if expired():
            return
        run_once(url)
        time.sleep(61)  # не повторять запрос в ту же минуту


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Парсер данных ЧПУ (ЛР2)")
    ap.add_argument("--url", default=DEFAULT_URL, help="URL источника JSON")
    ap.add_argument("--once", action="store_true", help="один запрос и выход")
    ap.add_argument("--interval", type=int, default=60, help="период опроса, секунд (по умолчанию 60)")
    ap.add_argument("--at", nargs="+", metavar="HH:MM", help="запросы в указанные часы (каждый день)")
    ap.add_argument("--duration", type=int, default=None, help="ограничить время работы, секунд (для теста)")
    args = ap.parse_args()

    if args.once:
        run_once(args.url)
    elif args.at:
        run_schedule(args.url, "at", args.interval, args.at, args.duration)
    else:
        run_schedule(args.url, "interval", args.interval, [], args.duration)


if __name__ == "__main__":
    main()
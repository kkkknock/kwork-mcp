"""Command line interface: scan, queue, next, mark, status.

The autopilot never sends offers. It only reads the public project list, prepares
drafts and tracks local limits. Sending is done through the MCP server
(``prepare_write`` -> user confirmation -> ``commit_write``).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import logging
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import draft, fetch, filters, limits
from .config import Config, ConfigError
from .models import Project, format_days, format_money, from_iso, get_timezone, now_utc
from .state import VALID_QUEUE_STATUSES, State, StateError

log = logging.getLogger("autopilot")


def _setup_console() -> None:
    """Force UTF-8 on the real Windows console so Russian output and ₽ do not crash.

    Only the interpreter's own streams are touched; redirected test captures keep
    their encoding.
    """
    pairs = ((sys.stdout, getattr(sys, "__stdout__", None)), (sys.stderr, getattr(sys, "__stderr__", None)))
    for stream, original in pairs:
        if stream is None or original is None or stream is not original:
            continue
        if isinstance(stream, io.TextIOWrapper):
            with contextlib.suppress(AttributeError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def _fmt_dt(dt: datetime | None, config: Config) -> str:
    if dt is None:
        return "—"
    local = now_utc(dt).astimezone(get_timezone(config.limits.timezone_name))
    return local.strftime("%d.%m %H:%M МСК")


def _parse_now(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = from_iso(value)
    if parsed is None:
        raise SystemExit(f"не удалось разобрать --now {value!r} (нужен ISO-8601)")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m autopilot",
        description="Человекоподобный автопилот Kwork: только чтение биржи, фильтры, очередь черновиков. Отклики не отправляются.",
    )
    parser.add_argument(
        "--config", type=Path, default=None, help="путь к config.yaml (по умолчанию autopilot/config.yaml)"
    )
    parser.add_argument("--db", type=Path, default=None, help="путь к SQLite (по умолчанию data/autopilot.db)")
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="режим по умолчанию: никаких сетевых записей, только чтение",
    )
    parser.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="не используется: автопилот не умеет отправлять отклики",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="подробный лог в stderr")
    parser.add_argument("--now", default=None, help=argparse.SUPPRESS)

    sub = parser.add_subparsers(dest="command", required=True, metavar="команда")

    def add_common_overrides(subparser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        # Allow --now/--db/--config after the subcommand as well; SUPPRESS keeps
        # the value parsed by the top-level parser when the option is omitted.
        subparser.add_argument("--now", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        subparser.add_argument("--db", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        subparser.add_argument("--config", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        subparser.add_argument(
            "--dry-run",
            dest="dry_run",
            action="store_true",
            default=argparse.SUPPRESS,
            help="режим по умолчанию: никаких сетевых записей, только чтение",
        )
        subparser.add_argument(
            "--no-dry-run",
            dest="dry_run",
            action="store_false",
            default=argparse.SUPPRESS,
            help="не используется: автопилот не умеет отправлять отклики",
        )
        return subparser

    scan = add_common_overrides(
        sub.add_parser("scan", help="собрать заказы, отфильтровать, записать в БД и показать топ")
    )
    scan.add_argument(
        "--pages",
        type=int,
        default=None,
        help="сколько страниц биржи взять (по умолчанию все до last_page, максимум 31)",
    )
    scan.add_argument("--limit", type=int, default=None, help="остановиться после N заказов")
    scan.add_argument("--top", type=int, default=10, help="сколько заказов показать (по умолчанию 10)")
    scan.add_argument("--offline", action="store_true", help="не ходить в сеть, взять data/projects.json")
    scan.add_argument("--no-cache", action="store_true", help="не сохранять и не использовать кэш")
    scan.add_argument("--fixture", type=Path, default=None, help="взять заказы из JSON/HTML-фикстуры (без сети)")

    queue = add_common_overrides(sub.add_parser("queue", help="сформировать очередь с черновиками (не отправляет)"))
    queue.add_argument("--top", type=int, default=5, help="сколько проектов поставить в очередь (по умолчанию 5)")
    queue.add_argument("--min-score", type=float, default=0.0, help="минимальный score проекта")

    add_common_overrides(sub.add_parser("next", help="показать следующий отклик, когда он разрешён лимитами"))

    mark = add_common_overrides(sub.add_parser("mark", help="сменить статус элемента очереди"))
    mark.add_argument("project_id", type=int, help="id проекта")
    mark.add_argument("status", choices=VALID_QUEUE_STATUSES, help="новый статус")

    add_common_overrides(sub.add_parser("status", help="показать лимиты, отправки за окно, следующий слот и очередь"))
    return parser


def _source_projects(args: argparse.Namespace, config: Config) -> tuple[list[Project], str, bool, str | None, int]:
    """Return (projects, source label, from_cache, warning, pages_fetched)."""
    cache_path = None if args.no_cache else config.cache_path()
    if args.fixture:
        projects = fetch.load_fixture(args.fixture)
        if args.limit:
            projects = projects[: args.limit]
        return projects, f"фикстура {args.fixture}", False, None, 0
    if args.offline:
        if not cache_path:
            raise fetch.FetchError("--offline несовместим с --no-cache")
        result = fetch.fetch_projects(offline=True, cache_path=cache_path, limit=args.limit)
        return result.projects, "кэш data/projects.json", True, None, 0
    result = fetch.fetch_projects(
        pages=args.pages,
        limit=args.limit,
        cache_path=cache_path,
    )
    return result.projects, "kwork.ru/projects", result.cached, result.warning, result.pages_fetched


def cmd_scan(args: argparse.Namespace, config: Config, state: State, now: datetime | None) -> int:
    moment = now or now_utc()
    projects, source, cached, warning, pages_fetched = _source_projects(args, config)
    evaluations = filters.evaluate_all(projects, config, now=moment)
    passed = [ev for ev in evaluations if ev.passed]
    skipped = [ev for ev in evaluations if not ev.passed]

    new_count = 0
    for ev in evaluations:
        if state.project_row(ev.project.id) is None:
            new_count += 1
        state.upsert_project(
            ev.project,
            score=ev.score if ev.passed else 0.0,
            status="new" if ev.passed else "skipped",
            skip_reason="; ".join(ev.skip_reasons),
            now=moment,
        )

    print("Режим: dry-run — Kwork только читается, отклики не отправляются.")
    print(f"Источник: {source}" + (" (кэш)" if cached and source.startswith("kwork") else ""))
    if warning:
        print(f"Предупреждение: {warning}")
    pages_note = f" (страниц: {pages_fetched})" if pages_fetched else ""
    print(f"Собрано заказов: {len(projects)}{pages_note}")
    print(f"Прошло фильтры: {len(passed)}, отсеяно: {len(skipped)}, впервые в базе: {new_count}")

    breakdown = filters.skip_breakdown(evaluations)
    if breakdown:
        print("Причины отсева: " + "; ".join(f"{reason} — {count}" for reason, count in breakdown[:8]))

    top = sorted(passed, key=lambda ev: (-ev.score, -ev.project.id))[: max(0, args.top)]
    if not top:
        print("\nПодходящих проектов нет. Ослабьте правила в config.yaml или повторите scan позже.")
        return 0
    print(f"\nТоп-{len(top)}:")
    for index, ev in enumerate(top, 1):
        project = ev.project
        status = state.project_status(project.id) or "new"
        print(
            f"{index:2d}. #{project.id}  {format_money(project.budget)}  {project.max_days} дн.  "
            f"откликов: {project.offers_count}  ~{format_money(ev.hourly_rate)}/ч  "
            f"score {ev.score:.1f}  [{status}]  {project.name}"
        )
        print(f"    почему: {'; '.join(ev.why)}")
    print("\nДальше: python -m autopilot queue --top 5")
    return 0


def _buyer_on_cooldown(project: Project, state: State, config: Config, now: datetime) -> bool:
    if not project.buyer:
        return False
    last = state.buyer_last_offer(project.buyer)
    if last is None:
        return False
    return now - last < timedelta(days=config.limits.buyer_cooldown_days)


def cmd_queue(args: argparse.Namespace, config: Config, state: State, now: datetime | None) -> int:
    moment = now or now_utc()
    rows = state.projects_by_status("new", min_score=args.min_score)
    selected: list[tuple[Project, filters.Evaluation]] = []
    cooldown_skipped = 0
    for row in rows:
        if state.is_queued(row["id"]):
            continue
        project = Project.from_state_row(row)
        if _buyer_on_cooldown(project, state, config, moment):
            cooldown_skipped += 1
            continue
        evaluation = filters.evaluate(project, config, now=moment)
        if not evaluation.passed:
            continue
        selected.append((project, evaluation))
        if len(selected) >= max(0, args.top):
            break

    if not selected:
        print("Нет подходящих проектов для очереди. Сначала scan или ослабьте --min-score / правила.")
        return 0

    slots = limits.plan_slots(state, config, len(selected), now=moment)
    if not slots:
        print(
            "Очередь не создана: есть отправка в статусе unknown. Сверьте её (reconcile_write) и отметьте sent/skipped."
        )
        return 1

    created = 0
    for (project, evaluation), slot in zip(selected, slots, strict=True):
        generated = draft.generate_draft(project, evaluation, config, now=moment)
        ok = state.queue_project(
            project.id,
            draft_text=generated.text,
            price=generated.price,
            due_at=slot,
            offer_title=generated.title,
            duration_days=generated.duration_days,
            now=moment,
        )
        if not ok:
            continue
        created += 1
        print(
            f"В очередь: #{project.id} «{project.name}» — {format_money(generated.price)}, "
            f"срок {format_days(generated.duration_days)}, слот {_fmt_dt(slot, config)}, "
            f"score {evaluation.score:.1f}"
        )
    if cooldown_skipped:
        print(f"Пропущено из-за 30-дневной паузы по заказчику: {cooldown_skipped}")
    print(f"\nДобавлено в очередь: {created}. Отклики не отправлялись.")
    print("Дальше: python -m autopilot next")
    return 0


def _print_next(row: dict[str, Any], project: Project, config: Config) -> None:
    due = from_iso(row["due_at"])
    print(f"Следующий отклик: #{project.id} «{project.name}»")
    print(f"Заказчик: {project.buyer or '—'} (найм {project.buyer_hired}%, проектов {project.buyer_wants})")
    print(
        f"Бюджет: {format_money(project.budget)} (максимум {format_money(project.possible_budget)}) | "
        f"срок: {project.max_days} дн. | откликов: {project.offers_count}"
    )
    print(f"Ссылка: {project.url}")
    print(f"Статус в очереди: {row['status']} | слот: {_fmt_dt(due, config)}")
    print()
    text = str(row["draft_text"])
    print(f"--- ЧЕРНОВИК ({len(text)} знаков) ---")
    print(text)
    print("--- КОНЕЦ ЧЕРНОВИКА ---")
    print()
    print("Для MCP prepare_write (action: submit_offer):")
    print(f"  project_id: {project.id}")
    print(f"  title: {row['offer_title'] or project.name}")
    print(f"  price: {round(float(row['price']))}")
    print(f"  duration_days: {int(row['duration_days'])}")
    print("  description: <текст черновика выше, целиком>")
    print()
    print("Порядок:")
    print("  1. Проверьте текст и цену; при правках поправьте черновик до отправки.")
    print(
        "  2. prepare_write → покажите пользователю точный текст, цену и заказчика → commit_write только после явного «да»."
    )
    print(f"  3. python -m autopilot mark {project.id} prepared   # после prepare_write")
    print(f"  4. python -m autopilot mark {project.id} sent       # после успешного commit_write")
    print(
        f"     Если commit вернул submission_unknown: python -m autopilot mark {project.id} unknown, затем reconcile_write."
    )
    print(f"     Если отклик не подходит: python -m autopilot mark {project.id} skipped")


def cmd_next(args: argparse.Namespace, config: Config, state: State, now: datetime | None) -> int:
    moment = now or now_utc()
    if state.has_unknown():
        ids = ", ".join(f"#{pid}" for pid in state.unknown_projects())
        print(
            f"Отправка заблокирована: проект {ids} в статусе unknown. "
            "Сверьте запись через reconcile_write, затем: python -m autopilot mark <id> sent (или skipped)."
        )
        return 1
    rows = state.pending_queue()
    if not rows:
        print("Очередь пуста. Сначала: python -m autopilot queue --top 5")
        return 0

    notes: list[str] = []
    earliest: datetime | None = None
    chosen: tuple[dict[str, Any], Project] | None = None
    for row in rows:
        project = state.project(int(row["project_id"]))
        if project is None:
            continue
        decision = limits.can_send(project, state, config, now=moment)
        due = from_iso(row["due_at"])
        if not decision.allowed:
            notes.append(f"#{project.id}: {decision.reason}")
            if decision.next_at is not None and (earliest is None or decision.next_at < earliest):
                earliest = decision.next_at
            continue
        if due is not None and due > moment:
            notes.append(f"#{project.id}: запланирован на {_fmt_dt(due, config)}")
            if earliest is None or due < earliest:
                earliest = due
            continue
        chosen = (row, project)
        break

    if chosen is None:
        print("Сейчас отправлять нельзя.")
        for note in notes[:10]:
            print(f"  - {note}")
        if earliest is not None:
            print(f"Следующий слот: {_fmt_dt(earliest, config)}")
        return 0

    _print_next(chosen[0], chosen[1], config)
    return 0


def cmd_mark(args: argparse.Namespace, config: Config, state: State, now: datetime | None) -> int:
    moment = now or now_utc()
    gap = limits.pick_gap_minutes(config) if args.status == "sent" else None
    try:
        result = state.mark(args.project_id, args.status, now=moment, gap_minutes=gap)
    except StateError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    if result == "already":
        print(f"Проект #{args.project_id} уже отмечен как sent — повторная запись не добавлена.")
        return 0
    print(f"Проект #{args.project_id}: статус → {args.status}")
    if args.status == "sent":
        next_at = limits.next_allowed_at(state, config, now=moment)
        print(
            f"Отправка записана ({_fmt_dt(moment, config)}). "
            f"Следующий отклик не раньше: {_fmt_dt(next_at, config)} (пауза {gap} мин)."
        )
    elif args.status == "unknown":
        print(
            "Пока запись в unknown, новые отклики заблокированы. Вызовите reconcile_write, затем mark <id> sent или skipped."
        )
    elif args.status == "skipped":
        print("Проект снят с очереди.")
    return 0


def cmd_status(args: argparse.Namespace, config: Config, state: State, now: datetime | None) -> int:
    moment = now or now_utc()
    snapshot = limits.limit_status(state, config, now=moment)
    lc = config.limits
    print(f"Профиль: {config.profile.name}")
    active_note = "активные часы" if snapshot["active_now"] else "тихие часы"
    print(
        f"Время: {_fmt_dt(snapshot['now'], config)} | окно {lc.active_start:%H:%M}–{lc.active_end:%H:%M} | {active_note}"
    )
    print(
        f"Лимит: {snapshot['sends_in_window']} / {snapshot['max_per_window']} за {snapshot['window_hours']:g} ч | "
        f"осталось в окне: {snapshot['remaining_in_window']}"
    )
    print(
        f"Пауза между откликами: {lc.min_gap_minutes}–{lc.max_gap_minutes} мин | одному заказчику: раз в {lc.buyer_cooldown_days} дн."
    )
    last = snapshot["last_send"]
    if last is not None:
        gap_note = f" (пауза после неё {snapshot['last_gap_minutes']} мин)" if snapshot["last_gap_minutes"] else ""
        print(f"Последняя отправка: {_fmt_dt(last, config)}{gap_note}")
    else:
        print("Последняя отправка: —")
    if snapshot["blocked_unknown"]:
        ids = ", ".join(f"#{pid}" for pid in snapshot["unknown_projects"])
        print(f"БЛОК: отправка {ids} в статусе unknown — сверьте через reconcile_write.")
    print(f"Следующий слот: {_fmt_dt(snapshot['next_allowed'], config)}")
    upcoming = limits.plan_slots(state, config, 3, now=moment)
    if upcoming:
        print("Ближайшие слоты: " + ", ".join(_fmt_dt(slot, config) for slot in upcoming))
    queue_counts = snapshot["queue_counts"]
    if queue_counts:
        print("Очередь: " + ", ".join(f"{key}: {value}" for key, value in sorted(queue_counts.items())))
    else:
        print("Очередь: пусто")
    project_counts = snapshot["project_counts"]
    if project_counts:
        print("Проекты: " + ", ".join(f"{key}: {value}" for key, value in sorted(project_counts.items())))
    else:
        print("Проекты: пусто")
    print(f"Всего отправок: {snapshot['sends_total']} | заказчиков в базе: {snapshot['buyers_total']}")
    print("Режим: dry-run — автопилот не отправляет отклики, только готовит черновики.")
    return 0


HANDLERS: dict[str, Callable[[argparse.Namespace, Config, State, datetime | None], int]] = {
    "scan": cmd_scan,
    "queue": cmd_queue,
    "next": cmd_next,
    "mark": cmd_mark,
    "status": cmd_status,
}


def main(argv: Sequence[str] | None = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if not args.dry_run:
        print(
            "Автопилот не отправляет отклики: отправка только через MCP prepare_write/commit_write. Режим остаётся dry-run."
        )
        args.dry_run = True
    try:
        config = Config.load(args.config)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    try:
        moment = _parse_now(args.now)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2
    db_path = args.db or config.db_path()
    try:
        with State(db_path) as state:
            return HANDLERS[args.command](args, config, state, moment)
    except (fetch.FetchError, StateError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

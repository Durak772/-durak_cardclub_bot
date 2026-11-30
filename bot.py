#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Стальной круг (Steel Ring) — аркадная игра на точность и выдержку для Telegram.

Запуск:
    pip install "aiogram>=3.4.0"
    export BOT_TOKEN="123456:ABC..."        # Windows (PowerShell): $env:BOT_TOKEN="..."
    python bot.py

Необязательно: DATA_FILE=путь/к/файлу.json (по умолчанию steel_ring_data.json рядом с bot.py)
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import random
import secrets
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)

# --------------------------------------------------------------------------- #
#                                  Настройки                                  #
# --------------------------------------------------------------------------- #

N_SLOTS = 12              # слотов на круге
LIVES_SOLO = 3            # жизней в соло
LIVES_MULTI = 2           # жизней в групповой игре
MAX_PLAYERS = 6           # максимум игроков в одном раунде
BOSS_EVERY = 5            # каждый N-й уровень — босс
TURN_TIMEOUT = 60         # секунд на ход (затем ход можно пропустить)
LOBBY_TTL = 900           # лобби без активности закрывается через 15 минут
PLAY_TTL = 1800           # игра без ходов закрывается через 30 минут
OVER_TTL = 900            # сколько хранить завершённую игру в памяти
MAX_ELAPSED = 20.0        # потолок времени вращения при расчёте броска, сек
REFRESH_COOLDOWN = 1.5    # пауза между «Обновить», сек
TOP_COOLDOWN = 8.0        # пауза между показами рейтинга по кнопке, сек
TOP_LIMIT = 10

DATA_FILE = os.environ.get(
    "DATA_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "steel_ring_data.json"),
)

EMO = {0: "⚪", 1: "🗡️", 2: "⭐", 3: "👑"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("steel_ring")

esc = html.escape

RULES = (
    "🗡 <b>Стальной круг</b> — игра на точность и выдержку.\n\n"
    "В центре вращается мишень. На ней есть занятые слоты (🗡️), свободные (⚪), "
    "бонусные (⭐) и на боссе — ядро (👑). Ряд эмодзи показывает слоты в том порядке, "
    "в каком они проходят под стрелкой; <b>первый слот — под стрелкой в момент показа</b>. "
    "Кольцо продолжает крутиться: клинок попадёт в тот слот, который окажется "
    "под стрелкой <b>в момент твоего нажатия</b>. Скорость и направление показаны — "
    "рассчитай время!\n\n"
    "🎯 <b>Бросок</b> — в слот под стрелкой.\n"
    "◀️ <b>Слот −1</b> — в слот, который только что прошёл стрелку.\n"
    "▶️ <b>Слот +1</b> — в слот, который идёт следом.\n"
    "⚡ <b>Риск ×2</b> — очки ×2, но клинок может отклониться на соседний слот.\n"
    "🔄 <b>Обновить</b> — свежий снимок кольца (если засмотрелся).\n\n"
    "Попал в свободный слот — очки и рост множителя серии (до ×3). "
    "Попал в занятый — минус жизнь и сброс серии. Каждый 5-й уровень — босс: "
    "ядро 👑 даёт огромные очки, а победа над боссом — крупную награду.\n\n"
    "👤 <b>В личке</b>: соло на 3 жизни — бей свой рекорд.\n"
    "👥 <b>В группе</b>: /play открывает набор игроков (до 6). Ходим по очереди "
    "по кнопкам в одном сообщении, у каждого 2 жизни; побеждает набравший больше очков.\n\n"
    "Команды: /play — играть, /top — рейтинг, /stats — моя статистика, "
    "/stop — остановить игру, /help — правила."
)


# --------------------------------------------------------------------------- #
#                         Хранилище (JSON, безопасно)                         #
# --------------------------------------------------------------------------- #

REC_DEFAULT = {
    "name": "",
    "score": 0,
    "best": 0,
    "wins": 0,
    "games": 0,
    "best_streak": 0,
    "best_level": 1,
    "hits": 0,
    "bonuses": 0,
}


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class Storage:
    """Рейтинг: data['chats'][chat_id]['players'][user_id] и data['users'][user_id]."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.data: Dict[str, dict] = {"chats": {}, "users": {}}
        self._lock = asyncio.Lock()

    def load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("корень файла — не объект")
            chats = raw.get("chats")
            users = raw.get("users")
            self.data = {
                "chats": chats if isinstance(chats, dict) else {},
                "users": users if isinstance(users, dict) else {},
            }
            log.info("Данные загружены из %s", self.path)
        except (OSError, ValueError) as e:
            log.error("Не удалось прочитать %s: %s", self.path, e)
            try:
                backup = f"{self.path}.corrupt-{int(time.time())}"
                os.replace(self.path, backup)
                log.error("Повреждённый файл сохранён как %s", backup)
            except OSError:
                pass
            self.data = {"chats": {}, "users": {}}

    def _write(self, payload: str) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, self.path)

    async def save(self) -> None:
        async with self._lock:
            try:
                payload = json.dumps(self.data, ensure_ascii=False, indent=1)
                await asyncio.to_thread(self._write, payload)
            except (OSError, TypeError, ValueError) as e:
                log.error("Не удалось сохранить данные: %s", e)

    # ---- доступ к областям ----
    def chat_scope(self, chat_id: int, title: str) -> dict:
        chats = self.data.setdefault("chats", {})
        entry = chats.get(str(chat_id))
        if not isinstance(entry, dict):
            entry = {}
            chats[str(chat_id)] = entry
        if not isinstance(entry.get("players"), dict):
            entry["players"] = {}
        entry["title"] = title[:64]
        return entry["players"]

    def chat_players_ro(self, chat_id: int) -> dict:
        entry = self.data.get("chats", {}).get(str(chat_id))
        if isinstance(entry, dict) and isinstance(entry.get("players"), dict):
            return entry["players"]
        return {}

    def users_ro(self) -> dict:
        users = self.data.get("users", {})
        return users if isinstance(users, dict) else {}

    def users_scope(self) -> dict:
        if not isinstance(self.data.get("users"), dict):
            self.data["users"] = {}
        return self.data["users"]


def get_rec(scope: dict, uid: int, name: str) -> dict:
    rec = scope.get(str(uid))
    if not isinstance(rec, dict):
        rec = {}
        scope[str(uid)] = rec
    for key, default in REC_DEFAULT.items():
        if key == "name":
            if not isinstance(rec.get("name"), str):
                rec["name"] = default
        elif not _is_int(rec.get(key)):
            rec[key] = default
    rec["name"] = name
    return rec


def num(rec: dict, key: str) -> int:
    v = rec.get(key, 0)
    return v if _is_int(v) else 0


storage = Storage(DATA_FILE)


# --------------------------------------------------------------------------- #
#                               Модель игры                                   #
# --------------------------------------------------------------------------- #

@dataclass
class Player:
    uid: int
    name: str
    lives: int = 0
    score: int = 0
    streak: int = 0
    best_streak: int = 0
    hits: int = 0
    bonuses: int = 0
    shots: int = 0


@dataclass
class Game:
    gid: str
    chat_id: int
    private: bool
    chat_title: str
    host_id: int
    players: List[Player]
    state: str = "lobby"          # lobby | play | over
    message_id: int = 0
    level: int = 1
    max_level: int = 1
    slots: List[int] = field(default_factory=list)
    needed: int = 0
    placed: int = 0
    boss: bool = False
    dir: int = 1
    speed: float = 1.0
    base: float = 0.0
    ts: float = field(default_factory=time.monotonic)
    turn: int = 0
    turn_started: float = field(default_factory=time.monotonic)
    step: int = 0
    log: str = ""
    reason: str = ""
    cancelled: bool = False
    winner_uid: Optional[int] = None
    records: Set[int] = field(default_factory=set)
    last_active: float = field(default_factory=time.monotonic)
    last_refresh: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


games: Dict[str, Game] = {}
chat_games: Dict[int, Game] = {}
top_cooldown: Dict[int, float] = {}


class SR(CallbackData, prefix="sr"):
    a: str            # действие
    g: str = "0"      # id игры
    s: int = 0        # номер шага (защита от устаревших и двойных нажатий)


def pname(user: User) -> str:
    name = (user.full_name or "").strip()
    if not name:
        name = f"@{user.username}" if user.username else str(user.id)
    return name[:24]


def find_player(game: Game, uid: int) -> Optional[Player]:
    for p in game.players:
        if p.uid == uid:
            return p
    return None


def mult(streak: int) -> float:
    return min(1.0 + 0.25 * streak, 3.0)


# ---- генерация уровня ----------------------------------------------------- #

def roll_motion(game: Game, new_level: bool = False) -> None:
    lvl = game.level
    lo = min(0.5 + 0.04 * lvl, 2.0)
    hi = min(1.3 + 0.15 * lvl, 3.5)
    if game.boss:
        lo *= 1.2
        hi *= 1.25
    game.speed = round(random.uniform(lo, max(hi, lo + 0.2)), 1)
    if new_level:
        game.dir = random.choice((1, -1))
    elif random.random() < 0.4:
        game.dir = -game.dir


def setup_level(game: Game) -> None:
    lvl = game.level
    game.boss = lvl % BOSS_EVERY == 0
    occupied = 5 if game.boss else min(2 + lvl // 3, 5)
    game.needed = 5 if game.boss else min(3 + lvl // 3, 5)
    game.placed = 0
    slots = [0] * N_SLOTS
    idx = list(range(N_SLOTS))
    random.shuffle(idx)
    for i in idx[:occupied]:
        slots[i] = 1
    free = idx[occupied:]
    if game.boss:
        slots[free[0]] = 3
        slots[free[1]] = 2
    else:
        for i in free[: random.choice((1, 2))]:
            slots[i] = 2
    game.slots = slots
    roll_motion(game, new_level=True)
    game.base = float(random.randrange(N_SLOTS))
    game.ts = time.monotonic()


def maybe_spawn_bonus(game: Game) -> None:
    if 2 in game.slots or 3 in game.slots:
        return
    if random.random() < 0.35:
        free = [i for i, v in enumerate(game.slots) if v == 0]
        if len(free) > 2:
            game.slots[random.choice(free)] = 2


def tape(game: Game) -> List[int]:
    cur = int(math.floor(game.base + 0.5)) % N_SLOTS
    return [game.slots[(cur + game.dir * k) % N_SLOTS] for k in range(N_SLOTS)]


def do_throw(game: Game, player: Player, aim: str) -> str:
    now = time.monotonic()
    elapsed = min(max(now - game.ts, 0.0), MAX_ELAPSED)
    pos = game.base + game.dir * game.speed * elapsed
    cur = int(math.floor(pos + 0.5)) % N_SLOTS
    risky = aim == "x"
    off = {"l": -1, "r": 1}.get(aim, 0)
    jitter = random.choice((-1, 0, 1)) if risky else 0
    target = (cur + game.dir * (off + jitter)) % N_SLOTS
    kind = game.slots[target]
    k2 = 2 if risky else 1
    name = esc(player.name)
    player.shots += 1
    cleared = False

    if kind == 1:
        lost = player.streak
        player.lives -= 1
        player.streak = 0
        text = f"💥 <b>{name}</b>: клинок отскочил от занятого слота! −1 ❤️"
        if lost >= 2:
            text += f" (серия {lost} потеряна)"
        if player.lives <= 0:
            text += f"\n💀 {name} выбывает"
    else:
        m = mult(player.streak)
        if kind == 0:
            pts = int(10 * game.level * m * k2)
            game.placed += 1
            text = f"✅ <b>{name}</b>: попадание! +{pts}"
        elif kind == 2:
            pts = int(50 * game.level * k2)
            game.placed += 1
            player.bonuses += 1
            text = f"⭐ <b>{name}</b>: бонусная цель! +{pts}"
        else:
            pts = int(150 * game.level * m * k2)
            game.placed += 2
            player.bonuses += 1
            text = f"👑 <b>{name}</b>: удар в ядро босса! +{pts}"
        if risky:
            text += " (риск ×2)"
        game.slots[target] = 1
        player.score += pts
        player.streak += 1
        player.hits += 1
        player.best_streak = max(player.best_streak, player.streak)
        if player.streak >= 2:
            text += f"\n🔥 Серия {player.streak} · следующий множитель ×{mult(player.streak):.2f}"
        if game.placed >= game.needed:
            cleared = True

    if cleared:
        bonus = (300 if game.boss else 100) * game.level
        player.score += bonus
        text += f"\n🎉 Уровень {game.level} пройден"
        text += " — босс повержен!" if game.boss else "!"
        text += f" +{bonus}"
        game.level += 1
        game.max_level = max(game.max_level, game.level)
        setup_level(game)
        if game.boss:
            text += "\n👑 Впереди БОСС — скорость выше, награда больше!"
    else:
        game.base = pos % N_SLOTS
        game.ts = now
        roll_motion(game)
        maybe_spawn_bonus(game)
    return text


def after_turn(game: Game, advance: bool = True) -> bool:
    """Возвращает True, если игра окончена."""
    alive = [p for p in game.players if p.lives > 0]
    multi = len(game.players) > 1
    if (multi and len(alive) <= 1) or (not multi and not alive):
        return True
    if advance:
        n = len(game.players)
        for k in range(1, n + 1):
            i = (game.turn + k) % n
            if game.players[i].lives > 0:
                game.turn = i
                break
        game.turn_started = time.monotonic()
    game.step += 1
    return False


def start_play(game: Game) -> None:
    multi = len(game.players) > 1
    if multi:
        random.shuffle(game.players)
    for p in game.players:
        p.lives = LIVES_MULTI if multi else LIVES_SOLO
        p.score = p.streak = p.best_streak = p.hits = p.bonuses = p.shots = 0
    game.level = 1
    game.max_level = 1
    game.state = "play"
    setup_level(game)
    game.turn = 0
    game.turn_started = time.monotonic()
    game.step += 1
    game.log = "🚀 Игра началась! Удачи!"


# --------------------------------------------------------------------------- #
#                           Безопасные обёртки Telegram                       #
# --------------------------------------------------------------------------- #

async def ack(call: CallbackQuery, text: Optional[str] = None, alert: bool = False) -> None:
    try:
        await call.answer(text=text, show_alert=alert)
    except TelegramAPIError:
        pass


async def safe_send(
    bot: Bot, chat_id: int, text: str, kb: Optional[InlineKeyboardMarkup] = None
) -> Optional[Message]:
    for _ in range(2):
        try:
            return await bot.send_message(chat_id, text, reply_markup=kb)
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after, 3))
        except TelegramAPIError as e:
            log.warning("send_message в чат %s не удалось: %s", chat_id, e)
            return None
    return None


async def strip_markup(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=None
        )
    except TelegramAPIError:
        pass


async def edit_or_resend(
    bot: Bot, game: Game, text: str, kb: Optional[InlineKeyboardMarkup]
) -> None:
    for _ in range(2):
        try:
            await bot.edit_message_text(
                text=text,
                chat_id=game.chat_id,
                message_id=game.message_id,
                reply_markup=kb,
            )
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after, 3))
        except TelegramBadRequest as e:
            m = str(e).lower()
            if "message is not modified" in m:
                return
            if any(s in m for s in (
                "message to edit not found",
                "message can't be edited",
                "message_id_invalid",
            )):
                msg = await safe_send(bot, game.chat_id, text, kb)
                if msg:
                    game.message_id = msg.message_id
                return
            log.warning("edit_message_text: %s", e)
            return
        except TelegramAPIError as e:
            log.warning("edit_message_text: %s", e)
            return


# --------------------------------------------------------------------------- #
#                                  Отрисовка                                  #
# --------------------------------------------------------------------------- #

def btn(text: str, a: str, game: Game) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text, callback_data=SR(a=a, g=game.gid, s=game.step).pack()
    )


def render_lobby(game: Game) -> str:
    lines = ["🗡 <b>Стальной круг</b> — набор игроков", ""]
    for i, p in enumerate(game.players, 1):
        crown = " 👑 хост" if p.uid == game.host_id else ""
        lines.append(f"{i}. {esc(p.name)}{crown}")
    lines += [
        "",
        f"Игроков: {len(game.players)}/{MAX_PLAYERS}",
        "Один игрок — соло на 3 жизни. Двое и больше — ходим по очереди, "
        "по 2 жизни, побеждает тот, у кого больше очков.",
        "",
        "Жмите «Присоединиться». Хост запускает игру кнопкой «Начать».",
    ]
    return "\n".join(lines)


def kb_lobby(game: Game) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("✅ Присоединиться", "jn", game), btn("🚪 Выйти", "lv", game)],
        [btn("▶️ Начать", "st", game), btn("❌ Отмена", "cx", game)],
        [InlineKeyboardButton(text="🏆 Рейтинг", callback_data=SR(a="tp").pack())],
    ])


def render_play(game: Game) -> str:
    cur = game.players[game.turn]
    multi = len(game.players) > 1
    head = f"🗡 <b>Стальной круг</b> · уровень <b>{game.level}</b>"
    if game.boss:
        head += "  👑 <b>БОСС</b>"
    done = min(game.placed, game.needed)
    bar = "▰" * done + "▱" * (game.needed - done)
    arrow = "↻ по часовой" if game.dir == 1 else "↺ против часовой"
    row = "".join(EMO[v] for v in tape(game))

    lines = [
        head,
        f"Клинки: {bar} {done}/{game.needed}",
        "",
        f"👉 {row}",
        f"{arrow} · скорость ≈ <b>{game.speed:.1f}</b> слота/сек",
        "<i>⚪ свободно · 🗡️ клинок · ⭐ бонус · 👑 ядро босса</i>",
        "",
    ]
    for i, p in enumerate(game.players):
        if p.lives <= 0:
            mark, hearts = "💀", "—"
        else:
            mark = "▶️" if i == game.turn else "▫️"
            hearts = "❤️" * p.lives
        streak = f" · 🔥{p.streak} (×{mult(p.streak):.2f})" if p.streak else ""
        lines.append(f"{mark} {esc(p.name)} {hearts} · <b>{p.score}</b> оч.{streak}")
    lines.append("")
    if game.log:
        lines.append(game.log)
        lines.append("")
    if multi:
        lines.append(f"🎯 Ход: <b>{esc(cur.name)}</b> (⏳ {TURN_TIMEOUT} с, затем ход можно пропустить)")
    else:
        lines.append("🎯 Твой бросок!")
    return "\n".join(lines)


def kb_play(game: Game) -> InlineKeyboardMarkup:
    rows = [
        [btn("◀️ Слот −1", "tl", game), btn("🎯 Бросок", "tc", game), btn("Слот +1 ▶️", "tr", game)],
        [btn("⚡ Риск ×2", "tx", game), btn("🔄 Обновить", "rf", game)],
    ]
    last = [btn("🏳️ Сдаться", "sd", game)]
    if len(game.players) > 1:
        last.insert(0, btn("⏭ Пропустить ход", "sk", game))
    rows.append(last)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def render_over(game: Game) -> str:
    if game.cancelled:
        extra = f"\n<i>{esc(game.reason)}</i>" if game.reason else ""
        return "🚪 <b>Лобби закрыто.</b>" + extra
    ranked = sorted(game.players, key=lambda p: (-p.score, -p.hits))
    lines = [
        "🏁 <b>Игра окончена</b> · «Стальной круг»",
        f"Дошли до уровня <b>{game.max_level}</b>",
        "",
    ]
    medals = ["🥇", "🥈", "🥉"]
    for i, p in enumerate(ranked):
        medal = medals[i] if (len(ranked) > 1 and i < 3) else "•"
        rec = " 🏆 новый рекорд!" if p.uid in game.records else ""
        lines.append(
            f"{medal} {esc(p.name)} — <b>{p.score}</b> оч. · попаданий {p.hits} · "
            f"лучшая серия {p.best_streak}{rec}"
        )
    if game.winner_uid is not None:
        w = find_player(game, game.winner_uid)
        if w:
            lines += ["", f"🎉 Победитель: <b>{esc(w.name)}</b>!"]
    if game.reason:
        lines += ["", f"<i>{esc(game.reason)}</i>"]
    return "\n".join(lines)


def kb_over() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔁 Новая игра", callback_data=SR(a="ag").pack()),
        InlineKeyboardButton(text="🏆 Рейтинг", callback_data=SR(a="tp").pack()),
    ]])


def build_view(game: Game) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    if game.state == "lobby":
        return render_lobby(game), kb_lobby(game)
    if game.state == "play":
        return render_play(game), kb_play(game)
    return render_over(game), kb_over()


async def refresh(bot: Bot, game: Game) -> None:
    text, kb = build_view(game)
    await edit_or_resend(bot, game, text, kb)


# ---- рейтинг и статистика ------------------------------------------------- #

MEDALS = ["🥇", "🥈", "🥉"]


def build_top(chat: Chat) -> str:
    private = chat.type == "private"
    if private:
        scope = storage.users_ro()
        title = "🏆 <b>Стальной круг — зал славы (личные игры)</b>"
    else:
        scope = storage.chat_players_ro(chat.id)
        title = f"🏆 <b>Рейтинг чата «{esc((chat.title or '')[:40])}»</b>"
    rows = [
        r for r in scope.values()
        if isinstance(r, dict) and num(r, "games") > 0
    ]
    rows.sort(key=lambda r: (num(r, "score"), num(r, "best")), reverse=True)
    if not rows:
        return title + "\n\nПока никто не сыграл. Жми /play и стань первым!"
    lines = [title, ""]
    for i, r in enumerate(rows[:TOP_LIMIT]):
        medal = MEDALS[i] if i < 3 else f"{i + 1}."
        nm = esc(str(r.get("name", "?"))[:24])
        lines.append(
            f"{medal} {nm} — <b>{num(r, 'score')}</b> оч. · рекорд {num(r, 'best')} · "
            f"побед {num(r, 'wins')} · игр {num(r, 'games')}"
        )
    return "\n".join(lines)


def build_stats(chat: Chat, user: User) -> str:
    scope = storage.users_ro() if chat.type == "private" else storage.chat_players_ro(chat.id)
    rec = scope.get(str(user.id))
    if not isinstance(rec, dict) or num(rec, "games") == 0:
        return "Ты ещё не играл здесь. Жми /play!"
    where = "личные игры" if chat.type == "private" else "этот чат"
    games_n = max(num(rec, "games"), 1)
    return (
        f"📊 <b>{esc(pname(user))}</b> — {where}\n\n"
        f"Всего очков: <b>{num(rec, 'score')}</b>\n"
        f"Рекорд за игру: <b>{num(rec, 'best')}</b>\n"
        f"Среднее за игру: {num(rec, 'score') // games_n}\n"
        f"Лучшая серия: {num(rec, 'best_streak')}\n"
        f"Лучший уровень: {num(rec, 'best_level')}\n"
        f"Попаданий: {num(rec, 'hits')} · бонусов: {num(rec, 'bonuses')}\n"
        f"Игр: {num(rec, 'games')} · побед: {num(rec, 'wins')}"
    )


def kb_top() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎮 Играть", callback_data=SR(a="ag").pack())
    ]])


# --------------------------------------------------------------------------- #
#                         Жизненный цикл игры и статистика                    #
# --------------------------------------------------------------------------- #

def scope_for(game: Game) -> dict:
    if game.private:
        return storage.users_scope()
    return storage.chat_scope(game.chat_id, game.chat_title)


async def finish_game(bot: Bot, game: Game, reason: str = "") -> None:
    """Вызывать под game.lock. Завершает игру, сохраняет рейтинг, обновляет сообщение."""
    if game.state == "over":
        return
    was_play = game.state == "play"
    if not was_play:
        game.cancelled = True
    game.state = "over"
    game.step += 1
    game.reason = reason
    game.last_active = time.monotonic()
    if chat_games.get(game.chat_id) is game:
        del chat_games[game.chat_id]

    if was_play and any(p.shots > 0 for p in game.players):
        if len(game.players) > 1:
            top = max(game.players, key=lambda p: (p.score, p.lives > 0, p.hits))
            if top.score > 0:
                game.winner_uid = top.uid
        scope = scope_for(game)
        for p in game.players:
            if p.shots == 0:
                continue
            rec = get_rec(scope, p.uid, p.name)
            rec["games"] += 1
            rec["score"] += p.score
            rec["hits"] += p.hits
            rec["bonuses"] += p.bonuses
            if p.score > rec["best"]:
                rec["best"] = p.score
                if p.score > 0:
                    game.records.add(p.uid)
            rec["best_streak"] = max(rec["best_streak"], p.best_streak)
            rec["best_level"] = max(rec["best_level"], game.max_level)
            if p.uid == game.winner_uid:
                rec["wins"] += 1
        await storage.save()
    await refresh(bot, game)


def create_game(chat: Chat, user: User) -> Game:
    """Синхронно создаёт и регистрирует игру (без await — защита от гонок)."""
    private = chat.type == "private"
    game = Game(
        gid=secrets.token_hex(4),
        chat_id=chat.id,
        private=private,
        chat_title=chat.title or "",
        host_id=user.id,
        players=[Player(uid=user.id, name=pname(user))],
    )
    if private:
        start_play(game)
    games[game.gid] = game
    chat_games[chat.id] = game
    return game


async def post_game(bot: Bot, game: Game) -> bool:
    text, kb = build_view(game)
    msg = await safe_send(bot, game.chat_id, text, kb)
    if msg is None:
        game.state = "over"
        if chat_games.get(game.chat_id) is game:
            del chat_games[game.chat_id]
        games.pop(game.gid, None)
        return False
    game.message_id = msg.message_id
    game.last_active = time.monotonic()
    return True


async def bump_game(bot: Bot, game: Game) -> None:
    """Переносит сообщение активной игры вниз чата."""
    async with game.lock:
        if game.state == "over":
            return
        old = game.message_id
        text, kb = build_view(game)
        msg = await safe_send(bot, game.chat_id, text, kb)
        if msg:
            game.message_id = msg.message_id
            await strip_markup(bot, game.chat_id, old)


async def can_stop(bot: Bot, game: Game, user: User) -> bool:
    if game.private or user.id == game.host_id:
        return True
    if time.monotonic() - game.last_active > TURN_TIMEOUT * 2 and find_player(game, user.id):
        return True
    try:
        member = await bot.get_chat_member(game.chat_id, user.id)
        return member.status in ("creator", "administrator")
    except TelegramAPIError:
        return False


# --------------------------------------------------------------------------- #
#                                   Хендлеры                                  #
# --------------------------------------------------------------------------- #

router = Router()


@router.message(Command("start", "help"))
async def cmd_start(message: Message, bot: Bot) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎮 Играть", callback_data=SR(a="ag").pack()),
        InlineKeyboardButton(text="🏆 Рейтинг", callback_data=SR(a="tp").pack()),
    ]])
    await safe_send(bot, message.chat.id, RULES, kb)


@router.message(Command("play"))
async def cmd_play(message: Message, bot: Bot) -> None:
    chat, user = message.chat, message.from_user
    if user is None or user.is_bot:
        await safe_send(bot, chat.id, "Не могу определить игрока (анонимный админ?). Нажми /play от своего имени.")
        return
    if chat.type not in ("private", "group", "supergroup"):
        return
    existing = chat_games.get(chat.id)
    if existing is not None and existing.state != "over":
        if chat.type != "private":
            await bump_game(bot, existing)
            return
        async with existing.lock:
            await finish_game(bot, existing, "Игра заменена новой.")
        if chat_games.get(chat.id) is not None:
            return
    game = create_game(chat, user)
    await post_game(bot, game)


@router.message(Command("top"))
async def cmd_top(message: Message, bot: Bot) -> None:
    await safe_send(bot, message.chat.id, build_top(message.chat), kb_top())


@router.message(Command("stats"))
async def cmd_stats(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    await safe_send(bot, message.chat.id, build_stats(message.chat, message.from_user))


@router.message(Command("stop"))
async def cmd_stop(message: Message, bot: Bot) -> None:
    chat, user = message.chat, message.from_user
    if user is None:
        return
    game = chat_games.get(chat.id)
    if game is None or game.state == "over":
        await safe_send(bot, chat.id, "Сейчас нет активной игры. Начни: /play")
        return
    if not await can_stop(bot, game, user):
        await safe_send(bot, chat.id, "Остановить игру может хост или админ чата.")
        return
    async with game.lock:
        await finish_game(bot, game, f"Остановлена: {pname(user)}.")


@router.callback_query(SR.filter())
async def on_callback(call: CallbackQuery, callback_data: SR, bot: Bot) -> None:
    if call.from_user is None or call.message is None:
        await ack(call)
        return
    a = callback_data.a
    if a == "ag":
        await handle_again(call, bot)
    elif a == "tp":
        await handle_top(call, bot)
    else:
        await handle_game_action(call, callback_data, bot)


async def handle_again(call: CallbackQuery, bot: Bot) -> None:
    chat = call.message.chat
    if chat.type not in ("private", "group", "supergroup"):
        await ack(call)
        return
    existing = chat_games.get(chat.id)
    if existing is not None and existing.state != "over":
        await ack(call, "Здесь уже идёт игра — используй её сообщение (или /play).", True)
        return
    game = create_game(chat, call.from_user)
    ok = await post_game(bot, game)
    await ack(call, None if ok else "Не удалось отправить сообщение в чат.", not ok)
    if ok:
        await strip_markup(bot, chat.id, call.message.message_id)


async def handle_top(call: CallbackQuery, bot: Bot) -> None:
    chat = call.message.chat
    now = time.monotonic()
    if now - top_cooldown.get(chat.id, 0.0) < TOP_COOLDOWN:
        await ack(call, "Рейтинг только что показывали — смотри выше ⬆️")
        return
    top_cooldown[chat.id] = now
    await ack(call)
    await safe_send(bot, chat.id, build_top(chat), kb_top())


async def handle_game_action(call: CallbackQuery, cb: SR, bot: Bot) -> None:
    game = games.get(cb.g)
    if game is None or game.state == "over":
        await ack(call, "Эта игра уже завершена. Начни новую: /play", True)
        return
    if call.message.message_id != game.message_id:
        await ack(call, "Это старое сообщение игры — используй актуальное.", True)
        return
    async with game.lock:
        if game.state == "over":
            await ack(call, "Игра уже завершена.", True)
            return
        game.last_active = time.monotonic()
        if game.state == "lobby":
            await lobby_action(call, cb, game, bot)
        else:
            await play_action(call, cb, game, bot)


async def lobby_action(call: CallbackQuery, cb: SR, game: Game, bot: Bot) -> None:
    user = call.from_user
    a = cb.a
    if a == "jn":
        if find_player(game, user.id):
            await ack(call, "Ты уже в игре 🗡")
        elif len(game.players) >= MAX_PLAYERS:
            await ack(call, "Мест больше нет.", True)
        else:
            game.players.append(Player(uid=user.id, name=pname(user)))
            game.step += 1
            await refresh(bot, game)
            await ack(call, "Ты в игре! 🗡")
    elif a == "lv":
        p = find_player(game, user.id)
        if p is None:
            await ack(call, "Ты и так не в списке.")
            return
        game.players.remove(p)
        game.step += 1
        if not game.players:
            await finish_game(bot, game, "Все игроки вышли.")
        else:
            if game.host_id == user.id:
                game.host_id = game.players[0].uid
            await refresh(bot, game)
        await ack(call, "Ты вышел из набора.")
    elif a == "st":
        if user.id != game.host_id:
            host = find_player(game, game.host_id)
            await ack(call, f"Начать может только хост: {host.name if host else '—'}.", True)
            return
        start_play(game)
        await refresh(bot, game)
        await ack(call, "Поехали!")
    elif a == "cx":
        if user.id != game.host_id and not await can_stop(bot, game, user):
            await ack(call, "Закрыть лобби может хост или админ.", True)
            return
        await finish_game(bot, game, "Отменено хостом.")
        await ack(call)
    else:
        await ack(call)


async def play_action(call: CallbackQuery, cb: SR, game: Game, bot: Bot) -> None:
    user = call.from_user
    a = cb.a
    player = find_player(game, user.id)
    if player is None:
        await ack(call, "Ты не участвуешь в этой игре. Начни свою: /play", True)
        return
    if cb.s != game.step:
        await ack(call, "Кнопка устарела — ход уже обработан.")
        return
    if player.lives <= 0:
        await ack(call, "Ты выбыл из этого раунда 💀")
        return
    cur = game.players[game.turn]
    now = time.monotonic()

    if a in ("tl", "tc", "tr", "tx", "rf"):
        if cur.uid != user.id:
            await ack(call, f"Сейчас ходит {cur.name}.")
            return
        if a == "rf":
            if now - game.last_refresh < REFRESH_COOLDOWN:
                await ack(call, "Не так быстро 🙂")
                return
            elapsed = min(max(now - game.ts, 0.0), MAX_ELAPSED)
            game.base = (game.base + game.dir * game.speed * elapsed) % N_SLOTS
            game.ts = now
            game.last_refresh = now
            game.step += 1
            game.log = "🔄 Снимок кольца обновлён."
            await refresh(bot, game)
            await ack(call)
            return
        game.log = do_throw(game, player, a[1])
        over = after_turn(game, advance=True)
        if over:
            await finish_game(bot, game)
        else:
            await refresh(bot, game)
        await ack(call)
    elif a == "sk":
        if len(game.players) < 2:
            await ack(call)
            return
        left = TURN_TIMEOUT - (now - game.turn_started)
        if left > 0:
            await ack(call, f"Ещё рано: у {cur.name} осталось {int(left) + 1} с.", True)
            return
        cur.lives -= 1
        cur.streak = 0
        game.log = f"⏳ <b>{esc(cur.name)}</b> не успел бросить — −1 ❤️, ход пропущен."
        if cur.lives <= 0:
            game.log += f"\n💀 {esc(cur.name)} выбывает"
        over = after_turn(game, advance=True)
        if over:
            await finish_game(bot, game)
        else:
            await refresh(bot, game)
        await ack(call)
    elif a == "sd":
        was_current = cur.uid == player.uid
        player.lives = 0
        player.streak = 0
        game.log = f"🏳️ <b>{esc(player.name)}</b> сдался."
        over = after_turn(game, advance=was_current)
        if over:
            await finish_game(bot, game, "Игрок сдался.")
        else:
            await refresh(bot, game)
        await ack(call)
    else:
        await ack(call)


# --------------------------------------------------------------------------- #
#                         Фоновая уборка и запуск                             #
# --------------------------------------------------------------------------- #

async def janitor(bot: Bot) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            now = time.monotonic()
            for game in list(games.values()):
                idle = now - game.last_active
                if game.state == "over":
                    if idle > OVER_TTL:
                        games.pop(game.gid, None)
                elif (game.state == "lobby" and idle > LOBBY_TTL) or (
                    game.state == "play" and idle > PLAY_TTL
                ):
                    async with game.lock:
                        if game.state != "over":
                            await finish_game(bot, game, "Время вышло: долго не было действий.")
            for cid in [c for c, t in top_cooldown.items() if now - t > 3600]:
                top_cooldown.pop(cid, None)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка в janitor")


@router.errors()
async def on_error(event) -> bool:  # type: ignore[no-untyped-def]
    log.error("Необработанная ошибка: %s", getattr(event, "exception", event), exc_info=True)
    return True


async def main() -> None:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        print(
            "ОШИБКА: не задана переменная окружения BOT_TOKEN.\n"
            "Получите токен у @BotFather и запустите, например:\n"
            "  export BOT_TOKEN=\"123456:ABC...\" && python bot.py",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)

    storage.load()
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    try:
        me = await bot.get_me()
    except TelegramAPIError as e:
        print(f"ОШИБКА: не удалось подключиться к Telegram (проверьте BOT_TOKEN): {e}",
              file=sys.stderr, flush=True)
        await bot.session.close()
        raise SystemExit(1)

    try:
        await bot.set_my_commands([
            BotCommand(command="play", description="Играть в «Стальной круг»"),
            BotCommand(command="top", description="Рейтинг игроков"),
            BotCommand(command="stats", description="Моя статистика"),
            BotCommand(command="stop", description="Остановить игру"),
            BotCommand(command="help", description="Правила игры"),
        ])
        await bot.delete_webhook(drop_pending_updates=True)
    except TelegramAPIError as e:
        log.warning("Не удалось настроить команды/вебхук: %s", e)

    print(f"✅ «Стальной круг» запущен как @{me.username} (id {me.id}). "
          f"Данные: {DATA_FILE}", flush=True)

    cleaner = asyncio.create_task(janitor(bot))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        cleaner.cancel()
        await storage.save()
        await bot.session.close()
        print("🛑 Бот остановлен.", flush=True)


if __name__ == "__main__":
    print("Запуск бота «Стальной круг»...", flush=True)
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Выход.", flush=True)

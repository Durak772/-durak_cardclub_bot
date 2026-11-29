import asyncio
import html
import logging
import os
import random
from contextlib import suppress
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    Message,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("durak")

SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["6", "7", "8", "9", "10", "J", "Q", "K", "A"]
HAND_SIZE = 6
MAX_PLAYERS = 6
GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}

router = Router()


# ───────────────────────── Модели ─────────────────────────

@dataclass(frozen=True)
class Card:
    rank: str
    suit: str

    def __str__(self) -> str:
        return f"{self.rank}{self.suit}"

    @property
    def power(self) -> int:
        return RANKS.index(self.rank)


CARD_BY_TEXT = {str(Card(r, s)): Card(r, s) for r in RANKS for s in SUITS}


def beats(attack: Card, defense: Card, trump: str) -> bool:
    if defense.suit == attack.suit:
        return defense.power > attack.power
    return defense.suit == trump and attack.suit != trump


@dataclass
class Player:
    user_id: int
    name: str
    hand: list = field(default_factory=list)
    out: bool = False

    @property
    def mention(self) -> str:
        return f'<a href="tg://user?id={self.user_id}">{html.escape(self.name)}</a>'


@dataclass
class Pair:
    attack: Card
    defense: Card | None = None


@dataclass
class Game:
    chat_id: int
    host_id: int
    players: list = field(default_factory=list)
    started: bool = False
    deck: list = field(default_factory=list)
    trump_card: Card | None = None
    attacker: Player | None = None
    defender: Player | None = None
    table: list = field(default_factory=list)
    taking: bool = False
    round_limit: int = HAND_SIZE
    discard_count: int = 0
    finished: list = field(default_factory=list)
    lobby_msg_id: int | None = None
    status_msg_id: int | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def trump_suit(self) -> str:
        return self.trump_card.suit

    def find(self, user_id: int):
        for p in self.players:
            if p.user_id == user_id:
                return p
        return None

    def active(self) -> list:
        return [p for p in self.players if not p.out]

    def seat_after(self, p: Player) -> Player:
        i = self.players.index(p)
        return self.players[(i + 1) % len(self.players)]

    def first_active_from(self, p: Player) -> Player:
        cur = p
        for _ in range(len(self.players)):
            if not cur.out:
                return cur
            cur = self.seat_after(cur)
        return p

    def next_active(self, p: Player) -> Player:
        return self.first_active_from(self.seat_after(p))

    def table_ranks(self) -> set:
        ranks = set()
        for pr in self.table:
            ranks.add(pr.attack.rank)
            if pr.defense is not None:
                ranks.add(pr.defense.rank)
        return ranks

    def open_attacks(self) -> list:
        return [pr.attack for pr in self.table if pr.defense is None]

    def legal_cards(self, player: Player) -> set:
        if not self.started or player.out:
            return set()
        if player is self.defender:
            if self.taking:
                return set()
            opened = self.open_attacks()
            return {c for c in player.hand
                    if any(beats(a, c, self.trump_suit) for a in opened)}
        if not self.table:
            return set(player.hand) if player is self.attacker else set()
        if len(self.table) >= self.round_limit:
            return set()
        ranks = self.table_ranks()
        return {c for c in player.hand if c.rank in ranks}


# Состояние в памяти: chat_id -> Game, user_id -> chat_id
games: dict = {}
user_game: dict = {}
_bg_tasks: set = set()


def cleanup(game: Game) -> None:
    games.pop(game.chat_id, None)
    for p in game.players:
        if user_game.get(p.user_id) == game.chat_id:
            user_game.pop(p.user_id, None)


# ───────────────────────── Игровая логика ─────────────────────────

def start_game(game: Game) -> None:
    deck = [Card(r, s) for s in SUITS for r in RANKS]
    random.shuffle(deck)
    game.trump_card = deck[0]  # нижняя карта колоды, добирается последней
    for _ in range(HAND_SIZE):
        for p in game.players:
            if deck:
                p.hand.append(deck.pop())
    game.deck = deck
    game.started = True
    trumps = [(c.power, p) for p in game.players for c in p.hand
              if c.suit == game.trump_suit]
    game.attacker = min(trumps, key=lambda x: x[0])[1] if trumps else random.choice(game.players)
    game.defender = game.next_active(game.attacker)


def play_card(game: Game, player: Player, card: Card):
    """Возвращает текст ошибки или None, если ход выполнен."""
    if card not in player.hand:
        return "у вас нет такой карты."
    if player is game.defender:
        if game.taking:
            return "вы уже берёте карты."
        targets = [pr for pr in game.table if pr.defense is None]
        if not targets:
            return "бить пока нечего, ждите атаку."
        for pr in targets:
            if beats(pr.attack, card, game.trump_suit):
                pr.defense = card
                player.hand.remove(card)
                return None
        return "этой картой не отбиться."
    if not game.table:
        if player is not game.attacker:
            return "первым ходит атакующий."
        game.round_limit = min(HAND_SIZE, len(game.defender.hand))
    else:
        if len(game.table) >= game.round_limit:
            return "больше подкидывать нельзя."
        if card.rank not in game.table_ranks():
            return "подкинуть можно только карту того же ранга, что уже на столе."
    game.table.append(Pair(card))
    player.hand.remove(card)
    return None


def finish_round(game: Game, took: bool) -> None:
    d = game.defender
    if took:
        for pr in game.table:
            d.hand.append(pr.attack)
            if pr.defense is not None:
                d.hand.append(pr.defense)
    else:
        game.discard_count += sum(1 + (pr.defense is not None) for pr in game.table)
    game.table = []
    game.taking = False

    # Добор: атакующий, остальные по кругу, отбивающийся последним
    n = len(game.players)
    start = game.players.index(game.attacker)
    seq = [game.players[(start + i) % n] for i in range(n)]
    order = [p for p in seq if not p.out and p is not d] + [d]
    for p in order:
        while len(p.hand) < HAND_SIZE and game.deck:
            p.hand.append(game.deck.pop())

    for p in game.players:
        if not p.out and not p.hand and not game.deck:
            p.out = True
            game.finished.append(p)

    if len(game.active()) < 2:
        return
    nxt = game.first_active_from(game.seat_after(d)) if took else game.first_active_from(d)
    game.attacker = nxt
    game.defender = game.next_active(nxt)


def maybe_auto_finish(game: Game) -> None:
    if not game.table:
        return
    full = len(game.table) >= game.round_limit
    all_beaten = all(pr.defense is not None for pr in game.table)
    if game.taking:
        if full:
            finish_round(game, took=True)
    elif all_beaten and (full or not game.defender.hand):
        finish_round(game, took=False)


# ───────────────────────── Отрисовка ─────────────────────────

def lobby_text(game: Game) -> str:
    names = "\n".join(f"{i}. {p.mention}" for i, p in enumerate(game.players, 1))
    return (f"🎴 <b>Дурак</b> — набор игроков ({len(game.players)}/{MAX_PLAYERS})\n\n"
            f"{names}\n\nНужно минимум 2 игрока. Начать игру может создатель лобби.")


def lobby_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Войти", callback_data="join"),
         InlineKeyboardButton(text="➖ Выйти", callback_data="leave")],
        [InlineKeyboardButton(text="▶️ Начать игру", callback_data="begin")],
    ])


def render(game: Game) -> str:
    trump = f"Козырь: <b>{game.trump_suit}</b>"
    if game.deck:
        trump += f" (внизу колоды {game.trump_card})"
    lines = [
        "🎴 <b>Дурак</b>",
        trump,
        f"📚 В колоде: {len(game.deck)} · 🗑 Бито: {game.discard_count}",
        "",
        f"⚔️ Атакует: {game.attacker.mention}",
        f"🛡 Отбивается: {game.defender.mention}",
        "",
    ]
    if game.table:
        lines.append("Стол:")
        for i, pr in enumerate(game.table, 1):
            lines.append(f"{i}. {pr.attack} ← {pr.defense if pr.defense is not None else '❔'}")
    else:
        lines.append("Стол пуст")
    lines.append("")
    lines.append("🃏 " + " · ".join(f"{html.escape(p.name)}: {len(p.hand)}" for p in game.active()))
    lines.append("")
    if game.taking:
        lines.append(f"🤚 {game.defender.mention} берёт карты. Можно подкинуть ещё, "
                     f"затем атакующий нажимает «Готово».")
    elif not game.table:
        lines.append(f"👉 Ход: {game.attacker.mention}. Нажмите «Мои карты» и выберите карту.")
    elif game.open_attacks():
        lines.append(f"🛡 {game.defender.mention} должен отбить карты или нажать «Взять». "
                     f"Подкидывать можно карты рангов, что уже на столе.")
    else:
        lines.append("✅ Всё отбито. Можно подкинуть карту или нажать «Бито».")
    return "\n".join(lines)


def table_kb(game: Game) -> InlineKeyboardMarkup:
    done_text = "✅ Готово" if game.taking else "✅ Бито"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🃏 Мои карты", switch_inline_query_current_chat="")],
        [InlineKeyboardButton(text="🤚 Взять", callback_data="take"),
         InlineKeyboardButton(text=done_text, callback_data="bito")],
    ])


async def post_status(bot: Bot, game: Game) -> None:
    if game.status_msg_id:
        with suppress(TelegramAPIError):
            await bot

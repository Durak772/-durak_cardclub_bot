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
            await bot.delete_message(game.chat_id, game.status_msg_id)
    msg = await bot.send_message(game.chat_id, render(game), reply_markup=table_kb(game))
    game.status_msg_id = msg.message_id


async def conclude_if_over(bot: Bot, game: Game) -> bool:
    active = game.active()
    if len(active) > 1:
        return False
    lines = ["🏁 <b>Игра окончена!</b>", ""]
    for i, p in enumerate(game.finished, 1):
        lines.append(f"{i}. {html.escape(p.name)} — вышел из игры")
    if active:
        lines.append(f"\n🤡 Дурак: {active[0].mention}")
    else:
        lines.append("\n🤝 Ничья — все вышли одновременно.")
    lines.append("\nНовая игра: /durak")
    if game.status_msg_id:
        with suppress(TelegramAPIError):
            await bot.delete_message(game.chat_id, game.status_msg_id)
    await bot.send_message(game.chat_id, "\n".join(lines))
    cleanup(game)
    return True


async def after_change(bot: Bot, game: Game) -> None:
    maybe_auto_finish(game)
    if await conclude_if_over(bot, game):
        return
    await post_status(bot, game)


def schedule_delete(bot: Bot, chat_id: int, message_id: int, delay: float = 6) -> None:
    async def job():
        await asyncio.sleep(delay)
        with suppress(TelegramAPIError):
            await bot.delete_message(chat_id, message_id)

    task = asyncio.create_task(job())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def warn(bot: Bot, chat_id: int, text: str) -> None:
    with suppress(TelegramAPIError):
        msg = await bot.send_message(chat_id, text)
        schedule_delete(bot, chat_id, msg.message_id)


# ───────────────────────── Команды ─────────────────────────

HELP_TEXT = (
    "🎴 <b>Дурак</b> (подкидной, 36 карт)\n\n"
    "1. Добавьте меня в группу (лучше отключить Privacy Mode в BotFather).\n"
    "2. В группе отправьте /durak — откроется набор игроков.\n"
    "3. Свои карты смотрите и ходите через кнопку «🃏 Мои карты» "
    "или вводите @durak_cardclub_bot в поле сообщения.\n\n"
    "Команды: /durak — новая игра, /stop — остановить игру."
)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("durak"), F.chat.type == ChatType.PRIVATE)
async def cmd_durak_private(message: Message) -> None:
    await message.answer("Игра создаётся в групповом чате. Добавьте меня в группу и отправьте там /durak.")


@router.message(Command("durak"), F.chat.type.in_(GROUP_TYPES))
async def cmd_durak(message: Message) -> None:
    chat_id = message.chat.id
    user = message.from_user
    if chat_id in games:
        await message.reply("В этом чате уже идёт игра или набор. Остановить: /stop")
        return
    if user.id in user_game:
        await message.reply("Вы уже участвуете в другой игре.")
        return
    game = Game(chat_id=chat_id, host_id=user.id)
    game.players.append(Player(user.id, user.full_name))
    games[chat_id] = game
    user_game[user.id] = chat_id
    msg = await message.answer(lobby_text(game), reply_markup=lobby_kb())
    game.lobby_msg_id = msg.message_id


@router.message(Command("stop"), F.chat.type.in_(GROUP_TYPES))
async def cmd_stop(message: Message, bot: Bot) -> None:
    game = games.get(message.chat.id)
    if not game:
        await message.reply("Активной игры нет.")
        return
    allowed = message.from_user.id == game.host_id
    if not allowed:
        with suppress(TelegramAPIError):
            member = await bot.get_chat_member(message.chat.id, message.from_user.id)
            allowed = member.status in ("creator", "administrator")
    if not allowed:
        await message.reply("Остановить игру может создатель лобби или администратор чата.")
        return
    for mid in (game.lobby_msg_id, game.status_msg_id):
        if mid:
            with suppress(TelegramAPIError):
                await bot.delete_message(game.chat_id, mid)
    cleanup(game)
    await message.answer("🛑 Игра остановлена. Новая игра: /durak")


# ───────────────────────── Лобби (кнопки) ─────────────────────────

async def refresh_lobby(cb: CallbackQuery, game: Game) -> None:
    with suppress(TelegramAPIError):
        await cb.message.edit_text(lobby_text(game), reply_markup=lobby_kb())


@router.callback_query(F.data == "join")
async def cb_join(cb: CallbackQuery) -> None:
    game = games.get(cb.message.chat.id)
    if not game or game.started:
        await cb.answer("Набор закрыт.", show_alert=True)
        return
    user = cb.from_user
    if game.find(user.id):
        await cb.answer("Вы уже в списке.")
        return
    if user.id in user_game:
        await cb.answer("Вы уже участвуете в другой игре.", show_alert=True)
        return
    if len(game.players) >= MAX_PLAYERS:
        await cb.answer("Мест нет.", show_alert=True)
        return
    game.players.append(Player(user.id, user.full_name))
    user_game[user.id] = game.chat_id
    await cb.answer("Вы в игре!")
    await refresh_lobby(cb, game)


@router.callback_query(F.data == "leave")
async def cb_leave(cb: CallbackQuery, bot: Bot) -> None:
    game = games.get(cb.message.chat.id)
    if not game or game.started:
        await cb.answer("Игра уже началась или закрыта.", show_alert=True)
        return
    player = game.find(cb.from_user.id)
    if not player:
        await cb.answer("Вас нет в списке.")
        return
    game.players.remove(player)
    user_game.pop(player.user_id, None)
    await cb.answer("Вы вышли.")
    if not game.players:
        with suppress(TelegramAPIError):
            await cb.message.edit_text("Лобби закрыто — все вышли. Новая игра: /durak")
        cleanup(game)
        return
    if game.host_id == player.user_id:
        game.host_id = game.players[0].user_id
    await refresh_lobby(cb, game)


@router.callback_query(F.data == "begin")
async def cb_begin(cb: CallbackQuery, bot: Bot) -> None:
    game = games.get(cb.message.chat.id)
    if not game or game.started:
        await cb.answer("Игра уже началась или закрыта.", show_alert=True)
        return
    if cb.from_user.id != game.host_id:
        await cb.answer("Начать игру может только создатель лобби.", show_alert=True)
        return
    if len(game.players) < 2:
        await cb.answer("Нужно минимум 2 игрока.", show_alert=True)
        return
    async with game.lock:
        if game.started:
            await cb.answer()
            return
        start_game(game)
        await cb.answer("Поехали!")
        with suppress(TelegramAPIError):
            await bot.delete_message(game.chat_id, game.lobby_msg_id)
        await bot.send_message(
            game.chat_id,
            f"🎲 Карты розданы по {HAND_SIZE}. Козырь: <b>{game.trump_suit}</b>.\n"
            f"Первым ходит {game.attacker.mention} (младший козырь).",
        )
        await post_status(bot, game)


# ───────────────────────── Игровые кнопки ─────────────────────────

@router.callback_query(F.data == "take")
async def cb_take(cb: CallbackQuery, bot: Bot) -> None:
    game = games.get(cb.message.chat.id)
    if not game or not game.started:
        await cb.answer("Игра не идёт.", show_alert=True)
        return
    async with game.lock:
        if games.get(game.chat_id) is not game:
            await cb.answer("Игра завершена.", show_alert=True)
            return
        player = game.find(cb.from_user.id)
        if not player:
            await cb.answer("Вы не участвуете в этой игре.", show_alert=True)
            return
        if player is not game.defender:
            await cb.answer("Взять карты может только отбивающийся.", show_alert=True)
            return
        if game.taking:
            await cb.answer("Вы уже берёте карты.")
            return
        if not game.open_attacks():
            await cb.answer("Брать нечего — ждите атаку.", show_alert=True)
            return
        game.taking = True
        await cb.answer("Вы берёте карты.")
        await after_change(bot, game)


@router.callback_query(F.data == "bito")
async def cb_bito(cb: CallbackQuery, bot: Bot) -> None:
    game = games.get(cb.message.chat.id)
    if not game or not game.started:
        await cb.answer("Игра не идёт.", show_alert=True)
        return
    async with game.lock:
        if games.get(game.chat_id) is not game:
            await cb.answer("Игра завершена.", show_alert=True)
            return
        player = game.find(cb.from_user.id)
        if not player:
            await cb.answer("Вы не участвуете в этой игре.", show_alert=True)
            return
        if player is not game.attacker:
            await cb.answer("Это кнопка атакующего.", show_alert=True)
            return
        if not game.table:
            await cb.answer("Стол пуст — сначала сходите.", show_alert=True)
            return
        if not game.taking and game.open_attacks():
            await cb.answer("Не все карты отбиты.", show_alert=True)
            return
        took = game.taking
        finish_round(game, took=took)
        await cb.answer("Готово." if took else "Бито!")
        await after_change(bot, game)


# ───────────────────────── Inline-режим: «Мои карты» ─────────────────────────

@router.inline_query()
async def on_inline(q: InlineQuery) -> None:
    chat_id = user_game.get(q.from_user.id)
    game = games.get(chat_id) if chat_id else None
    player = game.find(q.from_user.id) if game else None
    if not game or not game.started or not player or player.out:
        await q.answer(
            [], cache_time=0, is_personal=True,
            button=InlineQueryResultsButton(text="Вы сейчас не в игре «Дурак»", start_parameter="help"),
        )
        return

    legal = game.legal_cards(player)
    hand = sorted(player.hand, key=lambda c: (c not in legal, SUITS.index(c.suit), c.power))
    if player is game.defender:
        verb = "отбить"
    elif not game.table:
        verb = "сходить"
    else:
        verb = "подкинуть"

    results = [InlineQueryResultArticle(
        id="hand",
        title=f"🃏 Мои карты ({len(hand)}) · козырь {game.trump_suit}",
        description=" ".join(str(c) for c in hand) or "Карт нет",
        input_message_content=InputTextMessageContent(message_text="👀 смотрит свои карты"),
    )]
    for i, card in enumerate(hand):
        ok = card in legal
        star = " ⭐ козырь" if card.suit == game.trump_suit else ""
        results.append(InlineQueryResultArticle(
            id=f"c{i}",
            title=f"{card}{star}",
            description=f"✅ Можно {verb}" if ok else "⛔ Сейчас нельзя сыграть",
            input_message_content=InputTextMessageContent(message_text=f"🃏 {card}"),
        ))
    await q.answer(results, cache_time=0, is_personal=True)


@router.message(F.via_bot, F.chat.type.in_(GROUP_TYPES))
async def on_card_message(message: Message, bot: Bot) -> None:
    if message.via_bot.id != bot.id:
        return
    text = (message.text or "").replace("\ufe0f", "").strip()
    if text.startswith("👀"):
        with suppress(TelegramAPIError):
            await message.delete()
        return
    if not text.startswith("🃏"):
        return
    card = CARD_BY_TEXT.get(text[1:].strip())
    game = games.get(message.chat.id)
    if not card or not game or not game.started:
        return
    async with game.lock:
        if games.get(game.chat_id) is not game:
            return
        player = game.find(message.from_user.id)
        if not player:
            return
        err = play_card(game, player, card)
        with suppress(TelegramAPIError):
            await message.delete()
        if err:
            await warn(bot, game.chat_id, f"⛔ {player.mention}: {err}")
            return
        await after_change(bot, game)


# ───────────────────────── Ошибки и запуск ─────────────────────────

@router.errors()
async def on_error(event: ErrorEvent) -> bool:
    log.exception("Ошибка при обработке апдейта: %s", event.exception)
    cb = event.update.callback_query
    if cb:
        with suppress(TelegramAPIError):
            await cb.answer("Что-то пошло не так, попробуйте ещё раз.", show_alert=True)
    return True


async def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Бот запущен")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())

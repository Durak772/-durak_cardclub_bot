import asyncio
import html
import logging
import os
import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SUITS = ["♠", "♣", "♦", "♥"]
RANKS = ["6", "7", "8", "9", "10", "J", "Q", "K", "A"]
RANK_VALUE = {r: i for i, r in enumerate(RANKS)}


@dataclass(frozen=True)
class Card:
    rank: str
    suit: str

    def label(self) -> str:
        return f"{self.rank}{self.suit}"

    def beats(self, other: "Card", trump: str) -> bool:
        if self.suit == other.suit:
            return RANK_VALUE[self.rank] > RANK_VALUE[other.rank]
        return self.suit == trump and other.suit != trump


@dataclass
class Player:
    user_id: int
    name: str
    hand: List[Card] = field(default_factory=list)

    def mention(self) -> str:
        return f'<a href="tg://user?id={self.user_id}">{html.escape(self.name)}</a>'

    def sort_hand(self, trump: str) -> None:
        self.hand.sort(key=lambda c: (1 if c.suit == trump else 0, RANK_VALUE[c.rank], c.suit))


@dataclass
class TablePair:
    attack: Card
    defense: Optional[Card] = None


@dataclass
class Game:
    chat_id: int
    creator_id: int
    players: List[Player] = field(default_factory=list)
    started: bool = False
    finished: bool = False
    deck: List[Card] = field(default_factory=list)
    trump: str = "♠"
    trump_card: Optional[Card] = None
    attacker_idx: int = 0
    defender_idx: int = 1
    table: List[TablePair] = field(default_factory=list)
    taking: bool = False
    passed_users: set[int] = field(default_factory=set)
    status_msg_id: Optional[int] = None
    hand_msg_ids: Dict[int, int] = field(default_factory=dict)

    def player_by_id(self, user_id: int) -> Optional[Player]:
        for p in self.players:
            if p.user_id == user_id:
                return p
        return None

    def player_index(self, user_id: int) -> int:
        for i, p in enumerate(self.players):
            if p.user_id == user_id:
                return i
        return -1

    @property
    def attacker(self) -> Player:
        return self.players[self.attacker_idx % len(self.players)]

    @property
    def defender(self) -> Player:
        return self.players[self.defender_idx % len(self.players)]

    def next_active_index(self, start_idx: int, skip_user_id: Optional[int] = None) -> int:
        n = len(self.players)
        for step in range(1, n + 1):
            idx = (start_idx + step) % n
            p = self.players[idx]
            if p.user_id != skip_user_id and len(p.hand) > 0:
                return idx
        return start_idx % n

    def table_ranks(self) -> set[str]:
        ranks: set[str] = set()
        for pair in self.table:
            ranks.add(pair.attack.rank)
            if pair.defense is not None:
                ranks.add(pair.defense.rank)
        return ranks

    def open_attacks(self) -> List[TablePair]:
        return [pair for pair in self.table if pair.defense is None]

    def max_toss_count(self) -> int:
        # В первом раунде можно подкинуть не более 5 карт, далее — не более 6
        limit = 5 if len(self.deck) == 36 - 6 * len(self.players) and not self.table else 6
        return min(limit, len(self.defender.hand) - len(self.open_attacks()))

    def setup_deck_and_deal(self) -> None:
        cards = [Card(r, s) for s in SUITS for r in RANKS]
        random.shuffle(cards)
        self.trump_card = cards[-1]
        self.trump = self.trump_card.suit
        self.deck = cards
        for p in self.players:
            p.hand = []
            while len(p.hand) < 6 and self.deck:
                p.hand.append(self.deck.pop(0))
            p.sort_hand(self.trump)
        self.started = True
        self.finished = False
        self.attacker_idx = 0
        self.defender_idx = 1 % len(self.players)
        self.table = []
        self.taking = False
        self.passed_users = set()

    def refill_hands(self, defender_took: bool) -> None:
        order: List[Player] = []
        n = len(self.players)
        for step in range(n):
            idx = (self.attacker_idx + step) % n
            p = self.players[idx]
            if p.user_id != self.defender.user_id:
                order.append(p)
        if not defender_took:
            order.append(self.defender)

        for p in order:
            while len(p.hand) < 6 and self.deck:
                p.hand.append(self.deck.pop(0))
            p.sort_hand(self.trump)

    def remove_eliminated_players(self) -> None:
        if self.deck:
            return
        self.players = [p for p in self.players if len(p.hand) > 0]
        if self.players:
            self.attacker_idx %= len(self.players)
            self.defender_idx %= len(self.players)


games: Dict[int, Game] = {}
router = Router()


def lobby_text(game: Game) -> str:
    lines = [
        "🃏 <b>Дурак (подкидной, 36 карт)</b>",
        "Набор игроков открыт (от 2 до 6 человек).",
        "",
        "<b>Игроки:</b>",
    ]
    if not game.players:
        lines.append("— Пока никого нет")
    else:
        for i, p in enumerate(game.players, start=1):
            lines.append(f"{i}. {p.mention()}")
    lines.extend(
        [
            "",
            "Перед началом убедитесь, что вы написали боту /start в личке — туда будут приходить ваши карты.",
        ]
    )
    return "\n".join(lines)


def lobby_kb(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ Войти", callback_data=f"join:{chat_id}"),
                InlineKeyboardButton(text="➖ Выйти", callback_data=f"leave:{chat_id}"),
            ],
            [
                InlineKeyboardButton(text="▶️ Начать игру", callback_data=f"start_game:{chat_id}"),
                InlineKeyboardButton(text="🛑 Отменить", callback_data=f"cancel_game:{chat_id}"),
            ],
        ]
    )


def table_text(game: Game) -> str:
    trump_label = game.trump_card.label() if game.trump_card else game.trump
    lines = [
        f"🃏 <b>Дурак</b> | Козырь: <b>{html.escape(game.trump)}</b> ({html.escape(trump_label)}) | Колода: <b>{len(game.deck)}</b>",
        "",
        "<b>Игроки:</b>",
    ]
    for p in game.players:
        marks = []
        if p.user_id == game.attacker.user_id:
            marks.append("атакует")
        if p.user_id == game.defender.user_id:
            marks.append("отбивается")
        role_str = f" ({', '.join(marks)})" if marks else ""
        lines.append(f"• {p.mention()}{role_str} — карт: <b>{len(p.hand)}</b>")

    lines.append("")
    if game.table:
        lines.append("<b>Стол:</b>")
        for i, pair in enumerate(game.table, start=1):
            atk = html.escape(pair.attack.label())
            dfn = html.escape(pair.defense.label()) if pair.defense else "❓"
            lines.append(f"{i}. {atk} → {dfn}")
    else:
        lines.append("<b>Стол пуст</b>")

    lines.append("")
    if game.taking:
        lines.append(
            f"✋ {game.defender.mention()} берёт карты. Остальные могут подкинуть карты того же достоинства, "
            f"затем атакующий нажимает <b>✅ Готово</b>."
        )
    elif not game.table:
        lines.append(f"👉 Ход: {game.attacker.mention()} выбирает карту для атаки.")
    elif game.open_attacks():
        lines.append(f"🛡 {game.defender.mention()} отбивает открытую карту.")
    else:
        lines.append(
            f"➕ Можно подкинуть карты (до {game.max_toss_count()} шт.) или нажать <b>✅ Готово</b>, чтобы завершить бит."
        )

    return "\n".join(lines)


def table_kb(game: Game) -> InlineKeyboardMarkup:
    done_text = "✅ Готово"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🃏 Мои карты", callback_data=f"my_hand:{game.chat_id}"),
                InlineKeyboardButton(text="✋ Взять", callback_data=f"take:{game.chat_id}"),
                InlineKeyboardButton(text=done_text, callback_data=f"done:{game.chat_id}"),
            ]
        ]
    )


def hand_kb(game: Game, player: Player) -> InlineKeyboardMarkup:
    player.sort_hand(game.trump)
    rows: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for idx, card in enumerate(player.hand):
        row.append(
            InlineKeyboardButton(
                text=card.label(),
                callback_data=f"play:{game.chat_id}:{idx}",
            )
        )
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [InlineKeyboardButton(text="🔄 Обновить карты", callback_data=f"my_hand:{game.chat_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_or_update_hand(bot: Bot, game: Game, player: Player) -> None:
    player.sort_hand(game.trump)
    text = (
        f"🃏 Ваши карты (Козырь: <b>{html.escape(game.trump)}</b>):\n"
        + (" ".join(html.escape(c.label()) for c in player.hand) if player.hand else "Карт не осталось")
    )
    kb = hand_kb(game, player)
    old_msg_id = game.hand_msg_ids.get(player.user_id)
    try:
        if old_msg_id:
            await bot.edit_message_text(
                chat_id=player.user_id,
                message_id=old_msg_id,
                text=text,
                reply_markup=kb,
            )
            return
    except TelegramAPIError:
        pass

    try:
        sent = await bot.send_message(
            chat_id=player.user_id,
            text=text,
            reply_markup=kb,
        )
        game.hand_msg_ids[player.user_id] = sent.message_id
    except TelegramAPIError:
        logger.info("Не удалось отправить личное сообщение игроку %s", player.user_id)


async def sync_all_hands(bot: Bot, game: Game) -> None:
    for p in game.players:
        await send_or_update_hand(bot, game, p)


async def post_status(bot: Bot, game: Game, override_text: Optional[str] = None, remove_kb: bool = False) -> None:
    text = override_text if override_text is not None else table_text(game)
    kb = None if remove_kb else table_kb(game)
    if game.status_msg_id:
        try:
            await bot.edit_message_text(
                chat_id=game.chat_id,
                message_id=game.status_msg_id,
                text=text,
                reply_markup=kb,
            )
            return
        except TelegramAPIError:
            pass

    sent = await bot.send_message(
        chat_id=game.chat_id,
        text=text,
        reply_markup=kb,
    )
    game.status_msg_id = sent.message_id


async def check_game_end(bot: Bot, game: Game) -> bool:
    if game.deck:
        return False

    remaining = [p for p in game.players if len(p.hand) > 0]
    if len(remaining) <= 1:
        game.finished = True
        game.started = False
        if len(remaining) == 1:
            loser = remaining[0]
            msg = (
                f"🏁 <b>Игра окончена!</b>\n"
                f"В дураках остаётся {loser.mention()}."
            )
        else:
            msg = "🏁 <b>Игра окончена!</b> Ничья — карты закончились у всех одновременно."
        await post_status(bot, game, override_text=msg, remove_kb=True)
        games.pop(game.chat_id, None)
        return True
    return False


async def finish_round(bot: Bot, game: Game, defender_took: bool) -> None:
    if defender_took:
        for pair in game.table:
            game.defender.hand.append(pair.attack)
            if pair.defense is not None:
                game.defender.hand.append(pair.defense)
        game.defender.sort_hand(game.trump)
        took_id = game.defender.user_id
        game.refill_hands(defender_took=True)
        if await check_game_end(bot, game):
            return
        game.remove_eliminated_players()
        if await check_game_end(bot, game):
            return
        # Если защищающийся взял карты, ход переходит к следующему после защищающегося
        prev_def_idx = next(
            (i for i, p in enumerate(game.players) if p.user_id == took_id),
            game.defender_idx,
        )
        game.attacker_idx = game.next_active_index(prev_def_idx)
        game.defender_idx = game.next_active_index(game.attacker_idx, skip_user_id=game.players[game.attacker_idx].user_id)
    else:
        game.refill_hands(defender_took=False)
        if await check_game_end(bot, game):
            return
        game.remove_eliminated_players()
        if await check_game_end(bot, game):
            return
        # Если отбился, следующий атакующий — бывший защищающийся (если остался в игре)
        prev_def_id = game.defender.user_id
        def_pos = game.player_index(prev_def_id)
        if def_pos != -1 and len(game.players[def_pos].hand) > 0:
            game.attacker_idx = def_pos
        else:
            game.attacker_idx = game.next_active_index(game.attacker_idx)
        game.defender_idx = game.next_active_index(game.attacker_idx, skip_user_id=game.players[game.attacker_idx].user_id)

    game.table = []
    game.taking = False
    game.passed_users = set()
    await post_status(bot, game)
    await sync_all_hands(bot, game)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "🃏 <b>Дурак (подкидной, 36 карт)</b>\n\n"
        "<b>Как играть:</b>\n"
        "1. Добавьте бота в групповой чат и выдайте права администратора (включая удаление сообщений при необходимости).\n"
        "2. Напишите /durak в группе, чтобы открыть лобби и нажать <b>Войти</b>.\n"
        "3. Вернитесь сюда в личку — здесь будут появляться ваши карты с кнопками для хода.\n\n"
        "<b>Команды:</b>\n"
        "/durak — создать лобби в группе\n"
        "/cancel — отменить текущую игру в группе",
    )


@router.message(Command("durak"))
async def cmd_durak(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("Команда /durak предназначена для групповых чатов. Добавьте бота в группу и напишите /durak там.")
        return

    existing = games.get(message.chat.id)
    if existing and (existing.started or not existing.finished):
        await message.reply("В этом чате уже идёт игра или открыт набор. Используйте /cancel, чтобы сбросить.")
        return

    creator_id = message.from_user.id if message.from_user else 0
    creator_name = message.from_user.full_name if message.from_user else "Игрок"
    game = Game(chat_id=message.chat.id, creator_id=creator_id)
    if creator_id:
        game.players.append(Player(user_id=creator_id, name=creator_name))
    games[message.chat.id] = game

    sent = await message.answer(lobby_text(game), reply_markup=lobby_kb(message.chat.id))
    game.status_msg_id = sent.message_id


@router.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    game = games.pop(message.chat.id, None)
    if not game:
        await message.answer("Активной игры в этом чате нет.")
        return
    await post_status(message.bot, game, override_text="🛑 Игра отменена.", remove_kb=True)


@router.callback_query(F.data.startswith("join:"))
async def cb_join(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game or game.started:
        await callback.answer("Лобби уже закрыто или игра началась.", show_alert=True)
        return

    user = callback.from_user
    if game.player_by_id(user.id):
        await callback.answer("Вы уже в игре.")
        return

    if len(game.players) >= 6:
        await callback.answer("Максимум 6 игроков.", show_alert=True)
        return

    game.players.append(Player(user_id=user.id, name=user.full_name))
    await post_status(callback.bot, game, override_text=lobby_text(game))
    await callback.answer("Вы вошли в игру!")


@router.callback_query(F.data.startswith("leave:"))
async def cb_leave(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game or game.started:
        await callback.answer("Нельзя выйти после старта игры.", show_alert=True)
        return

    user_id = callback.from_user.id
    player = game.player_by_id(user_id)
    if not player:
        await callback.answer("Вас нет в списке игроков.")
        return

    game.players = [p for p in game.players if p.user_id != user_id]
    await post_status(callback.bot, game, override_text=lobby_text(game))
    await callback.answer("Вы вышли из лобби.")


@router.callback_query(F.data.startswith("cancel_game:"))
async def cb_cancel_game(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game:
        await callback.answer("Игра уже завершена.")
        return

    if callback.from_user.id != game.creator_id and game.player_by_id(callback.from_user.id) is None:
        await callback.answer("Только участник или создатель может отменить игру.", show_alert=True)
        return

    games.pop(chat_id, None)
    await post_status(callback.bot, game, override_text="🛑 Лобби закрыто.", remove_kb=True)
    await callback.answer("Отменено.")


@router.callback_query(F.data.startswith("start_game:"))
async def cb_start_game(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game:
        await callback.answer("Лобби не найдено.", show_alert=True)
        return
    if game.started:
        await callback.answer("Игра уже идёт.")
        return
    if len(game.players) < 2:
        await callback.answer("Нужно минимум 2 игрока.", show_alert=True)
        return

    game.setup_deck_and_deal()
    await post_status(callback.bot, game)
    await sync_all_hands(callback.bot, game)
    await callback.answer("Игра началась! Карты отправлены в личку.")


@router.callback_query(F.data.startswith("my_hand:"))
async def cb_my_hand(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game or not game.started:
        await callback.answer("Игра не активна.", show_alert=True)
        return

    player = game.player_by_id(callback.from_user.id)
    if not player:
        await callback.answer("Вы не участвуете в этой игре.", show_alert=True)
        return

    try:
        await send_or_update_hand(callback.bot, game, player)
        await callback.answer("Карты обновлены в личке.")
    except TelegramAPIError:
        await callback.answer("Сначала напишите боту /start в личном чате.", show_alert=True)


@router.callback_query(F.data.startswith("take:"))
async def cb_take(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game or not game.started:
        await callback.answer("Игра не активна.", show_alert=True)
        return

    if callback.from_user.id != game.defender.user_id:
        await callback.answer("Взять карты может только защищающийся игрок.", show_alert=True)
        return

    if not game.open_attacks() and not game.table:
        await callback.answer("На столе нет карт для взятия.", show_alert=True)
        return

    if game.taking:
        await callback.answer("Вы уже решили брать карты.")
        return

    game.taking = True
    await post_status(callback.bot, game)
    await callback.answer("Вы берёте карты. Остальные могут подкинуть.")


@router.callback_query(F.data.startswith("done:"))
async def cb_done(callback: CallbackQuery) -> None:
    chat_id = int(callback.data.split(":")[1])
    game = games.get(chat_id)
    if not game or not game.started:
        await callback.answer("Игра не активна.", show_alert=True)
        return

    user_id = callback.from_user.id
    player = game.player_by_id(user_id)
    if not player:
        await callback.answer("Вы не участвуете в игре.", show_alert=True)
        return

    if game.taking:
        if user_id == game.attacker.user_id or len(game.defender.hand) <= len(game.table):
            await callback.answer("Завершаем приём карт.")
            await finish_round(callback.bot, game, defender_took=True)
            return
        game.passed_users.add(user_id)
        others = {p.user_id for p in game.players if p.user_id != game.defender.user_id and len(p.hand) > 0}
        if others and others.issubset(game.passed_users):
            await finish_round(callback.bot, game, defender_took=True)
        else:
            await callback.answer("Вы пасанули подкидывание.")
        return

    if game.open_attacks():
        await callback.answer("Сначала защищающийся должен отбить открытые карты или нажать «Взять».", show_alert=True)
        return

    if not game.table:
        await callback.answer("Стол пуст — сделайте первый ход.")
        return

    if user_id == game.attacker.user_id:
        await finish_round(callback.bot, game, defender_took=False)
        await callback.answer("Бито!")
        return

    if user_id != game.defender.user_id and len(player.hand) > 0:
        game.passed_users.add(user_id)
        others = {p.user_id for p in game.players if p.user_id != game.defender.user_id and len(p.hand) > 0}
        if others and others.issubset(game.passed_users):
            await finish_round(callback.bot, game, defender_took=False)
            await callback.answer("Все пасанули — бито!")
        else:
            await callback.answer("Вы пасанули.")
        return

    await callback.answer("Нажмите «Готово» может атакующий или подкидывающие игроки.", show_alert=True)


@router.callback_query(F.data.startswith("play:"))
async def cb_play_card(callback: CallbackQuery) -> None:
    _, chat_id_str, idx_str = callback.data.split(":")
    chat_id = int(chat_id_str)
    card_idx = int(idx_str)

    game = games.get(chat_id)
    if not game or not game.started:
        await callback.answer("Игра не активна.", show_alert=True)
        return

    user_id = callback.from_user.id
    player = game.player_by_id(user_id)
    if not player:
        await callback.answer("Вы не участвуете в этой игре.", show_alert=True)
        return

    if card_idx < 0 or card_idx >= len(player.hand):
        await callback.answer("Карта уже сыграна, обновляю руку.")
        await send_or_update_hand(callback.bot, game, player)
        return

    card = player.hand[card_idx]

    # Защита
    if user_id == game.defender.user_id and not game.taking:
        open_pairs = game.open_attacks()
        if not open_pairs:
            await callback.answer("Сейчас нет открытых карт для защиты.", show_alert=True)
            return

        target_pair = open_pairs[0]
        if not card.beats(target_pair.attack, game.trump):
            await callback.answer(f"{card.label()} не бьёт {target_pair.attack.label()} (козырь {game.trump}).", show_alert=True)
            return

        player.hand.pop(card_idx)
        target_pair.defense = card
        player.sort_hand(game.trump)

        if not game.deck and len(player.hand) == 0:
            await finish_round(callback.bot, game, defender_took=False)
            await callback.answer(f"Покрыли {target_pair.attack.label()} картой {card.label()}!")
            return

        await post_status(callback.bot, game)
        await send_or_update_hand(callback.bot, game, player)
        await callback.answer(f"Покрыли {target_pair.attack.label()} картой {card.label()}.")
        return

    # Атака или подкидывание
    if user_id == game.defender.user_id and game.taking:
        await callback.answer("Вы сейчас берёте карты.", show_alert=True)
        return

    if not game.table:
        if user_id != game.attacker.user_id:
            await callback.answer("Первый ход делает атакующий игрок.", show_alert=True)
            return
        player.hand.pop(card_idx)
        game.table.append(TablePair(attack=card))
        player.sort_hand(game.trump)
        await post_status(callback.bot, game)
        await send_or_update_hand(callback.bot, game, player)
        await callback.answer(f"Ход картой {card.label()}.")
        return

    # Подкидывание
    allowed_ranks = game.table_ranks()
    if card.rank not in allowed_ranks:
        await callback.answer("Можно подкидывать только карты достоинства, уже имеющегося на столе.", show_alert=True)
        return

    if game.max_toss_count() <= 0:
        await callback.answer("Достигнут лимит карт для подкидывания.", show_alert=True)
        return

    player.hand.pop(card_idx)
    game.table.append(TablePair(attack=card))
    game.passed_users.discard(user_id)
    player.sort_hand(game.trump)
    await post_status(callback.bot, game)
    await send_or_update_hand(callback.bot, game, player)
    await callback.answer(f"Подкинули {card.label()}.")


async def main() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    print("Бот запущен", flush=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

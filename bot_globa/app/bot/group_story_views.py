"""Native Telegram screens shared by group handlers and the deadline worker."""

from dataclasses import dataclass

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.group_story_texts import SCENES, card_echo, card_text
from app.domain.group_story import CARD_COUNT, split_card
from app.services.group_story import Board

Button = InlineKeyboardButton


@dataclass(frozen=True, slots=True)
class Screen:
    text: str
    keyboard: InlineKeyboardMarkup


def _button(title: str, action: str) -> Button:
    return Button(text=title, callback_data=f"gl:{action}")


def _screen(text: str, rows: list[list[Button]]) -> Screen:
    return Screen(text, InlineKeyboardMarkup(inline_keyboard=rows))


def story_screen(board: Board) -> Screen:
    scene = SCENES[board.scene]
    token = board.token
    if board.phase == "play":
        invitation = (
            f"🕰 <b>Прошлая жизнь чата · {scene.title}</b>\n\n{scene.intro}\n\n"
            "Нужно успеть все три дела. Выберите по одному, не сговариваясь. "
            "Если вас двое, одно дело возьмёт кот. На ходы — минута со старта."
        )
        if board.boost:
            invitation += f"\n🃏 «{card_text(board.boost)[0]}» подстрахует ещё в одном деле."
        invitation += (
            f"\n\nХодов — {board.players}. Нужно хотя бы два.\n"
            "В финале не будет имён, но по результату можно догадаться, кто что выбрал."
        )
        rows = [[_button(choice, f"{i}:{token}")] for i, choice in enumerate(scene.choices)]
        rows.append(
            [_button("Мой ход", f"mine:{token}"), _button("Выйти из игры", f"leave:{token}")]
        )
        return _screen(invitation, rows)

    next_round = [_button("Ещё раз", f"again:{token}"), _button("🃏 Колода чата", "deck")]
    if board.phase == "short":
        return _screen(
            "🕰 <b>Не хватило игроков</b>\n\nДля истории нужны хотя бы два человека. "
            "Позовите кого-нибудь и попробуйте ещё раз.",
            [next_round],
        )
    title, ending = card_text(board.code)
    _, mask = split_card(board.code)
    label = "Все три дела сделаны!" if mask == 7 else f"Успели сделать {mask.bit_count()} из 3."
    lines = [f"<b>{title}</b>", "", ending, "", label]
    lines.append(
        "Ходы игроков   "
        + "     ".join(
            f"{task.split()[0]} × {n}" for task, n in zip(scene.choices, board.counts, strict=True)
        )
    )
    if board.cat is not None:
        lines.append(f"🐈 Кот {scene.cat[board.cat]}.")
    if board.boost:
        help_text = (
            "В этот раз помощь карты не понадобилась."
            if board.bonus is None
            else f"Карта помогла с делом «{scene.choices[board.bonus]}»."
        )
        lines.append(f"🃏 {card_echo(board.boost)} {help_text}")
    lines.append("")
    if board.phase == "vote":
        lines.extend(
            [
                "Сохраним финал в колоду? Эту карту можно взять на подмогу в новой игре.",
                f"За — {board.approvals} из {board.players}. На согласие всех — до 5 минут.",
                "Одно нажатие «Без карты» отменит сохранение для всех.",
            ]
        )
        return _screen(
            "\n".join(lines),
            [[_button("В колоду", f"yes:{token}"), _button("Без карты", f"no:{token}")]],
        )
    lines.append(
        {
            "known": "🃏 Такая карта уже есть в колоде. Второй экземпляр не нужен.",
            "saved": "🃏 Все согласны! Карта добавлена в колоду.",
            "declined": "Оставляем эту историю в переписке. В колоду она не попадёт.",
            "expired": "Время вышло. Карту не сохранили.",
        }[board.phase]
    )
    return _screen("\n".join(lines), [next_round])


def deck_screen(deck: dict[str, int], topic: bool, page: int = 0) -> Screen:
    where = "этой темы" if topic else "этого чата"
    if not deck:
        return _screen(
            f"🃏 <b>Колода чата пока пуста</b>\n\nСыграйте в «Прошлую жизнь чата». "
            f"Если все игроки согласятся, финал станет первой картой {where}.",
            [[_button("🕰 Прошлая жизнь чата", "start")]],
        )
    size = 5
    page = min(page, (len(deck) - 1) // size)
    cards = sorted(deck.items(), key=lambda pair: pair[1])
    rows = [
        [_button(card_text(code)[0], f"card:{handle}")]
        for handle, code in cards[page * size : (page + 1) * size]
    ]
    arrows = []
    if page:
        arrows.append(_button("‹ Назад", f"page:{page - 1}"))
    if (page + 1) * size < len(cards):
        arrows.append(_button("Дальше ›", f"page:{page + 1}"))
    if arrows:
        rows.append(arrows)
    rows.append([_button("Сыграть без карты", "start")])
    return _screen(
        f"🃏 <b>Колода чата · {len(deck)} из {CARD_COUNT}</b>\n\n"
        f"Здесь собраны финалы {where}. Откройте карту, чтобы вспомнить историю "
        "или взять её в следующую игру.",
        rows,
    )


def card_screen(handle: str, code: int, confirmation: str = "") -> Screen:
    title, ending = card_text(code)
    if confirmation:
        return _screen(
            f"Удалить «{title}» из общей колоды?\n\nИстория останется в переписке. "
            "Если карта участвует в текущей игре, она больше не поможет.",
            [
                [
                    _button("Да, удалить", f"confirm:{handle}:{confirmation}"),
                    _button("Отмена", f"card:{handle}"),
                ]
            ],
        )
    return _screen(
        f"🃏 <b>{title}</b>\n\n{ending}\n\nВ новой истории карта поможет с одним делом "
        "и останется в колоде.",
        [
            [_button("Сыграть с картой", f"use:{handle}")],
            [_button("‹ К колоде", "page:0"), _button("Удалить", f"remove:{handle}")],
        ],
    )


def feedback(result: str) -> str:
    if result.startswith(("picked:", "mine:")):
        kind, scene, choice = result.split(":")
        label = "Ход принят" if kind == "picked" else "Ваш ход"
        return f"{label} · {SCENES[int(scene)].choices[int(choice)]}"
    return {
        "started": "Игра началась",
        "busy": "В этом чате уже идёт партия. Дождитесь финала и решения о карте.",
        "left": "Вы вышли. Снова сыграть можно в следующем раунде.",
        "choose": "Сначала выберите одно из трёх дел.",
        "spectator": "Судьбу карты решают только игроки этого раунда.",
        "declined": "Карту не сохраняем.",
        "approved": "Ваш голос учтён. До общего решения можно нажать «Без карты».",
        "saved": "Карта в колоде!",
        "admin": "Удалить карту может только администратор группы.",
        "retry": "Не удалось обновить игру. Попробуйте ещё раз.",
    }.get(result, "Эта кнопка устарела. Откройте /pastlife или /deck.")

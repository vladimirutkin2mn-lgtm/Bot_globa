from app.bot.commands import GROUP_COMMANDS, VISIBLE_GROUP_COMMANDS


def test_visible_group_commands_match_the_compact_group_cjm() -> None:
    assert [(command.command, command.description) for command in VISIBLE_GROUP_COMMANDS] == [
        ("compatibility", "💞 Совместимость"),
        ("duel", "⚔️ Астро-дуэль"),
        ("grouphelp", "✨ Другие игры"),
    ]


def test_hidden_story_commands_remain_supported_by_explicit_invocation() -> None:
    assert {"pastlife", "deck"} <= {command.command for command in GROUP_COMMANDS}
    assert {"pastlife", "deck"}.isdisjoint(command.command for command in VISIBLE_GROUP_COMMANDS)

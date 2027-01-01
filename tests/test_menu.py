"""Меню выбора события для кнопки «➕ Добавить напоминание»."""

import bot
from conftest import make_event


def _callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def test_empty_menu_falls_back_to_manual_code():
    text, markup = bot._render_subscribe_menu([])
    assert "нет событий" in text
    assert _callbacks(markup) == ["sub:code"]


def test_menu_lists_events_with_pick_buttons():
    events = [
        make_event(id="Event_1", title="Первое"),
        make_event(id="Event_2", title="Второе"),
    ]
    text, markup = bot._render_subscribe_menu(events)
    assert "Event_1" not in text  # id пользователю не показываем
    assert "Первое" in text and "Второе" in text
    assert _callbacks(markup) == ["sub_pick:Event_1", "sub_pick:Event_2", "sub:code"]


def test_menu_escapes_html_in_title():
    text, _ = bot._render_subscribe_menu([make_event(title="Слив <b>и>код</b>")])
    assert "&lt;b&gt;и&gt;код&lt;/b&gt;" in text
    assert "<b>и>код</b>" not in text


def test_menu_paginates():
    events = [make_event(id=f"Ev_{i}") for i in range(12)]

    text0, markup0 = bot._render_subscribe_menu(events, 0)
    assert "стр. 1/2" in text0
    callbacks0 = _callbacks(markup0)
    assert len(callbacks0) == bot.SUB_MENU_PAGE_SIZE + 2  # события + ручной ввод + «Вперёд»
    assert "subpage:1" in callbacks0 and "subpage:0" not in callbacks0

    text1, markup1 = bot._render_subscribe_menu(events, 1)
    assert "стр. 2/2" in text1
    callbacks1 = _callbacks(markup1)
    assert len(callbacks1) == 12 - bot.SUB_MENU_PAGE_SIZE + 2
    assert "subpage:0" in callbacks1 and "subpage:1" not in callbacks1


def test_menu_clamps_out_of_range_page():
    events = [make_event(id=f"Ev_{i}") for i in range(3)]
    text, markup = bot._render_subscribe_menu(events, 99)
    assert "стр." not in text  # одна страница — маркера нет
    assert "sub_pick:Ev_2" in _callbacks(markup)
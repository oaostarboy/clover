"""A reply never breaks an ordinary word at the edge of the terminal.

The streamed reply used to leave wrapping to the terminal, which cuts at the last
column: "I can help you wri" / "te an email." These tests put what the CLI prints on
a small model of a terminal and compare its rows with the words of the reply.
"""
import os
import re
import shutil
import sys

import pytest
from wcwidth import wcwidth

import cli as climod
from cli import CloverCLI

WIDTHS = (40, 60, 80, 100, 120)
PLAIN = (
    "Happy to help with your messy notes. Paste them here and I will sort everything into "
    "clear steps, beginning with whatever deserves attention first, then the smaller things "
    "that can wait until tomorrow afternoon or later this week."
)
MARKDOWN = f"""## A plan for this week

{PLAIN}

- **Groceries**: remember vegetables, bread, washing powder and something nice for Saturday evening with friends
- Telephone the dentist about the appointment that was cancelled, and ask whether Thursday morning is possible
  1. Confirm the insurance number before calling, because the receptionist always wants that information

```
rsync --archive --verbose --human-readable --exclude cache Documents/projects Backup/projects-december
```

The end."""
URL = "https://example.com/" + "a-long-path/" * 14 + "end"
WITH_URL = f"Read the instructions at {URL} before you continue with the remaining questions please."
# One cell or two, depending on the terminal: the count can never be trusted.
WITH_EMOJI = "⚠️ Careful: 👩‍💻 " + PLAIN


def _rows(printed, width):
    """What a terminal shows: it fills a row, then goes on in the next one."""
    rows = []
    for line in re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(printed)).split("\n"):
        row, used = "", 0
        for ch in line:
            cells = max(0, wcwidth(ch))
            if used + cells > width:
                rows.append(row)
                row, used = "", 0
            row, used = row + ch, used + cells
        rows.append(row)
    return rows


def _broken_words(rows, reply):
    words = set(re.findall(r"[^\W_]+", reply))
    broken = []
    for row, following in zip(rows, rows[1:]):
        last, first = re.search(r"[^\W_]+$", row), re.match(r"[^\W_]+", following)
        if last and first and last[0] + first[0] in words:
            broken.append((last[0], first[0]))
    return broken


@pytest.fixture
def screen(monkeypatch):
    printed = []
    monkeypatch.setattr(climod, "_cprint", printed.append)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(climod, "_OUTPUT_HISTORY", type(climod._OUTPUT_HISTORY)(maxlen=200))

    def set_width(width):
        monkeypatch.setattr(shutil, "get_terminal_size", lambda *a, **k: os.terminal_size((width, 24)))
        return printed

    return set_width


def _cli(mode="strip", calm=False):
    cli = CloverCLI.__new__(CloverCLI)
    cli.show_reasoning = False
    cli.final_response_markdown = mode
    cli.show_timestamps = False
    cli._calm_chat = calm
    cli._spinner_text = ""
    cli._invalidate = lambda *a, **k: None
    cli._reset_stream_state()
    return cli


def _stream(cli, reply):
    for i in range(0, len(reply), 7):
        cli._stream_delta(reply[i:i + 7])
    cli._flush_stream()


@pytest.mark.parametrize("calm", [False, True])
@pytest.mark.parametrize("mode", ["strip", "raw"])
@pytest.mark.parametrize("reply", [PLAIN, MARKDOWN, WITH_EMOJI], ids=["plain", "markdown", "emoji"])
@pytest.mark.parametrize("width", WIDTHS)
def test_streamed_reply_breaks_no_word(screen, width, reply, mode, calm):
    printed = screen(width)
    _stream(_cli(mode, calm), reply)
    rows = _rows(printed, width)
    assert _broken_words(rows, reply) == []
    assert re.findall(r"\w+", " ".join(rows)) == re.findall(
        r"\w+", " ".join(r for p in printed for r in re.sub(r"\x1b\[[0-9;]*m", "", p).split("\n"))
    )
    for word in re.findall(r"[^\W_]+", PLAIN):
        assert word in " ".join(rows)


@pytest.mark.parametrize("mode", ["strip", "raw", "render"])
@pytest.mark.parametrize("reply", [PLAIN, MARKDOWN], ids=["plain", "markdown"])
@pytest.mark.parametrize("width", WIDTHS)
def test_settled_reply_breaks_no_word(screen, width, reply, mode):
    printed = screen(width)
    climod.ChatConsole().print(climod.Panel(
        climod._render_final_assistant_content(reply, mode=mode),
        box=climod.rich_box.HORIZONTALS, padding=(1, 0), width=CloverCLI._scrollback_box_width(),
    ))
    plain = [re.sub(r"\x1b\[[0-9;]*m", "", p) for p in printed]
    assert max(map(len, plain)) <= width
    assert _broken_words(plain, reply) == []


@pytest.mark.parametrize("width", WIDTHS)
def test_only_a_word_longer_than_the_line_is_cut(screen, width):
    printed = screen(width)
    _stream(_cli(), WITH_URL)
    rows = _rows(printed, width)
    # the address starts on a row of its own and is whole when copied
    assert any(r.startswith("https://") for r in rows)
    assert URL in "".join(re.sub(r"\x1b\[[0-9;]*m", "", p) for p in printed)
    assert _broken_words(rows, WITH_URL.replace(URL, "")) == []


def test_a_paragraph_stays_one_line_for_copy(screen):
    """Terminals join the rows of one long line on copy; real newlines would come along."""
    printed = screen(40)
    _stream(_cli(), PLAIN)
    body = [p for p in printed if "Happy" in p]
    assert len(body) == 1 and "\n" not in body[0]
    copied = re.sub(r"\x1b\[[0-9;]*m", "", body[0])
    assert re.sub(" +", " ", copied) == PLAIN


def test_chinese_text_fills_the_row(screen):
    printed = screen(41)
    reply = "好的，" + "请把你的笔记粘贴到这里" * 8
    _stream(_cli(), reply)
    body = next(p for p in printed if "好的" in p)
    assert re.sub(r"\x1b\[[0-9;]*m", "", body) == reply


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("reply", [
    "使用Python编写程序，" * 12,
    "문장을 여기에 붙여넣으면 가장 먼저 해야 할 일부터 순서대로 정리해 드리겠습니다 " * 3,
], ids=["chinese-with-english", "korean"])
def test_words_in_wide_scripts_stay_whole(screen, width, reply):
    printed = screen(width)
    _stream(_cli(), reply)
    rows = _rows(printed, width)
    if "Python" in reply:
        assert "".join(rows).count("Python") == sum(r.count("Python") for r in rows) == 12
    else:
        assert _broken_words(rows, reply) == []


def test_the_space_after_a_cut_word_is_kept(screen):
    printed = screen(40)
    _stream(_cli(), "x" * 80 + " afterwards")
    assert _rows(printed, 40)[-2:-1] == ["afterwards"]
    assert re.search(r"x\s+afterwards", "".join(printed))


def test_a_redraw_wraps_again_at_the_new_width(screen):
    screen(100)
    cli = _cli()
    _stream(cli, PLAIN)
    screen(40)
    replayed = []
    for entry in climod._OUTPUT_HISTORY:
        replayed += entry().splitlines() if callable(entry) else [entry]
    assert any("Happy" in line for line in replayed)
    assert _broken_words(_rows(replayed, 40), PLAIN) == []


def test_output_to_a_file_is_untouched(screen, monkeypatch):
    printed = screen(40)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    _stream(_cli(), PLAIN)
    assert any(PLAIN in p for p in printed)


@pytest.mark.parametrize("width", WIDTHS)
def test_thinking_box_breaks_no_word(screen, width):
    printed = screen(width)
    cli = _cli()
    for i in range(0, len(PLAIN), 7):
        cli._stream_reasoning_delta(PLAIN[i:i + 7])
    cli._close_reasoning_box()
    assert _broken_words(_rows(printed, width), PLAIN) == []

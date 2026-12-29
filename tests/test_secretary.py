"""Автоответчик: таймеры, очередь, изоляция от агента."""
import datetime as dt
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N

TMP = tempfile.mkdtemp()
os.environ.update(WORKSPACE=TMP + "/ws", DATA_DIR=TMP + "/data", ALLOWED_USER_IDS="1", ADMIN_USER_IDS="1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config  # noqa: E402
import scheduler  # noqa: E402

OWNER = next(iter(config.ADMINS))


class Bot:
    def __init__(self, user=OWNER):
        self.sent, self.user = [], user

    async def get_business_connection(self, _):
        return N(user=N(id=self.user), is_enabled=True, rights=N(can_reply=True))

    async def send_message(self, chat, text, business_connection_id=None):
        self.sent.append((chat, text, business_connection_id))


class Kobold:
    reply = "<think>hmm</think>Привет!"
    tools = None

    async def chat(self, messages, tools=None, **_):
        self.tools = tools
        return {"message": {"content": self.reply}, "finish_reason": "stop"}


def message(chat, sender, text, when):
    return N(business_connection_id="c", sender_business_bot=None, from_user=N(id=sender, is_bot=False),
             chat=N(id=chat, type="private", first_name="Аня", last_name=None), text=text, caption=None,
             date=dt.datetime.fromtimestamp(when, dt.timezone.utc))


class SecretaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.kobold, self.bot = Kobold(), Bot()
        self.s = scheduler.Secretary(N(db=sqlite3.connect(":memory:")), self.kobold)
        self.s.set_enabled(OWNER, True)

    def due(self, chat):
        return self.s.db.execute("SELECT due FROM auto_chats WHERE chat=?", (chat,)).fetchone()[0]

    async def test_hour_then_ten_minutes_until_owner_replies(self):
        t = time.time() - 4000
        await self.s.on_message(self.bot, message(5, 5, "ты тут?", t))
        self.assertAlmostEqual(self.due(5), t + 3600, delta=1)
        self.assertIsNone(self.s.next_due(t + 3000))
        await self.s.answer(self.bot, *self.s.next_due(time.time()))
        self.assertEqual(self.bot.sent[0], (5, "🤖 apixion:\nПривет!", "c"))
        self.assertEqual(len(self.bot.sent), 1)  # копию хозяину не шлём
        self.assertEqual([x["function"]["name"] for x in self.kobold.tools or []], ["web_search"])
        self.assertIsNone(self.due(5))
        now = time.time()
        await self.s.on_message(self.bot, message(5, 5, "а?", now))
        self.assertAlmostEqual(self.due(5), now + 600, delta=1)
        await self.s.on_message(self.bot, message(5, OWNER, "я тут", now))
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM auto_chats").fetchone()[0], 0)
        await self.s.on_message(self.bot, message(5, 5, "ок", now))
        self.assertAlmostEqual(self.due(5), now + 3600, delta=1)

    async def test_queue_order(self):
        t = time.time() - 9000
        await self.s.on_message(self.bot, message(7, 7, "второй", t + 100))
        await self.s.on_message(self.bot, message(6, 6, "первый", t))
        order = []
        while row := self.s.next_due(time.time()):
            order.append(row[1])
            await self.s.answer(self.bot, *row)
        self.assertEqual(order, [6, 7])

    async def test_owner_answer_during_generation_cancels_send(self):
        await self.s.on_message(self.bot, message(5, 5, "?", time.time() - 4000))

        async def chat(messages, **_):
            await self.s.on_message(self.bot, message(5, OWNER, "сам отвечу", time.time()))
            return {"message": {"content": "поздно"}}
        self.kobold.chat = chat
        await self.s.answer(self.bot, *self.s.next_due(time.time()))
        self.assertEqual(self.bot.sent, [])

    async def test_long_dialog_is_summarized_and_separate(self):
        old = time.time() - 9000
        for i in range(40):
            await self.s.on_message(self.bot, message(5, 5, f"{i} " + "слово " * 600, old + i))
        await self.s.on_message(self.bot, message(6, 6, "другой чат", old))

        async def chat(messages, **_):
            return {"message": {"content": "краткая сводка"}, "finish_reason": "stop"}
        self.kobold.chat = chat
        summary, history = await self.s.compact(OWNER, 5)
        self.assertEqual(summary, "краткая сводка")
        self.assertLess(len(history), 40)
        self.assertTrue(history[-1]["text"].startswith("39 "))
        self.assertEqual((await self.s.compact(OWNER, 6))[0], "")

    async def test_cut_off_answer_is_not_sent(self):
        await self.s.on_message(self.bot, message(5, 5, "?", time.time() - 4000))
        self.kobold.reply = "<think>по кругу по кругу"
        await self.s.answer(self.bot, *self.s.next_due(time.time()))
        self.assertEqual(self.bot.sent, [])

    async def test_strangers_connection_is_ignored(self):
        await self.s.on_message(Bot(user=999), message(5, 5, "?", time.time()))
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM auto_chats").fetchone()[0], 0)


class RoutingTests(unittest.TestCase):
    def test_business_message_never_reaches_the_agent(self):
        from telegram import Update
        import agent
        handlers = []
        agent.register_handlers(N(add_handler=handlers.append))
        user = {"id": next(iter(agent.ADMINS)), "is_bot": False, "first_name": "me"}
        for text in ("привет", "/reset", "/env A=1"):
            body = {"message_id": 1, "date": 0, "chat": {"id": 5, "type": "private"}, "from": user, "text": text,
                    "business_connection_id": "c"}
            if text.startswith("/"):
                body["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
            update = Update.de_json({"update_id": 1, "business_message": body}, N(username="bot", defaults=None))
            matched = [h.callback.__name__ for h in handlers if h.check_update(update) not in (None, False)]
            self.assertEqual(matched, ["on_business_message"], text)


if __name__ == "__main__":
    unittest.main()

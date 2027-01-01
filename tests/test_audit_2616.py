"""Offline checks for the 2.6.15 audit. Run with python tests/test_audit_2616.py."""

import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_plugin import make_plugin
from arkmaster import assets
from arkmaster.drop_render import build_rows
from arkmaster.drops import Penguin
from arkmaster.prts import Prts
from arkmaster.recruit_render import Combo, select_combos
from arkmaster.service import ArkService, ServiceConfig


class Audit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assets.reopen_stores()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = make_plugin(_is_main=True)
        self.p.config.basic.cache_dir = tmp.name
        self.p.config.delay.send_delay_seconds = 0
        self.addAsyncCleanup(self.p.on_unload)

    async def test_routes_and_order(self):
        p = self.p
        p.config.broadcast.group_ids = ["42", "43"]
        p._remember_session("42", "a", "qq")
        p._remember_session("42", "b", "other")
        p._remember_session("43", "c", "qq")
        p._remember_session("44", "never", "qq")
        await p._write_json_state_async("barrier.json", {})
        p._load_broadcast_state()
        self.assertEqual(p._group_stream("42", "qq"), "a")
        self.assertEqual(p._group_stream("42", "other"), "b")
        self.assertEqual(p._group_stream("43", "qq"), "c")
        self.assertNotIn("never", p._routes.values())
        p._remember_session("42", "new-account", "qq")
        self.assertFalse(p._group_stream("42", "qq"))
        self.assertFalse(p._inflight_futures)

    async def test_rebind(self):
        p = self.p
        p.config.broadcast.group_ids = ["42"]
        p.config.permission.admin_users = ["1"]
        p._remember_session("42", "a")
        p._remember_session("42", "b")
        kind, params = p._parse_command("播报 重绑")
        ctx = dict(user_id="2", is_group=True, platform="qq", stream_id="b", chat_id="42")
        params["_ctx"] = ctx
        await p._answer(kind, params)
        self.assertFalse(p._group_stream("42", "qq"))
        ctx.update(user_id="1", is_group=False)
        await p._answer(kind, params)
        self.assertFalse(p._group_stream("42", "qq"))
        ctx.update(is_group=True)
        await p._answer(kind, params)
        await p._write_json_state_async("barrier.json", {})
        p._load_broadcast_state()
        self.assertEqual(p._group_stream("42", "qq"), "b")

    async def test_cancel_waiter(self):
        gate = asyncio.Event()
        a, b = [asyncio.create_task(self.p._share_tool("key", gate.wait)) for _ in range(2)]
        await asyncio.sleep(0)
        a.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await a
        gate.set()
        self.assertTrue(await asyncio.wait_for(b, 1))

    async def test_tool_users_and_logs(self):
        p = self.p
        p._answer = AsyncMock(return_value=("ok", b"png"))
        p._send_image = AsyncMock(return_value=True)
        ctx = dict(stream_id="qq:group:42", group_id="42", platform="qq")
        for uid in ("1", "2", "2"):
            await p.tool_drop(item="糖", user_id=uid, **ctx)
        self.assertEqual(p._send_image.await_count, 2)
        p._answer.side_effect = RuntimeError("secret")
        with patch.object(p.ctx.logger, "error") as log:
            await p.tool_drop(item="secret", user_id="1", **ctx)
            await p.tool_operator(name="secret", user_id="1", **ctx)
            self.assertEqual(log.call_count, 2)
            self.assertNotIn("secret", str(log.call_args_list))

    async def test_busy_sync_yields(self):
        p = self.p
        p.config.sync.enabled = p.config.sync.run_on_start = True
        p._last_sync_cached = 0
        with p._sync_active_lock:
            task = asyncio.create_task(p._auto_sync_loop())
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(p._last_sync_cached, 0)

    async def test_partial_sync(self):
        p = self.p
        p._service = SimpleNamespace(
            sync=lambda verbose: "partial",
            last_sync_results=({"status": "warn"},),
            close=lambda: None,
        )
        p._write_last_sync_async = AsyncMock()
        self.assertFalse(await p._auto_sync_once())
        p._write_last_sync_async.assert_not_awaited()

    async def test_legacy_session(self):
        p = self.p
        p.config.broadcast.group_ids = ["42"]
        await p._write_json_state_async(
            "group_sessions.json", {"42": "unknown", "43": "old"}
        )
        p._load_broadcast_state()
        self.assertFalse(p._group_stream("42", "qq"))
        p._remember_session("42", "new", "qq")
        await p._write_json_state_async("barrier.json", {})
        self.assertEqual(p._read_json_state("group_sessions.json"), {"qq|42": "new"})

    async def test_stale_page(self):
        client = Prts(self.p.config.basic.cache_dir)
        old = [{"charId": "a", "cn": "甲"}]

        def stale(*args, **kwargs):
            client._mark_stale()
            return [{"charId": "b", "cn": "乙"}], True

        client._cargo_paginated = stale
        client._cache_read = Mock(return_value=old)
        client._cache_write = Mock()
        self.assertEqual(client.all_chars(refresh=True), old)
        client._cache_write.assert_not_called()

    async def test_calendar_text_refresh(self):
        p = self.p
        p._is_admin = lambda uid: True
        p.config.render.send_image = False
        svc = p.svc
        svc.calendar_snapshot = Mock(return_value={"updated": "new"})
        svc.calendar_summary = Mock(return_value="ok")
        self.assertEqual(
            await p._answer("calendar", {"refresh": True, "user_id": "a"}), ("ok", None)
        )
        svc.calendar_snapshot.assert_called_once_with(True)
        svc.calendar_summary.assert_called_once_with({"updated": "new"})

    async def test_recruit(self):
        combos = [
            Combo((str(n),), [SimpleNamespace(rarity=n, name=str(n))])
            for n in (6, 5, 4, 1)
        ]
        self.assertTrue(select_combos(combos, 3)[-1].is_robot)
        self.p.svc.store.prefetch_avatars = Mock()
        with (
            patch(
                "arkmaster.recruit_scan.read_tags_detail",
                return_value=(["a", "b"], [], True),
            ),
            patch("arkmaster.recruit_render.build_combos", return_value=combos),
            patch("arkmaster.recruit_render.render_recruit"),
            patch("arkmaster.recruit_render.to_png_bytes", return_value=b"png"),
        ):
            _, head = self.p.svc.recruit_scan_card(b"test")
        self.assertIn("6★", head)
        self.assertNotIn("6、5", head)
        self.assertIn("小车", head)

    async def test_tool(self):
        p = self.p
        p._answer = AsyncMock(return_value=("ok", b"png"))
        p._send_image = AsyncMock(return_value=True)

        async def query(n, mid="a"):
            return await p.tool_drop(
                item="糖", limit=n, stream_id="qq:group:42", message_id=mid
            )

        await asyncio.gather(query(5), query(5))
        await query(5)
        await query(8)
        await query(8, "b")
        self.assertEqual(p._send_image.await_count, 3)

    async def test_delivery(self):
        p = self.p
        p._answer = AsyncMock(side_effect=RuntimeError("offline"))
        p._send_text_delayed = AsyncMock(return_value=False)
        self.assertFalse(await p._dispatch({}, "operator", {"name": "a"}, "s"))
        p._answer = AsyncMock(return_value=("text", b"png"))
        p._send_image = AsyncMock(return_value=False)
        p._send_text_delayed.return_value = True
        self.assertTrue(
            await p._dispatch({"stream_id": "s"}, "operator", {"name": "a"}, "s")
        )
        self.assertFalse(p._served)
        self.assertEqual(p._rem_budget(0), 0)

    async def test_store(self):
        cfg = ServiceConfig(cache_dir=self.p.config.basic.cache_dir)
        a, b = ArkService(cfg), ArkService(cfg)
        pool = a.store
        a.close(retire=True)
        self.assertIs(pool, b.store)
        self.assertFalse(pool._closed)
        b.close(retire=True)
        self.assertTrue(pool._closed)

    async def test_drop(self):
        raw = [
            dict(code="A", per_run=1, ap_cost=24),
            dict(code="B", per_run=0.6, ap_cost=6),
        ]
        for value in (0, 10):
            rows = build_rows(raw, [], value)
            self.assertEqual(rows[0].code, "B")
            self.assertEqual(rows[0].target_rel, 1)
        self.assertFalse(Penguin.matrix_row_active({"start": 1001}, now=1))
        self.assertTrue(Penguin.matrix_row_active({"start": 1000}, now=1))
        self.assertFalse(Penguin.matrix_row_active({"end": 1000}, now=1))
        self.assertFalse(
            Penguin.stage_open(
                {"existence": {"CN": {"exist": True, "openTime": 1001}}}, now=1
            )
        )


if __name__ == "__main__":
    unittest.main()

"""The event bridge (alttprbot/events) and its Discord subscribers."""

import asyncio
import dataclasses
import inspect
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from alttprbot import events
from alttprbot.events import types as event_types

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_bus():
    events.clear()
    yield
    events.clear()


def run(coro):
    return asyncio.run(coro)


# --- the registry -----------------------------------------------------------

def test_every_event_class_is_registered():
    defined = {
        obj for _, obj in inspect.getmembers(event_types, inspect.isclass)
        if issubclass(obj, events.Event) and obj is not events.Event
    }
    assert defined == set(events.ALL_EVENTS)
    assert set(events.__all__) >= {cls.__name__ for cls in events.ALL_EVENTS}


def test_event_names_are_unique_object_verb():
    names = [cls.name for cls in events.ALL_EVENTS]
    assert len(names) == len(set(names))
    for name in names:
        assert re.fullmatch(r"[a-z_]+\.[a-z_]+", name), name


def test_events_are_frozen():
    event = events.ElectionBallotCast(election_id=1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.election_id = 2
    assert event.occurred_at.tzinfo is not None


def test_events_package_imports_no_front_end():
    """Any layer may publish, so the bridge itself must not pull in a bot or the web app."""
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / 'tests')!r})\n"
        "import conftest\n"
        "import alttprbot.events\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
        "{'discord', 'alttprbot_discord', 'alttprbot_racetime', 'alttprbot_api', 'alttprbot_audit', 'racetime_bot', 'quart'})\n"
        "assert not bad, bad\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-4000:]


# --- the bus ----------------------------------------------------------------

def test_publish_delivers_to_matching_subscribers_only():
    received = []

    async def on_ballot(event):
        received.append(("ballot", event.election_id))

    async def on_daily(event):
        received.append(("daily", event.hash_id))

    async def on_anything(event):
        received.append(("any", event.name))

    events.subscribe(events.ElectionBallotCast, on_ballot)
    events.subscribe(events.DailyChallengeAvailable, on_daily)
    events.subscribe(events.Event, on_anything)

    async def main():
        events.publish(events.ElectionBallotCast(election_id=7))
        await events.drain()

    run(main())
    assert sorted(received) == [("any", "election.ballot_cast"), ("ballot", 7)]


def test_subscribe_accepts_a_tuple_of_classes_and_unsubscribe_stops_delivery():
    received = []

    async def handler(event):
        received.append(event.name)

    token = events.subscribe((events.ElectionBallotCast, events.DailyChallengeAvailable), handler)

    async def main():
        events.publish(events.DailyChallengeAvailable(hash_id="abc"))
        await events.drain()
        events.unsubscribe(token)
        events.publish(events.DailyChallengeAvailable(hash_id="def"))
        await events.drain()

    run(main())
    assert received == ["daily.challenge_available"]


def test_publish_does_not_wait_for_subscribers():
    order = []

    async def slow(event):
        await asyncio.sleep(0)
        order.append("subscriber")

    events.subscribe(events.ElectionBallotCast, slow)

    async def main():
        events.publish(events.ElectionBallotCast(election_id=1))
        order.append("publisher")
        await events.drain()

    run(main())
    assert order == ["publisher", "subscriber"]


def test_a_failing_subscriber_does_not_reach_the_publisher_or_others(caplog):
    received = []

    async def broken(event):
        raise RuntimeError("boom")

    async def fine(event):
        received.append(event.election_id)

    events.subscribe(events.ElectionBallotCast, broken)
    events.subscribe(events.ElectionBallotCast, fine)

    async def main():
        events.publish(events.ElectionBallotCast(election_id=3))
        await events.drain()

    run(main())
    assert received == [3]
    assert "boom" in caplog.text


def test_publish_without_a_loop_is_dropped_not_raised(caplog):
    async def handler(event):
        raise AssertionError("should not run")

    events.subscribe(events.ElectionBallotCast, handler)
    events.publish(events.ElectionBallotCast(election_id=1))
    assert "no running event loop" in caplog.text


def test_subscribe_rejects_sync_handlers_and_non_events():
    with pytest.raises(TypeError):
        events.subscribe(events.ElectionBallotCast, lambda e: None)

    async def handler(event):
        pass

    with pytest.raises(TypeError):
        events.subscribe(dict, handler)


# --- Discord subscribers ----------------------------------------------------

START = datetime(2026, 11, 23, 20, 0, tzinfo=timezone.utc)
SEED = datetime(2026, 11, 23, 19, 50, tzinfo=timezone.utc)


def room_opened(**overrides):
    fields = dict(
        event_slug="alttprdaily",
        episode_id=123,
        room_name="alttpr/clever-link-1234",
        room_url="https://racetime.gg/alttpr/clever-link-1234",
        title="Daily Race",
        start_time=START,
        seed_time=SEED,
        broadcast_channels=("speedgaming",),
    )
    fields.update(overrides)
    return events.TournamentRoomOpened(**fields)


def test_daily_announcements_match_the_old_wording():
    import discord

    from alttprbot_discord import notifications

    start, start_r = discord.utils.format_dt(START), discord.utils.format_dt(START, "R")
    seed_r = discord.utils.format_dt(SEED, "R")
    url = "https://racetime.gg/alttpr/clever-link-1234"

    assert notifications.daily_announcement(room_opened(), notifications.DAILY_ANNOUNCEMENTS['alttprdaily']) == (
        f"SpeedGaming Daily Race Series - Daily Race - {start} ({start_r}) on speedgaming"
        f" - Seed Distributed {seed_r} - {url}"
    )
    # A role mention and no seed time (the shape the removed SMZ3 weekly used).
    weekly = {'channel_id': 1, 'heading': "Weekly Race", 'mention': "<@&449260882501959700>",
              'webhook_mention': None, 'show_seed_time': False}
    assert notifications.daily_announcement(
        room_opened(event_slug="weekly", broadcast_channels=()), weekly
    ) == f"<@&449260882501959700> Weekly Race - Daily Race - {start} ({start_r}) - {url}"


class FakeBot:
    def __init__(self):
        self.channel = mock.AsyncMock()
        self.users = {1: mock.AsyncMock(), 2: mock.AsyncMock()}

    def is_ready(self):
        return True

    def get_channel(self, channel_id):
        return self.channel

    def get_user(self, user_id):
        return self.users.get(user_id)

    async def fetch_user(self, user_id):
        raise AssertionError("every test user is cached")


def test_room_opened_dms_the_players():
    from alttprbot_discord import notifications

    bot = FakeBot()
    notifications.register(bot)

    async def main():
        events.publish(room_opened(event_slug="alttprleague", versus="a vs. b", player_discord_ids=(1, 2)))
        await events.drain()

    run(main())
    bot.channel.send.assert_not_called()
    for user in bot.users.values():
        embed = user.send.call_args.kwargs['embed']
        assert embed.title == "RT.gg Room Opened - a vs. b"
        assert "https://racetime.gg/alttpr/clever-link-1234" in embed.description


def test_room_opened_dm_failure_does_not_stop_the_others():
    import discord

    from alttprbot_discord import notifications

    bot = FakeBot()
    bot.users[1].send.side_effect = discord.HTTPException(mock.Mock(status=403), "nope")
    notifications.register(bot)

    async def main():
        events.publish(room_opened(event_slug="alttprleague", player_discord_ids=(1, 2)))
        await events.drain()

    run(main())
    bot.users[2].send.assert_awaited_once()


def test_daily_room_opened_posts_the_announcement(monkeypatch):
    import config

    from alttprbot_discord import notifications

    monkeypatch.setattr(config, "SG_DISCORD_WEBHOOK", "")
    bot = FakeBot()
    notifications.register(bot)

    async def main():
        events.publish(room_opened())
        await events.drain()

    run(main())
    content = bot.channel.send.call_args.kwargs['content']
    assert content.startswith("SpeedGaming Daily Race Series - Daily Race")


def test_register_twice_does_not_double_deliver():
    from alttprbot_discord import notifications

    bot = FakeBot()
    notifications.register(bot)
    notifications.register(bot)

    async def main():
        events.publish(room_opened(event_slug="alttprleague", player_discord_ids=(1,)))
        await events.drain()

    run(main())
    assert bot.users[1].send.call_count == 1


# --- tournament engine audit, commentary and settings -----------------------


def test_audit_recorded_posts_content_and_embed():
    import discord

    from alttprbot_discord import notifications

    bot = FakeBot()
    notifications.register(bot)
    embed = discord.Embed(title="Seed", description="details")
    embed.add_field(name="Permalink", value="https://alttpr.com/h/abc")

    async def main():
        events.publish(events.TournamentAuditRecorded(
            event_slug="alttpr", episode_id=1, channel_id=111, content="hello", embed=embed.to_dict()))
        await events.drain()

    run(main())
    sent = bot.channel.send.call_args.kwargs
    assert sent["content"] == "hello"
    assert sent["embed"].to_dict() == embed.to_dict()


def test_audit_recorded_without_embed():
    from alttprbot_discord import notifications

    bot = FakeBot()
    notifications.register(bot)

    async def main():
        events.publish(events.TournamentAuditRecorded(event_slug="alttpr", episode_id=1, channel_id=111, content="x"))
        await events.drain()

    run(main())
    bot.channel.send.assert_awaited_once_with(content="x", embed=None)


def test_commentary_ready_posts_the_embed():
    import discord

    from alttprbot_discord import notifications

    bot = FakeBot()
    notifications.register(bot)
    embed = discord.Embed(title="Commentary")

    async def main():
        events.publish(events.TournamentCommentaryReady(
            event_slug="alttpr", episode_id=1, channel_id=222, embed=embed.to_dict()))
        await events.drain()

    run(main())
    assert bot.channel.send.call_args.kwargs["embed"].title == "Commentary"


def test_missing_channel_is_skipped():
    from alttprbot_discord import notifications

    bot = FakeBot()
    bot.get_channel = lambda channel_id: None
    notifications.register(bot)

    async def main():
        events.publish(events.TournamentAuditRecorded(event_slug="alttpr", episode_id=1, channel_id=1, content="x"))
        await events.drain()

    run(main())  # no exception, nothing to assert on beyond that


def settings_submitted(players):
    import discord

    return events.TournamentSettingsSubmitted(
        event_slug="alttpres", episode_id=7, audit_channel_id=111,
        embed=discord.Embed(title="Settings").to_dict(), players=players)


def test_settings_submitted_posts_audit_and_dms_players():
    from alttprbot_discord import notifications

    bot = FakeBot()
    notifications.register(bot)

    async def main():
        events.publish(settings_submitted((
            events.TournamentPlayerRef(name="a", discord_id=1),
            events.TournamentPlayerRef(name="b", discord_id=2),
        )))
        await events.drain()

    run(main())
    assert bot.channel.send.call_args.kwargs["embed"].title == "Settings"
    bot.channel.send.assert_awaited_once()
    for user in bot.users.values():
        assert user.send.call_args.kwargs["embed"].title == "Settings"


def test_settings_submitted_reports_players_it_cannot_dm():
    """Same wording and @here mention as the engine's old direct sends."""
    import discord

    from alttprbot_discord import notifications

    bot = FakeBot()
    bot.users[2].send.side_effect = discord.HTTPException(mock.Mock(status=403), "nope")
    bot.users[2].name = "bob"
    bot.users[2].discriminator = "0"
    notifications.register(bot)

    async def main():
        events.publish(settings_submitted((
            events.TournamentPlayerRef(name="carol", discord_id=None),
            events.TournamentPlayerRef(name="bob", discord_id=2),
        )))
        await events.drain()

    run(main())
    alerts = [c for c in bot.channel.send.call_args_list if c.args]
    assert [c.args[0] for c in alerts] == ["@here could not send DM to carol", "@here could not send DM to bob#0"]
    for c in alerts:
        assert c.kwargs["allowed_mentions"].everyone is True
        assert c.kwargs["embed"].title == "Settings"

import asyncio
from dataclasses import dataclass, field
import time

import discord
from discord import Message

from .config import SUPPRESS_CHECK_INTERVALS, SUPPRESS_MAX_ATTEMPTS


@dataclass
class SuppressionToken:
    original_id: int
    channel_id: int
    source: str                 # "relay" or "keto"
    reply_id: int | None = None
    created_at: float = field(default_factory=time.monotonic)
    attempts: int = 0
    resolved: bool = False
    forbidden: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SuppressionMixin:
    def _get_messageable(self, channel_id: int) -> discord.abc.Messageable:
        ch = self.get_channel(channel_id)
        if isinstance(ch, discord.abc.Messageable):
            return ch
        return self.get_partial_messageable(channel_id)

    async def _apply_suppress(
        self,
        token: SuppressionToken,
        reason: str,
        msg: Message | None = None,
        embeds_count: int | None = None,
        flag_before: bool | None = None,
    ) -> bool:
        """Executes suppress=True on a full Message object with detailed logging."""
        if token.forbidden:
            return False
        if token.attempts >= SUPPRESS_MAX_ATTEMPTS:
            print(
                f"[SUPPRESS][CAP] orig={token.original_id} source={token.source} "
                f"reply={token.reply_id} reached max attempts ({SUPPRESS_MAX_ATTEMPTS})"
            )
            return False

        channel = self._get_messageable(token.channel_id)
        if msg is None:
            try:
                msg = await channel.fetch_message(token.original_id)
            except discord.NotFound:
                print(
                    f"[SUPPRESS][GONE] orig={token.original_id} source={token.source} "
                    f"reason={reason} -> Original message deleted"
                )
                token.resolved = True
                return False
            except discord.HTTPException as e:
                print(
                    f"[SUPPRESS][ERR] orig={token.original_id} source={token.source} "
                    f"reason={reason} fetch failed -> HTTP {e.status}: {e}"
                )
                return False

            if not msg.embeds and msg.flags.suppress_embeds:
                token.resolved = True
                return True

            embeds_count = len(msg.embeds)
            flag_before = msg.flags.suppress_embeds

        token.attempts += 1
        attempt_no = token.attempts

        try:
            await msg.edit(suppress=True)
            print(
                f"[SUPPRESS][EDIT] orig={token.original_id} source={token.source} "
                f"reply={token.reply_id} attempt=#{attempt_no} reason={reason} "
                f"embeds_before={embeds_count} flag_before={flag_before} -> OK"
            )
            return True
        except discord.Forbidden:
            token.forbidden = True
            print(
                f"[SUPPRESS][FAIL] orig={token.original_id} ch={token.channel_id} "
                f"source={token.source} reply={token.reply_id} attempt=#{attempt_no} "
                f"reason={reason} -> Forbidden (Missing 'Manage Messages')"
            )
            return False
        except discord.NotFound:
            print(
                f"[SUPPRESS][GONE] orig={token.original_id} source={token.source} "
                f"attempt=#{attempt_no} reason={reason} -> Original message deleted"
            )
            token.resolved = True
            return False
        except discord.HTTPException as e:
            print(
                f"[SUPPRESS][ERR] orig={token.original_id} source={token.source} "
                f"reply={token.reply_id} attempt=#{attempt_no} reason={reason} -> HTTP {e.status}: {e}"
            )
            return False

    def _issue_suppression_token(
        self,
        original_msg: Message,
        source: str,
        reply_id: int | None = None,
    ) -> SuppressionToken:
        """
        Pairs a Keto or Relay fixed-link reply with a SuppressionToken so the original
        message's embeds are guaranteed to be suppressed and logged.
        """
        existing = self._suppression_tokens.get(original_msg.id)
        if existing:
            if reply_id and not existing.reply_id:
                existing.reply_id = reply_id
            print(
                f"[SUPPRESS][TOKEN~] orig={original_msg.id} source={source} "
                f"reply={reply_id} (reusing active token from {existing.source})"
            )
            return existing

        token = SuppressionToken(
            original_id=original_msg.id,
            channel_id=original_msg.channel.id,
            source=source,
            reply_id=reply_id,
        )
        self._suppression_tokens[original_msg.id] = token
        print(
            f"[SUPPRESS][TOKEN+] orig={token.original_id} ch={token.channel_id} "
            f"source={source} reply={reply_id} "
            f"orig_embeds={len(original_msg.embeds)} flag={original_msg.flags.suppress_embeds}"
        )
        asyncio.create_task(self._run_suppression_token(original_msg, token))
        return token

    async def _run_suppression_token(self, original_msg: Message, token: SuppressionToken):
        channel = self._get_messageable(token.channel_id)
        try:
            async with token.lock:
                if original_msg.embeds or not original_msg.flags.suppress_embeds:
                    ok = await self._apply_suppress(
                        token,
                        reason="token_issued",
                        msg=original_msg,
                        embeds_count=len(original_msg.embeds),
                        flag_before=original_msg.flags.suppress_embeds,
                    )
                    if not ok and token.forbidden:
                        return

            last_fresh: Message | None = None
            for wait_sec in SUPPRESS_CHECK_INTERVALS:
                await asyncio.sleep(wait_sec)
                if token.forbidden or token.original_id not in self._suppression_tokens:
                    return

                async with token.lock:
                    try:
                        fresh = await channel.fetch_message(token.original_id)
                        last_fresh = fresh
                    except discord.NotFound:
                        print(f"[SUPPRESS][GONE] orig={token.original_id} deleted during verify")
                        return
                    except discord.HTTPException as e:
                        print(f"[SUPPRESS][WARN] fetch failed for orig={token.original_id}: {e}")
                        continue

                    elapsed = time.monotonic() - token.created_at
                    if fresh.embeds or not fresh.flags.suppress_embeds:
                        token.resolved = False
                        ok = await self._apply_suppress(
                            token,
                            reason=f"verify@{elapsed:.1f}s",
                            msg=fresh,
                            embeds_count=len(fresh.embeds),
                            flag_before=fresh.flags.suppress_embeds,
                        )
                        if not ok and token.forbidden:
                            return
                    elif not token.resolved:
                        token.resolved = True
                        print(
                            f"[SUPPRESS][OK] orig={token.original_id} source={token.source} "
                            f"reply={token.reply_id} t={elapsed:.1f}s attempts={token.attempts}"
                        )

            if last_fresh is not None and not token.resolved:
                try:
                    final_msg = await channel.fetch_message(token.original_id)
                    if final_msg.embeds or not final_msg.flags.suppress_embeds:
                        print(
                            f"[SUPPRESS][UNRESOLVED] orig={token.original_id} source={token.source} "
                            f"reply={token.reply_id} embeds={len(final_msg.embeds)} "
                            f"flag={final_msg.flags.suppress_embeds} attempts={token.attempts}"
                        )
                    else:
                        print(
                            f"[SUPPRESS][OK] orig={token.original_id} source={token.source} "
                            f"reply={token.reply_id} attempts={token.attempts}"
                        )
                except (discord.NotFound, discord.HTTPException):
                    pass
        except Exception as e:
            print(f"[SUPPRESS][EXC] orig={token.original_id}: {e}")
        finally:
            self._suppression_tokens.pop(token.original_id, None)

    async def _handle_raw_suppress_event(
        self,
        token: SuppressionToken,
        embeds_count: int,
        flag_suppressed: bool | None,
    ):
        async with token.lock:
            if token.forbidden or token.original_id not in self._suppression_tokens:
                return
            token.resolved = False
            await self._apply_suppress(
                token,
                reason="raw_edit",
                msg=None,
                embeds_count=embeds_count,
                flag_before=flag_suppressed,
            )
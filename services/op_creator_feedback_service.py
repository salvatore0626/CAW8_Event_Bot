from __future__ import annotations

import io
import re
import time
from datetime import datetime, timezone

import discord

from database import get_connection


def completed_op_feedback(event_id: int) -> dict | None:
    """Read only operation remarks; no author identity enters the DM payload."""
    with get_connection() as conn:
        event = conn.execute(
            """
            SELECT oe.event_id, oe.scheduled_at, ot.name AS op_name, ot.creator
            FROM op_events oe
            JOIN op_templates ot ON ot.id = oe.op_template_id
            WHERE oe.event_id = ? AND oe.status = 'Complete'
            """,
            (int(event_id),),
        ).fetchone()
        if event is None:
            return None
        creator = str(event["creator"] or "").strip()
        if not creator.isdecimal() or int(creator) <= 0:
            return None
        rows = conn.execute(
            """
            SELECT op_remarks FROM attendance
            WHERE scheduled_op_id = ?
              AND status IN ('submitted', 'complete')
              AND NULLIF(TRIM(op_remarks), '') IS NOT NULL
            """,
            (int(event_id),),
        ).fetchall()

    # Alphabetical order avoids exposing attendance submission/slot order.
    remarks = sorted(
        (str(row["op_remarks"]).strip() for row in rows if str(row["op_remarks"]).strip()),
        key=str.casefold,
    )
    if not remarks:
        return None
    return {
        "event_id": int(event["event_id"]),
        "scheduled_at": int(event["scheduled_at"]),
        "op_name": str(event["op_name"]),
        "creator_id": int(creator),
        "remarks": remarks,
    }


def claim_feedback_delivery(event_id: int, creator_id: int) -> bool:
    """Persist the claim before awaiting Discord, preventing concurrent duplicates."""
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS op_creator_feedback_delivery (
                event_id INTEGER PRIMARY KEY,
                creator_id TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                FOREIGN KEY (event_id) REFERENCES op_events(event_id)
            )
            """
        )
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO op_creator_feedback_delivery
                (event_id, creator_id, status, updated_at)
            VALUES (?, ?, 'sending', ?)
            """,
            (int(event_id), str(creator_id), int(time.time())),
        )
        if inserted.rowcount:
            return True
        # A rejected/failed send may be retried on a subsequent completion.
        retry = conn.execute(
            """
            UPDATE op_creator_feedback_delivery
            SET status = 'sending', creator_id = ?, updated_at = ?
            WHERE event_id = ? AND status = 'failed'
            """,
            (str(creator_id), int(time.time()), int(event_id)),
        )
        return bool(retry.rowcount)


def record_feedback_delivery(event_id: int, status: str) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE op_creator_feedback_delivery SET status = ?, updated_at = ?
            WHERE event_id = ?
            """,
            (status, int(time.time()), int(event_id)),
        )


def anonymous_feedback_text(feedback: dict) -> str:
    lines = []
    for index, remark in enumerate(feedback["remarks"], start=1):
        # Do not expose mention IDs or clickable user references in the remarks.
        remark = re.sub(r"<@!?\d+>", "[user]", remark)
        lines.append(f"{index}. {remark}")
    return "\n\n".join(lines)


async def send_op_creator_feedback(bot: discord.Client, event_id: int) -> bool:
    """One anonymous DM per completed event; creator settings/roles do not apply."""
    claimed = False
    try:
        feedback = completed_op_feedback(event_id)
        if feedback is None:
            return False
        claimed = claim_feedback_delivery(event_id, feedback["creator_id"])
        if not claimed:
            return False

        creator = bot.get_user(feedback["creator_id"])
        if creator is None:
            creator = await bot.fetch_user(feedback["creator_id"])
        header = (
            f"**{feedback['op_name']} #{feedback['event_id']}**\n"
            f"<t:{feedback['scheduled_at']}:F>\n\n"
            "**Remarks**\n"
        )
        remarks = anonymous_feedback_text(feedback)
        content = header + remarks
        kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
        if len(content.encode("utf-16-le")) // 2 <= 1900:
            await creator.send(content=content, **kwargs)
        else:
            # Keep the full remarks in one DM, even beyond Discord's text limit.
            attachment = discord.File(
                io.BytesIO((
                    f"{feedback['op_name']} #{feedback['event_id']}\n"
                    + datetime.fromtimestamp(feedback["scheduled_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    + "\n\nRemarks\n" + remarks
                ).encode("utf-8")),
                filename=f"operation_{feedback['event_id']}_remarks.txt",
            )
            await creator.send(
                content=header + "The full anonymous remarks are attached.",
                file=attachment,
                **kwargs,
            )
        record_feedback_delivery(event_id, "sent")
        return True
    except Exception as error:
        if claimed:
            try:
                record_feedback_delivery(event_id, "failed")
            except Exception:
                pass
        # DM failures must not prevent the op completion or its other updates.
        print(f"⚠️ Creator feedback DM for OP #{int(event_id)} failed: {type(error).__name__}")
        return False

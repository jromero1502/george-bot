"""George — all Azure Functions triggers (Python v2 programming model).

Flow: telegram_webhook (HTTP) validates + enqueues -> process_update (queue)
runs the agent and replies -> reminder_scheduler (timer) finds due
reminders and enqueues them -> reminder_worker (queue) sends them.
"""
from __future__ import annotations

import dataclasses
import json
import logging
from datetime import datetime
from typing import Any, List, Optional

import azure.functions as func

from george import affirmation, context, dates, message_context, plan, progress, reminder_rules, telegram
from george.agent import AgentResult, generate_reminder_message, generate_report_message, run_agent
from george.config import estimate_cost_usd, settings
from george.document_intelligence import extract_text as extract_image_text
from george.groq_stt import transcribe
from george.repositories import chats as chats_repo
from george.repositories import conversations as conversations_repo
from george.repositories import plans as plans_repo
from george.repositories import reminders as reminders_repo
from george.repositories import tenants as tenants_repo
from george.repositories.cosmos import get_database
from george.scheduling import next_state_after_fire
from george.tool_log import TOOL_LOG_PREFIX, format_tool_log
from george.tools.common import ToolContext
from george.util import new_id, utc_now, utc_now_iso

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("george")

app = func.FunctionApp()

_POISON_QUEUE = f"{settings.queue_incoming}-poison"
_ACTIONS_POISON_QUEUE = f"{settings.queue_actions}-poison"
_STALE_REMINDER_SECONDS = 30 * 60


# ---------------------------------------------------------------------------
# Telegram webhook — HTTP-triggered, must return fast. Does auth + whitelist
# checks only, then hands off to the queue.
# ---------------------------------------------------------------------------
@app.route(route="telegram/{path}", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
@app.queue_output(arg_name="outMsg", queue_name=settings.queue_incoming, connection="AzureWebJobsStorage")
def telegram_webhook(req: func.HttpRequest, outMsg: func.Out[str]) -> func.HttpResponse:
    path = req.route_params.get("path")
    if path != settings.telegram_webhook_path:
        logger.warning("telegram_webhook: unknown path segment %r", path)
        return func.HttpResponse(status_code=404)

    if not telegram.verify_webhook_secret(req.headers.get("X-Telegram-Bot-Api-Secret-Token")):
        logger.warning("telegram_webhook: missing or invalid secret token header")
        return func.HttpResponse(status_code=401)

    try:
        update = req.get_json()
    except ValueError:
        logger.warning("telegram_webhook: request body is not valid JSON")
        return func.HttpResponse(status_code=400)

    message = update.get("message") or update.get("edited_message")
    if message is None:
        # Some other update type (callback_query, my_chat_member, ...) — ack, ignore.
        return func.HttpResponse(status_code=200)

    chat_id = str(message["chat"]["id"])

    # Answered before the whitelist on purpose: the platform_admin needs the id
    # of a brand-new group to enable it, and by definition it isn't listed yet.
    # Exposes nothing the person asking can't already see in Telegram.
    command = (message.get("text") or "").strip().split(maxsplit=1)[0].split("@")[0].lower() if message.get("text") else ""
    if command == "/chatid":
        try:
            telegram.send_message(chat_id, f"chatId: {chat_id}", reply_to_message_id=message.get("message_id"))
        except Exception:
            logger.exception("telegram_webhook: failed to answer /chatid in chat %s", chat_id)
        return func.HttpResponse(status_code=200)

    if chats_repo.is_authorized(chat_id) is None:
        logger.info("telegram_webhook: chat %s is not on the whitelist, dropping", chat_id)
        # Still 200: Telegram would otherwise retry delivery of an update we
        # will never process.
        return func.HttpResponse(status_code=200)

    # Fire immediately so the user sees "escribiendo..." right away instead of
    # silence while the message sits in the queue — process_update sends it
    # again once it actually starts working, since Telegram's typing
    # indicator only lasts ~5s on its own. Best-effort: never let a Telegram
    # hiccup here stop the message from being enqueued.
    try:
        telegram.send_chat_action(chat_id, "typing")
    except Exception:
        logger.exception("telegram_webhook: failed to send early typing action to chat %s", chat_id)

    queue_payload = {
        "updateId": update.get("update_id"),
        "chatId": chat_id,
        "message": message,
    }
    # Audio y foto tardan (transcripción/OCR + el turno): acuse inmediato, fijo y
    # sin modelo. process_update lo reutiliza como mensaje de estado y lo borra
    # al responder.
    if "voice" in message or "photo" in message:
        try:
            ack = telegram.send_message(
                chat_id,
                progress.ACK_VOICE if "voice" in message else progress.ACK_PHOTO,
                reply_to_message_id=message.get("message_id"),
            )
            ack_id = telegram.message_id_of(ack)
            if ack_id is not None:
                queue_payload["ackMessageId"] = ack_id
        except Exception:
            logger.exception("telegram_webhook: failed to send ack to chat %s", chat_id)
    # Test hook (scripts/simulate_update.py --voice): a synthetic update can
    # carry a local file path for the voice note, bypassing Telegram's
    # getFile/download entirely — see process_update below.
    if message.get("localAudioPath"):
        queue_payload["localAudioPath"] = message["localAudioPath"]

    outMsg.set(json.dumps(queue_payload))
    return func.HttpResponse(status_code=200)


# ---------------------------------------------------------------------------
# Background processing of one inbound Telegram message.
# ---------------------------------------------------------------------------
def _as_speaker(user_name: Optional[str], text: str) -> str:
    return f"[{user_name or 'alguien'}]: {text}"


_MAX_REMINDER_CHARS = 1200


def _stamp(ts: Optional[str], tz_name: Optional[str]) -> Optional[str]:
    """'lun 07/12 09:57' in the business's timezone, or None (no tz, no/bad ts)."""
    if not ts or not tz_name:
        return None
    try:
        return dates.short_stamp(dates.parse(ts).astimezone(dates.zone(tz_name)))
    except ValueError:
        return None


def _append(messages: list[dict[str, Any]], role: str, content: str) -> None:
    """The API wants alternating turns: a reminder and the reply before it are merged."""
    if messages and messages[-1]["role"] == role:
        messages[-1] = {"role": role, "content": messages[-1]["content"] + "\n\n" + content}
        return
    if not messages and role == "assistant":
        messages.append({"role": "user", "content": "(inicio del historial disponible)"})
    messages.append({"role": role, "content": content})


def _history_to_messages(
    history_docs: list[dict[str, Any]], group: bool = False, tz_name: Optional[str] = None
) -> list[dict[str, Any]]:
    """Turns stored `conversations` docs into the alternating user/assistant
    message list for the Anthropic API. In a group several people share the
    history, so each user turn is tagged with who said it (see process_update).
    With `tz_name`, user turns carry when they were sent, so George can tell
    yesterday's messages from today's. Scheduled messages George sent are
    included (marked as automatic): the user often answers them."""
    messages: list[dict[str, Any]] = []
    for doc in history_docs:
        assistant_text = (doc.get("output") or {}).get("text")
        stamp = _stamp(doc.get("ts"), tz_name)
        if doc.get("direction") == "outbound":
            if assistant_text:
                when = f" el {stamp}" if stamp else ""
                _append(
                    messages,
                    "assistant",
                    f"{assistant_text[:_MAX_REMINDER_CHARS]}\n\n{TOOL_LOG_PREFIX}: mensaje automático programado, "
                    f"enviado{when}.]",
                )
            continue
        user_text = (doc.get("input") or {}).get("transcript") or (doc.get("input") or {}).get("text")
        if user_text:
            # A reply/forward keeps its context in later turns too: a bare "sí" is
            # meaningless in the history without the message it answered.
            user_text = message_context.with_context(user_text, (doc.get("input") or {}).get("context"))
            if group:
                user_text = _as_speaker(doc.get("userName"), user_text)
            _append(messages, "user", f"[Enviado: {stamp}] {user_text}" if stamp else user_text)
        if assistant_text:
            # What the tools REALLY did in this turn — see tool_log.py for why the
            # plain reply text isn't enough for the model to go on.
            _append(messages, "assistant", assistant_text + format_tool_log(doc.get("toolCalls"), assistant_text))
    return messages


def _try_fast_confirm(
    ctx: ToolContext, chat_id: str, user_text: str, reference: Optional[str], history_docs: list[dict[str, Any]]
) -> bool:
    """A bare "sí" right after George proposed a plan confirms it in code, without
    the model (which sometimes answered "lo ejecuto" without calling the tool).
    Only when that proposal is the very last thing in the chat: after a reminder,
    another question or a reply-to, the "sí" may be about something else."""
    if reference or not affirmation.is_affirmation(user_text) or not history_docs:
        return False
    last = history_docs[-1]
    if last.get("direction") != "inbound" or not any(
        c.get("name") == "propose_actions" and c.get("ok") for c in last.get("toolCalls") or []
    ):
        return False
    pending = plans_repo.get_pending_plan(chat_id)
    if pending is None or pending.get("tenantId") != ctx.tenant_id or pending.get("role") != ctx.role:
        return False
    return plans_repo.transition(pending, "confirmed") is not None


@app.queue_trigger(arg_name="msg", queue_name=settings.queue_incoming, connection="AzureWebJobsStorage")
@app.queue_output(arg_name="actionMsg", queue_name=settings.queue_actions, connection="AzureWebJobsStorage")
def process_update(msg: func.QueueMessage, actionMsg: func.Out[str]) -> None:
    payload = json.loads(msg.get_body().decode("utf-8"))
    chat_id = payload["chatId"]
    message = payload["message"]

    chat = chats_repo.is_authorized(chat_id)
    if chat is None:
        logger.warning("process_update: chat %s no longer authorized, dropping", chat_id)
        return

    user_name = (message.get("from") or {}).get("first_name") or chat.get("name") or chat_id
    ctx, error_message = context.build_context(chat_id, user_name, new_id(), chat=chat)
    if error_message:
        logger.warning("process_update: chat %s could not resolve role/tenant: %s", chat_id, error_message)
        telegram.send_message(chat_id, error_message)
        return

    # De a un mensaje por tenant: el turno completo (y la ejecución de planes,
    # ver action_worker) corre bajo el mismo lock. Si no se libera a tiempo,
    # LockBusy sube y el mensaje vuelve a la cola por el reintento normal.
    with plans_repo.tenant_lock(_lock_key(ctx.tenant_id, chat_id)):
        _process_update_locked(msg, actionMsg, payload, chat_id, message, user_name, ctx)


def _reference_context(chat_id: str, message: dict[str, Any], ctx: ToolContext) -> Optional[str]:
    """What this message replies to / forwards (george/message_context.py). The
    lookup of a replied-to voice note or photo is best-effort: a Cosmos hiccup
    must never stop the turn, the model just gets 'sin texto disponible'."""
    replied = message.get("reply_to_message")
    looked_up: Optional[str] = None
    if isinstance(replied, dict) and message_context.needs_lookup(replied) and replied.get("message_id") is not None:
        try:
            looked_up = conversations_repo.find_inbound_text_by_message_id(chat_id, replied["message_id"])
        except Exception:
            logger.exception("process_update: could not look up replied-to message %s in chat %s", replied.get("message_id"), chat_id)
    tz_name = (ctx.tenant or {}).get("timezone") or settings.default_timezone
    return message_context.reference_context(message, tz_name, looked_up)


def _cost(result: AgentResult) -> float:
    return round(
        estimate_cost_usd(
            result.input_tokens,
            result.output_tokens,
            cache_read_tokens=result.cache_read_tokens,
            cache_write_tokens=result.cache_write_tokens,
        ),
        6,
    )


def _lock_key(tenant_id: Optional[str], chat_id: str) -> str:
    return tenant_id or f"chat:{chat_id}"


def _process_update_locked(
    msg: func.QueueMessage,
    actionMsg: func.Out[str],
    payload: dict[str, Any],
    chat_id: str,
    message: dict[str, Any],
    user_name: str,
    ctx: ToolContext,
) -> None:
    # Mensaje de estado (progress.py): reutiliza el acuse del webhook si lo hubo y
    # se borra siempre al terminar, con respuesta final ya enviada o no.
    status = progress.StatusMessage(chat_id, message.get("message_id"), payload.get("ackMessageId"))
    try:
        _process_update_body(msg, actionMsg, payload, chat_id, message, user_name, ctx, status)
    finally:
        status.clear()


def _process_update_body(
    msg: func.QueueMessage,
    actionMsg: func.Out[str],
    payload: dict[str, Any],
    chat_id: str,
    message: dict[str, Any],
    user_name: str,
    ctx: ToolContext,
    status: progress.StatusMessage,
) -> None:
    update_id = payload.get("updateId")
    correlation_id = ctx.correlation_id

    # Dentro del lock a propósito: una redelivery no puede adelantarse al intento original.
    if update_id is not None and conversations_repo.already_processed(chat_id, update_id):
        logger.info("process_update: update %s for chat %s already processed, skipping", update_id, chat_id)
        return

    telegram.send_chat_action(chat_id, "typing")

    input_record: dict[str, Any]
    stt_record: Optional[dict[str, Any]] = None
    ocr_record: Optional[dict[str, Any]] = None
    user_text: Optional[str]

    if "voice" in message:
        voice = message["voice"]
        input_record = {
            "type": "voice",
            "text": None,
            "audio": {
                "fileId": voice.get("file_id"),
                "durationSec": voice.get("duration"),
                "sizeBytes": voice.get("file_size"),
            },
        }
        # Test hook: scripts/simulate_update.py can point at a local audio
        # file directly, bypassing Telegram's getFile/download entirely.
        local_path = payload.get("localAudioPath")
        if local_path:
            with open(local_path, "rb") as f:
                audio_bytes = f.read()
        else:
            file_path = telegram.get_file(voice["file_id"])
            audio_bytes = telegram.download_file(file_path)

        user_text, stt_meta = transcribe(audio_bytes)
        stt_record = {
            "provider": "groq",
            "model": settings.groq_stt_model,
            "durationSec": voice.get("duration"),
            **stt_meta,
        }
        input_record["transcript"] = user_text
    elif "photo" in message:
        # Telegram sends one PhotoSize per resolution, smallest first — the
        # last one is the highest-resolution version.
        photo = message["photo"][-1]
        caption = message.get("caption")
        input_record = {
            "type": "photo",
            "text": None,
            "image": {
                "fileId": photo.get("file_id"),
                "width": photo.get("width"),
                "height": photo.get("height"),
                "caption": caption,
            },
        }
        # Test hook: scripts/simulate_update.py --photo bypasses Telegram's
        # getFile/download the same way --voice does for localAudioPath.
        local_path = payload.get("localImagePath")
        if local_path:
            with open(local_path, "rb") as f:
                image_bytes = f.read()
        else:
            file_path = telegram.get_file(photo["file_id"])
            image_bytes = telegram.download_file(file_path)

        ocr_text, ocr_meta = extract_image_text(image_bytes)
        ocr_record = {"provider": "azure_document_intelligence", "model": "prebuilt-read", **ocr_meta}
        ocr_note = ocr_text or "(no se detectó texto en la imagen)"
        label = "Texto extraído de la imagen enviada (OCR automático, puede tener errores de lectura)"
        user_text = f"{caption}\n\n[{label}]:\n{ocr_note}" if caption else f"[{label}]:\n{ocr_note}"
        input_record["transcript"] = user_text
    elif "text" in message:
        user_text = message["text"]
        input_record = {"type": "text", "text": user_text, "transcript": None}
    else:
        telegram.send_message(chat_id, "Por ahora solo puedo procesar mensajes de texto, fotos o notas de voz.")
        return

    if payload.get("ackMessageId") and user_text and user_text.strip():
        status.show(progress.AFTER_TRANSCRIBE)

    if not user_text or not user_text.strip():
        telegram.send_message(chat_id, "No logré entender el mensaje, ¿puedes intentarlo de nuevo?")
        return

    # Telegram message id: lets a later reply to THIS voice/photo find its transcript/OCR.
    input_record["messageId"] = message.get("message_id")
    reference = _reference_context(chat_id, message, ctx)
    if reference:
        input_record["context"] = reference

    history_docs = conversations_repo.get_recent(chat_id, settings.history_turns)
    in_group = telegram.is_group_chat(chat_id)
    tz_name = (ctx.tenant or {}).get("timezone") or settings.default_timezone
    history_messages = _history_to_messages(history_docs, group=in_group, tz_name=tz_name)

    if "photo" in message:
        photo_ref = {"message_id": message.get("message_id"), "file_id": message["photo"][-1].get("file_id")}
        ctx = dataclasses.replace(ctx, photo=photo_ref)

    fast_confirmed = _try_fast_confirm(ctx, chat_id, user_text, reference, history_docs)
    if fast_confirmed:
        result = AgentResult(
            reply_text="Listo, lo ejecuto.",
            turns=0,
            input_tokens=0,
            output_tokens=0,
            stop_reason="fast_confirm",
            tool_calls=[{"name": "confirm_pending", "input": {}, "ok": True, "resultSummary": "por código"}],
            tenant_id=ctx.tenant_id,
            role=ctx.role,
        )
    else:
        # input_record above keeps the raw text; only what the model sees is tagged
        # (when, speaker in groups) and prefixed (what this message replies to / forwards).
        model_text = message_context.with_context(user_text, reference)
        if in_group:
            model_text = _as_speaker(user_name, model_text)
        stamp = _stamp(utc_now_iso(), tz_name)
        result = run_agent(ctx, history_messages, f"[Enviado: {stamp}] {model_text}", on_tools=status.on_tools)

    telegram.send_message(chat_id, result.reply_text, reply_to_message_id=message.get("message_id"))

    # confirm_pending dejó el plan en estado "confirmed": se ejecuta en otro
    # mensaje de cola (action_worker), con el acuse de arriba ya enviado.
    if any(c["name"] == "confirm_pending" and c["ok"] for c in result.tool_calls):
        actionMsg.set(json.dumps({"chatId": chat_id, "replyTo": message.get("message_id")}))

    conversations_repo.create_conversation(
        chat_id,
        # From `result`, not the `ctx` built above: if the turn called
        # switch_business/switch_to_platform_admin, ctx got refreshed
        # mid-turn inside run_agent (see agent._CONTEXT_SWITCH_TOOLS) and
        # this reflects where the conversation actually ended up.
        tenantId=result.tenant_id,
        userId=str((message.get("from") or {}).get("id", chat_id)),
        userName=user_name,
        role=result.role,
        direction="inbound",
        input=input_record,
        output={"text": result.reply_text},
        llm={
            "provider": "anthropic",
            "model": settings.anthropic_model,
            "inputTokens": result.input_tokens,
            "outputTokens": result.output_tokens,
            "cacheReadTokens": result.cache_read_tokens,
            "cacheCreationTokens": result.cache_write_tokens,
            "turns": result.turns,
            "stopReason": result.stop_reason,
            "latencyMs": round(result.latency_ms, 1),
            "costUsd": _cost(result),
            "verification": result.verification,
        },
        stt=stt_record,
        ocr=ocr_record,
        toolCalls=result.tool_calls,
        trace={
            "correlationId": correlation_id,
            "updateId": update_id,
            "attempt": msg.dequeue_count,
        },
        error=None,
    )


# ---------------------------------------------------------------------------
# Action worker — ejecuta el plan que el usuario confirmó. Sin modelo: corre
# las acciones guardadas tal cual (george/plan.py::run_plan) y reporta lo que
# las tools realmente devolvieron.
# ---------------------------------------------------------------------------
@app.queue_trigger(arg_name="msg", queue_name=settings.queue_actions, connection="AzureWebJobsStorage")
def action_worker(msg: func.QueueMessage) -> None:
    payload = json.loads(msg.get_body().decode("utf-8"))
    chat_id = payload["chatId"]

    pending = plans_repo.get_plan(chat_id)
    if pending is None:
        logger.warning("action_worker: no plan for chat %s", chat_id)
        return

    with plans_repo.tenant_lock(_lock_key(pending.get("tenantId"), chat_id)):
        current = plans_repo.get_plan(chat_id)
        if current is None:
            return
        if current.get("status") == "running":
            # El intento anterior murió a medias. Re-ejecutar podría duplicar lo ya
            # hecho, así que NO se reintenta: se avisa para que lo verifiquen.
            plans_repo.transition(current, "done", interrupted=True)
            telegram.send_message(
                chat_id,
                "⚠️ La ejecución se interrumpió a la mitad y no puedo asegurar qué quedó hecho. "
                "Revisa los datos antes de repetirla.",
            )
            return
        if current.get("status") != "confirmed":
            logger.info("action_worker: plan for chat %s is %s, nothing to do", chat_id, current.get("status"))
            return
        running = plans_repo.transition(current, "running")
        if running is None:
            return

        correlation_id = new_id()
        ctx, _error = context.build_context(chat_id, running.get("userName") or chat_id, correlation_id)
        if ctx is None or ctx.tenant_id != running.get("tenantId") or ctx.role != running.get("role"):
            # Entre la propuesta y la ejecución cambió el negocio activo o el rol: no se ejecuta a ciegas.
            plans_repo.transition(running, "done", failed="context_changed")
            telegram.send_message(
                chat_id,
                "❌ No ejecuté el plan porque cambió el negocio activo o tu rol desde que lo propuse. "
                "Pídemelo de nuevo.",
            )
            return

        results, audit = plan.run_plan(running, ctx)
        text = plan.format_results(results)
        plans_repo.transition(running, "done", results=[{"label": r["label"], "ok": r["ok"]} for r in results])

    telegram.send_message(chat_id, text, reply_to_message_id=payload.get("replyTo"))
    conversations_repo.create_conversation(
        chat_id,
        tenantId=ctx.tenant_id,
        userId="system",
        userName="George",
        role=ctx.role,
        direction="execution",
        input={"type": "execution", "text": None, "transcript": None},
        output={"text": text},
        toolCalls=audit,
        trace={"correlationId": correlation_id, "planId": running.get("planId"), "attempt": msg.dequeue_count},
        error=None,
    )


# ---------------------------------------------------------------------------
# Reminder scheduler — timer trigger, runs every 10 minutes. Finds reminders
# whose nextRunAt has passed, advances each one exactly once (ETag-guarded),
# and hands off the actual send to reminder_worker via the queue.
# ---------------------------------------------------------------------------
def _run_reminder_scan(out: func.Out) -> int:
    now_iso = utc_now_iso()
    due = reminders_repo.get_due(now_iso)
    queued: list[str] = []

    for reminder in due:
        try:
            updates = next_state_after_fire(reminder)
        except ValueError:
            logger.exception("reminder_scheduler: invalid schedule on reminder %s, skipping", reminder["id"])
            continue

        advanced = reminders_repo.try_claim_and_advance(reminder, updates)
        if advanced is None:
            # Another concurrent scan already claimed this firing — skip.
            continue

        queued.append(
            json.dumps(
                {
                    "reminderId": reminder["id"],
                    "tenantId": reminder.get("tenantId"),
                    "name": reminder.get("name"),
                    "kind": reminder.get("kind"),
                    "body": reminder.get("body"),
                    "target": reminder.get("target"),
                    "skipIfLogged": reminder.get("skipIfLogged"),
                    "scheduledFor": now_iso,
                }
            )
        )

    if queued:
        out.set(queued)
    return len(queued)


@app.timer_trigger(schedule="0 */10 * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
@app.queue_output(arg_name="outMsgs", queue_name=settings.queue_reminders, connection="AzureWebJobsStorage")
def reminder_scheduler(timer: func.TimerRequest, outMsgs: func.Out[List[str]]) -> None:
    count = _run_reminder_scan(outMsgs)
    if count:
        logger.info("reminder_scheduler: queued %d reminder(s)", count)


@app.route(route="ops/run-reminders", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
@app.queue_output(arg_name="outMsgs", queue_name=settings.queue_reminders, connection="AzureWebJobsStorage")
def run_reminders_now(req: func.HttpRequest, outMsgs: func.Out[List[str]]) -> func.HttpResponse:
    count = _run_reminder_scan(outMsgs)
    return func.HttpResponse(json.dumps({"queued": count}), mimetype="application/json")


# ---------------------------------------------------------------------------
# Reminder worker — actually sends a due reminder to its target chat(s).
# ---------------------------------------------------------------------------
def _resolve_target(tenant_id: Optional[str], target: dict[str, Any]) -> list[str]:
    if target.get("type") == "chat" and target.get("chatId"):
        return [target["chatId"]]
    if target.get("type") == "role" and target.get("role") and tenant_id:
        return [c["chatId"] for c in chats_repo.list_chats_by_role(tenant_id, target["role"])]
    return []


@app.queue_trigger(arg_name="msg", queue_name=settings.queue_reminders, connection="AzureWebJobsStorage")
def reminder_worker(msg: func.QueueMessage) -> None:
    payload = json.loads(msg.get_body().decode("utf-8"))
    reminder_id = payload["reminderId"]
    scheduled_for = payload.get("scheduledFor")

    if scheduled_for:
        fired_at = datetime.fromisoformat(scheduled_for.replace("Z", "+00:00"))
        if (utc_now() - fired_at).total_seconds() > _STALE_REMINDER_SECONDS:
            logger.warning(
                "reminder_worker: dropping stale reminder %s (scheduled for %s)", reminder_id, scheduled_for
            )
            return

    chat_ids = _resolve_target(payload.get("tenantId"), payload.get("target", {}))
    if not chat_ids:
        logger.warning(
            "reminder_worker: no chats resolved for reminder %s (target=%s)", reminder_id, payload.get("target")
        )
        reminders_repo.record_run_result(reminder_id, ok=False)
        return

    condition = payload.get("skipIfLogged")
    if condition and payload.get("tenantId"):
        try:
            tenant = tenants_repo.get_tenant(payload["tenantId"])
            if reminder_rules.already_logged(payload["tenantId"], condition, tenant, utc_now_iso()):
                logger.info("reminder_worker: %s skipped, already logged today", reminder_id)
                return
        except Exception:  # noqa: BLE001 - if the check fails, better to remind
            logger.exception("reminder_worker: could not check skipIfLogged for %s", reminder_id)

    body = payload.get("body", "")
    report_result: Optional[AgentResult] = None
    if payload.get("kind") == "prompt":
        tenant = tenants_repo.get_tenant(payload["tenantId"]) if payload.get("tenantId") else None
        text = generate_reminder_message(body, tenant)
    elif payload.get("kind") == "report":
        tenant = tenants_repo.get_tenant(payload["tenantId"]) if payload.get("tenantId") else None
        # role='owner' so the read tools below aren't blocked by require_role,
        # but generate_report_message restricts the actual tool surface to
        # the record-reading tools only — see agent._REPORT_TOOL_NAMES.
        report_ctx = ToolContext(
            chat_id=chat_ids[0],
            role="owner",
            user_name="George",
            correlation_id=new_id(),
            tenant_id=payload.get("tenantId"),
            tenant=tenant,
        )
        try:
            previous = conversations_repo.last_reminder_text(chat_ids[0], reminder_id)
        except Exception:  # noqa: BLE001
            logger.exception("reminder_worker: could not read the previous report %s", reminder_id)
            previous = None
        report_result = generate_report_message(body, report_ctx, previous=previous)
        text = report_result.reply_text
    else:
        text = body

    ok = True
    for chat_id in chat_ids:
        try:
            telegram.send_message(chat_id, text)
            conversation_fields: dict[str, Any] = {
                "tenantId": payload.get("tenantId"),
                "userId": "system",
                "userName": "George",
                "role": "system",
                "direction": "outbound",
                "input": {"type": "reminder", "text": None, "transcript": None},
                "output": {"text": text},
                "trace": {"correlationId": new_id(), "reminderId": reminder_id},
            }
            if report_result is not None:
                conversation_fields["llm"] = {
                    "provider": "anthropic",
                    "model": settings.anthropic_model,
                    "inputTokens": report_result.input_tokens,
                    "outputTokens": report_result.output_tokens,
                    "cacheReadTokens": report_result.cache_read_tokens,
                    "cacheCreationTokens": report_result.cache_write_tokens,
                    "turns": report_result.turns,
                    "stopReason": report_result.stop_reason,
                    "latencyMs": round(report_result.latency_ms, 1),
                    "costUsd": _cost(report_result),
                }
                conversation_fields["toolCalls"] = report_result.tool_calls
            conversations_repo.create_conversation(chat_id, **conversation_fields)
        except Exception:
            logger.exception("reminder_worker: failed sending reminder %s to chat %s", reminder_id, chat_id)
            ok = False

    reminders_repo.record_run_result(reminder_id, ok=ok)


# ---------------------------------------------------------------------------
# Poison queue handler — a message that failed 3 times (host.json
# maxDequeueCount) lands here. Notify the owner so it doesn't just vanish.
# ---------------------------------------------------------------------------
@app.queue_trigger(arg_name="msg", queue_name=_POISON_QUEUE, connection="AzureWebJobsStorage")
def poison_handler(msg: func.QueueMessage) -> None:
    body = msg.get_body().decode("utf-8", errors="replace")
    logger.error("poison_handler: message dead-lettered after retries: %s", body)

    try:
        payload = json.loads(body)
        chat_id = payload.get("chatId", "desconocido")
    except (ValueError, AttributeError):
        chat_id = "desconocido"

    telegram.send_message(
        settings.platform_admin_chat_id,
        f"⚠️ Un mensaje del chat {chat_id} falló al procesarse después de varios intentos. Revisa los logs.",
    )


@app.queue_trigger(arg_name="msg", queue_name=_ACTIONS_POISON_QUEUE, connection="AzureWebJobsStorage")
def actions_poison_handler(msg: func.QueueMessage) -> None:
    body = msg.get_body().decode("utf-8", errors="replace")
    logger.error("actions_poison_handler: plan execution dead-lettered: %s", body)
    try:
        chat_id = json.loads(body).get("chatId")
    except (ValueError, AttributeError):
        chat_id = None
    if chat_id:
        telegram.send_message(chat_id, "❌ No pude ejecutar lo que confirmaste. Revisa qué quedó guardado y vuelve a pedirlo.")
    telegram.send_message(
        settings.platform_admin_chat_id,
        f"⚠️ Un plan confirmado del chat {chat_id or 'desconocido'} falló después de varios intentos. Revisa los logs.",
    )


# ---------------------------------------------------------------------------
# Health check.
# ---------------------------------------------------------------------------
@app.route(route="health", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def health(req: func.HttpRequest) -> func.HttpResponse:
    cosmos_ok = True
    try:
        get_database().read()
    except Exception:
        logger.exception("health: Cosmos DB check failed")
        cosmos_ok = False

    status = "ok" if cosmos_ok else "degraded"
    return func.HttpResponse(
        json.dumps({"status": status, "cosmos": cosmos_ok}),
        status_code=200 if cosmos_ok else 503,
        mimetype="application/json",
    )

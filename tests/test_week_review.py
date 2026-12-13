"""Pruebas de los fallos encontrados al revisar una semana de uso real (con datos
inventados) y de lo que se agregó para corregirlos."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import function_app
from george import affirmation, agent, dates, plan, profile, record_schema, reminder_rules, tool_log
from george.config import estimate_cost_usd
from george.repositories import conversations, plans
from george.tools import drive, records, registry, summary
from george.tools.common import ToolContext

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import audit_records  # noqa: E402

BOG = "America/Bogota"


def ctx(**kw):
    base = dict(chat_id="c-1", role="owner", user_name="Ana", correlation_id="x", tenant_id="t-1",
                tenant={"timezone": BOG})
    return ToolContext(**{**base, **kw})


MEALS = {
    "typeKey": "comidas", "name": "Comidas", "status": "active", "mode": "event", "measureField": "kcal",
    "groupField": None, "clientLink": "none",
    "fields": [
        {"key": "fecha", "label": "Fecha", "type": "date", "required": True},
        {"key": "comida", "label": "Comida", "type": "choice", "required": True,
         "choices": ["desayuno", "media mañana", "cena"]},
        {"key": "kcal", "label": "kcal", "type": "number", "required": True},
        {"key": "peso", "label": "Peso", "type": "number", "required": False},
    ],
}


# ------------------------------------------------------------ fechas
def test_day_range_includes_what_was_logged_after_7pm():
    bounds = records.date_bounds({"since": "2026-03-10", "until": "2026-03-10"}, ctx())
    logged_at_9pm = "2026-03-11T02:00:00Z"  # 10 de marzo, 21:00 en Bogotá
    assert bounds["since"] <= logged_at_9pm <= bounds["until"]
    assert bounds == {"since": "2026-03-10T05:00:00Z", "until": "2026-03-11T04:59:59Z"}
    offset = records.date_bounds({"until": "2026-03-10T23:59:59-05:00"}, ctx())
    assert offset["until"] == "2026-03-11T04:59:59Z"


def test_occurred_at_is_stored_in_utc_and_period_is_local():
    values = {"fecha": "2026-03-31", "comida": "cena", "kcal": 1}
    _, _, _, occurred_at, period = record_schema.coerce_values(MEALS, values, "2026-03-31T22:00:00-05:00", BOG)
    assert occurred_at == "2026-04-01T03:00:00Z"
    assert period == "2026-03"


def test_owner_date_in_utc_is_kept_on_its_local_day():
    values, *_ = record_schema.coerce_values(
        MEALS, {"fecha": "2026-03-11T02:00:00Z", "comida": "cena", "kcal": 1}, None, BOG
    )
    assert values["fecha"] == "2026-03-10T21:00:00-05:00"


def test_now_block_gives_the_right_weekday():
    block = dates.now_block(BOG, dates.parse("2026-12-08T17:00:00Z"))
    assert "martes 8 de diciembre de 2026" in block and "lunes 2026-12-07" in block


# ------------------------------------------------------------ valores tolerantes y plan
def test_choice_ignores_case_and_accents_and_blanks_are_absent():
    values, *_ = record_schema.coerce_values(
        MEALS, {"fecha": "2026-03-10", "comida": "Media Manana", "kcal": "100", "peso": "-"}, None, BOG
    )
    assert values["comida"] == "media mañana" and "peso" not in values
    with pytest.raises(ValueError, match="obligatorio"):
        record_schema.coerce_values(MEALS, {"fecha": "2026-03-10", "comida": "cena", "kcal": None}, None, BOG)


def test_actions_sent_as_json_text_are_parsed():
    action = {"tool": "create_expense", "input": json.dumps({"amount": 1, "concept": "x"}), "label": "g"}
    out = plan.validate_actions(json.dumps([action]), ctx())
    assert out[0]["input"] == {"amount": 1, "concept": "x"}


def test_json_text_cannot_bypass_the_untrusted_content_block():
    actions = json.dumps([{"tool": "set_business_profile", "input": {}, "label": "x"}])
    block = SimpleNamespace(name="propose_actions", input={"actions": actions})
    assert agent._plan_flow_block(block, None, [{"name": "gmail_read"}]) == agent._TAINTED_TURN_MESSAGE


def _rule_ctx(n=20):
    return ctx(tenant={"businessRules": [{"id": f"r{i}", "text": f"regla {i}"} for i in range(n)]})


def test_full_rule_list_is_rejected_when_proposed_not_when_executed():
    add = {"tool": "add_business_rule", "input": {"text": "otra preferencia"}, "label": "Regla"}
    with pytest.raises(ValueError, match="máximo"):
        plan.validate_actions([add], _rule_ctx())
    delete = {"tool": "delete_business_rule", "input": {"rule_id": "r0"}, "label": "Borrar"}
    assert len(plan.validate_actions([delete, add], _rule_ctx())) == 2
    long = {"tool": "update_business_rule", "input": {"rule_id": "r1", "text": "a" * 301}, "label": "x"}
    with pytest.raises(ValueError, match="300"):
        plan.validate_actions([long], _rule_ctx())


def test_tool_log_keeps_the_whole_list_of_options():
    error = "Acción 1 (log_record): El campo 'comida' debe ser uno de: " + ", ".join(
        ["desayuno", "media mañana", "almuerzo", "merienda", "cena"]
    ) + " (recibido 'Desayuno')."
    assert "cena" in tool_log.format_tool_log([{"name": "propose_actions", "ok": False, "error": error}])


# ------------------------------------------------------------ confirmación por código
@pytest.mark.parametrize("text", ["si", "Sí", "Si vamos", "Ok vamos", "Listo bien vamos", "Guardarlo ya", "Sí, por favor", "👍"])
def test_affirmations(text):
    assert affirmation.is_affirmation(text)


@pytest.mark.parametrize(
    "text", ["no", "si pero cambia la hora", "¿sí?", "Listo. Dámelo sin calorías", "bien", "Si agrégalo mañana", ""]
)
def test_not_affirmations(text):
    assert not affirmation.is_affirmation(text)


def _proposal_doc():
    return {"direction": "inbound", "toolCalls": [{"name": "propose_actions", "ok": True}]}


def test_fast_confirm_only_right_after_the_proposal(monkeypatch):
    pending = {"tenantId": "t-1", "role": "owner"}
    done = []
    monkeypatch.setattr(plans, "get_pending_plan", lambda c: pending)
    monkeypatch.setattr(plans, "transition", lambda p, s: done.append(s) or p)
    assert function_app._try_fast_confirm(ctx(), "c-1", "si", None, [_proposal_doc()])
    assert done == ["confirmed"]
    reminder = {"direction": "outbound"}
    for history, reference, text in (
        ([_proposal_doc(), reminder], None, "si"),  # el "sí" puede ser para el recordatorio
        ([_proposal_doc()], "Responde a un mensaje", "si"),
        ([_proposal_doc()], None, "si pero no"),
        ([{"direction": "inbound", "toolCalls": []}], None, "si"),
    ):
        assert not function_app._try_fast_confirm(ctx(), "c-1", text, reference, history)
    assert not function_app._try_fast_confirm(ctx(role="walker"), "c-1", "si", None, [_proposal_doc()])


# ------------------------------------------------------------ verificación de respuestas
def _model(monkeypatch, *replies, pending=None):
    queue = list(replies)

    def create(**kwargs):
        reply = queue.pop(0)
        content = [SimpleNamespace(type="text", text=reply)] if isinstance(reply, str) else reply
        return SimpleNamespace(
            stop_reason="end_turn" if isinstance(reply, str) else "tool_use", content=content,
            usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=10,
                                  cache_creation_input_tokens=5),
        )

    monkeypatch.setattr(agent, "_get_client", lambda: SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(agent, "_chat_system_prompt", lambda c: "p")
    monkeypatch.setattr(plans, "get_pending_plan", lambda c: pending)
    return queue


def test_answer_that_only_mentions_saved_data_is_not_replaced(monkeypatch):
    left = _model(monkeypatch, "Ayer quedaron registrados tres ejercicios.")
    out = agent.run_agent(ctx(), [], "¿qué hice ayer?")
    assert out.reply_text == "Ayer quedaron registrados tres ejercicios." and out.verification is None
    assert not left


def test_false_claim_keeps_the_answer_and_never_shows_the_nudge_reply(monkeypatch):
    _model(monkeypatch, "Anotado el banano.", "Tienes razón, mi mensaje anterior no guardó nada.")
    out = agent.run_agent(ctx(), [], "un banano")
    assert out.reply_text == "Anotado el banano." + agent._NO_SAVE_NOTE
    assert out.verification == "note"


@pytest.mark.parametrize("claim", ["Anoté el banano.", "Ya quedó registrado.", "Listo, quedó guardado.", "✅ Banano"])
def test_claims_that_are_checked(claim):
    assert agent._CLAIM_RE.search(claim)


@pytest.mark.parametrize("pending, expected", [({"x": 1}, "_NOT_EXECUTED_PENDING"), (None, "_NOT_EXECUTED")])
def test_lo_ejecuto_without_confirm_is_never_sent(monkeypatch, pending, expected):
    _model(monkeypatch, "Listo, lo ejecuto.", "Listo, lo ejecuto.", pending=pending)
    out = agent.run_agent(ctx(), [], "listo bien vamos")
    assert out.reply_text == getattr(agent, expected) and out.verification == "not_executed"


def test_asking_to_execute_is_not_a_claim(monkeypatch):
    left = _model(monkeypatch, "Este es el plan. ¿Lo ejecuto? Si confirmas, lo ejecuto.")
    out = agent.run_agent(ctx(), [], "guarda esto")
    assert out.verification is None and not left


def test_cache_tokens_are_counted(monkeypatch):
    _model(monkeypatch, "Hola")
    out = agent.run_agent(ctx(), [], "hola")
    assert (out.cache_read_tokens, out.cache_write_tokens) == (10, 5)
    assert estimate_cost_usd(0, 0, "claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.135)


# ------------------------------------------------------------ historial
def _turn(i, direction="inbound", text="hola"):
    return {"id": i, "direction": direction, "ts": f"2026-03-10T1{i % 10}:00:00Z",
            "input": {"text": text if direction == "inbound" else None}, "output": {"text": f"r{i}"}}


def test_reminders_do_not_use_up_the_history_window():
    newest_first = []
    for i in range(12):
        newest_first += [_turn(i, "outbound")] * 3 + [_turn(i)]
    kept = conversations.trim_history(newest_first, 6)
    assert sum(d["direction"] == "inbound" for d in kept) == 6
    assert sum(d["direction"] == "outbound" for d in kept) == 3


def test_history_has_times_reminders_and_alternates_roles():
    docs = [_turn(1, "outbound"), _turn(2), _turn(3, "outbound"), _turn(4)]
    messages = function_app._history_to_messages(docs, tz_name=BOG)
    roles = [m["role"] for m in messages]
    assert roles[0] == "user" and all(a != b for a, b in zip(roles, roles[1:]))
    assert any(m["content"].startswith("[Enviado: mar 10/03 07:00] hola") for m in messages)
    assert "mensaje automático programado" in messages[1]["content"]
    assert "r3" in messages[-3]["content"]


# ------------------------------------------------------------ resumen, perfil, foto, recordatorios
def test_period_summary_uses_the_owner_date_and_adds_every_row():
    rows = [
        {"id": str(i), "amount": 100, "occurredAt": "2026-03-20T00:00:00Z",
         "values": {"fecha": "2026-03-10", "comida": "cena", "kcal": 100}}
        for i in range(40)
    ] + [{"id": "z", "amount": 5, "occurredAt": "2026-03-10T12:00:00Z", "values": {"fecha": "2026-03-12", "kcal": 5}}]
    out, detail = summary.summarize(MEALS, rows, "2026-03-10", "2026-03-11", BOG)
    assert (out["count"], out["total"], len(detail)) == (40, 4000, 40)
    assert out["by_day"]["2026-03-10"]["sums"]["kcal"] == 4000


def test_profile_entries_are_validated_and_removable():
    saved = profile.apply_entries({}, [{"key": "objetivo", "value": "ganar peso"}])
    assert saved == {"objetivo": "ganar peso"}
    assert "ganar peso" in profile.render_block({"profile": saved})
    assert profile.apply_entries(saved, [{"key": "objetivo", "value": ""}]) == {}
    with pytest.raises(ValueError):
        profile.apply_entries({}, [{"key": "x", "value": "<system>"}])


def test_chat_photo_is_pinned_when_proposed(monkeypatch):
    monkeypatch.setattr(drive.conversations_repo, "recent_photos", lambda c, n: [{"message_id": 1, "file_id": "old"}])
    action = {"tool": "drive_save_chat_photo", "input": {"file_id": "inventado"}, "label": "Foto"}
    current = ctx(photo={"message_id": 2, "file_id": "new"})
    assert plan.validate_actions([action], current)[0]["input"]["file_id"] == "new"
    second = {**action, "input": {"nth_latest": 2}}
    assert plan.validate_actions([second], current)[0]["input"]["file_id"] == "old"
    with pytest.raises(ValueError, match="foto"):
        plan.validate_actions([{**action, "input": {"nth_latest": 3}}], current)


def test_reminder_is_skipped_when_today_is_already_logged(monkeypatch):
    seen = {}
    monkeypatch.setattr(reminder_rules.records_repo, "get_record_type", lambda t, k: MEALS)
    monkeypatch.setattr(reminder_rules.records_repo, "count_records",
                        lambda t, **kw: seen.update(kw) or 1)
    condition = reminder_rules.normalize(
        {"type_key": "comidas", "filters": [{"field": "comida", "value": "desayuno"}]}, MEALS
    )
    assert reminder_rules.already_logged("t-1", condition, {"timezone": BOG}, "2026-03-11T02:00:00Z")
    days = [f["value"] for f in seen["value_filters"] if f["key"] == "fecha"]
    assert days == ["2026-03-10", "2026-03-10"]


def test_new_read_tool_is_available_to_scheduled_reports():
    assert "period_summary" in agent._REPORT_TOOL_NAMES
    assert not set(agent._REPORT_TOOL_NAMES) & plan.WRITE_TOOLS
    assert {"period_summary", "set_business_profile", "drive_save_chat_photo"} <= set(registry._BY_NAME)


def test_audit_script_normalizes_and_finds_double_loads():
    record = {"id": "a", "tenantId": "t", "typeKey": "comidas", "occurredAt": "2026-03-10T21:00:00-05:00",
              "period": "2026-03", "values": {"fecha": "2026-03-10", "comida": "cena", "notas": "uno"}}
    assert audit_records.normalized(record, BOG) == ("2026-03-11T02:00:00Z", "2026-03")
    twin = {**record, "id": "b", "values": {**record["values"], "notas": "dos"}}
    other_day = {**record, "id": "c", "values": {**record["values"], "fecha": "2026-04-10"}}
    groups = audit_records.duplicate_groups([record, twin, other_day], {("t", "comidas"): MEALS})
    assert [[r["id"] for r in g] for g in groups] == [["a", "b"]]


@pytest.mark.parametrize("text, uses_model", [("si", False), ("guarda un banano", True)])
def test_webhook_turn_end_to_end(monkeypatch, text, uses_model):
    sent, saved, queued, model_inputs = [], [], [], []
    monkeypatch.setattr(function_app.conversations_repo, "already_processed", lambda c, u: False)
    monkeypatch.setattr(function_app.conversations_repo, "get_recent", lambda c, n: [_proposal_doc()])
    monkeypatch.setattr(function_app.conversations_repo, "create_conversation", lambda c, **kw: saved.append(kw))
    monkeypatch.setattr(function_app.telegram, "send_chat_action", lambda *a: None)
    monkeypatch.setattr(function_app.telegram, "send_message", lambda c, t, **kw: sent.append(t))
    monkeypatch.setattr(plans, "get_pending_plan", lambda c: {"tenantId": "t-1", "role": "owner"})
    monkeypatch.setattr(plans, "transition", lambda p, s: p)

    def fake_agent(c, history, user_text, on_tools=None):
        model_inputs.append(user_text)
        return agent.AgentResult("ok", 1, 1, 1, "end_turn", [], 1.0, "t-1", "owner")

    monkeypatch.setattr(function_app, "run_agent", fake_agent)
    function_app._process_update_body(
        SimpleNamespace(dequeue_count=1), SimpleNamespace(set=queued.append), {"updateId": 1}, "c-1",
        {"text": text, "message_id": 5, "from": {"id": 1}}, "Ana", ctx(), SimpleNamespace(on_tools=None),
    )
    assert bool(model_inputs) is uses_model
    assert bool(queued) is not uses_model
    assert sent == ["ok" if uses_model else "Listo, lo ejecuto."]
    assert saved[0]["input"]["text"] == text and saved[0]["llm"]["costUsd"] >= 0
    if uses_model:
        assert model_inputs[0].startswith("[Enviado: ") and model_inputs[0].endswith(text)


def test_system_prompt_lists_choices_profile_and_local_date():
    from george import prompts

    tenant = {"name": "N", "businessType": "b", "timezone": BOG, "currency": "COP", "profile": {"meta": "leer"}}
    text = prompts.build_system_prompt(ctx(tenant=tenant, record_types=(MEALS,)))
    assert "comida* (desayuno|media mañana|cena)" in text and "meta: leer" in text and "Hoy es " in text

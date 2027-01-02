"""Boundaries in short localized notifications, independent of the English name model."""

from __future__ import annotations

import re

from .contact_log import _EMAIL, _PHONE

# Only a fully parsed record qualifies. Every free variable is a protected
# field. No wildcard prefix, arbitrary literal or interpolated ID is public.
_STATUS = re.compile(
    r"(?:Rendez-vous|Entretien|Appel) (?:reporté|confirmé|annulé|prévu)"
    r"(?: au (?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche))?|"
    r"(?:Rückmeldung|Bestätigung|Antwort|Lieferung) (?:ausstehend|angefordert|erhalten)"
    r"(?: \(Versuch [1-9]\))?|"
    r"¿(?:Listo|Preparado|Disponible) para (?:recoger|enviar|entregar)\?|"
    r"(?:Chamado|Pedido|Atendimento) (?:reaberto|aberto|encerrado|confirmado)"
    r"(?: às (?:[01]\d|2[0-3]):[0-5]\d)?|"
    r"(?:再配達|配送|注文|予約|変更|申請)を(?:受け付けました|確認しました|完了しました)"
)
_FIELDS = (
    (
        "EMAIL",
        re.compile(
            r"(?:(?:écrire|envoyer un message) à |(?:per )?E-Mail an |"
            r"(?:Avisar|Notificar|Enviar) por correo a |[Ee]-?mail: |連絡先：|メール：)"
        ),
        _EMAIL,
    ),
    (
        "PHONE",
        re.compile(
            r"(?:(?:appeler|composer) le |(?:telefonisch )?unter |Teléfono(?: de contacto)?: |"
            r"fone: |telefone: |電話番号：|電話：)"
        ),
        _PHONE,
    ),
    (
        "PERSON",
        re.compile(r"(?:Pour (?:prévenir|contacter|informer) |contato: |nome: |担当者：|氏名：)"),
        re.compile(r"[^,;|。／、\r\n]{1,96}"),
    ),
)
_SEPARATOR = re.compile(r"(?: \| | – |, |; | ou |\. |。|／| )")
_END = re.compile(r"(?: \(solo (?:mañanas|tardes)\))?[.。]?")


def notification(text, spans, span_type, *, phi=False):
    """Replace model name guesses only if all fields have independent protection."""
    if len(text) > 512 or not (status := _STATUS.match(text)):
        return spans
    pos = status.end()
    fields = {}
    missing = set()
    while pos < len(text) and not _END.fullmatch(text, pos):
        separator = _SEPARATOR.match(text, pos)
        if not separator:
            return spans
        for kind, label, pattern in _FIELDS:
            cue = label.match(text, separator.end())
            if cue:
                break
        else:
            return spans
        if kind in fields:
            return spans
        start = cue.end()
        value = pattern.match(text, start)
        if value and kind == "PERSON" and value[0] != value[0].strip():
            value = pattern.fullmatch(text, start, start + len(value[0].rstrip()))
        if text.startswith("none", start) and (not value or value[0] == "none"):
            fields[kind] = None
            pos = start + 4
            missing.add((start, pos))
        elif value:
            pos = value.end()
            fields[kind] = span_type(start, pos, kind)
        else:
            return spans
    if "EMAIL" not in fields or "PHONE" not in fields:
        return spans
    guesses = {"PERSON", "FIRST_NAME", "LAST_NAME"} if phi else {"PERSON"}

    def fixed_id(span):
        if not phi or span.kind != "ID":
            return False
        # Only the exact absent marker or an alphabetic part of a closed
        # status phrase. Never restore a number or an arbitrary variable.
        return (span.start, span.end) in missing or (
            span.end <= status.end() and text[span.start : span.end].isalpha()
        )

    retained = [span for span in spans if span.kind not in guesses and not fixed_id(span)]
    return retained + [span for span in fields.values() if span]

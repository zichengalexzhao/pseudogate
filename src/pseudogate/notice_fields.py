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
    spans = patient_fields(text, spans, span_type, phi=phi)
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


# Field labels also occur in fragments, outside a complete notification.
# Keep combining marks and format characters inside the value. Stop at a
# field delimiter, not an ASCII word boundary in the middle of a name.
_PATIENT_FIELDS = (
    re.compile(
        r"(?i)(?:रोगी|मरीज|नाम|ชื่อผู้ป่วย|ชื่อคนไข้|ผู้ป่วย|пациент(?:ка)?|ФИО|"
        r"שם המטופל(?:ת)?|שם החולה|اسم المريض(?:ة)?|اسم المراجع|ασθενής|όνομα ασθενή)"
        r"[ \t]*[:：=—–-][ \t]*(?P<value>[^|•;؛\r\n]+)"
    ),
    re.compile(r"(?:موعد|حجز) (?P<value>[^،.;؛|\r\n]{1,256}?)(?= (?:إلى|ليوم|بتاريخ|في) )"),
    re.compile(r"^(?P<value>[^।|\r\n]{1,256}?) के लिए (?=पुनः|जाँच|जांच|रिपोर्ट|अपॉइंटमेंट)"),
    re.compile(r"^(?P<value>[^,\r\n]+), +(?=(?:η|το|ο) +(?:συνταγή|ραντεβού|εξέταση|έλεγχος)\b)", re.I),
)

# Some models tag labels as names or opaque IDs. Preserve only their
# fixed syntax. Never drop removal, date, URL or secret spans.
_CLINICAL_SYNTAX = re.compile(
    r"(?<!\w)(?:ईमेल(?=[: ])|Τηλέφωνο:|(?:Δεν )?απαιτείται νηστεία|"
    r"(?:البريد الإلكتروني|الهاتف|โทรศัพท์|อีเมล):|"
    r"(?:μεταφέρθηκε|αναβλήθηκε) για (?:αύριο|σήμερα)|"
    r"(?:मरीज|रोगी|फ़ोन|Телефон|Почта):|Запись (?:отменена|подтверждена|перенесена)|"
    r"Уведомление по (?:телефону|почте)|или по (?:телефону|почте)|"
    r"אין להגיע ל(?:מרפאה|בדיקה)|שם המטופל(?:ת)?:|דוא״ל:|טלפון:|התור (?:בוטל|נדחה)|"
    r"اسم المراجع:|(?:η συνταγή|το ραντεβού) σας (?:ανανεώθηκε|εγκρίθηκε|ακυρώθηκε)"
    r"(?: για)?|Για (?:διευκρινίσεις|πληροφορίες):|"
    r"Заявка на (?:повторный|первичный) приём|(?:принята|одобрена), но дата ещё не назначена|"
    r"תוצאות (?:הבדיקה|הבדיקות) נשלחו אל)(?!\w)"
)


# A clock adjacent to a label, only in standard mode. PHI date and
# time decisions must stay with the finder.
_CLOCK_LABEL = re.compile(r"، الساعة (?:[٠١][٠-٩]|٢[٠-٣]):[٠-٥][٠-٩]\. البريد:")
_FOLLOWING_LABEL = re.compile(
    r" (?:\||•) (?:Почта|Телефон|Email|ईमेल|फ़ोन|Τηλέφωνο|الهاتف|البريد الإلكتروني|โทรศัพท์|อีเมล|טלפון|דוא״ל)(?=:)"
    r"|\r?\n(?:Направление|Заключение)(?= (?:ещё не )?выдано\b)"
)
_NEXT_FIELD = re.compile(r"\.(?=$|[ \t]+(?:Уведомление|Телефон|Почта|Адрес)\b)")


def patient_fields(text, spans, span_type, *, phi=False):
    fields = []
    for pattern in _PATIENT_FIELDS:
        for match in pattern.finditer(text):
            value = _NEXT_FIELD.split(match["value"].rstrip(), maxsplit=1)[0].rstrip()
            if value:
                start = match.start("value")
                fields.append((start, start + len(value), value == "none"))
    if not fields:
        return spans
    result = list(spans)
    if len(text) <= 1024:
        syntax = [m.span() for m in _CLINICAL_SYNTAX.finditer(text)]
        syntax.extend(m.span() for m in re.finditer(r"، اسم (?:المراجع|المريض|المريضة):", text))
        guesses = {"PERSON", "FIRST_NAME", "LAST_NAME"}
        if phi:
            guesses.add("ID")
        else:
            syntax.extend(m.span() for m in _CLOCK_LABEL.finditer(text))
        # A name guess can straddle a separator and absorb the next
        # label. Trim only the exact separator and label. The full name
        # span is supplied independently, including both sides of a space.
        for a, b, missing in fields:
            label = _FOLLOWING_LABEL.match(text, b)
            if label and not missing:
                syntax.append((a, label.end()))
        result = [
            span for span in spans
            if span.kind not in guesses
            or not any(a <= span.start and span.end <= b for a, b in syntax)
        ]
    result.extend(span_type(a, b, "PERSON") for a, b, missing in fields if not missing)
    return result

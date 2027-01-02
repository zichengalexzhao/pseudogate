"""Keep fixed assignment labels when a detector masks a whole contact field."""

from __future__ import annotations

import re
from dataclasses import replace

# A single address can legally contain "=" in its local part. Require a delimited
# group containing both contact types, with no dynamic keys or trailing prose.
_EMAIL = re.compile(r"[a-zA-Z0-9_.+-]{1,64}@[a-zA-Z0-9-]{1,63}(?:\.[a-zA-Z0-9-]{1,63}){1,6}")
_PHONE = re.compile(r"\+?[0-9](?:[ .-]?[0-9]){7,14}")
_LABELS = {
    "owner": _EMAIL, "email": _EMAIL, "contact_email": _EMAIL, "recipient": _EMAIL,
    "phone": _PHONE, "mobile": _PHONE, "contact_phone": _PHONE, "telephone": _PHONE,
}


def preserve_labels(text, spans):
    """Preserve fixed labels and delimiters. Never remove coverage of a field value."""
    # Some phone detectors consume the opening bracket of a list cell.
    # Keep the exact phone span so the same value keeps its identity.
    if "[" in text:
        spans = type(spans)(
            replace(s, start=s.start + 1)
            if s.kind == "PHONE" and text[s.start:s.start + 1] == "[" and text[s.end:s.end + 1] == "]"
            and _PHONE.fullmatch(text, s.start + 1, s.end) else s
            for s in spans
        )
    if " | " not in text or len(text) > 4096 or "\n" in text or "\r" in text:
        return spans
    prefix, _, suffix = text.rpartition(" | ")
    parts = suffix.split("; ")
    if not prefix.strip() or not 2 <= len(parts) <= len(_LABELS):
        return spans
    offset = len(prefix) + 3
    fields = {}
    for part in parts:
        key, _, value = part.partition("=")
        pattern = _LABELS.get(key)
        if not pattern or key in fields or (value != "none" and not pattern.fullmatch(value)):
            return spans
        fields[key] = offset, offset + len(key) + 1, offset + len(part)
        offset += len(part) + 2
    if len({_LABELS[key] for key in fields}) != 2:
        return spans
    # These are already merged, non-overlapping spans. A match that crosses a
    # field boundary or leaves even a single value character out is ineligible.
    positions = {span.end: i for i, span in enumerate(spans)}
    updated = list(spans)
    syntax = set()
    present = False
    for start, value, end in fields.values():
        syntax.add((end, end + 1))
        if text[value:end] == "none":
            # Leave any detector coverage of the marker itself unchanged.
            syntax.update(((start, value - 1), (start, value)))
            continue
        present = True
        if end not in positions:
            return spans
        index = positions[end]
        span = spans[index]
        if not start <= span.start <= value or span.kind not in {"EMAIL", "PHONE", "URL", "SECRET"}:
            return spans
        updated[index] = replace(span, start=value)
    if not present:
        return spans
    return type(spans)(s for s in updated if (s.start, s.end) not in syntax)


def email_kinds(text, spans):
    """A URL hit can cover an entire mailbox. Keep the mask and correct its shape."""
    return [
        replace(s, kind="EMAIL") if s.kind == "URL" and _EMAIL.fullmatch(text, s.start, s.end) else s
        for s in spans
    ]


# English NER can read an isolated foreign status or a contact heading as a
# person. Recognize a bounded notice grammar, never these words in free prose.
_STATUS = (
    r"(?:(?:Zahlung|Bestellung|Anfrage|Lieferung|Buchung|Rechnung) "
    r"(?:bestätigt|erhalten|abgelehnt|storniert|versandt|erfasst|geprüft)|"
    r"(?:Réponse|Commande|Demande|Livraison|Réservation|Facture) "
    r"(?:reçue|confirmée|refusée|annulée|expédiée|enregistrée|validée))"
)
_MAIL = rf"(?P<mail>none|{_EMAIL.pattern})"
_TEL = rf"(?P<tel>none|{_PHONE.pattern})"
_GAP = r"(?:[.:;,]| [|/—-])? +"
_NOTICES = (
    re.compile(
        rf"(?:(?P<status>{_STATUS}){_GAP}|[^\r\n]{{1,128}}? [—|-] )?"
        rf"(?P<key>Email|E-mail|Kontakt|Correo|destino|Destinatario|Courriel):? "
        rf"(?P<bracket><)?{_MAIL}(?(bracket)>){_GAP}"
        rf"(?P<phone_key>Callback|Phone|Mobile|Telefon|Teléfono|teléfono|Téléphone):? {_TEL}"
        r"(?:\.|\. [^\r\n]{1,128})?"
    ),
    re.compile(rf"(?P<status>{_STATUS}) / {_TEL} / {_MAIL}"),
)


def notice_spans(text, spans):
    """Discard only isolated PERSON guesses inside fixed operational slots."""
    if len(text) > 512 or not any(s.kind == "PERSON" for s in spans):
        return spans
    covered = {(s.start, s.end, s.kind) for s in spans}
    for pattern in _NOTICES:
        match = pattern.fullmatch(text)
        if not match:
            continue
        for field, kind in (("mail", "EMAIL"), ("tel", "PHONE")):
            if match[field] != "none" and (*match.span(field), kind) not in covered:
                return spans
        slots = [match.span(k) for k, v in match.groupdict().items() if v and k not in ("mail", "tel", "bracket")]
        if "key" in match.groupdict() and text[:match.start("key")].endswith("— "):
            slots.append((match.start("key") - 2, match.end("key")))
        break
    else:
        slots = _sentence_slots(text, covered)
    return [s for s in spans if s.kind != "PERSON" or not any(
        start <= s.start < s.end <= end for start, end in slots
    )]



# Sentence-initial status constructions. A word in this vocabulary on its
# own is never sufficient. Keep status recognition separate from contact cues.
_CLAUSE = re.compile(
    r"(?:^|[.!?] )¿?(?:"
    r"(?:Entrega|Reserva|Factura|Solicitud|Respuesta) (?:pendiente|aceptada|confirmada|enviada|cancelada)|"
    r"(?:Reembolso|Pedido|Pago|Envío) (?:pendiente|autorizado|rechazado|aceptado|confirmado|cancelado)|"
    r"(?:Pagamento|Ordine|Rimborso|Invio) (?:eseguito|confermato|inviato|annullato|ricevuto)|"
    r"(?:Fila|Entrega|Resposta|Reserva|Solicitação) (?:encerrada|aberta|pendente|concluída|enviada)|"
    r"(?:Taak|Betaling|Bestelling|Aanvraag) (?:voltooid|verwerkt|ontvangen|geannuleerd)|"
    r"(?:(?:Demande|Commande|Livraison|Réservation) en |En )(?:attente|cours|préparation)"
    r")(?=[.!?;:]| [—:])"
)
_MAIL_CUE = re.compile(
    r"(?<!\w)(?:E-?mail|Correo|Courriel|E-Mail|contatto|contato|endereço|indirizzo|"
    r"schrijf naar|stuur naar|Écrire à|Nachricht an|E-Mail an):? $"
)
_PHONE_CUE = re.compile(
    r"(?<!\w)(?:Rückruf unter|Anrufen unter|contactar al|llamar al|Bel|Bellen naar|"
    r"rappel au|appeler au|composer le|Téléphone|Telefone|Telefon|Rufnummer|Telefonnummer|Llamar|tel\.|mobile):? $"
)
_CONTACT = re.compile(rf"(?<![\w@+=])(?:{_EMAIL.pattern}|{_PHONE.pattern}|none)(?![\w@+]|\.\w)")


def _sentence_slots(text, covered, *, labels_only=False):
    """Require two complete contact slots, including at least one explicit cue."""
    matches = [
        m for m in _CONTACT.finditer(text)
        if m[0] != "none" or not text[:m.start()].endswith(("Name: ", "Patient: "))
    ]
    if len(matches) != 2:
        return []
    slots = []
    kinds = []
    for match in matches:
        value = match[0]
        kind = None if value == "none" else "EMAIL" if "@" in value else "PHONE"
        if kind and (*match.span(), kind) not in covered:
            return []
        prefix = text[:match.start()]
        for cue, expected in ((_MAIL_CUE, "EMAIL"), (_PHONE_CUE, "PHONE")):
            label = cue.search(prefix)
            if label:
                # A cue after an arbitrary name or prose is ambiguous.
                before = prefix[:label.start()].rstrip()
                if before and not before.endswith((".", "!", "?", ";", "|", "/", "(", "•", "—", " of", " ou")):
                    return []
                if kind and kind != expected:
                    return []
                kind = expected
                slots.append((label.start(), label.end() - (2 if label[0].endswith(": ") else 1)))
                break
        kinds.append(kind)
    if not slots or kinds[0] == kinds[1]:
        return []
    clauses = [m.span() for m in _CLAUSE.finditer(text)]
    if any(text[a:b] == "Bel" for a, b in slots) and (len(slots) != 2 or not clauses):
        return []
    if labels_only:
        return slots if len(slots) == 2 else []
    return slots + clauses


def phi_contact_labels(text, spans):
    """Only exact name predictions on two validated contact headings are eligible."""
    names = {"FIRST_NAME", "LAST_NAME", "PERSON"}
    if len(text) > 512 or not any(s.kind in names for s in spans):
        return spans
    slots = _sentence_slots(text, {(s.start, s.end, s.kind) for s in spans}, labels_only=True)
    return [s for s in spans if s.kind not in names or (s.start, s.end) not in slots]

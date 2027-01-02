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
    for start, value, end in fields.values():
        if text[value:end] == "none":
            # Leave any detector coverage of the marker itself unchanged.
            syntax.update(((start, value - 1), (end, end + 1)))
            continue
        if end not in positions:
            return spans
        index = positions[end]
        span = spans[index]
        if not start <= span.start <= value or span.kind not in {"EMAIL", "PHONE", "URL", "SECRET"}:
            return spans
        updated[index] = replace(span, start=value)
    if len(syntax) == 2 * len(fields):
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
    for pattern in _NOTICES:
        match = pattern.fullmatch(text)
        if not match:
            continue
        covered = {(s.start, s.end, s.kind) for s in spans}
        for field, kind in (("mail", "EMAIL"), ("tel", "PHONE")):
            if match[field] != "none" and (*match.span(field), kind) not in covered:
                return spans
        slots = [match.span(k) for k, v in match.groupdict().items() if v and k not in ("mail", "tel", "bracket")]
        if "key" in match.groupdict() and text[:match.start("key")].endswith("— "):
            slots.append((match.start("key") - 2, match.end("key")))
        return [s for s in spans if s.kind != "PERSON" or not any(
            start <= s.start < s.end <= end for start, end in slots
        )]
    return spans

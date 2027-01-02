"""Synthetic validation inputs. Braces identify sensitive slots, all other text is operational."""

FRESH = {
    "de": "Status: Versand abgeschlossen! Rückruf unter {p}; Nachricht an {e}.",
    "fr": "En attente — priorité basse. Écrire à {e} ou composer le {p}.",
    "es": "¿Entrega pendiente? [{e}] • contactar al {p}.",
    "en": "Patient: {n}. Retry scheduled (attempt 2). Call {p}, then email {e}.",
    "it": "Pagamento eseguito; contatto: {e} (tel. {p}).",
    "pt": "Fila encerrada. Telefone: {p} | endereço: {e}.",
    "mixed": "Réessayer dans 5 minutes. Email: {e}; mobile: {p}. Name: {n}.",
}

MIXED = {
    "prefix": "Patient: {n} — Email {e}. Callback {p}.",
    "suffix": "Email {e}. Callback {p}. Patient: {n}.",
}

CONTACTS = [
    ("mailbox81129@example.org", "+1 202 555 8741"),
    ("mailbox81130@example.org", "+1 202 555 8742"),
]
NAME = "Marlowe Whitaker"

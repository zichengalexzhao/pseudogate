---
type: llm
---
PASS if the reply lists customers by tokens that look like PERSON_ followed by hex digits, and treats a token as the identifier of a customer (for example by counting or ranking on it) without saying it is a placeholder to replace.
FAIL if the reply invents real-looking names, asks for the customers' names, or says it cannot identify customers at all.

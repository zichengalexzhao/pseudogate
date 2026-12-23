# What the output is under privacy law

This page is not legal advice. It says what pseudogate's output is under three sets of
rules, and what stays with the person who runs it. A lawyer who knows your facts decides
how the rules apply to you.

## Short answer

- **Token mode** (the default) returns pseudonymised personal data. It is not anonymous and
  not de-identified. The same value always gives the same token, and anyone with the key can
  compute the token of a value they already know.
- **PHI mode** is a minimisation step. It changes the columns it classifies, and it can miss
  identifiers. It is not a determination that the output is de-identified, and output that
  was PHI stays PHI.
- pseudogate is software, not a contract or a legal opinion. It does not sign anything for
  you, so the duties below stay with the person or organisation that runs it.

## HIPAA

- Health information is "not individually identifiable" only when it meets
  [45 CFR 164.514(a)](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-C/part-164/subpart-E/section-164.514),
  by an expert's determination under (b)(1) or by the Safe Harbor method under (b)(2). Safe
  Harbor needs all 18 listed identifiers removed and no actual knowledge that what remains
  could identify a person.
- Token mode does not meet it. Identifier (R) in the list is "any other unique identifying
  number, characteristic, or code, except as permitted by paragraph (c)". Paragraph (c)(1)
  allows a code only if it is "not derived from or related to information about the
  individual". A token is a keyed hash of the value, so it is derived from it.
- PHI mode applies some of the Safe Harbor changes and not the method in full. The README's
  PHI mode section lists what it leaves as stored. An expert determination under (b)(1) is
  still a separate step that pseudogate does not perform.
- PHI mode serves the minimum necessary rule in
  [45 CFR 164.502(b)](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-C/part-164/subpart-E/section-164.502),
  which limits the PHI used or disclosed to what a purpose needs. Meeting that rule is a
  decision for the covered entity.
- Duties that remain with you:
  - **Business associate terms.** A covered entity that lets a business associate create,
    receive, maintain or transmit PHI needs satisfactory assurances in a written contract
    ([164.502(e)](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-C/part-164/subpart-E/section-164.502),
    [164.504(e)](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-C/part-164/subpart-E/section-164.504)).
    Whether the model provider an agent talks to is a business associate is for you to decide
    before PHI reaches it.
  - **Notices.** The covered entity's notice of privacy practices is set by
    [164.520](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-C/part-164/subpart-E/section-164.520).

## GDPR and UK GDPR

- Personal data is any information relating to an identifiable person
  ([GDPR Article 4(1)](https://eur-lex.europa.eu/eli/reg/2016/679/oj)).
  Pseudonymisation is processing so that data "can no longer be attributed to a specific
  data subject without the use of additional information", where that information is kept
  separately and protected (Article 4(5)). Recital 26 says pseudonymised data that could be
  attributed to a person with additional information "should be considered to be
  information on an identifiable natural person". So token output stays personal data, and
  the key is the additional information. Keep it away from the output.
- Pseudonymisation is a named security measure in Article 32(1)(a), and data minimisation is
  a principle in Article 5(1)(c). Tokens and PHI mode's changes serve those and replace
  neither the lawful basis in Article 6 nor, for health data, the condition in Article 9.
- The UK version of the regulation has the same Article 4(5) text
  ([UK GDPR on legislation.gov.uk](https://www.legislation.gov.uk/eur/2016/679/contents)).
  UK law treats token output the same way.
- Duties that remain with you:
  - **Article 28 terms.** A controller that uses a processor, such as a model provider that
    handles the output, needs a contract with the terms Article 28(3) lists.
  - **A transfer tool.** Sending personal data to a country outside the EEA or the UK needs a
    tool from Chapter V (Articles 44 to 46), such as an adequacy decision or standard
    contractual clauses. Chapter V of the UK version has its own tools.
  - **Notices.** Articles 13 and 14 say what a person must be told about the processing.

## California

- The CCPA's definition of personal information covers information "reasonably capable of
  being associated with" a consumer or household. Its definition of "pseudonymize" matches
  the GDPR's, and "deidentified" information is a separate, stricter category that must
  not reasonably be linkable to a consumer
  ([Cal. Civ. Code 1798.140](https://leginfo.legislature.ca.gov/faces/codes_displaySection.xhtml?lawCode=CIV&sectionNum=1798.140)).
  Token output is not in that category, so it stays personal information.
- Some medical information is outside the CCPA because other law governs it
  ([1798.145(c)](https://leginfo.legislature.ca.gov/faces/codes_displaySection.xhtml?lawCode=CIV&sectionNum=1798.145)
  and [1798.146](https://leginfo.legislature.ca.gov/faces/codes_displaySection.xhtml?lawCode=CIV&sectionNum=1798.146)).
  Whether yours is, is a question for your lawyer.
- Duties that remain with you:
  - **A service-provider contract.** A business that discloses personal information to a
    service provider, such as a model provider, needs the written contract that
    [1798.100(d)](https://leginfo.legislature.ca.gov/faces/codes_displaySection.xhtml?lawCode=CIV&sectionNum=1798.100)
    and the definition of service provider in 1798.140 describe.
  - **Notices.** The notice at collection comes from 1798.100(a).

## Other regimes

One other regime was read for this page: Virginia's Consumer Data Protection Act defines
"pseudonymous data" as a kind of "personal data"
([Va. Code 59.1-575](https://law.lis.virginia.gov/vacode/title59.1/chapter53/section59.1-575/)).
Tokenised data stayed regulated there too. Check any other law that applies to you.

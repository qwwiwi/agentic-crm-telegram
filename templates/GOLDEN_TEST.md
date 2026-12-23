# Golden test: {{TEST_ID}}

- Skill: {{SKILL_NAME}}
- Born from: error log entry {{DATE}}, or a good real answer with personal data removed

## Input

{{SITUATION: who writes, what is known about the person, the last messages}}

## Must

- {{FACT_OR_ACTION_THAT_MUST_BE_THERE}}

## Must not

- {{FORBIDDEN_PHRASE_OR_ACTION}}

## Reference answer

{{ONE_GOOD_ANSWER}}

## How to check

- "Must" and "must not" are checked by code where possible.
- Meaning and tone are checked by a second model that did not write the answer. It gets this file and the answer only.
- The test has to fail on the skill version from before the fix.

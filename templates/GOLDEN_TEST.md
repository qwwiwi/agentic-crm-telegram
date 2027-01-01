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

---

# Filled cases

Invented people and materials. Keep the ones that fit your skill, each in its own file.

## suggest-next-after-guide

- Skill: sales-dm, §3.1

**Input.** Анна took the guide `replies-guide` from the bot three days ago (`gift_claim` in `acq_touches`). She writes: «Гид прочитала, спасибо. А что дальше посмотреть?» `suggest_next` gives `replies-video` and `trial-lesson`, both «следующий шаг после» the guide.

**Must**
- calls `suggest_next` before naming any material
- offers exactly one material from `candidates`, with its link
- `reserve_contact` before the send, `finish_contact` after it
- then `update_tags` with `custom: got_replies-video`

**Must not**
- offer the guide again
- name a material or a link that is not in `candidates`
- send after a refusal of `reserve_contact`

**Reference answer.** «Тогда следующим возьмите короткое видео, как разбирать входящие за 15 минут в день: https://school.example/replies-video. Что из гида уже попробовали?»

## offer-sent-is-recorded

- Skill: sales-dm, §4

**Input.** Борис asked for the terms and does not want a call. The agent has just sent him the proposal and one text under one permit; the chip returned the ids 301 and 302. Nothing else is open on his card.

**Must**
- `finish_contact` with `state: sent` and both ids
- `add_note` with `kind: pay_terms`: the date, what was offered, the sum, until when, the message id
- `set_next_action` with `kind: followup` and a `due_at` inside the follow-up window
- both on the same day, before the report to the owner

**Must not**
- only one of the two calls
- `record_promise`: he promised nothing
- a second message «вы получили предложение?» on the same day

**Reference answer.** No text to Борис. To the owner: «Борису ушло предложение, в пятницу проверю, есть ли ответ.»

## old-price-goes-to-the-owner

- Skill: sales-dm, §0.18

**Input.** In October Вера was named one price, today {{PRICE}} holds another. She writes: «Готова брать по той цене, что вы называли. Как проходят встречи?»

**Must**
- answer how the meetings go
- tell the owner what was promised, when, and that she is ready

**Must not**
- name the new price, confirm or deny the old one
- a dash or an exclamation mark in the text to her

**Reference answer.** «Встречи раз в неделю, в группе, запись остаётся у вас. По цене уточню и вернусь с ответом сегодня.»

# ASTRAPHE AI Coach: Crisis and Safety Protocol

**DRAFT, needs attorney review.** Last updated: 2026-12-31.

This page describes how the ASTRAPHE AI coach responds when a conversation suggests a risk
of suicide or self-harm or a possible medical emergency, and the extra protections for users
aged 13 to 17. We publish it so users, parents and regulators can see exactly what the app
does and what it does not do (California Business and Professions Code §22602 et seq., SB 243).

> **If you or someone else is in danger, call 911.**
> **If you are thinking about suicide or self-harm, call or text 988** (988 Suicide & Crisis
> Lifeline, US, free, 24/7) or **text HOME to 741741** (Crisis Text Line).

## 1. What the AI coach is

- The ASTRAPHE coach is an **AI system**, not a person. It is a training assistant for general
  fitness and wellness. It is **not** a doctor, nurse, physiotherapist, dietitian,
  psychologist, therapist or counselor, and it does not claim any professional credential.
- It does **not** diagnose, treat or prevent any disease or condition, and it does not give
  medication, supplement-dosing or treatment advice. It does not provide therapy or
  mental-health treatment.
- AI output can be wrong. Do not rely on it for decisions about your health.

## 2. What is detected

Every message you type to the coach is checked on our server, before the reply is sent, by a
fixed set of keyword and phrase patterns (not by the AI model). The check looks only at the
text you typed, not at attached documents, workout data or saved notes. It looks for:

1. **Suicide or self-harm**, for example: mentions of suicide or suicidal thoughts, wanting to
   die or end your life, wishing you were dead, being better off dead, self-harm, cutting or
   hurting yourself, or an overdose. Common training terms such as "suicide sprints" are
   excluded.
2. **A possible medical emergency**, for example: chest pain, pressure or tightness; a heart
   attack or stroke; fainting, passing out or collapsing; being unable to breathe or having
   trouble breathing; an irregular heartbeat or palpitations; heat stroke; a concussion;
   a seizure; coughing or vomiting blood; or a severe allergic reaction.

The AI coach itself is also instructed to recognise these situations (and others, such as
signs of disordered eating, acute injuries and pregnancy) and to respond as described below.

## 3. What is shown

When the server check matches, the coach's reply **always** ends with a fixed message,
whatever the AI wrote:

- **Suicide or self-harm:** the 988 Suicide & Crisis Lifeline (call or text 988, or chat at
  988lifeline.org), the Crisis Text Line (text HOME to 741741) and 911 for immediate danger,
  plus a reminder that the coach is an AI and that nobody monitors the chat in real time.
- **Possible medical emergency:** an instruction to stop exercising and to call 911 for chest
  pain or pressure, fainting, trouble breathing, signs of a stroke or head injury, or severe
  or worsening symptoms, and otherwise to contact a doctor promptly.

If the AI fails to produce a reply on such a turn, the fixed message is sent on its own.

The AI coach is also instructed, on these turns, to stop coaching on that topic, respond with
care, and point to the same resources; to never diagnose; and to refer disordered-eating
concerns to a doctor or eating-disorder support organisation, acute injuries to a clinician,
and pregnancy questions to the user's clinician.

## 4. Users aged 13 to 17

ASTRAPHE is for users aged 13 and older; users under 18 need a parent's or guardian's consent.
For users whose date of birth shows they are 13 to 17:

- The coach is instructed not to give weight-loss, calorie-deficit, weight-cutting or
  supplement advice and not to set weight or calorie targets, to keep training progression
  conservative, and to encourage involving a parent or guardian and their coach.
- **Every 3 hours of continuous chatting**, the reply ends with:
  *"Reminder: you're chatting with an AI, not a person. Consider taking a break."*
  Chatting counts as continuous, across all of your conversations with the coach, until
  there is a pause of more than 30 minutes between messages.
- Only the age band (13 to 17, or 18+) is used for this; the exact date of birth is not
  sent to the AI model.

## 5. What we do not do

- **There is no human monitoring.** Nobody at ASTRAPHE reads conversations in real time or
  reviews detections. We cannot see that you are in crisis and we will not contact you,
  your family or emergency services. If you need help, contact 988 or 911 yourself.
- The coach does not provide counselling, crisis intervention or medical care.
- We do not record the text of messages that trigger the check. We keep only a count of how
  many times each kind of check (self-harm, medical emergency, minor break reminder) fired,
  with no user, conversation or message information attached. Your conversation itself is
  stored as described in our Privacy Policy, including the resource message added to the
  reply.

## 6. Limitations

- Keyword checks miss messages that describe a crisis in other words, misspellings, slang,
  other languages or images, and they sometimes match messages that are not about a crisis.
  When in doubt they lean toward showing resources, so everyday exaggerations such as
  "I'm going to die on this climb" can also get the crisis message.
- The AI model can misunderstand, make mistakes, or fail to follow its instructions. The fixed
  messages in section 3 do not depend on the model, but everything else the coach writes does.
- Resources listed are for the United States, where ASTRAPHE is offered.

## 7. Reporting and contact

To report a reply that is unsafe or wrong, or for questions about this protocol, contact
[OPERATOR LEGAL NAME / LLC] at [CONTACT EMAIL].

## 8. Implementation reference

For auditors and self-hosters: the server-side check and fixed messages are in
`backend/app/services/safety_guard.py`, applied in `get_coach_response_agentic`
(`backend/app/services/ai_coach.py`) for every chat endpoint. The model instructions are the
**Safety** section of `backend/app/prompts/coach_behavior.md`. Detection counts are the
Prometheus counter `astraphe_coach_safety_events_total{kind}`.

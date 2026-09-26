# Vera Message Engine — magicpin AI Challenge

A stateful HTTP service that composes WhatsApp messages for merchants and their
customers from the four pushed contexts, and handles the conversation that follows.

```bash
pip install -r requirements.txt
uvicorn vera.main:app --host 0.0.0.0 --port 8080

cd dataset && python generate_dataset.py --out ../expanded   # 50 merchants, 200 customers, 100 triggers
python -m pytest tests -q                                    # 32 checks
```

## Approach

**Deterministic grounded composer, with the LLM as an optional rewrite stage.**

1. **Fact pack** (`facts.py`) — the four contexts are flattened into rendered
   facts, and every numeric token they contain is recorded. That set is the
   anti-fabrication whitelist: a body may not print a number the contexts never
   licensed.
2. **Strategy per trigger kind** (`strategies.py`) — 26 kinds, each answering
   "why now" from facts that were actually pushed. When a payload is thin (the
   dataset ships many as `{"placeholder": true}`, and the judge injects unseen
   kinds), the strategy grounds in merchant/customer data instead of inventing
   the payload it wishes it had. Unmapped kinds reach a grounded catch-all.
   Where the category digest carries a finding, strategies cite it with its
   source and act on its `actionable` — e.g. a weekend IPL match gets "skip the
   match-night promo, push delivery", backed by the category's own order data.
3. **Voice** (`voice.py`) — register per vertical (clinical-peer for dentists,
   coach for gyms). Facts stay in English so citations and prices stay
   checkable; the ask switches to Hindi when the audience's language says so.
   Customer-facing asks say "we", never "I" — they go from the merchant's number.
4. **Guardrail fence** (`guardrails.py`) — every body, deterministic or
   polished, must pass: no URL, no ungrounded number, no category taboo, no
   internal jargon or slug leak, exactly one CTA and it lands last, not a repeat
   of anything already sent on that thread. A reworded body must additionally
   introduce no name, source or acronym the draft did not already contain — the
   non-numeric half of fabrication. Failure means the message is not sent.
5. **Planner** (`planner.py`) — ranks on urgency and merchant fit, one message
   per *recipient* per tick, capped at 20. Drops spent suppression keys,
   opted-out merchants and customer sends without a consent basis. It does not
   re-check `expires_at`: `available_triggers` is the judge's own list of what is
   active, and the local simulator sends the wall clock against April-dated
   triggers — a clock check there silenced 21 of 25 seed triggers. Candidates are filtered before composing, then composed in parallel
   under an 8s deadline, so a full 20-action tick lands in ~8s against the
   harness's 30s limit. `{"actions": []}` is a normal outcome.
6. **Reply machine** (`reply.py`) — detectors in priority order: hostile → end
   plus a 30-day merchant opt-out; auto-reply (canned phrasing, or the same long
   message twice) → prompt once, back off 24h, then close; a customer's turn →
   book the slot they picked / confirm / close, in the merchant's voice; explicit
   deferral → wait, even alongside a yes; a soft "no" → close quietly, no global
   opt-out; "yes" → deliver a concrete, grounded artefact that matches the advice
   already given, and ask only for CONFIRM; CONFIRM → report it done; in-scope
   question → answer from pushed facts; out-of-scope → decline and return to the
   thread.

Auto-reply strikes are counted **per merchant, not per conversation**, because
the replay harness opens a fresh conversation id for each canned reply — a
per-conversation counter never reaches the threshold and the bot never exits.

## Tradeoffs

- **Determinism first.** The deterministic path is the product; `llm.py` only
  rewords a draft and its output must clear the same fence. No API key, dead
  endpoint or quota wall degrades quality instead of causing an outage — after
  three consecutive failures the stage switches itself off. Current Claude
  models reject `temperature`, so sampling cannot be pinned: prompt-hash caching
  holds a rewrite stable within a run, and the deterministic composer is what
  makes the bot reproducible. Leave polish off when byte-exact replay matters.
- **One signal, not every fact.** The rubric penalises stacking, so hooks quote
  one signal plus at most one supporting clause, and the rewrite stage is not
  shown the fact pack at all — it can only tighten what the draft already chose.
- **Malformed context is expected.** Pushed context is not assumed well-formed:
  non-numeric metrics, null sub-objects, a payload that is not a dict, a
  non-string language preference and an unparseable `now` are all tolerated,
  and an unparseable clock does not silently expire every trigger.
- **Silence over filler.** A strategy with nothing to stand on returns nothing,
  and a body that fails validation is dropped rather than repaired loosely.
- **Consent gated by what the message is, not the trigger kind.** Service
  messages about the customer's own booking need any standing consent; anything
  that creates new demand needs explicit promotional consent. Gating it the
  other way blocks appointment reminders while permitting winback blasts.
- **In-memory state.** The harness never restarts the bot mid-test, so a single
  lock and a dict beat a database here.

## What additional context would have helped most

1. **Live slot and inventory data.** Recall and refill messages currently echo
   the slots the trigger carries. Real availability would let us propose the
   actual next opening that matches the customer's preferred time.
2. **Locality peer cohorts.** `peer_stats` is category-wide, so social proof has
   to stay at "the peer median". A real count of nearby merchants would support
   "3 dentists in Lajpat Nagar did this last month" — the strongest lever in the
   brief and the one we can currently only gesture at.
3. **Merchant timezone and quiet hours.** Send timing is the judge's to decide
   right now; knowing local business hours would let the planner hold a
   low-urgency nudge until the merchant is actually behind the counter.

# Memory

Tell obi something once and it knows it in later conversations:

```text
you › remember that relay is short on solar and battery until spring
obi › Got it.
      Remembered as M1: "Relay is short on solar and battery" (until 2027-03-20). I will use it in answers to anyone who asks.
```

- **Correct or forget**: "correct M1: …", "forget M1", or describe the fact in your own words.
- **See it all**: ask "what do you remember?" in `obi chat`, or run `obi memory list`. Everywhere else obi
  does not read out the list.
- **Who can change it**: you, in `obi chat`, `obi voice`, or your own direct message to obi on Slack. Channels,
  other people, the web page and MCP clients cannot. obi never saves anything by itself, and text it
  reads in logs or configs cannot become a fact.
- **Where it is used**: everywhere obi works, for anyone who asks: terminal, Slack, web, voice, radio and
  Claude Desktop/Code (read when that app starts obi). obi is told not to recite the list, but a fact can
  come up in any answer, and anyone can hear the radio. Do not put private things in it. Passwords and keys are refused, but what you type is still sent to the model
  and kept in the audit trail, like any message.
- **What it does**: obi uses facts to explain things and says it was told. Live data wins. The hourly watcher
  sees them too, and may name a known cause; a fact never hides a problem.
- **Room**: 300 characters each, 8,000 in all. When it is full, obi says so.

Without a model:

```text
obi memory list [--all]            what is remembered; --all adds what was forgotten or replaced
obi memory add "…" [--until DATE]
obi memory replace M1 "…"
obi memory forget M1
```

Kept in `~/.local/state/obi/memory.db`; nothing is ever deleted from it. To switch it off:

```toml
[memory]
enabled = false
```

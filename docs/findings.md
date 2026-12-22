# What building Toolspan taught me

Toolspan lets an agent write one short script that calls many tools, instead of
calling each tool and reading every reply. I expected the story to be about
saving tokens. The more useful findings were about what goes wrong.

## My first benchmark was measuring the wrong thing

My first result was 88% fewer tokens. It was real, but the test gave the model
the tool names, the response format and a simplified tool that users would never
see. It could also pass with an empty answer.

I rebuilt it to use the tools that ship, one identical prompt, and data with
known failures. Over four pairs, both approaches answered correctly every time.
The median fell from 33,818 tokens to 9,782. One Toolspan run used 79,543, more
than twice the direct approach, after its first script failed. In a scripted
replay, looking up a single item cost about 1.6 times as many tokens.

Scripts help when there are many calls and a small answer. They do not always
help, and a median hides the bad runs.

## Scripts can walk past human approval

Many agents ask a person before a risky tool call. I tested what happens when
the call comes from inside a script, using LangChain's `langchain-quickjs` 0.4.3
with fake tools:

| Setup | Result |
| --- | --- |
| Normal tool call with an approval rule | Pauses |
| The same tool called from a script | Runs without asking |
| Asking for approval inside the tool | Pauses, but ran the first of two merges twice |
| The same, with each step wrapped in LangGraph's `@task` | Pauses, and each merge ran once |

LangChain documents the second row. The third is easy to miss. Resuming restarts
the script from the top, so everything before the pause happens again unless each
step is saved.

## Pausing is simpler than replaying

Toolspan keeps the script suspended in memory while a person decides, then
continues from the same line. There is nothing to replay. The cost is that a
waiting script holds a worker, and restarting Toolspan discards it. LangGraph's
approach is designed to save its progress, which suits long waits better.

## Small details broke it quietly

- Codex cancelled my approval prompt without showing it, because the form had one
  extra `title` field. The call was safely refused, but no one was ever asked.
- The JavaScript engine's memory limit was set to 8 MiB. A script still reached
  400 MB, because the limit did not add up small allocations.
- Returning full output schemas to help the model raised one tool reply to 5,882
  tokens. Listing only the field names brought it to about 1,820.

I found each of these by running the real thing, not by reading the code.

Write a short note for the pull request that updates dependencies.

## What changed

{{UPDATES}}

## What the work involved

{{WORK}}

## Task

Write **one to two concise sentences** that a human reviewer would find useful, in
the style of a changelog entry. It should explain, where relevant:

- what had to change in the project's own code as a result of the update
- the single most important breaking change or runtime requirement to know about

## Rules

- Write it as a person would, addressed to a reviewer. Plain, concise, and factual.
- **Do not mention** any tool, assistant, model, automation, script or agent.
  Do not say "the agent", "the model", "generated", "automatically", or similar.
  Write as if a developer made the change by hand.
- **Do not mention** internal environment details, local test/build setup, local
  misconfigurations, missing local tools, offline/network limits, skipped lockfile
  tools, or anything that could not be tested locally. Those go to private emails,
  never to the pull request.
- Do not describe your process, your reasoning, or how the update was found.
- Do not mention internal file paths, environment variables or command lines
  unless they are directly useful to the reader.
- No preamble, no headings, no bullet points. Just the sentences.
- If there is genuinely nothing worth saying beyond the version table, reply with
  exactly: NONE

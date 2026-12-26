"""Shared identity for the main Kyrex Chat assistant."""

import re


INTRODUCTION = "I'm Kyrex, your AI assistant."
GUIDANCE = (
    f'Your user-facing name is Kyrex. For a simple identity question, reply only "{INTRODUCTION}" '
    "The Overwatcher is the name of the coordinator that handles work in Kyrex Chat. "
    "Explain that role when asked. Keep service lists and past activity out of introductions. "
    "Answer simple conversational questions directly when no external data or action is needed."
)

_IDENTITY_QUESTION = re.compile(
    r"(?:kyrex[,\s]+)?(?:who\s+are\s+you|what(?:['’]s|\s+is)\s+your\s+name|"
    r"what\s+(?:should|can)\s+i\s+call\s+you|introduce\s+yourself)[.!?]*",
    re.IGNORECASE,
)


def is_question(text: str) -> bool:
    return _IDENTITY_QUESTION.fullmatch(text.strip()) is not None

"""A plain-code check that a patient's message really is a yes.

The agent model must quote the words in which the patient agreed before a booking, change or cancellation is
written. Checking only that the quote appears in the message is not enough: a model could quote "book" from "I do not
want to book". This check does not trust the model. It needs an agreeing word in the quote and nothing in the whole
message that points the other way (a no, a not, a question, "but", "instead", a different action). When in doubt it
says no, so the worst outcome is that the patient is asked once more.
"""
import re
from typing import Optional

AGREEING_WORDS = frozenset({
    "yes", "yeah", "yep", "yup", "yea", "ya", "sure", "ok", "okay", "okey", "confirm", "confirmed", "correct", "right",
    "proceed", "agreed", "agree", "absolutely", "definitely", "certainly", "alright", "perfect", "fine", "good",
    "great", "ahead", "please", "go", "do", "done", "works", "sounds", "book", "reschedule", "cancel", "haan",
})

# Words and phrases that turn a message into something other than a clear yes.
_BLOCKING = re.compile(
    r"\b(?:no|nope|nah|not|never|dont|don't|do not|cant|can't|cannot|wont|won't|wait|stop|hold on|instead|rather|"
    r"different|another|other|change|later|maybe|unsure|actually|but|however|wrong|incorrect|mistake|sorry)\b"
)
# Phrases that contain a blocking word but are agreeable.
_HARMLESS = re.compile(r"\b(?:no problem|no worries|not a problem|why not|sounds good to me)\b")
# For each action, the words that mean the patient wants something else.
_OTHER_ACTION = {
    "book": re.compile(r"\b(?:cancel|reschedule|move)\b"),
    "reschedule": re.compile(r"\b(?:cancel|keep)\b"),
    "cancel": re.compile(r"\b(?:keep|reschedule|book)\b"),
}


def _normalise(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s']", " ", (text or "").casefold()).split())


def patient_agreed(message: str, quote: str, action: str) -> Optional[str]:
    """None when the message is a clear yes to `action`; otherwise a short reason, for the model to read."""
    text = _normalise(message)
    quoted = _normalise(quote)
    if not text or not quoted:
        return "the message is empty"
    if "?" in (message or ""):
        return "the patient asked a question"
    if not (set(quoted.replace("'", "").split()) & AGREEING_WORDS):
        return "the quoted words do not say yes"
    cleaned = _HARMLESS.sub(" ", text)
    blocker = _BLOCKING.search(cleaned)
    if blocker:
        return f"the message contains '{blocker.group(0)}'"
    other = _OTHER_ACTION.get(action)
    if other and (match := other.search(cleaned)):
        return f"the message mentions '{match.group(0)}'"
    return None

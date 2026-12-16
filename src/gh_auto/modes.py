"""Trigger matching, mode detection, intent and access control.

Ported from harness-action (src/modes.mjs). Standard library only. The GitHub
client used by :func:`check_access` is injected; this module performs no I/O of
its own and treats all event text as untrusted data.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
import unicodedata
from typing import Any
from urllib.parse import quote

_DO_VERBS = [
    "fix", "implement", "add", "create", "change", "update", "refactor", "remove", "delete", "rename", "write", "make", "apply",
    "commit", "push", "open", "migrate", "bump", "upgrade", "replace", "move", "convert", "rewrite", "improve", "optimize",
    "optimise", "clean", "format", "resolve", "patch", "build", "generate", "set", "enable", "disable", "revert", "translate", "document",
    "run", "install", "lance", "lancer", "exécute", "executer", "exécuter", "installe",
    "corrige", "corriger", "implémente", "implementer", "implémenter", "ajoute", "ajouter", "crée", "créer", "cree", "modifie", "modifier",
    "change", "changer", "supprime", "supprimer", "renomme", "renommer", "écris", "écrire", "fais", "faire", "applique", "appliquer",
    "mets", "mettre", "remplace", "remplacer", "déplace", "deplace", "refactorise", "refactoriser", "améliore", "ameliore", "nettoie",
    "génère", "genere", "traduis", "documente", "migre", "répare", "repare",
]
_ASK_LEADS = [
    "why", "what", "how", "which", "where", "when", "who", "whether", "is", "are", "does", "should",
    "explain", "review", "compare", "assess", "audit", "summarize", "summarise", "describe", "analyze", "analyse",
    "pourquoi", "quoi", "comment", "quel", "quelle", "quels", "quelles", "qu", "est-ce", "est", "explique", "expliquer",
    "résume", "resume", "audite", "décris", "decris",
]
_LEAD = re.compile(
    r"^(?:(?:hey|hi|ok|okay|please|pls|stp|svp|merci de|peux[- ]tu|tu peux|pourrais[- ]tu|can you|could you|would you|go ahead and|now|maintenant|alors|and|et|also|aussi)[\s,:!-]+)*",
    re.IGNORECASE,
)
_SCOPE = re.compile(r"^(?:in|on|at|for|dans|sur|pour|en)\s+[^,:\n]{1,80}[,:]\s*", re.IGNORECASE)
# Python's \w has the letter/number/underscore coverage needed here. The first
# word below is scanned explicitly to match JavaScript's Unicode \p{L}.
_FORCED = re.compile(r"^(ask|do)(?![\w'’-])(?!\s+(?:you|we|i|they|not|n't)\b)[\s:,-]*", re.IGNORECASE)
_COMMENT_EVENTS = {"issue_comment", "pull_request_review_comment", "pull_request_review", "issues", "discussion_comment"}


def _phrase_list(phrases: str | Iterable[str]) -> list[str]:
    values = [phrases] if isinstance(phrases, str) else list(phrases)
    return sorted((phrase for phrase in values if phrase), key=len, reverse=True)


def trigger_regex(phrases: str | Iterable[str], flags: str = "i") -> re.Pattern[str] | None:
    """Match any phrase as a whole token, trying the longest phrase first."""
    phrases_list = _phrase_list(phrases)
    if not phrases_list:
        return None
    re_flags = 0
    for flag in flags:
        if flag == "i":
            re_flags |= re.IGNORECASE
        elif flag == "m":
            re_flags |= re.MULTILINE
        elif flag == "s":
            re_flags |= re.DOTALL
        elif flag != "g":
            raise ValueError(f"Unsupported regular-expression flag: {flag}")
    # JavaScript's \w is ASCII-only; Python's includes Unicode letters.
    alternatives = "|".join(re.escape(phrase) for phrase in phrases_list)
    return re.compile(rf"(?<![A-Za-z0-9_-])(?:{alternatives})(?![A-Za-z0-9_-])", re_flags)


def find_trigger(text: str | None, phrases: str | Iterable[str]) -> str | None:
    """Return the trigger phrase found first in the text, if any."""
    if not text:
        return None
    pattern = trigger_regex(phrases)
    match = pattern.search(text) if pattern else None
    return match.group(0) if match else None


def contains_trigger(text: str | None, phrases: str | Iterable[str]) -> bool:
    """Return whether the text contains a whole-token trigger phrase."""
    return find_trigger(text, phrases) is not None


def _string(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def strip_triggers(text: Any, phrases: str | Iterable[str]) -> str:
    """Remove every whole-token trigger phrase from the text."""
    pattern = trigger_regex(phrases, "gi")
    value = _string(text)
    return pattern.sub("", value) if pattern else value


def glob_to_regex(glob: str) -> re.Pattern[str]:
    """Convert the comment-author ``*`` glob syntax to a regexp."""
    return re.compile("^" + ".*".join(re.escape(part) for part in glob.split("*")) + "$", re.IGNORECASE)


def matches_any(value: str, globs: Iterable[str]) -> bool:
    """Return whether a value matches any author glob."""
    return any(glob_to_regex(glob).search(value) is not None for glob in globs)


def _author(user: Any) -> dict[str, str] | None:
    if not isinstance(user, Mapping) or not user.get("login"):
        return None
    return {"login": user["login"], "type": user.get("type") if user.get("type") is not None else ""}


def detect_mode(ctx: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Detect tag, automation or skip mode and identify the request writer."""
    payload = ctx.get("payload") or {}
    phrases = inputs["trigger_phrases"]
    event_name = ctx.get("event_name", "")
    action = ctx.get("action", "")
    trigger_text = None
    reason = ""
    trigger = "mention"
    author = None

    if event_name in ("issue_comment", "pull_request_review_comment"):
        comment = payload.get("comment") or {}
        if action in ("created", "edited") and contains_trigger(comment.get("body"), phrases):
            trigger_text = comment["body"]
            reason = f"comment mentions {find_trigger(trigger_text, phrases)}"
            author = _author(comment.get("user"))
    elif event_name == "pull_request_review":
        review = payload.get("review") or {}
        if action == "submitted" and contains_trigger(review.get("body"), phrases):
            trigger_text = review["body"]
            reason = f"review mentions {find_trigger(trigger_text, phrases)}"
            author = _author(review.get("user"))
    elif event_name == "issues":
        issue = payload.get("issue") or {}
        assignee = payload.get("assignee") or {}
        label = payload.get("label") or {}
        assignee_trigger = inputs["assignee_trigger"]
        label_trigger = inputs["label_trigger"]
        if (
            action == "assigned"
            and assignee_trigger
            and (assignee.get("login") or "").lower() == assignee_trigger.lower()
        ):
            trigger_text = f"{issue.get('title')}\n\n{issue.get('body') or ''}"
            reason = f"issue assigned to {assignee_trigger}"
            trigger = "assignee"
        elif (
            action == "labeled"
            and label_trigger
            and (label.get("name") or "").lower() == label_trigger.lower()
        ):
            trigger_text = f"{issue.get('title')}\n\n{issue.get('body') or ''}"
            reason = f'label "{label_trigger}" applied'
            trigger = "label"
        elif (
            not inputs["prompt"]
            and action in ("opened", "edited")
            and (
                contains_trigger(issue.get("body"), phrases)
                or contains_trigger(issue.get("title"), phrases)
            )
        ):
            trigger_text = f"{issue.get('title')}\n\n{issue.get('body') or ''}"
            reason = f"issue mentions {find_trigger(trigger_text, phrases)}"
            author = _author(issue.get("user"))
    elif event_name in ("pull_request", "pull_request_target"):
        pull_request = payload.get("pull_request") or {}
        if (
            not inputs["prompt"]
            and action in ("opened", "edited")
            and contains_trigger(pull_request.get("body"), phrases)
        ):
            trigger_text = f"{pull_request.get('title')}\n\n{pull_request.get('body') or ''}"
            reason = f"pull request mentions {find_trigger(pull_request.get('body'), phrases)}"
            author = _author(pull_request.get("user"))

    if trigger_text is not None:
        return {"mode": "tag", "reason": reason, "trigger_text": trigger_text, "trigger": trigger, "author": author}
    if inputs["prompt"]:
        return {"mode": "automation", "reason": "prompt input supplied", "trigger_text": None}
    return {
        "mode": "skip",
        "reason": f"no prompt and no {' / '.join(phrases)} trigger in this {event_name or 'event'}",
        "trigger_text": None,
    }


def intent_for(mode_info: Mapping[str, Any], inputs: Mapping[str, Any]) -> str:
    """Classify a tag request as read-only ``ask`` or code-changing ``do``."""
    if mode_info["mode"] != "tag" or inputs["ask_mode"] == "off":
        return "do"
    if inputs["ask_mode"] == "always":
        return "ask"
    if mode_info.get("trigger") in ("label", "assignee"):
        return "do"
    return classify_intent(mode_info["trigger_text"], inputs["trigger_phrases"])


def _after_trigger(text: str, phrases: list[str]) -> str:
    pattern = trigger_regex(phrases)
    match = pattern.search(text) if pattern else None
    if match:
        return text[match.end():]
    lower = text.lower()
    hits = sorted(
        ((lower.find(phrase.lower()), phrase) for phrase in phrases if lower.find(phrase.lower()) >= 0),
        key=lambda hit: (hit[0], -len(hit[1])),
    )
    return text[hits[0][0] + len(hits[0][1]):] if hits else text


def _first_word(text: str) -> str:
    chars = []
    for char in text:
        if char != "-" and not unicodedata.category(char).startswith("L"):
            break
        chars.append(char)
    return "".join(chars).lower()


def classify_intent(text: str, phrases: str | Iterable[str]) -> str:
    """Read the first request word; unclear intent safely remains read-only."""
    request = _after_trigger(text, _phrase_list(phrases)).strip()
    forced = _FORCED.match(request)
    if forced:
        return forced.group(1).lower()
    request = _LEAD.sub("", request)
    request = _SCOPE.sub("", request)
    request = _LEAD.sub("", request)
    first = _first_word(request)
    if first in _ASK_LEADS:
        return "ask"
    return "do" if first in _DO_VERBS else "ask"


def wants_tracking_comment(ctx: Mapping[str, Any], inputs: Mapping[str, Any], mode: str) -> bool:
    """Return whether this run publishes a tracking issue/PR comment."""
    if not ctx.get("number"):
        return False
    if mode == "tag":
        return True
    return bool(
        inputs["track_progress"]
        and ctx.get("event_name") in ("pull_request", "pull_request_target", "issues", "issue_comment")
    )


def check_access(
    ctx: Mapping[str, Any],
    inputs: Mapping[str, Any],
    mode: str,
    github: Any,
    *,
    author: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check actor and original writer permissions through an injected client."""
    needs_check = mode == "tag" or ctx.get("event_name") in _COMMENT_EVENTS
    if not needs_check:
        return {"allowed": True, "reason": f"{ctx.get('event_name')} is not a user-triggered event"}

    def check(login: str, sender_type: str) -> dict[str, Any]:
        is_bot = sender_type == "Bot" or re.search(r"\[bot\]$", login, re.IGNORECASE) is not None
        if is_bot:
            bare = re.sub(r"\[bot\]$", "", login, flags=re.IGNORECASE)
            allowed = "*" in inputs["allowed_bots"] or any(
                re.sub(r"\[bot\]$", "", bot, flags=re.IGNORECASE).lower() == bare.lower()
                for bot in inputs["allowed_bots"]
            )
            return (
                {"allowed": True, "reason": f"bot {login} is allowed"}
                if allowed
                else {"allowed": False, "reason": f"bot {login} is not in allowed_bots"}
            )
        if "*" in inputs["allowed_non_write_users"] or any(
            user.lower() == login.lower() for user in inputs["allowed_non_write_users"]
        ):
            return {"allowed": True, "reason": f"{login} is in allowed_non_write_users"}
        encoded_login = quote(login, safe="-_.!~*'()")
        path = f"/repos/{ctx['owner']}/{ctx['repo']}/collaborators/{encoded_login}/permission"
        try:
            response = github.get(path) or {}
            permission = response.get("permission") if response.get("permission") is not None else "none"
            role = response.get("role_name") if response.get("role_name") is not None else permission
            if permission in ("admin", "write", "maintain") or role in ("admin", "maintain", "write"):
                return {"allowed": True, "reason": f"{login} has {role} access"}
            return {"allowed": False, "reason": f"{login} has {role} access; write access is required"}
        except Exception as error:
            if getattr(error, "status", None) == 404:
                return {"allowed": False, "reason": f"{login} is not a collaborator"}
            raise

    actor = check(ctx.get("actor", ""), ctx.get("sender_type", ""))
    if not actor["allowed"]:
        return actor
    if author and author["login"].lower() != ctx.get("actor", "").lower():
        writer = check(author["login"], author.get("type", ""))
        if not writer["allowed"]:
            return {
                "allowed": False,
                "reason": (
                    f"the request was written by {author['login']}, not by {ctx.get('actor', '')} "
                    f"who edited it: {writer['reason']}"
                ),
            }
    return actor


def keep_comment_author(login: str, inputs: Mapping[str, Any]) -> bool:
    """Apply include/exclude author globs, with exclusion taking priority."""
    if inputs["exclude_comments_by_actor"] and matches_any(login, inputs["exclude_comments_by_actor"]):
        return False
    if inputs["include_comments_by_actor"]:
        return matches_any(login, inputs["include_comments_by_actor"])
    return True

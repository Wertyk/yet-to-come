import re

_MOVE = re.compile(
    r"\b(?:(?:mov|remov|reschedul|postpon|delet)(?:e[ds]?|ing)|cancel(?:s|l?ed|l?ing)?|shift(?:s|ed|ing)?)\b"
)
_NEGATED = re.compile(r"\b(?:not|never|no|without|keep|unless|avoid)\b|n['\u2019]t\b")
_FILLER = {"the", "and", "with", "for", "our", "your"}


def permits_removal(errand: str, title: str) -> bool:
    names = set(re.findall(r"\b[^\W\d_]{3,}\b", title.casefold())) - _FILLER
    return any(
        _MOVE.search(clause) and not _NEGATED.search(clause) and names.intersection(re.findall(r"\w+", clause))
        for clause in re.split(r"[.;!?,\n]|\bbut\b", errand.casefold())
    )

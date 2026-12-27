import pytest


@pytest.mark.parametrize(
    ("errand", "event", "allowed"),
    [
        ("Move the dentist to Friday.", "Dentist", True),
        ("Move the dentist to Friday.", "Year-end call with Sam", False),
        ("Cancel everything on Tuesday.", "Dentist", False),
        ("If dinner collides with the dentist, move it.", "Dentist", False),
        ("Don\u2019t move the dentist.", "Dentist", False),
        ("Confirm dinner. Do not cancel the dentist.", "Dentist", False),
        ("Cancel the call with Sam, but keep the dentist.", "Dentist", False),
        ("Cancel the call with Sam, but keep the dentist.", "Year-end call with Sam", True),
    ],
)
def test_removal_requires_an_unnegated_clause_naming_the_event(errand: str, event: str, *, allowed: bool) -> None:
    from keeper.domain.calendar_permission import permits_removal

    assert permits_removal(errand, event) == allowed

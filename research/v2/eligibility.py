"""Execution-session membership evidence for new stock purchases."""


CONSTITUENT_STOCK_MODELS = frozenset({
    "DEF50", "C3", "E4M", "V5", "T_CALM_IND_MOM", "SATELLITE",
    "THREE_PILLAR_60_40", "THREE_PILLAR_50_50", "THREE_PILLAR_V3",
})


def execution_buy_blocker(constituent_required: bool, member: bool | None) -> str | None:
    if not constituent_required:
        return None
    # Research panels also supply NumPy boolean scalars. Keep this module usable
    # by the API without installing the research stack.
    if hasattr(member, "item"):
        member = member.item()
    if member is True:
        return None
    if member is False:
        return "not_constituent"
    return "membership_unknown"


def membership_row(panel, session):
    if panel is None:
        return None
    try:
        return panel[session]
    except (KeyError, IndexError):
        return None


def membership_at(panel, session, code):
    row = membership_row(panel, session)
    if row is None:
        return None
    try:
        return row[code]
    except (KeyError, IndexError):
        return None


def execution_buy_blockers(constituent_required, members, size):
    """Apply the scalar rule to a panel row, including nullable membership."""
    import numpy as np

    if not constituent_required or members is None:
        return np.full(size, execution_buy_blocker(constituent_required, None), dtype=object)
    values = np.asanyarray(members)
    if values.shape != (size,):
        raise ValueError("Membership row does not match the security axis")
    if values.dtype == np.bool_ and not np.ma.isMaskedArray(values):
        return np.where(values, execution_buy_blocker(True, True), execution_buy_blocker(True, False))
    return np.fromiter((execution_buy_blocker(True, value) for value in values), dtype=object, count=size)

from agentcluster.settings_session import (
    SESSION_SECONDS,
    TICKET_SECONDS,
    SettingsSessions,
)


def test_settings_session_tickets_and_sessions_expire() -> None:
    now = 1000.0
    sessions = SettingsSessions(lambda: now)
    ticket = sessions.issue_ticket()
    now += TICKET_SECONDS
    assert sessions.exchange(ticket) is None
    ticket = sessions.issue_ticket()
    session = sessions.exchange(ticket)
    assert session and sessions.valid(session)
    assert sessions.exchange(ticket) is None
    now += SESSION_SECONDS
    assert not sessions.valid(session)

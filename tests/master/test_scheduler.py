from datetime import date

import pytest

from rlprenota.master.scheduler import LeaseLost, Scheduler, LEASE_TTL_SECONDS
from rlprenota.master.searches import SearchRepo
from rlprenota.master.validation import SearchSecrets, SearchSettings

SECRETS = SearchSecrets.from_form({"codice_fiscale": "MRTMTT25D09F205Z", "tessera": "12345", "ricetta": "0300A1234567890"})


def settings(refresh="120", **kw):
    form = {"label": "Visita", "location_mode": "provinces", "province": ["BERGAMO"], "end_date": "2099-12-31",
            "refresh_seconds": refresh}
    form.update(kw)
    return SearchSettings.from_form(form, today=date(2026, 10, 9))


class Alerts:
    def __init__(self):
        self.user, self.admin = [], []

    def notify_user(self, user_id, text):
        self.user.append((user_id, text))

    def alert_admin(self, key, text):
        self.admin.append((key, text))


@pytest.fixture
def alerts():
    return Alerts()


@pytest.fixture
def repo(db, crypto, clock):
    return SearchRepo(db, crypto, clock=clock)


@pytest.fixture
def scheduler(db, repo, clock, alerts):
    return Scheduler(db, repo, alerts, clock=clock, workers=2)


@pytest.fixture
def user(auth):
    return auth.redeem_invite(auth.create_invite("Mario", login_name="mario"), 1111, None)


def test_lease_gives_due_search_with_secrets_once(scheduler, repo, user):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    assert lease.search_id == search_id and lease.secrets == SECRETS and lease.user_id == user
    assert scheduler.lease("w2") is None              # never two workers on the same search


def test_paused_or_not_due_searches_are_not_leased(scheduler, repo, user, clock):
    paused = repo.create(user, settings(), SECRETS)
    repo.pause(user, paused)
    assert scheduler.lease("w1") is None
    active = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="continue", duration=30)
    assert scheduler.lease("w1") is None              # next run only after the refresh interval
    clock.advance(121)
    assert scheduler.lease("w1").search_id == active


def test_expired_lease_is_requeued_and_late_completion_refused(scheduler, repo, user, clock):
    repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    clock.advance(LEASE_TTL_SECONDS + 1)               # worker died: no heartbeat
    scheduler.reap_expired()
    again = scheduler.lease("w2")
    assert again is not None and again.lease_id != lease.lease_id
    with pytest.raises(LeaseLost):
        scheduler.complete(lease.lease_id, outcome="continue", duration=10)
    with pytest.raises(LeaseLost):
        scheduler.heartbeat(lease.lease_id)


def test_heartbeat_keeps_the_lease(scheduler, repo, user, clock):
    repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    for _ in range(5):
        clock.advance(LEASE_TTL_SECONDS - 5)
        scheduler.heartbeat(lease.lease_id)
        scheduler.reap_expired()
    scheduler.complete(lease.lease_id, outcome="continue", duration=10)


def test_oldest_due_first(scheduler, repo, user, clock):
    first = repo.create(user, settings(), SECRETS)
    clock.advance(1)
    second = repo.create(user, settings(), SECRETS)
    assert scheduler.lease("w1").search_id == first
    assert scheduler.lease("w2").search_id == second


def test_transient_errors_back_off_but_never_pause_the_search(scheduler, repo, user, clock, alerts, db):
    """Session drops and portal hiccups are normal: keep retrying (max 8 min apart), tell the admin once."""
    search_id = repo.create(user, settings(), SECRETS)
    waits = []
    for _ in range(12):
        lease = scheduler.lease("w1")
        assert lease is not None
        scheduler.complete(lease.lease_id, outcome="error", error_kind="transient", message="timeout", duration=5)
        row = db.query_one("SELECT next_run_at, status FROM searches WHERE id = ?", (search_id,))
        waits.append(row["next_run_at"] - clock())
        clock.advance(row["next_run_at"] - clock() + 1)
    assert waits[:5] == [60, 120, 240, 480, 480] and max(waits) == 480
    assert repo.get(user, search_id).status == "active"         # still searching
    assert len(alerts.admin) == 1 and not alerts.user            # one heads-up to the admin, nothing to the user


def test_success_resets_failures(scheduler, repo, user, clock, db):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="error", error_kind="transient", message="x", duration=5)
    clock.advance(61)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="continue", duration=5, current_appointment="05/11/2026 - 08:30")
    row = db.query_one("SELECT consecutive_failures, current_appointment FROM searches WHERE id = ?", (search_id,))
    assert row["consecutive_failures"] == 0 and row["current_appointment"] == "05/11/2026 - 08:30"


def test_login_rejected_pauses_and_tells_the_user(scheduler, repo, user, alerts):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="error", error_kind="login_rejected", message="Ricetta scaduta", duration=5)
    assert repo.get(user, search_id).status == "error"
    assert len(alerts.user) == 1 and "Ricetta scaduta" in alerts.user[-1][1]
    assert "Ricetta scaduta" in alerts.admin[-1][1] and "Mario" in alerts.admin[-1][1]   # a copy, to spot misclassifications


@pytest.mark.parametrize("kind", ["transient", "internal", "portal_changed", "throttled"])
def test_errors_that_are_not_the_users_stay_with_the_admin(scheduler, repo, user, alerts, db, clock, kind):
    """The user's page keeps its last real result; the technical detail is on the admin page only."""
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="continue", duration=5, message="Nessuna nuova disponibilità migliore")
    clock.advance(3600)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="error", error_kind=kind, message="chromedriver: failed to start a thread",
                       selector="select#provincia", step="ricerca", duration=5)
    view = repo.get(user, search_id)
    assert view.status == "active" and view.last_result == "Nessuna nuova disponibilità migliore"
    assert not alerts.user
    row = db.query_one("SELECT last_error FROM searches WHERE id = ?", (search_id,))
    assert row["last_error"] == f"{kind}: chromedriver: failed to start a thread"
    clock.advance(3600)
    lease = scheduler.lease("w1")
    if lease is not None:   # a success clears the detail
        scheduler.complete(lease.lease_id, outcome="continue", duration=5)
        assert db.query_one("SELECT last_error FROM searches WHERE id = ?", (search_id,))["last_error"] == ""


def test_portal_change_needs_three_searches_to_pause_everything(scheduler, repo, user, auth, clock, alerts):
    other = auth.redeem_invite(auth.create_invite("Luigi", login_name="luigi"), 2222, None)
    for owner in (user, other, other):
        repo.create(owner, settings(), SECRETS)
    for worker in ("w1", "w2"):
        lease = scheduler.lease(worker)
        scheduler.complete(lease.lease_id, outcome="error", error_kind="portal_changed", message="x",
                           selector="select#provincia", step="ricerca", duration=5)
    assert not scheduler.globally_paused() and not alerts.admin   # two searches with a bad night: keep going
    lease = scheduler.lease("w3")
    scheduler.complete(lease.lease_id, outcome="error", error_kind="portal_changed", message="x", selector="select#provincia",
                       step="ricerca", duration=5)
    assert scheduler.globally_paused()
    assert "select#provincia" in alerts.admin[-1][1]
    clock.advance(3600)
    assert scheduler.lease("w1") is None               # nothing runs until the admin resumes
    scheduler.resume_global()
    assert scheduler.lease("w1") is not None


def test_throttling_pauses_globally_for_a_while(scheduler, repo, user, clock, alerts):
    repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="error", error_kind="throttled", message="429", duration=5)
    clock.advance(300)
    assert scheduler.lease("w1") is None
    clock.advance(400)
    assert scheduler.lease("w1") is not None
    assert alerts.admin


def test_booked_finishes_the_search_unless_continue(scheduler, repo, user, clock):
    done = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="booked", message="Prenotato 05/11/2026 08:30", duration=5)
    assert repo.get(user, done).status == "booked" and repo.secrets_for(done) is None
    keep = repo.create(user, settings(continua_dopo_prenotazione="on"), SECRETS)
    lease = scheduler.lease("w1")
    scheduler.complete(lease.lease_id, outcome="booked", message="Prenotato", duration=5, current_appointment="05/11/2026 - 08:30")
    view = repo.get(user, keep)
    assert view.status == "active" and view.current_appointment == "05/11/2026 - 08:30"


def test_interval_stretches_fairly_when_busy(scheduler, repo, user, auth, clock, db):
    users = [user] + [auth.redeem_invite(auth.create_invite(f"Utente{i}", login_name=f"utente{i}"), 3000 + i, None)
                      for i in range(3)]
    ids = [repo.create(u, settings(refresh="60"), SECRETS) for u in users]
    for search_id in ids:
        lease = scheduler.lease("w1")
        scheduler.complete(lease.lease_id, outcome="continue", duration=90)  # slow cycles
    rows = db.query("SELECT next_run_at, effective_interval FROM searches")
    # 4 searches x 90 s / 2 workers = 180 s: asking for 60 s is not sustainable
    assert all(r["effective_interval"] >= 180 for r in rows)


def test_permits_space_out_portal_searches(scheduler, clock):
    waits = [scheduler.permit() for _ in range(3)]
    assert waits[0] == 0 and 2.5 <= waits[1] <= 3.5 and 5 <= waits[2] <= 7


# --- the owner changes the search while a worker runs it ---

def test_edit_during_a_run_revokes_it_and_reruns_at_once_with_the_new_settings(scheduler, repo, user, db, clock):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    repo.update(user, search_id, settings(start_date="2027-01-01"))
    for call in (lambda: scheduler.lease_row(lease.lease_id), lambda: scheduler.heartbeat(lease.lease_id)):
        with pytest.raises(LeaseLost):                # permit, propose, decision and heartbeat refuse it
            call()
    assert scheduler.lease("w2") is None              # never two runs of one search at once
    scheduler.complete(lease.lease_id, outcome="dropped", duration=12)
    assert db.query_one("SELECT COUNT(*) AS n FROM leases")["n"] == 0
    rerun = scheduler.lease("w2")                     # no waiting for the refresh interval
    assert rerun.search_id == search_id and rerun.settings.start_date == "2027-01-01"
    assert repo.get(user, search_id).status == "active"


def test_result_of_a_revoked_run_does_not_undo_a_pause(scheduler, repo, user, clock):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    repo.pause(user, search_id)
    scheduler.complete(lease.lease_id, outcome="continue", duration=60)
    assert repo.get(user, search_id).status == "paused"
    clock.advance(10_000)
    assert scheduler.lease("w1") is None


def test_errors_of_a_revoked_run_are_not_counted(scheduler, repo, user):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    repo.update(user, search_id, settings(label="Nuova"))
    scheduler.complete(lease.lease_id, outcome="error", error_kind="transient", duration=60, message="x")
    assert repo.get(user, search_id).consecutive_failures == 0


def test_booking_accepted_before_the_pause_is_still_recorded(scheduler, repo, user):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    repo.pause(user, search_id)
    scheduler.complete(lease.lease_id, outcome="booked", message="Prenotato: 05/11/2099 08:30", duration=60,
                       current_appointment="05/11/2099 - 08:30")
    view = repo.get(user, search_id)
    assert view.status == "booked" and view.current_appointment == "05/11/2099 - 08:30"


def test_edit_while_waiting_for_an_answer_makes_the_search_active_again(scheduler, repo, user, db):
    search_id = repo.create(user, settings(), SECRETS)
    scheduler.lease("w1")
    with db.tx() as conn:
        conn.execute("UPDATE searches SET status = 'waiting' WHERE id = ?", (search_id,))
    repo.update(user, search_id, settings(label="Nuova"))
    assert repo.get(user, search_id).status == "active"


def test_deleted_search_report_is_refused(scheduler, repo, user):
    search_id = repo.create(user, settings(), SECRETS)
    lease = scheduler.lease("w1")
    repo.delete(user, search_id)
    with pytest.raises(LeaseLost):
        scheduler.complete(lease.lease_id, outcome="continue", duration=5)

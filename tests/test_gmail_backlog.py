"""plans/PR-Gmail-Backlog-Replay.md B1-B4: a check stays within its batch."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_gmail import FakeHistoryService
from test_service import (
    TEST_MAILBOX_IDENTITY_KEY,
    FakeGmail,
    FakeModel,
    SentPollingGateway,
    _active_entitlement,
    _imap_sent_scaffold,
    config,
)

from eom_email_watcher import gmail as gmail_module
from eom_email_watcher.db import Store
from eom_email_watcher.gmail import (
    GmailError,
    GmailGateway,
    MessageUnavailable,
    StaleHistoryCursor,
    _history_continuation_cursor,
)
from eom_email_watcher.mailbox import MailboxChanges, MailboxSession
from eom_email_watcher.service import Watcher

LIMIT = gmail_module.MAX_INCREMENTAL_MESSAGE_IDS
WATCHED = "trusted@example.com"
STRANGER = "stranger@example.com"


def labelled(message_id, *labels):
    """What Gmail records when labels are added, as moving mail to the trash does."""
    return {"labelsAdded": [{"message": {"id": message_id}, "labelIds": list(labels)}]}


def ids(count, start=0):
    return [f"message-{index}" for index in range(start, start + count)]


class Mailbox(FakeGmail):
    """The real Gmail history adapter over a scripted history, counting metadata reads."""

    def __init__(self, events, mail=None):
        super().__init__()
        self.service = FakeHistoryService({"historyId": "99999", "history": events})
        self.real = GmailGateway(self.service)
        self.mail = {} if mail is None else mail
        self.reads = []
        self.refuse_after = None
        self.expired = False
        self.recovery_pages = []
        self.recovery_starts = []

    def changes_since(self, cursor):
        if self.expired:
            raise StaleHistoryCursor("expired")
        return self.real.changes_since(cursor)

    def label_catalog(self):
        return (
            SimpleNamespace(label_id="Label_1", display_name="Invoices", label_type="user"),
        )

    def recovery_page(self, page_token, after, before, max_results=200, *, timeout_seconds=None):
        self.recovery_starts.append(datetime.fromtimestamp(after, tz=UTC))
        page = int(page_token or 0)
        following = str(page + 1) if page + 1 < len(self.recovery_pages) else None
        return tuple(self.recovery_pages[page]) if self.recovery_pages else (), following

    def metadata(self, message_id, *, timeout_seconds=None):
        if self.refuse_after is not None and len(self.reads) >= self.refuse_after:
            raise GmailError("Gmail metadata fetch failed (HTTP 403)")
        self.reads.append(message_id)
        if message_id not in self.mail:
            raise MessageUnavailable(f"Gmail message {message_id} unavailable (HTTP 404)")
        sender, labels = self.mail[message_id]
        return replace(
            super().metadata("allowed"),
            message_id=message_id,
            sender=sender,
            labels=frozenset(labels),
            locations=gmail_module.locations_from_labels(labels),
            received_at=datetime.now(UTC).isoformat(),
        )

    def take_reads(self):
        reads, self.reads = self.reads, []
        return reads


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path)


@pytest.fixture
def store(cfg):
    store = Store(cfg.database_file)
    store.initialize()
    store.reconcile_mailbox_identity(
        "gmail", "gmail-default", TEST_MAILBOX_IDENTITY_KEY,
        legacy_status="replacement", preserve_cursor=False,
    )
    store.set_state(
        "12345", datetime.now(UTC) - timedelta(days=2),
        mailbox_identity_key=TEST_MAILBOX_IDENTITY_KEY,
    )
    return store


def check(cfg, store, gateway, **kwargs):
    # A new watcher each time: only the saved position carries over.
    return Watcher(cfg, store, gateway, FakeModel()).check(deliver_notifications=False, **kwargs)


def drain(cfg, store, gateway, *, at_most=20):
    batches, states = [], []
    for _ in range(at_most):
        states.append(check(cfg, store, gateway)["mailbox_poll_state"])
        batches.append(gateway.take_reads())
        if states[-1] == "drained":
            return batches, states
    pytest.fail(f"backlog did not drain: {states}")


# B1


@pytest.mark.parametrize("readable", [False, True], ids=["deleted", "unwatched"])
def test_a_backlog_is_read_once_in_bounded_checks(cfg, store, readable):
    names = ids(1000)
    mail = {name: (STRANGER, {"INBOX"}) for name in names} if readable else {}
    gateway = Mailbox([labelled(name, "INBOX" if readable else "TRASH") for name in names], mail)

    batches, states = drain(cfg, store, gateway)

    assert [len(batch) for batch in batches] == [LIMIT] * 5
    assert [name for batch in batches for name in batch] == names
    assert states == ["pending"] * 4 + ["drained"]


@pytest.mark.parametrize(
    ("total", "sizes"),
    [(0, [0]), (1, [1]), (199, [199]), (200, [200]), (201, [200, 1]), (401, [200, 200, 1])],
)
def test_batch_sizes_at_the_limit(cfg, store, total, sizes):
    gateway = Mailbox([labelled(name, "INBOX") for name in ids(total)])

    batches, _states = drain(cfg, store, gateway)

    assert [len(batch) for batch in batches] == sizes


# B2


def _select_label(store):
    current = store.gmail_label_selector_set("gmail-default")
    store.add_gmail_label_selector(
        "gmail-default", TEST_MAILBOX_IDENTITY_KEY, "Label_1", "Invoices", current.revision
    )


@pytest.mark.parametrize(
    ("sender", "before", "gained"),
    [
        (WATCHED, set(), ("INBOX",)),
        (WATCHED, set(), ("SENT",)),
        (STRANGER, {"INBOX"}, ("Label_1",)),
        (STRANGER, {"INBOX"}, ("TRASH", "Label_1")),
    ],
)
def test_a_later_change_that_could_admit_is_read_again(
    cfg, store, monkeypatch, sender, before, gained
):
    _active_entitlement(monkeypatch)
    if "Label_1" in gained:
        _select_label(store)
    names = ids(LIMIT + 1)
    mail = {"message-0": (sender, before)}
    gateway = Mailbox([labelled(name, "INBOX") for name in names], mail)
    assert check(cfg, store, gateway)["discovered"] == 0
    assert gateway.take_reads() == names[:LIMIT]

    mail["message-0"] = (sender, before | set(gained))
    gateway.service.history.response["history"].append(labelled("message-0", *gained))
    result = check(cfg, store, gateway)

    assert sorted(gateway.take_reads()) == sorted(["message-0", names[-1]])
    assert result["discovered"] == 1
    assert store.recent(5)[0]["sender"] == sender


@pytest.mark.parametrize("later", [None, ("TRASH",), ("SPAM",), ("TRASH", "SPAM"), ("UNREAD",)])
def test_a_later_change_that_cannot_admit_is_not_read_again(cfg, store, later):
    names = ids(LIMIT + 1)
    gateway = Mailbox([labelled(name, "INBOX") for name in names])
    check(cfg, store, gateway)
    gateway.take_reads()
    if later:
        gateway.service.history.response["history"].append(labelled("message-0", *later))

    check(cfg, store, gateway)

    assert gateway.take_reads() == [names[-1]]


@pytest.mark.parametrize(
    "event",
    [
        {"messagesAdded": [{"message": {"id": "message-0", "labelIds": ["TRASH"]}}]},
        {"labelsAdded": [{"message": {"id": "message-0"}}]},
    ],
    ids=["added-again", "labels-not-stated"],
)
def test_an_event_that_does_not_rule_admission_out_is_read_again(event):
    events = [labelled(name, "INBOX") for name in ids(LIMIT + 1)] + [event]
    gateway = Mailbox(events)

    second = gateway.changes_since(gateway.changes_since("12345").cursor)

    assert second.revisit_ids == ("message-0",)


def test_an_event_already_seen_by_the_earlier_check_is_not_read_again():
    # message-0 repeats inside the first batch, before the position it saved.
    events = [labelled("message-0", "INBOX")] * 2 + [
        labelled(name, "INBOX") for name in ids(LIMIT, start=1)
    ]
    gateway = Mailbox(events)

    second = gateway.changes_since(gateway.changes_since("12345").cursor)

    assert second.message_ids == (f"message-{LIMIT}",)
    assert second.revisit_ids == ()


def test_a_stored_email_records_a_later_folder_without_a_read(cfg, store, monkeypatch):
    _active_entitlement(monkeypatch)
    names = ids(LIMIT + 1)
    gateway = Mailbox(
        [labelled(name, "INBOX") for name in names], {"message-0": (WATCHED, {"INBOX"})}
    )
    assert check(cfg, store, gateway)["discovered"] == 1
    gateway.take_reads()
    gateway.service.history.response["history"].append(labelled("message-0", "SENT"))

    check(cfg, store, gateway)

    assert gateway.take_reads() == [names[-1]]
    stored = store.recent(5)[0]["message_id"]
    assert store.message_locations(stored) == ["inbox", "sent"]


def _after_first_batch(revisits, new):
    """A saved position, then re-reads of its emails followed by new ones."""
    prefix = ids(LIMIT * 2)
    events = [labelled(name, "INBOX") for name in prefix]
    events += [labelled(name, "INBOX") for name in prefix[:revisits]]
    events += [labelled(name, "INBOX") for name in ids(new, start=len(prefix))]
    return events, _history_continuation_cursor("12345", prefix)


@pytest.mark.parametrize("revisits", [198, 199])
def test_new_emails_and_rereads_share_one_limit(revisits):
    events, cursor = _after_first_batch(revisits, new=2)

    changes = Mailbox(events).changes_since(cursor)

    assert len(changes.revisit_ids) == revisits
    assert len(changes.message_ids) == LIMIT - revisits
    assert changes.drained is (revisits == 198)


def test_repeated_changes_to_one_email_are_one_reread():
    events, cursor = _after_first_batch(LIMIT, new=0)
    events += [labelled("message-0", "INBOX")] * 2

    changes = Mailbox(events).changes_since(cursor)

    assert changes.drained is True
    assert changes.revisit_ids == tuple(ids(LIMIT))


@pytest.mark.parametrize("revisits", [LIMIT - 1, LIMIT, LIMIT + 1])
def test_rereads_after_the_last_new_email_share_the_limit(cfg, store, revisits):
    prefix = ids(LIMIT * 2)
    events = [labelled(name, "INBOX") for name in [*prefix, "new"]]
    events += [labelled(name, "INBOX") for name in prefix[:revisits]]
    store.set_state(
        _history_continuation_cursor("12345", prefix), datetime.now(UTC),
        mailbox_identity_key=TEST_MAILBOX_IDENTITY_KEY,
    )
    gateway = Mailbox(events)
    seen = Counter()

    for _ in range(4):
        result = check(cfg, store, gateway)
        reads = gateway.take_reads()
        assert len(reads) <= LIMIT
        seen.update(reads)
        if result["mailbox_poll_state"] == "drained" or result["stale_cursor_recovered"]:
            break

    assert seen["new"] >= 1
    if revisits <= LIMIT:
        assert result["mailbox_poll_state"] == "drained"
        assert set(prefix[:revisits]) <= set(seen)
    else:
        assert result["stale_cursor_recovered"] is True


@pytest.mark.parametrize(("revisits", "new"), [(LIMIT, 0), (LIMIT, 1), (LIMIT + 1, 1)])
def test_rereads_that_leave_no_room_for_progress_enter_recovery(cfg, store, revisits, new):
    events, cursor = _after_first_batch(revisits, new)
    store.set_state(
        cursor, datetime.now(UTC), mailbox_identity_key=TEST_MAILBOX_IDENTITY_KEY
    )
    gateway = Mailbox(events, {"found": (WATCHED, {"INBOX"})})
    gateway.recovery_pages = [["found"]]

    result = check(cfg, store, gateway)

    if new == 0:
        assert result["mailbox_poll_state"] == "drained"
        assert len(gateway.take_reads()) == LIMIT
        return
    assert result["stale_cursor_recovered"] is True
    assert gateway.take_reads() == ["found"]
    assert result["discovered"] == 1
    assert store.gmail_recovery_state("gmail-default") is None
    assert store.state(provider="gmail", account_id="gmail-default")[0] == "200"


# B3


def test_an_expired_position_recovers_from_before_the_unread_backlog(cfg, store):
    started = datetime.fromisoformat(store.state()[1])
    gateway = Mailbox(
        [labelled(name, "TRASH") for name in ids(LIMIT * 3)], {"missed": (WATCHED, {"INBOX"})}
    )
    for _ in range(2):
        assert check(cfg, store, gateway)["mailbox_poll_state"] == "pending"
    position, last_complete = store.state()
    assert '"returned":400' in position
    assert datetime.fromisoformat(last_complete) == started
    gateway.expired = True
    gateway.recovery_pages = [["missed"]]

    result = check(cfg, store, gateway)

    assert started - timedelta(minutes=6) <= gateway.recovery_starts[0] <= started
    assert result["discovered"] == 1


def test_a_drained_check_moves_the_recovery_start(cfg, store):
    before = datetime.now(UTC)

    check(cfg, store, Mailbox([labelled("message-0", "INBOX")]))

    assert datetime.fromisoformat(store.state()[1]) >= before


@pytest.mark.parametrize("drained", [False, True])
def test_the_sent_folder_follows_the_same_recovery_start(tmp_path, monkeypatch, drained):
    sent_cfg, sent_store, account_id, credential, identity, cursor = _imap_sent_scaffold(tmp_path)
    _active_entitlement(monkeypatch)

    class Sent(SentPollingGateway):
        def sent_changes_since(self, position):
            changes = super().sent_changes_since(position)
            following = f"eom-imap-v2:{credential}:77:9"
            return MailboxChanges(changes.message_ids, following, drained=drained)

    session = MailboxSession("imap", account_id, Sent(credential, identity, cursor))
    Watcher(sent_cfg, sent_store, session, FakeModel()).check()
    scope = {
        "provider": "imap", "account_id": account_id,
        "mailbox_identity_key": identity, "folder": "sent",
    }
    old = datetime.now(UTC) - timedelta(days=2)
    sent_store.set_folder_state(f"eom-imap-v2:{credential}:77:0", at=old, **scope)

    Watcher(sent_cfg, sent_store, session, FakeModel()).check()

    position, last_complete = sent_store.folder_state(**scope)
    assert position.endswith(":77:9")
    assert (datetime.fromisoformat(last_complete) > old) is drained


# B4 and throttling


def test_a_position_saved_by_the_earlier_version_continues(cfg, store):
    names = ids(2401)
    saved = _history_continuation_cursor("12345", names[:2200])
    store.set_state(
        saved, datetime.now(UTC), mailbox_identity_key=TEST_MAILBOX_IDENTITY_KEY
    )

    batches, states = drain(cfg, store, Mailbox([labelled(name, "TRASH") for name in names]))

    assert batches == [names[2200:2400], names[2400:]]
    assert states == ["pending", "drained"]


def test_a_refused_check_retries_the_same_batch_and_no_more(cfg, store):
    names = ids(LIMIT * 2)
    gateway = Mailbox([labelled(name, "TRASH") for name in names])
    check(cfg, store, gateway)
    gateway.take_reads()
    position = store.state()
    gateway.refuse_after = 50

    with pytest.raises(GmailError, match="403"):
        check(cfg, store, gateway)

    assert store.state() == position
    assert gateway.take_reads() == names[LIMIT : LIMIT + 50]
    gateway.refuse_after = None
    check(cfg, store, gateway)
    assert gateway.take_reads() == names[LIMIT:]

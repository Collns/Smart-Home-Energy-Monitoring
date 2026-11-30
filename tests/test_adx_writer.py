"""Unit tests for the ADX writer's local disk buffer (no Azure needed).

A fake ingest client stands in for Azure so we can switch it "down" and "up" and check
that no rows are lost or duplicated across an outage.
"""
import json
from datetime import datetime, timezone

import pytest

import adx_writer
from adx_writer import AdxWriter


class FakeClient:
    """Stands in for ManagedStreamingIngestClient."""

    def __init__(self):
        self.up = True
        self.received = {}          # table -> list of rows, in the order Azure got them
        self.calls = 0

    def ingest_from_stream(self, stream, ingestion_properties):
        self.calls += 1
        if not self.up:
            raise ConnectionError("Azure unreachable")
        rows = [json.loads(line) for line in stream.read().decode().splitlines()]
        self.received.setdefault(ingestion_properties.table, []).extend(rows)


def make_writer(tmp_path, monkeypatch, client=None):
    """AdxWriter without connecting to Azure or starting the background flush thread."""
    monkeypatch.setattr(adx_writer, "BUFFER_DIR", str(tmp_path))
    w = AdxWriter.__new__(AdxWriter)
    w.pending = {t: [] for t in adx_writer.MAPPINGS}
    w.lock = __import__("threading").Lock()
    w.client = client
    return w


def reading(seq):
    return {"ts": datetime(2026, 11, 30, 12, 0, seq % 60, tzinfo=timezone.utc),
            "device_id": "plug-fridge-01", "room": "kitchen", "appliance": "refrigerator",
            "seq": seq, "power_w": 150.0, "voltage_v": 120.0, "current_a": 1.25}


def buffered(tmp_path, table="PowerRaw"):
    path = tmp_path / f"buffer_{table}.jsonl"
    if not path.exists():
        return None
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def seqs(rows):
    return [r["seq"] for r in rows]


# --- ADX disabled: buffer file is the output --------------------------------------------

def test_disabled_appends_to_buffer_without_rereading(tmp_path, monkeypatch):
    w = make_writer(tmp_path, monkeypatch, client=None)
    w.write("PowerRaw", reading(1))
    w.flush()
    w.write("PowerRaw", reading(2))
    w.flush()
    w.flush()                                       # nothing new: nothing written
    assert seqs(buffered(tmp_path)) == [1, 2]       # each row exactly once


def test_datetime_written_as_iso_string(tmp_path, monkeypatch):
    w = make_writer(tmp_path, monkeypatch, client=None)
    w.write("PowerRaw", reading(1))
    w.flush()
    assert buffered(tmp_path)[0]["ts"] == "2026-11-30T12:00:01+00:00"


# --- ADX enabled ---------------------------------------------------------------------------

def test_azure_up_sends_rows_and_leaves_no_buffer(tmp_path, monkeypatch):
    fake = FakeClient()
    w = make_writer(tmp_path, monkeypatch, client=fake)
    for s in (1, 2, 3):
        w.write("PowerRaw", reading(s))
    w.flush()
    assert seqs(fake.received["PowerRaw"]) == [1, 2, 3]
    assert buffered(tmp_path) is None


def test_empty_flush_makes_no_call(tmp_path, monkeypatch):
    fake = FakeClient()
    w = make_writer(tmp_path, monkeypatch, client=fake)
    w.flush()
    assert fake.calls == 0


def test_outage_buffers_then_resends_everything_once_in_order(tmp_path, monkeypatch):
    fake = FakeClient()
    w = make_writer(tmp_path, monkeypatch, client=fake)

    w.write("PowerRaw", reading(1))
    w.flush()                                       # normal
    fake.up = False                                 # --- outage starts
    for s in range(2, 12):
        w.write("PowerRaw", reading(s))
        w.flush()                                   # every flush fails and retries backlog
        assert seqs(buffered(tmp_path)) == list(range(2, s + 1))   # grows, no duplicates
    fake.up = True                                  # --- Azure back
    w.write("PowerRaw", reading(12))
    w.flush()

    assert seqs(fake.received["PowerRaw"]) == list(range(1, 13))   # zero lost, zero dup, oldest first
    assert buffered(tmp_path) is None               # backlog cleared


def test_backlog_from_previous_run_is_sent_on_startup(tmp_path, monkeypatch):
    # processor crashed / restarted while Azure was down: the file is still on disk
    (tmp_path / "buffer_PowerRaw.jsonl").write_text(
        "\n".join(json.dumps({"seq": s}) for s in (1, 2)) + "\n")
    fake = FakeClient()
    w = make_writer(tmp_path, monkeypatch, client=fake)
    w.write("PowerRaw", reading(3))
    w.flush()
    assert seqs(fake.received["PowerRaw"]) == [1, 2, 3]
    assert buffered(tmp_path) is None


def test_tables_are_buffered_separately(tmp_path, monkeypatch):
    fake = FakeClient()
    fake.up = False
    w = make_writer(tmp_path, monkeypatch, client=fake)
    w.write("PowerRaw", reading(1))
    w.write("Alerts", {"ts": "2026-11-30T12:00:00Z", "appliance": "television",
                       "type": "threshold", "severity": "warning", "value": 300.0,
                       "message": "TV above 250 W for 5 min"})
    w.flush()
    assert seqs(buffered(tmp_path, "PowerRaw")) == [1]
    assert buffered(tmp_path, "Alerts")[0]["appliance"] == "television"

    fake.up = True
    w.flush()
    assert len(fake.received["PowerRaw"]) == 1 and len(fake.received["Alerts"]) == 1
    assert buffered(tmp_path, "PowerRaw") is None and buffered(tmp_path, "Alerts") is None


@pytest.mark.parametrize("table", list(adx_writer.MAPPINGS))
def test_ingest_uses_table_mapping(tmp_path, monkeypatch, table):
    captured = {}

    class Capture(FakeClient):
        def ingest_from_stream(self, stream, ingestion_properties):
            captured["props"] = ingestion_properties
            return super().ingest_from_stream(stream, ingestion_properties)

    w = make_writer(tmp_path, monkeypatch, client=Capture())
    w.write(table, {"seq": 1})
    w.flush()
    assert captured["props"].table == table
    assert captured["props"].ingestion_mapping_reference == adx_writer.MAPPINGS[table]

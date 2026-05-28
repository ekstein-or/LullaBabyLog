from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from agent.models import EditLastArgs, LogEventArgs, QueryLogArgs

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _validate_log(args: dict[str, object], *, now: datetime = NOW) -> LogEventArgs:
    return LogEventArgs.model_validate(args, context={"now": now})


def test_log_feed_amount_ok() -> None:
    args = _validate_log(
        {"type": "feed", "ts": NOW.isoformat(), "amount_ml": 130, "food": "formula"}
    )
    assert args.amount_ml == 130
    assert args.food == "formula"


def test_log_feed_breast_only_ok() -> None:
    args = _validate_log({"type": "feed", "ts": NOW.isoformat(), "food": "breast_left"})
    assert args.food == "breast_left"


def test_log_feed_requires_amount_or_food() -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "feed", "ts": NOW.isoformat()})


def test_log_diaper_requires_diaper_kind() -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "diaper", "ts": NOW.isoformat()})


def test_log_diaper_ok() -> None:
    args = _validate_log({"type": "diaper", "ts": NOW.isoformat(), "diaper": "wet"})
    assert args.diaper == "wet"


def test_log_diaper_invalid_kind_rejected() -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "diaper", "ts": NOW.isoformat(), "diaper": "explosive"})


def test_log_sleep_start_ok() -> None:
    _validate_log({"type": "sleep_start", "ts": NOW.isoformat()})


def test_log_weight_ok() -> None:
    args = _validate_log({"type": "weight", "ts": NOW.isoformat(), "weight_g": 4200})
    assert args.weight_g == 4200


def test_log_weight_requires_value() -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "weight", "ts": NOW.isoformat()})


def test_log_note_requires_text() -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "note", "ts": NOW.isoformat()})


@pytest.mark.parametrize("ml", [0, -1, -500, 2001, 99999])
def test_amount_ml_out_of_range(ml: float) -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "feed", "ts": NOW.isoformat(), "amount_ml": ml, "food": "formula"})


@pytest.mark.parametrize("grams", [0, -1, 30001, -200])
def test_weight_g_out_of_range(grams: float) -> None:
    with pytest.raises(ValidationError):
        _validate_log({"type": "weight", "ts": NOW.isoformat(), "weight_g": grams})


def test_ts_just_within_future_window_ok() -> None:
    in_5 = NOW + timedelta(seconds=300)
    _validate_log({"type": "feed", "ts": in_5.isoformat(), "amount_ml": 100})


def test_ts_too_far_future_rejected() -> None:
    too_far = NOW + timedelta(seconds=400)
    with pytest.raises(ValidationError):
        _validate_log({"type": "feed", "ts": too_far.isoformat(), "amount_ml": 100})


def test_ts_implausibly_old_rejected() -> None:
    ancient = datetime(1999, 12, 31, 23, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        _validate_log({"type": "feed", "ts": ancient.isoformat(), "amount_ml": 100})


def test_naive_ts_rejected() -> None:
    naive = NOW.replace(tzinfo=None)
    with pytest.raises(ValidationError):
        _validate_log({"type": "feed", "ts": naive.isoformat(), "amount_ml": 100})


def test_extra_field_rejected() -> None:
    with pytest.raises(ValidationError):
        _validate_log(
            {
                "type": "feed",
                "ts": NOW.isoformat(),
                "amount_ml": 100,
                "evil": "x",
            }
        )


def test_query_log_metric_required() -> None:
    with pytest.raises(ValidationError):
        QueryLogArgs.model_validate({})


def test_query_log_bad_metric_rejected() -> None:
    with pytest.raises(ValidationError):
        QueryLogArgs.model_validate({"metric": "drop_table"})


def test_query_log_ok() -> None:
    args = QueryLogArgs.model_validate({"metric": "feed_total"})
    assert args.metric == "feed_total"
    assert args.date is None


def test_edit_last_empty_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        EditLastArgs.model_validate({"fields": {}})


def test_edit_last_unknown_field_rejected() -> None:
    with pytest.raises(ValidationError):
        EditLastArgs.model_validate({"fields": {"id": 99}})


def test_edit_last_amount_out_of_range_rejected() -> None:
    with pytest.raises(ValidationError):
        EditLastArgs.model_validate({"fields": {"amount_ml": -1}})


def test_edit_last_diaper_invalid_rejected() -> None:
    with pytest.raises(ValidationError):
        EditLastArgs.model_validate({"fields": {"diaper": "explosive"}})


def test_edit_last_ok() -> None:
    args = EditLastArgs.model_validate({"type": "feed", "fields": {"amount_ml": 100}})
    assert args.fields == {"amount_ml": 100}


def test_edit_last_ts_naive_rejected() -> None:
    with pytest.raises(ValidationError):
        EditLastArgs.model_validate({"fields": {"ts": "2026-05-28T14:00:00"}})


def test_edit_last_ts_aware_ok() -> None:
    args = EditLastArgs.model_validate({"fields": {"ts": "2026-05-28T14:00:00+03:00"}})
    assert "ts" in args.fields

"""Read extraction from the real test database and mock only Google Sheets access."""

import json
from datetime import UTC, date, datetime
from sqlite3 import Connection
from uuid import uuid4

import litellm
import pytest
from pydantic import JsonValue
from pytest_mock import MockerFixture

from form.crud.session import SessionCRUD
from form.exceptions import FatalError, ProcessingError, UserInputError
from form.llm.llm import LLM
from form.llm.model import Name
from form.model.form import Form
from form.model.processing import Match, MatchNameRequest, MatchNameResponse
from form.model.session import Session, SessionStatus
from form.service.processing import ProcessingService
from form.service.session import SessionService
from form.settings import Settings


@pytest.fixture
def processing(
    settings: Settings, session_service: SessionService, llm
) -> ProcessingService:
    llm.query.return_value = MatchNameResponse(matches=[])
    return ProcessingService(settings, session_service, llm)


@pytest.fixture
def spreadsheet(mocker: MockerFixture):
    """Provide synthetic activity and family sheets at the external API boundary."""
    spreadsheet = mocker.patch(
        "form.service.processing.GoogleSpreadsheet"
    ).return_value.__enter__.return_value
    activity = mocker.Mock()
    activity.id = 42
    activity.get_all_values.return_value = [
        [
            "Datum",
            "Název akce",
            "Podtitul, téma",
            "Počet účastníků",
            "Počet dětí",
            "Lektor 2/zaměstnanec",
        ],
        ["VZOR", "Synthetic activity"],
        ["", ""],
    ]

    def member_sheet(title: str, sheet_id: int):
        members = mocker.Mock()
        members.id = sheet_id
        members.title = title
        members.row_count = 10
        members.col_count = 5
        members.get_all_values.return_value = [
            ["", "", "", "", "Aktivity"],
            ["", "", "", "", "Synthetic activity"],
            ["1", "Person Test", "", "", ""],
        ]
        return members

    members = member_sheet("Seznam unikátních rodin 1 - 6/2026 test", 43)
    second_half_members = member_sheet("Seznam unikátních rodin 7 - 12/2026 test", 44)
    spreadsheet.worksheets.return_value = [members, second_half_members]
    spreadsheet.worksheet.side_effect = {
        "Akce Oříšku": activity,
        members.title: members,
        second_half_members.title: second_half_members,
    }.__getitem__
    spreadsheet.fetch_sheet_metadata.return_value = {"sheets": []}
    return spreadsheet


@pytest.mark.anyio
async def test_process_loads_extraction_by_session_id(
    processing: ProcessingService,
    db_conn: Connection,
    form: Form,
    spreadsheet,
):
    """Processing reads the stored form instead of accepting caller-provided data."""
    form.static_fields.date.value = date(2026, 11, 9)
    session = Session(
        session_id=uuid4(),
        created_at=datetime.now(UTC),
        status=SessionStatus.REVIEWING,
        extracted_data=form.model_dump(mode="json"),
    )
    SessionCRUD().create(db_conn, session)

    await processing.process(session.session_id)

    spreadsheet.batch_update.assert_called_once()
    requests = spreadsheet.batch_update.call_args.args[0]["requests"]
    assert {
        "updateCells": {
            "start": {"sheetId": 42, "rowIndex": 2, "columnIndex": 0},
            "rows": [
                {
                    "values": [
                        {
                            "userEnteredValue": {
                                "numberValue": (
                                    date(2026, 11, 9) - date(1899, 12, 30)
                                ).days
                            },
                            "userEnteredFormat": {
                                "numberFormat": {"type": "DATE", "pattern": "d.m.yyyy"}
                            },
                        }
                    ]
                }
            ],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }
    } in requests


@pytest.mark.anyio
async def test_process_missing_session_rejects_before_google(
    processing: ProcessingService,
    mocker: MockerFixture,
):
    """A missing session cannot trigger a remote write."""
    connection = mocker.patch("form.service.processing.GoogleSpreadsheet")
    with pytest.raises(FatalError, match="Form processing failed"):
        await processing.process(uuid4())
    connection.assert_not_called()


@pytest.fixture
def review_session(db_conn: Connection, form: Form) -> Session:
    session = Session(
        session_id=uuid4(),
        created_at=datetime.now(UTC),
        status=SessionStatus.REVIEWING,
        extracted_data=form.model_dump(mode="json"),
    )
    SessionCRUD().create(db_conn, session)
    return session


@pytest.mark.anyio
async def test_processing_failure_cleans_session(
    processing: ProcessingService,
    session_service: SessionService,
    review_session: Session,
    db_conn: Connection,
    spreadsheet,
):
    """A failed remote write is not retried and removes the stored image and session."""
    error = RuntimeError("Synthetic processing failure")
    spreadsheet.batch_update.side_effect = error
    await session_service.save_image(review_session.session_id, b"stored-jpeg")
    with pytest.raises(FatalError, match="Form processing failed") as caught:
        await processing.process(review_session.session_id)
    assert caught.value.__cause__ is error
    spreadsheet.batch_update.assert_called_once()
    assert SessionCRUD().get(db_conn, review_session.session_id) is None
    with pytest.raises(FileNotFoundError):
        await session_service.load_image(review_session.session_id)


@pytest.mark.anyio
async def test_processing_input_error_preserves_reviewable_session(
    processing: ProcessingService,
    session_service: SessionService,
    review_session: Session,
    db_conn: Connection,
    spreadsheet,
):
    """A user error retains extracted data and the image, allowing processing to be retried."""
    await session_service.save_image(review_session.session_id, b"stored-jpeg")
    spreadsheet.batch_update.side_effect = UserInputError("Testovací chyba")
    with pytest.raises(UserInputError, match="Testovací chyba"):
        await processing.process(review_session.session_id)
    assert SessionCRUD().get(db_conn, review_session.session_id) == review_session
    assert await session_service.load_image(review_session.session_id) == b"stored-jpeg"
    spreadsheet.batch_update.side_effect = None
    await processing.process(review_session.session_id)
    stored = SessionCRUD().get(db_conn, review_session.session_id)
    assert stored is not None and stored.status == SessionStatus.FINISHED
    await session_service.delete(review_session.session_id)


@pytest.mark.parametrize("leading_name", [None, "Zzz Other"])
def test_write_members_updates_matched_name(
    processing: ProcessingService,
    form: Form,
    spreadsheet,
    llm,
    leading_name: str | None,
):
    """Use the matched spreadsheet spelling and update attendance without inserting a row."""
    person = Name(first_name="T.", surname="Persom")
    form.table_fields[0].name.value = person
    members = spreadsheet.worksheets.return_value[0]
    members.get_all_values.return_value[2][-1] = "2"
    if leading_name is not None:
        members.get_all_values.return_value.insert(2, ["1", leading_name])
    llm.query.return_value = MatchNameResponse(
        matches=[Match(new_name=person, existing_name="Person Test", confidence=81)]
    )

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    llm.query.assert_awaited_once_with(
        "form.service.processing.match_names",
        MatchNameRequest(
            new_names=[person],
            existing_names=["Person Test"]
            if leading_name is None
            else [leading_name, "Person Test"],
        ),
        MatchNameResponse,
    )
    assert all("insertDimension" not in request for request in requests)
    assert all("appendDimension" not in request for request in requests)
    row_index = 2 if leading_name is None else 3
    assert member_value(requests, row_index, 1) == {"stringValue": "Person Test"}
    assert member_value(requests, row_index, 4) == {"numberValue": 3}


def test_write_members_reuses_match_after_inserting_unmatched_name(
    processing: ProcessingService, form: Form, spreadsheet, llm
):
    """Only unmatched names insert rows; later matches use the shifted existing row."""
    matched = form.table_fields[0].model_copy(deep=True)
    person = Name(first_name="T.", surname="Person")
    matched.name.value = person
    form.table_fields[0].name.value = Name(first_name="New", surname="Aaa")
    form.table_fields.append(matched)
    llm.query.return_value = MatchNameResponse(
        matches=[
            Match(
                new_name=person,
                existing_name="Person Test",
                confidence=81,
            )
        ]
    )

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    insertions = [
        request["insertDimension"]
        for request in requests
        if "insertDimension" in request
    ]
    assert insertions == [
        {
            "range": {
                "sheetId": 43,
                "dimension": "ROWS",
                "startIndex": 2,
                "endIndex": 3,
            },
            "inheritFromBefore": True,
        }
    ]
    assert member_value(requests, 2, 1) == {"stringValue": "Aaa New"}
    assert member_value(requests, 3, 1) == {"stringValue": "Person Test"}
    assert member_value(requests, 3, 4) == {"numberValue": 1}


@pytest.mark.parametrize("invalid_part", ["new_name", "existing_name"])
def test_write_members_rejects_names_outside_match_request(
    processing: ProcessingService,
    form: Form,
    spreadsheet,
    llm,
    invalid_part: str,
):
    """An invented input or spreadsheet name cannot be used to prepare a remote write."""
    person = form.table_fields[0].name.value
    assert person is not None
    llm.query.return_value = MatchNameResponse(
        matches=[
            Match(
                new_name=Name(first_name="Other", surname="Person")
                if invalid_part == "new_name"
                else person,
                existing_name="Unknown Person"
                if invalid_part == "existing_name"
                else "Person Test",
                confidence=100,
            )
        ]
    )

    with pytest.raises(ProcessingError, match="outside the request"):
        processing.write_members(form, "Synthetic activity", spreadsheet)

    spreadsheet.batch_update.assert_not_called()


def test_write_members_skips_empty_names_in_match_request(
    processing: ProcessingService, form: Form, spreadsheet, llm
):
    """Exclude empty names and blank spreadsheet cells from the matching request."""
    empty = form.table_fields[0].model_copy(deep=True)
    empty.name.value = Name(first_name=" ", surname=None)
    missing = empty.model_copy(deep=True)
    missing.name.value = None
    form.table_fields.extend([empty, missing])
    spreadsheet.worksheets.return_value[0].get_all_values.return_value.append(
        ["2", " "]
    )

    processing.write_members(form, "Synthetic activity", spreadsheet)

    request = llm.query.call_args.args[1]
    assert request.new_names == [Name(first_name="Test", surname="Person")]
    assert request.existing_names == ["Person Test"]


def member_value(requests: list[dict], row: int, column: int) -> JsonValue:
    """Read a cell value from the Google Sheets requests sent at the external boundary."""
    return next(
        request["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]
        for request in requests
        if "updateCells" in request
        and request["updateCells"]["start"]["rowIndex"] == row
        and request["updateCells"]["start"]["columnIndex"] == column
    )


def test_processing_matches_names_with_structured_llm_response(
    settings: Settings,
    session_service: SessionService,
    form: Form,
    spreadsheet,
    mocker: MockerFixture,
):
    """The actual query serializes the name request and validates the JSON match list."""
    completion = mocker.patch(
        "form.llm.llm.litellm.acompletion",
        return_value=litellm.ModelResponse(
            choices=[
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "matches": [
                                    {
                                        "new_name": {
                                            "first_name": "Test",
                                            "surname": "Person",
                                        },
                                        "existing_name": "Person Test",
                                        "confidence": 100,
                                    }
                                ]
                            }
                        ),
                    }
                }
            ]
        ),
    )
    processing = ProcessingService(settings, session_service, LLM(settings))

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    input_data = completion.call_args.kwargs["messages"][1]["content"][0]["text"]
    assert json.loads(input_data) == {
        "new_names": [{"first_name": "Test", "surname": "Person"}],
        "existing_names": ["Person Test"],
    }
    assert completion.call_args.kwargs["response_format"] is MatchNameResponse
    assert all("insertDimension" not in request for request in requests)
    assert member_value(requests, 2, 1) == {"stringValue": "Person Test"}


def test_write_members_inserts_exact_name_without_response_match(
    processing: ProcessingService, form: Form, spreadsheet, llm
):
    """An exact spreadsheet spelling still inserts when the response has no match."""
    llm.query.return_value = MatchNameResponse(matches=[])
    spreadsheet.worksheets.return_value[0].get_all_values.return_value[2][-1] = "2"

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    assert any("insertDimension" in request for request in requests)
    assert member_value(requests, 3, 1) == {"stringValue": "Person Test"}
    assert member_value(requests, 3, 4) == {"numberValue": 1}


@pytest.mark.parametrize("same_target", [False, True])
def test_write_members_rejects_duplicate_response_names(
    processing: ProcessingService, form: Form, spreadsheet, llm, same_target: bool
):
    """Reject duplicate input-name matches instead of arbitrarily choosing the first."""
    person = form.table_fields[0].name.value
    assert person is not None
    spreadsheet.worksheets.return_value[0].get_all_values.return_value.append(
        ["2", "Person Other", "", "", ""]
    )
    llm.query.return_value = MatchNameResponse(
        matches=[
            Match(new_name=person, existing_name="Person Test", confidence=100),
            Match(
                new_name=person.model_copy(),
                existing_name="Person Test" if same_target else "Person Other",
                confidence=80,
            ),
        ]
    )

    with pytest.raises(ProcessingError, match="multiple matches for one name"):
        processing.write_members(form, "Synthetic activity", spreadsheet)

    spreadsheet.fetch_sheet_metadata.assert_not_called()
    spreadsheet.batch_update.assert_not_called()


def test_write_members_updates_original_match_after_identical_unmatched_insertion(
    processing: ProcessingService, form: Form, spreadsheet, llm
):
    """An inserted identical spelling must not divert a later match from its original row."""
    person = Name(first_name="T.", surname="Person")
    matched = form.table_fields[0].model_copy(deep=True)
    matched.name.value = person
    form.table_fields.append(matched)
    members = spreadsheet.worksheets.return_value[0]
    members.get_all_values.return_value[2][-1] = "2"
    members.get_all_values.return_value.insert(2, ["1", "Zzz Other"])
    llm.query.return_value = MatchNameResponse(
        matches=[Match(new_name=person, existing_name="Person Test", confidence=100)]
    )

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    assert sum("insertDimension" in request for request in requests) == 1
    assert member_value(requests, 2, 1) == {"stringValue": "Person Test"}
    assert member_value(requests, 2, 4) == {"numberValue": 1}
    assert member_value(requests, 4, 1) == {"stringValue": "Person Test"}
    assert member_value(requests, 4, 4) == {"numberValue": 3}


@pytest.mark.parametrize("confidence,matched", [(80, False), (81, True)])
def test_write_members_accepts_only_matches_above_confidence_threshold(
    processing: ProcessingService,
    form: Form,
    spreadsheet,
    llm,
    confidence: int,
    matched: bool,
):
    """An accepted match updates the canonical row; confidence 80 inserts instead."""
    person = Name(first_name="T.", surname="Aaa")
    form.table_fields[0].name.value = person
    llm.query.return_value = MatchNameResponse(
        matches=[
            Match(new_name=person, existing_name="Person Test", confidence=confidence)
        ]
    )

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    assert any("insertDimension" in request for request in requests) is not matched
    assert member_value(requests, 2, 1) == {
        "stringValue": "Person Test" if matched else "Aaa T."
    }


@pytest.mark.parametrize("surname,row_index", [("Aaa", 2), ("Černý", 3), ("Žák", 4)])
def test_write_members_inserts_new_names_in_czech_alphabetical_order(
    processing: ProcessingService,
    form: Form,
    spreadsheet,
    surname: str,
    row_index: int,
):
    """Insert before, between, or after existing names using Czech alphabetical order."""
    form.table_fields[0].name.value = Name(first_name="Test", surname=surname)
    members = spreadsheet.worksheets.return_value[0]
    members.get_all_values.return_value[2:] = [
        ["1", "Adam Test", "", "", ""],
        ["2", "Novák Test", "", "", ""],
    ]

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    insertion = next(
        request["insertDimension"]
        for request in requests
        if "insertDimension" in request
    )
    assert insertion == {
        "range": {
            "sheetId": 43,
            "dimension": "ROWS",
            "startIndex": row_index,
            "endIndex": row_index + 1,
        },
        "inheritFromBefore": True,
    }
    assert member_value(requests, row_index, 1) == {"stringValue": f"{surname} Test"}


def test_write_members_appends_when_new_name_reaches_grid_boundary(
    processing: ProcessingService, form: Form, spreadsheet
):
    """Grow a full grid before writing a name sorted after its last existing member."""
    form.table_fields[0].name.value = Name(first_name="Test", surname="Zzz")
    members = spreadsheet.worksheets.return_value[0]
    members.row_count = len(members.get_all_values.return_value)

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    assert {
        "appendDimension": {"sheetId": 43, "dimension": "ROWS", "length": 1}
    } in requests
    assert all("insertDimension" not in request for request in requests)
    assert member_value(requests, 3, 1) == {"stringValue": "Zzz Test"}


def test_write_members_reports_missing_member_start(
    processing: ProcessingService, form: Form, spreadsheet, llm
):
    """A missing member marker produces a processing error before looking up matches."""
    spreadsheet.worksheets.return_value[0].get_all_values.return_value[2][0] = ""

    with pytest.raises(ProcessingError, match="začátek seznamu členů"):
        processing.write_members(form, "Synthetic activity", spreadsheet)

    llm.query.assert_not_awaited()


@pytest.mark.parametrize(
    "activity_date,expected_title",
    [
        (date(2026, 6, 30), "Seznam unikátních rodin 1 - 6/2026"),
        (date(2026, 7, 1), "Seznam unikátních rodin 7 - 12/2026 test"),
        (date(2026, 12, 31), "Seznam unikátních rodin 7 - 12/2026 test"),
        (date(2027, 1, 1), "Seznam unikátních rodin 1 - 6/2027 test"),
    ],
)
def test_get_member_sheet_selects_activity_period(
    mocker: MockerFixture, activity_date: date, expected_title: str
):
    """Select the activity's half-year and year while accepting worksheet suffixes."""
    spreadsheet = mocker.Mock()
    sheets = [
        mocker.Mock(title=title)
        for title in [
            "Seznam unikátních rodin test",
            "Seznam unikátních rodin 1 - 6/2025",
            "Seznam unikátních rodin 1 - 6/2026",
            "Seznam unikátních rodin 7 - 12/2026 test",
            "Seznam unikátních rodin 1 - 6/2027 test",
        ]
    ]
    spreadsheet.worksheets.return_value = sheets

    worksheet = ProcessingService.get_member_sheet(spreadsheet, activity_date)

    assert worksheet is next(sheet for sheet in sheets if sheet.title == expected_title)


def test_get_member_sheet_rejects_other_periods(mocker: MockerFixture):
    """Do not fall back to another half-year, another year, or a generic family sheet."""
    spreadsheet = mocker.Mock()
    spreadsheet.worksheets.return_value = [
        mocker.Mock(title="Seznam unikátních rodin 1 - 6/2026"),
        mocker.Mock(title="Seznam unikátních rodin 7 - 12/2025"),
        mocker.Mock(title="Seznam unikátních rodin test"),
    ]

    with pytest.raises(ProcessingError, match="Seznam unikátních rodin 7 - 12/2026"):
        ProcessingService.get_member_sheet(spreadsheet, date(2026, 7, 1))


@pytest.mark.parametrize(
    "activity_date,sheet_id", [(date(2026, 6, 30), 43), (date(2026, 7, 1), 44)]
)
def test_write_members_targets_activity_period(
    processing: ProcessingService,
    form: Form,
    spreadsheet,
    activity_date: date,
    sheet_id: int,
):
    """Prepare member updates against the selected period rather than the first family sheet."""
    form.static_fields.date.value = activity_date

    requests = processing.write_members(form, "Synthetic activity", spreadsheet)

    update = next(
        request["updateCells"] for request in requests if "updateCells" in request
    )
    assert isinstance(update, dict)
    start = update["start"]
    assert isinstance(start, dict)
    assert start["sheetId"] == sheet_id
    selected = next(
        sheet for sheet in spreadsheet.worksheets.return_value if sheet.id == sheet_id
    )
    spreadsheet.worksheet.assert_called_once_with(selected.title)

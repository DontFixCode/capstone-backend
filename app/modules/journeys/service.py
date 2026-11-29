"""이동 시작·조회·수동 입력·위치 반영·기록 삭제의 업무 규칙.

- 시작: 검색 소유권·유효기간·후보의 검색 소속과 시작 방식(routing.views.start_mode)을 확인한다. 순위 후보는 ranked,
  자료 부족으로 순위가 없는 후보는 data_limited로 시작하고(시간·확률은 null과 사유), 기준 ETA상 연결 불가·실행 불가가
  확인된 후보는 CANDIDATE_NOT_STARTABLE(409)이다. 사용자당 활성 이동 1개는 DB 부분 UNIQUE와 같은 트랜잭션으로 보장한다. 선택 스냅샷(구간·승하차 위치·형상·차량 계획·
  목적지)을 저장하고 최초 재평가를 바로 예약하며, 환승별 예측을 evaluation_snapshot 이벤트로 결과 전에 고정한다.
- 입력: 세션 행을 잠그고 Idempotency-Key 중복을 먼저 검사한다(같은 입력은 기존 결과, 다른 입력은 409). 이어서 stateVersion·
  종료 여부·전이를 확인하고 이벤트 저장·상태 전이·버전 증가·재평가 예약(또는 종료 시 해제)을 한 트랜잭션에서 처리한다.
- 이동 중 재탐색: 버스 놓침(missed_bus)은 최근 위치(없으면 놓친 정류소)에서, 목적지 변경(destination_changed)은 최근 위치에서
  (탑승 중이면 계획 하차 정류소에서 하차 예상 시각 기준으로, 하차를 확인하면 그 정류소에서 다시) 새 검색을 접수하고 선택
  스냅샷에 reroute_* 값을 남긴다. 검색은 워커가 실행하고 제안은 workflows.guidance가 만든다. 놓친 뒤 원래 경로의 버스에 타면
  그 재탐색을 지우고, 대안을 수락하면 재탐색·목적지 변경 표시를 모두 지운다.
- 환승 결과(transfer_result)·결과 수정(correction): 이동 상태를 바꾸지 않는 기록이라 상태 버전을 올리거나 재평가를 예약하지
  않으며 종료된 이동에서도 받는다. 결과는 이 이동에서 결과 전에 고정한 evaluation_snapshot의 snapshotKey·선택 버전·환승 순번과
  일치해야 하고, 발생 시각·환승 도달 여부·실제 이용 연결을 확인한다. 한 환승의 결과는 1건이며, 바꾸려면 가장 최근 응답을
  supersedesEventId로 가리키는 correction을 보낸다(원본은 수정·삭제하지 않음). 사용자 결과는 공공 관측·transfer_samples를 바꾸지 않는다.
- 위치: 관측 시각이 더 새로울 때만 반영하고 수신 시각을 따로 기록한다. 위치가 없거나 오래됐던 상태에서 새 위치가 오면
  즉시 재평가를 예약한다.
- 기록 삭제: 종료된 본인 이동만 지운다(활성은 409). 이벤트·이 이동의 재평가 검색과 후보, 다른 이동이 참조하지 않는 시작 검색과
  후보를 한 트랜잭션에서 정리하고 공통 관측·비식별 표본·다른 사용자 자료는 건드리지 않는다. 계정 탈퇴(소프트 삭제)와 다르다.
- 탈퇴 계정: 개인 기록을 바꾸는 트랜잭션은 같은 트랜잭션에서 profiles 행을 FOR SHARE로 잠가 탈퇴 여부를 다시 확인한다.
  탈퇴 접수(FOR UPDATE)와 순서가 정해져 접수 직후 새 이동 시작·입력이 끼어들지 않는다(잠금 순서 profiles → journeys).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from pydantic import ValidationError
from psycopg.types.json import Jsonb

from app.core.config import Settings
from app.db.session import Database
from app.modules.evaluation import user_results
from app.modules.journeys import repository
from app.modules.journeys import state as journey_state
from app.modules.journeys.schemas import (MOVEMENT_CORRECTION_FIELDS, PAYLOADS, RESULT_CORRECTION_FIELDS, EventBody,
                                          LocationBody)
from app.modules.routing import repository as search_repository
from app.modules.routing import views as route_views
from app.modules.transit import repository as transit_repository
from app.modules.users import repository as profile_repository
from app.workflows.guidance import evaluation_snapshots
from app.workflows import search as search_flow

PAGE_SIZE = 20
ACCOUNT_DELETED_CANCEL_KEY = "system:account_deleted"
ACCOUNT_DELETED_REASON = "account_deleted"


class JourneyError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _require_writable_profile(conn: psycopg.Connection, user_id: UUID) -> None:
    """같은 트랜잭션에서 탈퇴 여부를 다시 확인하고 탈퇴 접수와 순서를 맞춘다(profiles FOR SHARE).

    인증 의존성의 확인과 이 트랜잭션 사이에 탈퇴가 커밋돼도 개인 기록을 바꾸지 않는다. 프로필이 없으면 이 사용자의 이동도 없다.
    """
    profile = profile_repository.get_profile(conn, user_id, for_share=True)
    if profile is not None and profile["deleted_at"] is not None:
        raise JourneyError(403, "ACCOUNT_DELETED", "탈퇴 처리된 계정입니다.")


def _queue_reroute(db: Database, user_id: UUID, snapshot: dict[str, Any], *, kind: str,
                   origin: search_flow.PlaceInput, origin_basis: str, now: datetime, settings: Settings | None,
                   start_at: datetime | None = None) -> dict[str, Any]:
    """현재 목적지로 가는 새 검색을 접수하고 선택 스냅샷에 재탐색 값을 남긴다(계산은 워커, 안내는 workflows.guidance).

    origin_basis는 출발점의 근거다: current_location(최근 위치) / missed_stop(놓친 승차 정류소) / waiting_stop(기다리던
    승차 정류소) / planned_alight_stop(탑승 중인 구간의 계획 하차 정류소) / alight_stop(실제 하차 정류소).
    start_at은 그 출발점에서 걷기 시작할 수 있는 시각(탑승 중이면 하차 예상 시각, 생략하면 지금)이다.
    접수하지 못하면 이전 재탐색 검색을 지우고 사유만 남긴다.
    """
    cleared = journey_state.clear_reroute(snapshot)
    base = {**cleared, "reroute_kind": kind, "reroute_requested_at": now.isoformat(),
            "reroute_origin": {"basis": origin_basis, "lat": origin.lat, "lon": origin.lon}}
    if settings is None:
        return {**base, "reroute_status": "search_unavailable", "reroute_reason": "search_settings_unavailable"}
    try:
        config = search_flow.load_search_config(settings)
        destination = snapshot["destination"]
        request = search_flow.SearchRequest(
            origin,
            search_flow.PlaceInput(destination["lat"], destination["lon"], name=destination.get("name"),
                                   address=destination.get("address"), provider=destination.get("provider"),
                                   external_id=destination.get("external_id")),
            start_at=start_at or now, source=search_flow.SOURCE_APP)
        accepted = search_flow.accept_app_search(db, config, user_id, request, now=now)
        return {**base, "reroute_search_id": str(accepted["search_id"]), "reroute_status": "queued",
                "reroute_reason": None}
    except (search_flow.SearchConfigError, search_flow.StaticDataUnavailable):
        return {**base, "reroute_status": "search_unavailable", "reroute_reason": "route_search_unavailable"}


def _fresh_location(journey: dict[str, Any], now: datetime, settings: Settings | None) -> search_flow.PlaceInput | None:
    """최근에 받은 사용자 위치. 없거나 오래됐으면 None(안내의 위치 최신성 기준과 같은 값으로 판단한다)."""
    if settings is None or journey.get("location_lat") is None or journey.get("location_lon") is None:
        return None
    try:
        config = search_flow.load_search_config(settings)
    except search_flow.SearchConfigError:
        return None
    max_age = settings.journey_location_max_age_seconds or config.evaluation_policy.max_data_age_seconds
    observed = journey.get("location_observed_at")
    if observed is None or (now - observed).total_seconds() > max_age:
        return None
    return search_flow.PlaceInput(journey["location_lat"], journey["location_lon"])


def _stop_place(point: dict[str, Any] | None) -> search_flow.PlaceInput | None:
    """구간의 승차·하차 지점(또는 정류소 행)을 검색 출발점으로. 좌표가 없으면 None."""
    point = point or {}
    if point.get("lat") is None or point.get("lon") is None:
        return None
    return search_flow.PlaceInput(point["lat"], point["lon"], name=point.get("name"))


def _expected_alight_at(journey: dict[str, Any], leg: dict[str, Any], now: datetime) -> datetime | None:
    """탑승 중인 구간의 하차 예상 시각: 현재 상태로 계산한 안내의 하차 ETA, 없으면 선택 당시 계획 차량의 하차 ETA.

    이미 지난 값은 쓰지 않는다. 둘 다 없으면 None(재탐색은 지금을 기준으로 접수하고 안내가 시각 없이 미리 보여 준다).
    """
    guidance = journey.get("guidance") or {}
    onboard = guidance.get("onboard") or {}
    values = []
    if guidance.get("base_state_version") == journey["state_version"] and onboard.get("leg_index") == leg["leg_index"]:
        values.append((onboard.get("alight_eta") or {}).get("predicted_arrival_at"))
    values.append((leg.get("alight_eta") or {}).get("predicted_arrival_at"))
    for value in values:
        try:
            at = datetime.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            at = None
        if at is not None and at.tzinfo is not None and at > now:
            return at
    return None


def _queue_from_planned_alight(db: Database, user_id: UUID, journey: dict[str, Any], snapshot: dict[str, Any],
                               leg: dict[str, Any], *, now: datetime, settings: Settings | None) -> dict[str, Any]:
    """탑승 중 목적지가 바뀐 경우: 타고 있는 구간은 유지하고, 계획 하차 정류소에서 하차 예상 시각에 출발하는 경로를 미리 찾는다.

    제안은 하차 확인 전까지 미리보기이며(수락은 하차 뒤), 하차를 확인하면 실제 하차 정류소·그 시각으로 다시 검색한다.
    """
    origin = _stop_place(leg.get("alight"))
    if origin is None:
        return {**journey_state.clear_reroute(snapshot), "reroute_kind": journey_state.REROUTE_DESTINATION,
                "reroute_status": "deferred_until_alight",
                "reroute_reason": "confirmed_onboard_segment_fixed_until_alight"}
    return _queue_reroute(db, user_id, snapshot, kind=journey_state.REROUTE_DESTINATION, origin=origin,
                          origin_basis="planned_alight_stop", now=now, settings=settings,
                          start_at=_expected_alight_at(journey, leg, now))


# ---------------------------------------------------------------- 시작

def start_journey(db: Database, user_id: UUID, search_id: UUID, candidate_id: UUID, *, now: datetime) -> dict:
    with db.transaction() as conn:
        _require_writable_profile(conn, user_id)
        search = search_repository.read_user_search(conn, search_id, user_id, for_share=True)
        if search is None:
            raise JourneyError(404, "NOT_FOUND", "검색이 없거나 요청 사용자 소유가 아닙니다.")
        candidate = search_repository.read_candidate(conn, candidate_id)
        if candidate is None or candidate["search_id"] != search_id:
            raise JourneyError(404, "NOT_FOUND", "후보가 없거나 이 검색에 속하지 않습니다.")
        mode, reason = route_views.start_mode(search, candidate, now)
        if mode is None:
            messages = {"SEARCH_NOT_READY": "검색을 계산하는 중입니다.", "SEARCH_FAILED": "실패한 검색입니다.",
                        "SEARCH_EXPIRED": "검색 결과의 유효기간이 지났습니다. 다시 검색하세요.",
                        "CANDIDATE_NOT_STARTABLE": "기준 ETA상 연결할 수 없거나 실행 불가가 확인된 후보는 안내를 "
                                                   "시작할 수 없습니다."}
            details = None
            if reason == "CANDIDATE_NOT_STARTABLE":
                details = {"connectionStatus": (candidate["evaluation"] or {}).get("connection_status")}
            raise JourneyError(409, reason, messages[reason], details=details)
        legs = candidate["legs"] or []
        try:
            progress = journey_state.initial_progress(legs)
        except journey_state.TransitionError as exc:
            raise JourneyError(exc.status_code, exc.code, exc.message) from None
        info = search.get("place_info") or {}

        def place(kind: str, lat: float, lon: float) -> dict[str, Any]:
            p = info.get(kind) or {}
            return {"lat": lat, "lon": lon, "name": p.get("name"), "address": p.get("address"),
                    "provider": p.get("provider"), "external_id": p.get("external_id")}

        snapshot = {
            "candidate_id": str(candidate["id"]), "search_id": str(search_id),
            "static_route_key": candidate["static_route_key"], "option_key": candidate["option_key"],
            "selection_version": 1, "legs": legs, "evaluation": candidate["evaluation"],
            "boarding_count": candidate["boarding_count"], "walking_seconds": candidate["walking_seconds"],
            "nominal_total_seconds": candidate["nominal_total_seconds"],
            "expected_total_seconds": candidate["expected_total_seconds"],
            "journey_probability": None if candidate["journey_probability"] is None
            else float(candidate["journey_probability"]),
            "time_status": candidate["time_status"], "nominally_feasible": candidate["nominally_feasible"],
            "ranking_mode": candidate["ranking_mode"], "rank_no": candidate["rank_no"],
            "start_mode": mode, "start_limit_reasons": route_views.start_limit_reasons(candidate),
            "evaluated_at": _iso(candidate["evaluated_at"]),
            "origin": place("origin", search["origin_lat"], search["origin_lon"]),
            "destination": place("destination", search["destination_lat"], search["destination_lon"]),
            "search_start_at": _iso(search["start_at"]), "static_version": str(search["static_version"]),
            "config_version": search["config_version"], "selected_at": _iso(now),
            # 활성 세션은 최초 검색이 만료된 뒤에도 대안 후보의 조회 대상을 유지한다.
            "alternative_targets": (search.get("summary") or {}).get("realtime_targets") or {},
        }
        conn.execute("SAVEPOINT start_journey")
        try:
            journey_id = repository.insert_journey(
                conn, user_id=user_id, search_id=search_id, candidate_id=candidate_id, snapshot=snapshot,
                movement_state=journey_state.initial_movement(legs), progress=progress, now=now)
        except psycopg.errors.UniqueViolation:
            conn.execute("ROLLBACK TO SAVEPOINT start_journey")
            active = repository.active_journey_id(conn, user_id)
            raise JourneyError(409, "ACTIVE_JOURNEY_EXISTS", "이미 진행 중인 이동이 있습니다.",
                               details={"activeJourneyId": str(active) if active else None}) from None
        # 사용자 결과를 알기 전에 비교 대상 예측(환승별)을 고정한다. 같은 키는 다시 만들거나 덮어쓰지 않는다.
        for key, payload in evaluation_snapshots(journey_id, candidate, selection_version=1,
                                                 config_version=search["config_version"], fixed_at=now):
            repository.insert_event(conn, journey_id=journey_id, idempotency_key=key,
                                    event_type="evaluation_snapshot", source="system", occurred_at=None,
                                    received_at=now, state_version_after=1, payload=payload, skip_existing=True)
        journey = repository.get_journey(conn, journey_id, user_id)
        journey["transfer_rows"] = transfer_rows(conn, journey)
        return journey


# ---------------------------------------------------------------- 조회

def _encode_cursor(row: dict[str, Any]) -> str:
    raw = json.dumps([row["started_at"].isoformat(), str(row["id"])])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        started, jid = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return datetime.fromisoformat(started), UUID(jid)
    except (ValueError, TypeError, json.JSONDecodeError):
        raise JourneyError(422, "INVALID_CURSOR", "cursor 형식이 잘못됐습니다.") from None


def list_user_journeys(db: Database, user_id: UUID, *, status: str | None,
                       cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
    before = _decode_cursor(cursor) if cursor else None
    with db.transaction() as conn:
        rows = repository.list_journeys(conn, user_id, status=status, before=before, limit=PAGE_SIZE + 1)
    more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    return rows, (_encode_cursor(rows[-1]) if more and rows else None)


def get_user_journey(db: Database, user_id: UUID, journey_id: UUID) -> dict[str, Any]:
    with db.transaction() as conn:
        row = repository.get_journey(conn, journey_id, user_id)
        if row is None:
            raise JourneyError(404, "NOT_FOUND", "이동이 없거나 요청 사용자 소유가 아닙니다.")
        row["transfer_rows"] = transfer_rows(conn, row)
    return row


def transfer_rows(conn: psycopg.Connection, journey: dict[str, Any]) -> list[dict[str, Any]]:
    """고정 예측(환승별)과 그 유효 사용자 결과. 상세 응답의 transferResults 재료."""
    snapshots = [e for e in repository.events(conn, journey["id"], "evaluation_snapshot") if e["source"] == "system"]
    effective = user_results.resolve(repository.result_events(conn, journey["id"]))
    return [{"snapshot": e["payload"], "fixed_at": e["received_at"],
             "effective": effective.get(e["payload"].get("snapshot_key"))} for e in snapshots]


# ---------------------------------------------------------------- 입력

def request_fingerprint(body: EventBody) -> tuple[dict[str, Any], str]:
    canonical = {"eventType": body.eventType, "stateVersion": body.stateVersion,
                 "occurredAt": body.occurredAt.isoformat() if body.occurredAt else None, "payload": body.payload}
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return canonical, hashlib.sha256(text.encode()).hexdigest()


def record_event(db: Database, user_id: UUID, journey_id: UUID, idempotency_key: str, body: EventBody, *,
                 now: datetime, clock_skew_seconds: float = 60.0,
                 settings: Settings | None = None) -> dict[str, Any]:
    canonical, fingerprint = request_fingerprint(body)
    with db.transaction() as conn:
        _require_writable_profile(conn, user_id)
        journey = repository.get_journey(conn, journey_id, user_id, for_update=True)
        if journey is None:
            raise JourneyError(404, "NOT_FOUND", "이동이 없거나 요청 사용자 소유가 아닙니다.")
        existing = repository.find_event(conn, journey_id, idempotency_key)
        if existing is not None:
            if existing["source"] == "manual" and existing["payload"].get("request_hash") == fingerprint:
                return {"event_id": existing["id"], "state_version_after": existing["state_version_after"],
                        "replayed": True}
            raise JourneyError(409, "IDEMPOTENCY_KEY_REUSED", "같은 Idempotency-Key가 다른 입력에 이미 사용됐습니다.")
        if body.eventType in journey_state.DEFERRED_EVENTS:
            raise JourneyError(422, "UNSUPPORTED_EVENT_TYPE", f"{body.eventType}은 "
                               f"{journey_state.DEFERRED_EVENTS[body.eventType]} 범위라 아직 받지 않습니다.")
        model = PAYLOADS[body.eventType]
        try:
            payload = model.model_validate(body.payload).model_dump(exclude_unset=True)
        except ValidationError as exc:
            raise JourneyError(422, "INVALID_PAYLOAD", "payload 형식이 잘못됐습니다.",
                               details=[{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]) from None
        if body.stateVersion != journey["state_version"]:
            raise JourneyError(409, "STATE_VERSION_CONFLICT", "앱이 확인한 상태 버전이 현재와 다릅니다.",
                               details={"currentStateVersion": journey["state_version"]})
        request = {"canonical": canonical, "fingerprint": fingerprint, "key": idempotency_key, "body": body,
                   "now": now, "skew": clock_skew_seconds}
        if body.eventType == "transfer_result":
            return _record_transfer_result(conn, journey, payload, request)
        if body.eventType == "correction":
            target = repository.get_event(conn, journey_id, int(payload["supersedesEventId"]))
            if target is not None and _is_result_event(target):
                return _record_result_correction(conn, journey, target, payload, request)
            if target is not None and target["event_type"] in ("board", "alight") and \
                    any(k in payload for k in RESULT_CORRECTION_FIELDS):
                raise JourneyError(422, "INVALID_CORRECTION", "result·actualConnection은 환승 결과 수정에만 쓸 수 있습니다.")
        resolved = _resolve_references(conn, journey_id, body.eventType, payload)
        if body.eventType == "missed_bus":
            guided = _guided_boarding(journey, payload.get("legIndex"))
            if guided is not None:
                resolved["guided"] = guided
        legs = (journey["selected_snapshot"] or {}).get("legs") or []
        proposed_snapshot = journey.get("proposed_snapshot") or {}
        if body.eventType in ("route_accepted", "route_rejected"):
            if (not proposed_snapshot or payload.get("proposalVersion") != proposed_snapshot.get("proposal_version")
                    or proposed_snapshot.get("base_state_version") != journey["state_version"]
                    or str(journey.get("proposed_candidate_id")) != str(proposed_snapshot.get("candidate_id"))):
                raise JourneyError(409, "PROPOSAL_STALE", "현재 상태에서 유효한 대안 제안이 없습니다.")
            if body.eventType == "route_accepted" and journey["movement_state"] == journey_state.ONBOARD:
                raise JourneyError(409, "CANNOT_SWITCH_ONBOARD", "현재 탑승 구간을 하차 확인한 뒤 대안을 수락할 수 있습니다.")
        try:
            transition = journey_state.apply(
                lifecycle_status=journey["lifecycle_status"], movement_state=journey["movement_state"],
                progress=journey["current_progress"] or {}, legs=legs, event_type=body.eventType, payload=payload,
                occurred_at=body.occurredAt, received_at=now, resolved=resolved)
        except journey_state.TransitionError as exc:
            raise JourneyError(exc.status_code, exc.code, exc.message) from None
        version = journey["state_version"] + 1
        event_id = repository.insert_event(
            conn, journey_id=journey_id, idempotency_key=idempotency_key, event_type=body.eventType, source="manual",
            occurred_at=body.occurredAt, received_at=now, state_version_after=version,
            payload={"request": canonical, "request_hash": fingerprint, "state_version_before":
                     journey["state_version"], "effect": transition.effect})
        progress = journey_state.stamp_event_id(body.eventType, transition.progress, event_id)
        active = transition.lifecycle_status == journey_state.ACTIVE
        repository.update_state(
            conn, journey_id, lifecycle_status=transition.lifecycle_status, movement_state=transition.movement_state,
            progress=progress, state_version=version, ended_at=now if transition.ended else journey["ended_at"],
            # 상태가 바뀌면 즉시 재평가를 예약하고, 완료·취소면 예약을 해제한다(수집 대상도 함께 빠진다).
            next_recalc_at=now if active else None)
        destination_kind = journey_state.REROUTE_DESTINATION
        if body.eventType == "destination_changed":
            snapshot = journey_state.clear_reroute(dict(journey["selected_snapshot"] or {}))
            snapshot["destination"] = transition.effect["destination"]
            snapshot["destination_changed_at"] = now.isoformat()
            boarded_index = ((journey["current_progress"] or {}).get("boarded") or {}).get("leg_index")
            if journey["movement_state"] == journey_state.ONBOARD and isinstance(boarded_index, int):
                # 타고 있는 구간은 유지하고 계획 하차 정류소에서 이어 갈 경로를 미리 찾는다(적용은 하차 확인 뒤).
                snapshot = _queue_from_planned_alight(db, user_id, journey, snapshot, legs[boarded_index],
                                                      now=now, settings=settings)
            elif journey["movement_state"] == journey_state.ONBOARD:
                snapshot.update(reroute_kind=destination_kind, reroute_status="deferred_until_alight",
                                reroute_reason="confirmed_onboard_segment_fixed_until_alight")
            else:
                origin, basis = _fresh_location(journey, now, settings), "current_location"
                next_index = (journey["current_progress"] or {}).get("next_bus_leg_index")
                if origin is None and journey["movement_state"] == journey_state.WAITING \
                        and isinstance(next_index, int) and 0 <= next_index < len(legs):
                    # 버스를 놓친 뒤 기다리는 중이면 그 승차 정류소에 있다고 본다.
                    origin, basis = _stop_place(legs[next_index].get("board")), "waiting_stop"
                if origin is not None:
                    snapshot = _queue_reroute(db, user_id, snapshot, kind=destination_kind, origin=origin,
                                              origin_basis=basis, now=now, settings=settings)
                else:
                    snapshot.update(reroute_kind=destination_kind, reroute_status="location_unavailable",
                                    reroute_reason="fresh_location_required_for_destination_change")
            repository.replace_selected_snapshot(conn, journey_id, snapshot)
        elif body.eventType == "missed_bus":
            # 원래 경로의 다음 차량을 기다리는 것과 지금 위치에서 다른 경로로 가는 것을 비교할 수 있게 새 검색을 접수한다.
            # 최근 위치가 없으면 놓친 승차 정류소를 출발점으로 쓴다. 목적지 변경이 걸려 있으면 그 재탐색을 이 위치에서 다시 한다.
            snapshot = dict(journey["selected_snapshot"] or {})
            origin, basis = _fresh_location(journey, now, settings), "current_location"
            if origin is None:
                origin, basis = _stop_place(legs[payload["legIndex"]].get("board")), "missed_stop"
            pending_destination = bool(snapshot.get("destination_changed_at"))
            if origin is not None:
                queued = _queue_reroute(
                    db, user_id, snapshot, origin=origin, origin_basis=basis, now=now, settings=settings,
                    kind=destination_kind if pending_destination else journey_state.REROUTE_MISSED_BUS)
                # 버스 놓침 재탐색을 접수하지 못하면 재탐색 없이 최초 검색의 후보로 비교한다(기존 방식).
                snapshot = queued if pending_destination or queued["reroute_status"] == "queued" \
                    else journey_state.clear_reroute(snapshot)
                repository.replace_selected_snapshot(conn, journey_id, snapshot)
        elif body.eventType == "board":
            snapshot = dict(journey["selected_snapshot"] or {})
            if snapshot.get("destination_changed_at"):
                # 목적지를 바꾼 뒤 기존 경로의 버스에 탔다. 그 구간의 계획 하차 정류소에서 이어 갈 경로를 다시 찾는다.
                snapshot = _queue_from_planned_alight(db, user_id, journey, snapshot,
                                                      legs[transition.effect["boarded"]["leg_index"]],
                                                      now=now, settings=settings)
                repository.replace_selected_snapshot(conn, journey_id, snapshot)
            elif snapshot.get("reroute_kind") == journey_state.REROUTE_MISSED_BUS:
                # 놓친 뒤 원래 경로의 버스에 탔으므로 그 정류소 기준 재탐색은 끝낸다.
                repository.replace_selected_snapshot(conn, journey_id, journey_state.clear_reroute(snapshot))
        elif body.eventType == "route_rejected":
            conn.execute("UPDATE app.journeys SET proposed_candidate_id = NULL, proposed_snapshot = NULL WHERE id = %s",
                         (journey_id,))
            progress.setdefault("rejected_candidate_ids", [])
            progress["rejected_candidate_ids"] = sorted(set([*progress["rejected_candidate_ids"],
                                                              str(proposed_snapshot.get("candidate_id"))]))
            progress["rejected_candidate_state_version"] = version
            conn.execute("UPDATE app.journeys SET current_progress = %s WHERE id = %s",
                         (Jsonb(progress), journey_id))
        elif body.eventType == "alight":
            snapshot = dict(journey["selected_snapshot"] or {})
            if snapshot.get("destination_changed_at"):
                # 탑승 중에 미리 찾은 경로는 하차 예상 기준이라, 실제로 내린 정류소·시각으로 다시 검색한다.
                alighted_leg = legs[transition.effect["alighted"]["leg_index"]]
                origin = _stop_place(resolved.get("stop_location")) or _stop_place(alighted_leg.get("alight"))
                if origin is not None:
                    snapshot = _queue_reroute(db, user_id, snapshot, kind=destination_kind, origin=origin,
                                              origin_basis="alight_stop", now=now, settings=settings)
                else:
                    snapshot = {**journey_state.clear_reroute(snapshot), "reroute_kind": destination_kind,
                                "reroute_status": "location_unavailable",
                                "reroute_reason": "fresh_location_required_after_alight"}
                repository.replace_selected_snapshot(conn, journey_id, snapshot)
        elif body.eventType == "route_accepted":
            chosen = journey_state.clear_reroute(dict(proposed_snapshot))
            accepted_progress = chosen.get("accepted_progress")
            chosen.pop("base_state_version", None)
            chosen.pop("proposal_version", None)
            chosen.pop("accepted_progress", None)
            chosen.pop("change_decision", None)
            chosen.pop("destination_changed_at", None)
            chosen["selection_version"] = journey["selection_version"] + 1
            chosen["selected_at"] = now.isoformat()
            progress = accepted_progress or journey_state.initial_progress(chosen.get("legs") or [])
            repository.set_route_selection(conn, journey_id,
                                           selected_candidate_id=UUID(str(proposed_snapshot["candidate_id"]))
                                           if proposed_snapshot.get("candidate_id") else None,
                                           selected_snapshot=chosen,
                                           selection_version=journey["selection_version"] + 1)
            repository.update_state(conn, journey_id, lifecycle_status=journey["lifecycle_status"],
                                    movement_state=_movement_after_accept(journey, legs, chosen.get("legs") or [],
                                                                          progress),
                                    progress=progress, state_version=version, ended_at=journey["ended_at"],
                                    next_recalc_at=now)
            accepted_candidate = {**chosen, "id": chosen["candidate_id"]}
            for key, snapshot_payload in evaluation_snapshots(
                    journey_id, accepted_candidate, selection_version=journey["selection_version"] + 1,
                    config_version=chosen.get("config_version"), fixed_at=now):
                repository.insert_event(conn, journey_id=journey_id, idempotency_key=key,
                                        event_type="evaluation_snapshot", source="system", occurred_at=None,
                                        received_at=now, state_version_after=version,
                                        payload=snapshot_payload, skip_existing=True)
        return {"event_id": event_id, "state_version_after": version, "replayed": False}


def _movement_after_accept(journey: dict[str, Any], old_legs: list[dict[str, Any]], new_legs: list[dict[str, Any]],
                           new_progress: dict[str, Any]) -> str:
    """대안을 수락한 뒤의 이동 상태. 정류소에서 기다리다가(waiting) 다른 정류소에서 타는 경로로 바꾸면 다시 걷는 상태로 둔다.

    waiting은 '다음 승차 정류소에 이미 있다'는 뜻이라, 그대로 두면 새 정류소까지의 도보 시간이 안내에서 빠진다.
    같은 정류소에서 타는 경로면 기다리는 상태를 유지한다.
    """
    movement = journey["movement_state"]
    if movement != journey_state.WAITING:
        return movement

    def board_stop(route_legs: list[dict[str, Any]], index: Any) -> Any:
        if not isinstance(index, int) or not 0 <= index < len(route_legs):
            return None
        return (route_legs[index].get("board") or {}).get("stop_id")

    old_stop = board_stop(old_legs, (journey["current_progress"] or {}).get("next_bus_leg_index"))
    new_stop = board_stop(new_legs, new_progress.get("next_bus_leg_index"))
    if old_stop is not None and old_stop == new_stop:
        return movement
    return journey_state.TRANSFERRING if new_progress.get("completed_bus_legs") else journey_state.WALKING


def _guided_boarding(journey: dict[str, Any], leg_index: Any) -> dict[str, Any] | None:
    """현재 상태 버전의 안내가 그 버스 구간에서 타라고 알려주던 차량과 승차 예상 시각. 그런 안내가 없으면 None.

    앱이 차량번호 없이 '버스를 놓쳤어요'를 보내도 사용자가 화면에서 본 차량을 놓친 차량으로 기록하는 데 쓴다.
    """
    guidance = journey.get("guidance") or {}
    boarding = guidance.get("next_boarding") or {}
    if guidance.get("base_state_version") != journey["state_version"] or boarding.get("leg_index") != leg_index:
        return None
    if boarding.get("predicted_arrival_at") is None:
        return None
    return {"vehicle_id": (boarding.get("vehicle") or {}).get("vehicle_id"),
            "predicted_arrival_at": boarding["predicted_arrival_at"]}


def _resolve_references(conn, journey_id: UUID, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    if payload.get("routeId") is not None:
        route = transit_repository.route_by_id(conn, int(payload["routeId"]))
        if route is None:
            raise JourneyError(422, "ROUTE_NOT_FOUND", "routeId에 해당하는 노선이 없습니다.")
        resolved.update(route_internal_id=route["id"], route_external_id=route["external_id"])
    if payload.get("stopId") is not None:
        stop = transit_repository.stop_by_id(conn, int(payload["stopId"]))
        if stop is None:
            raise JourneyError(422, "STOP_NOT_FOUND", "stopId에 해당하는 정류소가 없습니다.")
        resolved["stop_internal_id"] = stop["id"]
        resolved["stop_location"] = {"lat": stop["lat"], "lon": stop["lon"], "name": stop["name"]}
    if event_type == "correction":
        target = repository.get_event(conn, journey_id, int(payload["supersedesEventId"]))
        if target is None or target["event_type"] not in ("board", "alight"):
            raise JourneyError(422, "INVALID_CORRECTION_TARGET",
                               "수정할 탑승·하차·환승 결과 이벤트가 이 이동에 없습니다.")
        resolved["target"] = {"id": target["id"], "event_type": target["event_type"]}
    return resolved


# ---------------------------------------------------------------- 환승 결과·결과 수정

def _is_result_event(event: dict[str, Any]) -> bool:
    return event["event_type"] in ("transfer_result", "correction") and \
        ((event["payload"] or {}).get("effect") or {}).get("kind") == user_results.EFFECT_KIND


def _check_result_time(journey: dict[str, Any], snapshot_event: dict[str, Any], occurred_at: datetime | None,
                       now: datetime, skew: float) -> None:
    """결과 발생 시각은 예측 고정·이동 시작 이후이고 서버 수신 시각보다 미래가 아니어야 한다(기기 시계 오차 skew 허용)."""
    if occurred_at is None:
        return
    if (occurred_at - now).total_seconds() > skew:
        raise JourneyError(422, "OCCURRED_AT_IN_FUTURE", "occurredAt이 서버 수신 시각보다 미래입니다.")
    earliest = max(snapshot_event["received_at"], journey["started_at"])
    if (earliest - occurred_at).total_seconds() > skew:
        raise JourneyError(422, "OCCURRED_BEFORE_SNAPSHOT", "occurredAt이 예측을 고정한 이동 시작보다 이릅니다.",
                           details={"snapshotFixedAt": earliest})


def _planned_snapshot(journey: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """예측 스냅샷에 계획 노선이 없으면(이 기능 이전에 고정한 스냅샷) 같은 선택 버전의 선택 스냅샷 구간에서 채운다."""
    snap = dict(snapshot)
    selected = journey["selected_snapshot"] or {}
    if selected.get("selection_version", 1) != snap.get("selection_version"):
        return snap
    legs = {leg.get("leg_index"): leg for leg in selected.get("legs") or []}
    for side, index_key in (("front_route", "front_leg_index"), ("next_route", "next_leg_index")):
        if snap.get(side) is None and legs.get(snap.get(index_key)):
            leg = legs[snap[index_key]]
            snap[side] = {"route_internal_id": leg.get("route_internal_id"), "route_external_id": leg.get("route_id"),
                          "route_no": leg.get("route_no"), "pattern_key": leg.get("pattern_key")}
    return snap


def _recorded_connection(progress: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """이동 중 탑승 확인(board, 수정 반영)으로 기록된 앞·다음 구간의 노선·차량. 기록이 없으면 None 값."""
    boarded = {b["leg_index"]: b for b in
               [h.get("boarded") for h in progress.get("history") or []] + [progress.get("boarded")]
               if isinstance(b, dict) and "leg_index" in b}
    front, nxt = boarded.get(snapshot.get("front_leg_index")) or {}, boarded.get(snapshot.get("next_leg_index")) or {}
    return {"front_route": front.get("route_internal_id"), "front_vehicle": front.get("vehicle_no"),
            "next_route": nxt.get("route_internal_id"), "next_vehicle": nxt.get("vehicle_no")}


def _check_connection_routes(conn: psycopg.Connection, actual: dict[str, Any]) -> None:
    for key in ("frontRouteId", "nextRouteId"):
        if actual.get(key) is not None and transit_repository.route_by_id(conn, int(actual[key])) is None:
            raise JourneyError(422, "ROUTE_NOT_FOUND", f"{key}에 해당하는 노선이 없습니다.")


def _result_effect(conn: psycopg.Connection, journey: dict[str, Any], snapshot_event: dict[str, Any], *,
                   result: str, actual: dict[str, Any], occurred_at: datetime | None,
                   now: datetime) -> dict[str, Any]:
    """이 응답까지 반영한 결과 전체. 사슬의 마지막 effect가 유효 결과가 된다(evaluation.user_results)."""
    _check_connection_routes(conn, actual)
    snap = _planned_snapshot(journey, snapshot_event["payload"])
    recorded = _recorded_connection(journey["current_progress"] or {}, snap)
    match, evidence, differences = user_results.match_connection(snap, actual, recorded)
    return {
        "kind": user_results.EFFECT_KIND, "snapshot_key": snap["snapshot_key"],
        "snapshot_event_id": snapshot_event["id"], "selection_version": snap["selection_version"],
        "transfer_index": snap["transfer_index"], "front_leg_index": snap.get("front_leg_index"),
        "next_leg_index": snap.get("next_leg_index"), "result": result, "actual_connection": actual,
        "recorded_connection": recorded, "connection_match": match, "connection_evidence": evidence,
        "excluded_reasons": user_results.exclusion_reasons(result, match, differences),
        "occurred_at": _iso(occurred_at), "received_at": now.isoformat(),
        "journey_lifecycle_status": journey["lifecycle_status"],
        "journey_selection_version": journey["selection_version"],
    }


def _insert_result_event(conn: psycopg.Connection, journey: dict[str, Any], event_type: str,
                         effect: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """결과 기록은 이동 상태를 바꾸지 않는다: 상태 버전·재평가 예약을 그대로 두고 이벤트만 추가한다."""
    version = journey["state_version"]
    event_id = repository.insert_event(
        conn, journey_id=journey["id"], idempotency_key=request["key"], event_type=event_type, source="manual",
        occurred_at=request["body"].occurredAt, received_at=request["now"], state_version_after=version,
        payload={"request": request["canonical"], "request_hash": request["fingerprint"],
                 "state_version_before": version, "snapshot_key": effect["snapshot_key"], "effect": effect})
    return {"event_id": event_id, "state_version_after": version, "replayed": False}


def _record_transfer_result(conn: psycopg.Connection, journey: dict[str, Any], payload: dict[str, Any],
                            request: dict[str, Any]) -> dict[str, Any]:
    snapshot_event = repository.evaluation_snapshot(conn, journey["id"], payload["snapshotKey"])
    if snapshot_event is None:
        raise JourneyError(422, "SNAPSHOT_NOT_FOUND", "이 이동에서 결과 전에 고정한 예측(snapshotKey)이 없습니다.")
    snap = snapshot_event["payload"]
    if (snap.get("selection_version"), snap.get("transfer_index")) != (payload["selectionVersion"],
                                                                         payload["transferIndex"]):
        raise JourneyError(422, "SNAPSHOT_MISMATCH", "snapshotKey의 선택 버전·환승 순번과 요청 값이 다릅니다.",
                           details={"selectionVersion": snap.get("selection_version"),
                                    "transferIndex": snap.get("transfer_index")})
    _check_result_time(journey, snapshot_event, request["body"].occurredAt, request["now"], request["skew"])
    existing = user_results.resolve(repository.result_events(conn, journey["id"])).get(payload["snapshotKey"])
    if existing is not None:
        raise JourneyError(409, "TRANSFER_RESULT_EXISTS", "이 환승의 결과가 이미 있습니다. 바꾸려면 correction을 보내세요.",
                           details={"eventId": str(existing.effective_event_id),
                                    "originalEventId": str(existing.original_event_id)})
    progress = journey["current_progress"] or {}
    if journey["lifecycle_status"] == journey_state.ACTIVE and \
            snap.get("front_leg_index") not in (progress.get("completed_bus_legs") or []):
        raise JourneyError(409, "TRANSFER_NOT_REACHED", "아직 앞 버스에서 하차하지 않은 환승입니다.",
                           details={"frontLegIndex": snap.get("front_leg_index")})
    effect = _result_effect(conn, journey, snapshot_event, result=payload["result"],
                            actual=payload.get("actualConnection") or {}, occurred_at=request["body"].occurredAt,
                            now=request["now"])
    return _insert_result_event(conn, journey, "transfer_result", effect, request)


def _record_result_correction(conn: psycopg.Connection, journey: dict[str, Any], target: dict[str, Any],
                              payload: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """환승 결과 수정: 가장 최근 응답을 가리키는 새 이벤트로 남긴다. 원본·이전 수정은 그대로 둔다."""
    if any(k in payload for k in MOVEMENT_CORRECTION_FIELDS):
        raise JourneyError(422, "INVALID_CORRECTION", "환승 결과 수정은 result·actualConnection만 바꿀 수 있습니다.")
    if not any(k in payload for k in RESULT_CORRECTION_FIELDS):
        raise JourneyError(422, "INVALID_CORRECTION", "수정할 값이 없습니다.")
    events = repository.result_events(conn, journey["id"])
    chain = user_results.chain_of(events, target["id"])
    if chain is None:
        raise JourneyError(422, "INVALID_CORRECTION_TARGET", "수정할 환승 결과가 이 이동에 없습니다.")
    if target["id"] != chain.effective_event_id:
        raise JourneyError(409, "CORRECTION_TARGET_SUPERSEDED", "이미 수정된 응답입니다. 가장 최근 응답을 수정하세요.",
                           details={"latestEventId": str(chain.effective_event_id)})
    head = next(e for e in events if e["id"] == chain.effective_event_id)["payload"]["effect"]
    snapshot_event = repository.evaluation_snapshot(conn, journey["id"], chain.snapshot_key)
    if snapshot_event is None:  # 원 결과가 검증한 스냅샷이므로 없을 수 없지만, 근거 없는 결과는 만들지 않는다.
        raise JourneyError(422, "SNAPSHOT_NOT_FOUND", "결과에 연결된 예측 스냅샷이 없습니다.")
    _check_result_time(journey, snapshot_event, request["body"].occurredAt, request["now"], request["skew"])
    result = payload.get("result") or head["result"]
    actual = (payload.get("actualConnection") or {}) if "actualConnection" in payload \
        else dict(head.get("actual_connection") or {})
    effect = _result_effect(conn, journey, snapshot_event, result=result, actual=actual,
                            occurred_at=request["body"].occurredAt, now=request["now"])
    effect.update(supersedes_event_id=target["id"], original_event_id=chain.original_event_id,
                  changes={k: payload[k] for k in RESULT_CORRECTION_FIELDS if k in payload},
                  reason=payload.get("reason"))
    return _insert_result_event(conn, journey, "correction", effect, request)


# ---------------------------------------------------------------- 탈퇴에 따른 이동 취소

def cancel_for_account_deletion(conn: psycopg.Connection, user_id: UUID, *, now: datetime) -> list[UUID]:
    """탈퇴 접수 트랜잭션 안에서 활성 이동을 cancelled로 바꾸고 재평가 예약을 해제한다(이동 수집 대상도 함께 빠진다).

    사용자 취소와 같은 상태 전이를 쓰되 출처는 system, 사유는 account_deleted다. 이미 계산 중인 재평가는 저장 단계에서
    상태 버전·활성 여부·탈퇴 여부를 다시 확인하므로 결과가 반영되지 않는다(journeys.repository.save_guidance).
    """
    cancelled = []
    for journey in repository.user_active_journeys(conn, user_id):
        transition = journey_state.apply(
            lifecycle_status=journey["lifecycle_status"], movement_state=journey["movement_state"],
            progress=journey["current_progress"] or {}, legs=(journey["selected_snapshot"] or {}).get("legs") or [],
            event_type="cancelled", payload={"reason": ACCOUNT_DELETED_REASON}, occurred_at=None, received_at=now)
        progress = transition.progress
        progress["cancelled"] = {**progress.get("cancelled", {}), "by": "system"}
        version = journey["state_version"] + 1
        repository.insert_event(
            conn, journey_id=journey["id"], idempotency_key=ACCOUNT_DELETED_CANCEL_KEY, event_type="cancelled",
            source="system", occurred_at=None, received_at=now, state_version_after=version,
            payload={"reason": ACCOUNT_DELETED_REASON, "state_version_before": journey["state_version"],
                     "effect": transition.effect}, skip_existing=True)
        repository.update_state(conn, journey["id"], lifecycle_status=transition.lifecycle_status,
                                movement_state=transition.movement_state, progress=progress, state_version=version,
                                ended_at=now, next_recalc_at=None)
        cancelled.append(journey["id"])
    return cancelled


# ---------------------------------------------------------------- 기록 삭제

def delete_journey_record(db: Database, user_id: UUID, journey_id: UUID) -> dict[str, Any]:
    """종료된 본인 이동 1건과 개인 연결 기록을 지운다. 반환: 지운 범위(로그·시험용)."""
    with db.transaction() as conn:
        _require_writable_profile(conn, user_id)
        journey = repository.get_journey(conn, journey_id, user_id, for_update=True)
        if journey is None:
            raise JourneyError(404, "NOT_FOUND", "이동이 없거나 요청 사용자 소유가 아닙니다.")
        if journey["lifecycle_status"] == journey_state.ACTIVE:
            raise JourneyError(409, "JOURNEY_ACTIVE", "진행 중인 이동은 삭제할 수 없습니다. 먼저 완료하거나 취소하세요.")
        reevaluation = repository.reevaluation_search_ids(conn, journey_id)
        initial = journey["initial_search_id"]
        events = repository.delete_events(conn, journey_id)
        reeval_searches, reeval_candidates = repository.delete_searches(conn, reevaluation)
        repository.delete_journey(conn, journey_id, user_id)
        initial_deleted = initial_candidates = 0
        # 시작 검색은 다른 이동(같은 검색으로 다시 시작한 이동 등)이 참조하지 않을 때만 지운다. 잠근 뒤 확인해 동시 시작과 순서를 맞춘다.
        if initial is not None and repository.lock_search(conn, initial, user_id) \
                and not repository.search_referenced_elsewhere(conn, initial, journey_id):
            initial_deleted, initial_candidates = repository.delete_searches(conn, [initial])
    return {"journey_id": str(journey_id), "events": events, "reevaluation_searches": reeval_searches,
            "reevaluation_candidates": reeval_candidates, "initial_search_deleted": bool(initial_deleted),
            "initial_search_preserved": initial is not None and not initial_deleted,
            "initial_candidates": initial_candidates}


# ---------------------------------------------------------------- 위치

def update_location(db: Database, user_id: UUID, journey_id: UUID, body: LocationBody, *, now: datetime,
                    settings: Settings, max_age_seconds: float) -> bool:
    observed = body.observedAt
    if (observed - now).total_seconds() > settings.location_max_future_skew_seconds:
        raise JourneyError(422, "OBSERVED_AT_IN_FUTURE", "observedAt이 서버 수신 시각보다 미래입니다.")
    with db.transaction() as conn:
        _require_writable_profile(conn, user_id)
        journey = repository.get_journey(conn, journey_id, user_id, for_update=True)
        if journey is None:
            raise JourneyError(404, "NOT_FOUND", "이동이 없거나 요청 사용자 소유가 아닙니다.")
        if journey["lifecycle_status"] != journey_state.ACTIVE:
            raise JourneyError(409, "JOURNEY_ENDED", "이미 종료된 이동입니다.")
        previous = journey["location_observed_at"]
        was_limited = previous is None or (now - previous).total_seconds() > max_age_seconds
        updated = repository.update_location(conn, journey_id, lat=body.latitude, lon=body.longitude,
                                             observed_at=observed, received_at=now, accuracy_m=body.accuracyM,
                                             recalc_now=was_limited)
        snapshot = journey.get("selected_snapshot") or {}
        if (updated and snapshot.get("destination_changed_at") and not snapshot.get("reroute_search_id")
                and snapshot.get("reroute_status") == "location_unavailable"
                and journey["movement_state"] != journey_state.ONBOARD):
            snapshot = _queue_reroute(
                db, user_id, dict(snapshot), kind=journey_state.REROUTE_DESTINATION,
                origin=search_flow.PlaceInput(body.latitude, body.longitude), origin_basis="current_location",
                now=now, settings=settings)
            repository.replace_selected_snapshot(conn, journey_id, snapshot)
        return updated


# ---------------------------------------------------------------- 응답 구성

def _camel(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            head, *rest = str(key).split("_")
            out[head + "".join(p[:1].upper() + p[1:] for p in rest)] = _camel(item)
        return out
    if isinstance(value, list):
        return [_camel(v) for v in value]
    return value


def _sid(value: Any) -> str | None:
    return None if value is None else str(value)


def proposed_route_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    """대안 제안(proposedRoute). 저장 스냅샷을 그대로 내보내되, 환승 확률은 검색 후보와 같은 응답 필드로 바꾼다
    (probabilityRange = [probability, probability], 실제 범위는 probabilityBounds, routing.views.probability_fields)."""
    view = _camel(snapshot)
    for transfer in (view.get("evaluation") or {}).get("transfers") or []:
        if isinstance(transfer, dict):
            transfer.update(route_views.probability_fields(transfer.get("probability"),
                                                           transfer.get("probabilitySource"),
                                                           transfer.get("probabilityRange")))
    return view


def selected_route_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    pseudo_row = {**snapshot, "evaluation": snapshot.get("evaluation") or {}}
    return {
        "candidateId": snapshot.get("candidate_id"), "searchId": snapshot.get("search_id"),
        "staticRouteKey": snapshot.get("static_route_key"), "optionKey": snapshot.get("option_key"),
        "selectionVersion": snapshot.get("selection_version"), "rankingMode": snapshot.get("ranking_mode"),
        "rank": snapshot.get("rank_no"), "selectedAt": snapshot.get("selected_at"),
        # 이 기능 이전에 시작한 이동은 순위 후보만 허용됐으므로 ranked로 본다.
        "startMode": snapshot.get("start_mode") or route_views.START_RANKED,
        "startLimitReasons": snapshot.get("start_limit_reasons") or [],
        "origin": _camel(snapshot.get("origin")), "destination": _camel(snapshot.get("destination")),
        "legs": [route_views.leg_view(leg) for leg in snapshot.get("legs") or []],
        "evaluation": route_views.evaluation_view(pseudo_row),
    }


def progress_view(progress: dict[str, Any]) -> dict[str, Any]:
    def boarding(b: dict[str, Any] | None) -> dict[str, Any] | None:
        if not b:
            return None
        return {"legIndex": b.get("leg_index"), "routeId": _sid(b.get("route_internal_id")),
                "routeExternalId": b.get("route_external_id"), "patternKey": b.get("pattern_key"),
                "directionCode": b.get("direction_code"), "vehicleId": b.get("vehicle_no"),
                "basis": b.get("basis"), "matchesPlannedRoute": b.get("matches_planned_route"),
                "eventId": _sid(b.get("event_id")), "occurredAt": b.get("occurred_at"),
                "receivedAt": b.get("received_at"), "correctedBy": [_sid(e) for e in b.get("corrected_by", [])]}

    def alight(a: dict[str, Any] | None) -> dict[str, Any] | None:
        if not a:
            return None
        return {"legIndex": a.get("leg_index"), "stopId": _sid(a.get("stop_internal_id")), "seq": a.get("seq"),
                "matchesPlannedStop": a.get("matches_planned_stop"), "eventId": _sid(a.get("event_id")),
                "occurredAt": a.get("occurred_at"), "receivedAt": a.get("received_at"),
                "correctedBy": [_sid(e) for e in a.get("corrected_by", [])]}

    return {"legIndex": progress.get("leg_index"), "nextBusLegIndex": progress.get("next_bus_leg_index"),
            "boarded": boarding(progress.get("boarded")), "completedBusLegs": progress.get("completed_bus_legs", []),
            "lastAlight": alight(progress.get("last_alight")),
            "cancelled": _camel(progress.get("cancelled")), "completedAt": _camel(progress.get("completed_at"))}


def guidance_view(journey: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """현재 상태 버전에서 계산한 안내만 반환한다. 아직 새 상태로 계산하지 않았으면 None과 pending."""
    guidance = journey.get("guidance") or {}
    if not guidance or guidance.get("base_state_version") != journey["state_version"]:
        return None, "pending" if journey["lifecycle_status"] == journey_state.ACTIVE else "ended"
    view = _camel(guidance)
    view.pop("proposalSnapshot", None)
    for key in ("nextBoarding", "onboard"):
        if isinstance(view.get(key), dict):
            for id_key in ("routeId", "stopId", "alightStopId"):
                if id_key in view[key]:
                    view[key][id_key] = _sid(view[key][id_key])
    return view, "current"


def location_view(journey: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    if journey.get("location_observed_at") is None:
        return None
    return {"latitude": journey["location_lat"], "longitude": journey["location_lon"],
            "observedAt": journey["location_observed_at"], "receivedAt": journey["location_received_at"],
            "accuracyM": journey["location_accuracy_m"],
            "ageSeconds": (now - journey["location_observed_at"]).total_seconds()}


def transfer_results_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """환승별 고정 예측과 유효 사용자 결과. 앱은 snapshotKey·selectionVersion·transferIndex로 transfer_result를 보낸다.

    evaluationStatus: no_response(미응답) / unknown(확인 불가) / excluded(다른 연결 이용 등으로 대조 제외) / counted(대조 대상).
    """
    out = []
    effective = {r["snapshot"].get("snapshot_key"): r["effective"] for r in rows if r["effective"] is not None}
    status = {r["snapshot_key"]: r for r in user_results.comparison_rows([r["snapshot"] for r in rows], effective)}
    for row in sorted(rows, key=lambda r: (r["snapshot"].get("selection_version") or 0,
                                           r["snapshot"].get("transfer_index") or 0)):
        snap, found = row["snapshot"], row["effective"]
        out.append({
            "snapshotKey": snap.get("snapshot_key"), "selectionVersion": snap.get("selection_version"),
            "transferIndex": snap.get("transfer_index"), "frontLegIndex": snap.get("front_leg_index"),
            "nextLegIndex": snap.get("next_leg_index"),
            "prediction": {**route_views.probability_fields(snap.get("predicted_probability"),
                                                            snap.get("probability_source"),
                                                            snap.get("probability_range")),
                           "slackSeconds": snap.get("slack_seconds"),
                           "slackGrade": snap.get("slack_grade"), "slackEstimated": snap.get("slack_estimated"),
                           "connectionStatus": snap.get("connection_status"), "fixedAt": row["fixed_at"]},
            "result": None if found is None else {
                "value": found.result, "eventId": str(found.effective_event_id),
                "originalEventId": str(found.original_event_id),
                "correctionEventIds": [str(e) for e in found.chain[1:]],
                "connectionMatch": found.connection_match, "excludedReasons": list(found.excluded_reasons)},
            "evaluationStatus": status[snap.get("snapshot_key")]["status"],
        })
    return out


def journey_view(journey: dict[str, Any], now: datetime) -> dict[str, Any]:
    guidance, guidance_status = guidance_view(journey)
    return {
        "journeyId": str(journey["id"]), "lifecycleStatus": journey["lifecycle_status"],
        "movementState": journey["movement_state"], "connectionState": journey["connection_state"],
        "stateVersion": journey["state_version"], "selectionVersion": journey["selection_version"],
        "resultVersion": journey["result_version"],
        "selectedRoute": selected_route_view(journey["selected_snapshot"] or {}),
        # 대안 제안은 Phase 5 범위다.
        "proposedRoute": None if journey.get("proposed_snapshot") is None else proposed_route_view(journey["proposed_snapshot"]),
        "guidance": guidance, "guidanceStatus": guidance_status,
        "currentProgress": progress_view(journey["current_progress"] or {}),
        "location": location_view(journey, now),
        "initialSearchId": _sid(journey["initial_search_id"]),
        "startedAt": journey["started_at"], "endedAt": journey["ended_at"],
        # 환승별 고정 예측과 사용자 결과(상세·시작 응답). 스트림 메시지에는 넣지 않는다.
        "transferResults": transfer_results_view(journey.get("transfer_rows") or []),
    }


def journey_summary(journey: dict[str, Any]) -> dict[str, Any]:
    snapshot = journey["selected_snapshot"] or {}

    def place(p: dict[str, Any] | None) -> dict[str, Any] | None:
        if not p:
            return None
        return {"latitude": p.get("lat"), "longitude": p.get("lon"), "name": p.get("name"),
                "address": p.get("address")}

    return {"journeyId": str(journey["id"]), "lifecycleStatus": journey["lifecycle_status"],
            "movementState": journey["movement_state"], "origin": place(snapshot.get("origin")),
            "destination": place(snapshot.get("destination")), "startedAt": journey["started_at"],
            "endedAt": journey["ended_at"]}

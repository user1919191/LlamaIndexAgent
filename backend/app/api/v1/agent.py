import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.comparison_reviews import owned_library, trace_summary
from app.api.v1.qa import _event, citation_dict
from app.core.errors import AppError
from app.db import get_db
from app.dependencies import get_current_user
from app.models.comparison_review import ReviewSection
from app.models.library import Library
from app.models.qa import AgentDraft, QAMessage, QASession
from app.models.user import User
from app.services.agent import (apply_draft, build_scope, check_keys, check_scope, current_review,
                                owned_set_session, run_agent)
from app.services.comparison_review import fingerprint
from app.services.review_body import body_input
from app.services.qa import claim_turn, recent_history, release_turn


router = APIRouter(tags=['review-agent'])


class CreateAgentSession(BaseModel):
    analysisSetId: StrictInt = Field(gt=0)
    title: str | None = Field(default=None, max_length=200)
    model_config = ConfigDict(extra='forbid')


class AgentMessage(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    clientTurnId: UUID
    model_config = ConfigDict(extra='forbid')


class ApplyDraft(BaseModel):
    draftId: StrictInt = Field(gt=0)
    sectionKey: str = Field(min_length=1, max_length=32)
    expectedUpdatedAt: str = Field(min_length=1, max_length=50)
    model_config = ConfigDict(extra='forbid')


@router.post('/libraries/{library_id}/agent/sessions', status_code=201)
def create_agent_session(library_id: int, payload: CreateAgentSession,
                         db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    owned_library(db, library_id, user.id)
    if payload.title is not None and not payload.title.strip():
        raise AppError(400, 40001, 'Title cannot be blank')
    snapshot = build_scope(db, library_id, payload.analysisSetId)
    session = QASession(user_id=user.id, scope_type='SET', scope_id=payload.analysisSetId,
                        library_id=library_id, scope_snapshot=snapshot, scope_hash=fingerprint(snapshot),
                        snapshot_at=datetime.now(timezone.utc).replace(tzinfo=None),
                        title=payload.title.strip() if payload.title else None)
    db.add(session)
    db.commit()
    return {'code': 0, 'message': 'ok', 'data': {'sessionId': session.id, 'scopeType': 'SET',
            'scopeId': session.scope_id, 'scopeHash': session.scope_hash, 'docCount': len(snapshot['docIds'])}}


def _stream(sid: int, message: QAMessage, draft: AgentDraft | None, citations: list[dict]):
    answer, message_id = message.content, message.id

    def events():
        for offset in range(0, len(answer), 64):
            yield _event('delta', {'text': answer[offset:offset + 64]})
        yield _event('citations', {'citations': citations})
        if draft:
            yield _event('draft', {'draftId': draft.id, 'reviewId': draft.review_id,
                                   'sectionId': draft.section_id, 'status': draft.status})
        yield _event('done', {'messageId': message_id, 'sessionId': sid, 'finalText': answer})

    return StreamingResponse(events(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'})


@router.post('/agent/sessions/{sid}/messages')
def ask_agent(sid: int, payload: AgentMessage, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    question = payload.content.strip()
    if not question:
        raise AppError(400, 40001, 'Question cannot be blank')
    session = owned_set_session(db, sid, user.id)
    turn_id = str(payload.clientTurnId)
    prior = db.scalar(select(QAMessage).where(QAMessage.session_id == sid,
        QAMessage.role == 'assistant', QAMessage.client_turn_id == turn_id))
    if prior:
        original = db.scalar(select(QAMessage).where(QAMessage.session_id == sid,
            QAMessage.role == 'user', QAMessage.client_turn_id == turn_id))
        if not original or original.content != question:
            raise AppError(409, 40901, 'clientTurnId belongs to another question')
        draft = db.scalar(select(AgentDraft).where(AgentDraft.source_message_id == prior.id))
        return _stream(sid, prior, draft, [citation_dict(db, item, user.id) for item in (prior.citations or [])])

    snapshot = check_scope(db, session, user.id)
    check_keys(question, snapshot)
    token = claim_turn(db, session)
    try:
        history = recent_history(db, sid)
        db.rollback()
        answer, citations, pending, trace = run_agent(sid, user.id, snapshot, question, history)
        db.scalar(select(Library.id).where(Library.id == session.library_id).with_for_update())
        session = db.scalar(select(QASession).where(QASession.id == sid, QASession.user_id == user.id,
            QASession.scope_type == 'SET').with_for_update())
        if not session or session.active_turn_id != token:
            raise AppError(409, 40901, 'Agent session changed during generation')
        check_scope(db, session, user.id)
        if pending:
            review, _ = current_review(db, session, snapshot)
            section = db.scalar(select(ReviewSection).where(ReviewSection.id == pending['sectionId'],
                ReviewSection.review_id == review.id, ReviewSection.section_key == pending['sectionKey'],
                ReviewSection.level == 2))
            if (not section or review.id != pending['reviewId'] or
                    section.content_hash != pending['contentHash'] or section.updated_at != pending['updatedAt']):
                raise AppError(409, 40901, 'Review subsection changed during draft generation')
            data = {'instruction': pending['instruction'], 'inputHash': pending['inputHash'],
                    'sentences': pending['sentences']}
            if len(json.dumps(data, ensure_ascii=False)) > 64000:
                raise AppError(422, 42201, 'Draft is too large')
        db.add(QAMessage(session_id=sid, role='user', content=question, client_turn_id=turn_id))
        response = QAMessage(session_id=sid, role='assistant', content=answer, citations=citations,
                             tool_trace={'tools': trace}, client_turn_id=turn_id)
        db.add(response)
        db.flush()
        draft = None
        if pending:
            draft = AgentDraft(session_id=sid, source_message_id=response.id, review_id=review.id,
                section_id=section.id, section_key=section.section_key, scope_hash=session.scope_hash,
                base_content_hash=section.content_hash, base_updated_at=section.updated_at,
                draft_json=data)
            db.add(draft)
            db.flush()
        session.active_turn_id = None
        session.lease_until = None
        session.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        shown = [citation_dict(db, item, user.id) for item in citations]
    except Exception:
        db.rollback()
        release_turn(db, sid, token)
        raise
    return _stream(sid, response, draft, shown)


@router.get('/agent/sessions/{sid}/drafts/{draft_id}')
def get_draft(sid: int, draft_id: int, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    session = owned_set_session(db, sid, user.id)
    draft = db.scalar(select(AgentDraft).where(AgentDraft.id == draft_id, AgentDraft.session_id == sid))
    if not draft:
        raise AppError(404, 40401, 'Draft not found')
    try:
        snapshot = check_scope(db, session, user.id)
        if draft.status == 'DRAFT':
            review, _ = current_review(db, session, snapshot)
            section = db.get(ReviewSection, draft.section_id)
            if (review.id != draft.review_id or not section or section.review_id != review.id or
                    section.section_key != draft.section_key or section.level != 2 or
                    section.updated_at != draft.base_updated_at or section.content_hash != draft.base_content_hash or
                    body_input(db, review, section, draft.draft_json['instruction'], False)[0] != draft.draft_json['inputHash']):
                raise AppError(409, 40901, 'Draft target has changed')
        stale = False
    except AppError as exc:
        if exc.status_code != 409:
            raise
        stale = True
    return {'code': 0, 'message': 'ok', 'data': {'draftId': draft.id,
            'messageId': draft.source_message_id, 'reviewId': draft.review_id,
            'sectionId': draft.section_id, 'sectionKey': draft.section_key,
            'status': draft.status, 'stale': stale, 'baseUpdatedAt': draft.base_updated_at.isoformat(),
            'draft': draft.draft_json}}


@router.post('/agent/sessions/{sid}/apply')
def apply_agent_draft(sid: int, payload: ApplyDraft, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    session = owned_set_session(db, sid, user.id)
    draft = db.scalar(select(AgentDraft).where(AgentDraft.id == payload.draftId,
        AgentDraft.session_id == sid))
    if not draft:
        raise AppError(404, 40401, 'Draft not found')
    result = apply_draft(db, session, draft, user.id, payload.sectionKey, payload.expectedUpdatedAt)
    result['traceSummary'] = trace_summary(result['reviewId'], db, user)['data']
    return {'code': 0, 'message': 'ok', 'data': result}

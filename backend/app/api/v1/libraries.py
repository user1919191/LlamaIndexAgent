import hashlib
import asyncio
import json
import os
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.errors import AppError
from app.db import SessionLocal, get_db
from app.dependencies import get_current_user
from app.models.library import Category, Dimension, Document, Extraction, Library, Task
from app.models.user import User
from app.schemas import ExtractRequest, RetryExtractionRequest, SearchRequest
from app.services.indexing import indexed_chunk_count, search as vector_search
from app.services.parse_artifacts import read_document_text
from app.services.pdf_parser import ParseMode
from app.services.providers.catalog import validate_ref
from app.services.jobs import create_task
from app.api.v1.comparison_reviews import mark_stale


router = APIRouter(tags=['libraries', 'documents', 'tasks'])


class ReparseRequest(BaseModel):
    parseMode: ParseMode | None = None


def _owned_library(db: Session, library_id: int, user_id: int) -> Library:
    library = db.scalar(select(Library).where(Library.id == library_id, Library.user_id == user_id))
    if library is None:
        raise AppError(404, 40401, 'Library not found')
    return library


def _owned_document(db: Session, doc_id: int, user_id: int) -> Document:
    document = db.scalar(select(Document).join(Library, Library.id == Document.library_id).where(Document.id == doc_id, Library.user_id == user_id))
    if document is None:
        raise AppError(404, 40401, 'Document not found')
    return document


def _document_dict(document: Document) -> dict:
    return {'id': document.id, 'libraryId': document.library_id, 'filename': document.filename, 'title': document.title, 'authors': document.authors, 'year': document.year, 'pageCount': document.page_count, 'textChars': document.text_chars, 'status': document.status, 'indexReady': bool(document.index_ready), 'qaReady': bool(document.parse_version and document.parse_artifact_path), 'errorMessage': document.error_message, 'createdAt': document.created_at.isoformat() if document.created_at else None}


def _document_artifacts(db: Session, document: Document) -> tuple[list[dict], list[dict]]:
    if not document.parse_artifact_path or not document.parse_version:
        raise AppError(409, 40901, 'Document has no parsed artifacts')
    library = db.get(Library, document.library_id)
    try:
        with open(document.file_path, 'rb') as source:
            if hashlib.file_digest(source, 'sha256').hexdigest() != document.file_hash:
                raise ValueError('Source PDF hash mismatch')
        return read_document_text(db, library.user_id, document)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AppError(409, 40901, 'Parse artifacts are unavailable; reparse the document') from exc


@router.post('/libraries', status_code=status.HTTP_201_CREATED)
def create_library(payload: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    name = str(payload.get('name') or '').strip()
    if not name or len(name) > 120:
        raise AppError(400, 40001, 'Library name is required and must be at most 120 characters')
    library = Library(user_id=user.id, name=name, topic=payload.get('topic'), description=payload.get('description'))
    db.add(library)
    db.flush()
    defaults = [('method', 'Method'), ('dataset', 'Dataset'), ('metrics', 'Metrics'), ('novelty', 'Novelty')]
    db.add_all([Dimension(library_id=library.id, dim_key=key, label=label, required=True, sort_no=index) for index, (key, label) in enumerate(defaults)])
    db.commit()
    db.refresh(library)
    return {'code': 0, 'message': 'ok', 'data': {'library': {'id': library.id, 'name': library.name, 'topic': library.topic, 'description': library.description}}}


def _library_dict(db: Session, library: Library) -> dict:
    document_count, ready_count = db.execute(select(func.count(Document.id), func.coalesce(func.sum(case((Document.status == 'READY', 1), else_=0)), 0)).where(Document.library_id == library.id)).one()
    return {'id': library.id, 'name': library.name, 'topic': library.topic, 'description': library.description,
            'documentCount': document_count, 'readyCount': ready_count,
            'createdAt': library.created_at.isoformat() if library.created_at else None,
            'updatedAt': library.updated_at.isoformat() if library.updated_at else None}


@router.get('/libraries')
def list_libraries(page: int = 1, size: int = 20, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if page < 1 or not 1 <= size <= 100:
        raise AppError(400, 40001, 'Invalid pagination')
    query = select(Library).where(Library.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    libraries = db.scalars(query.order_by(Library.updated_at.desc()).offset((page - 1) * size).limit(size)).all()
    return {'code': 0, 'message': 'ok', 'data': {'items': [_library_dict(db, item) for item in libraries], 'total': total, 'page': page, 'size': size}}


@router.get('/libraries/{library_id}')
def get_library(library_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return {'code': 0, 'message': 'ok', 'data': {'library': _library_dict(db, _owned_library(db, library_id, user.id))}}


@router.post('/libraries/{library_id}/documents', status_code=status.HTTP_202_ACCEPTED)
async def upload_documents(library_id: int, files: list[UploadFile] = File(...), category_id: int | None = Form(None),
                           parseMode: ParseMode | None = Form(None), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    if category_id is not None and db.scalar(select(Category.id).where(Category.id == category_id, Category.library_id == library_id)) is None:
        raise AppError(404, 40401, 'Category not found')
    settings = get_settings()
    if not files or len(files) > settings.max_files_per_upload:
        raise AppError(400, 40001, 'Invalid upload batch size')
    accepted = []
    rejected = []
    max_bytes = settings.max_upload_mb * 1024 * 1024
    storage_root = Path(settings.storage_root).resolve()
    upload_tmp = storage_root / 'uploads'
    upload_tmp.mkdir(parents=True, exist_ok=True)
    new_ids = []
    for upload in files:
        filename = Path(upload.filename or 'document.pdf').name[:255]
        if Path(filename).suffix.lower() != '.pdf':
            rejected.append({'filename': filename, 'code': 41501, 'message': 'Only PDF files are supported'})
            continue
        temporary = upload_tmp / (uuid.uuid4().hex + '.tmp')
        try:
            digest = hashlib.sha256()
            size = 0
            with temporary.open('wb') as stream:
                while block := await upload.read(1024 * 1024):
                    size += len(block)
                    if size > max_bytes:
                        break
                    digest.update(block)
                    stream.write(block)
                if size <= max_bytes:
                    stream.flush()
                    os.fsync(stream.fileno())
            if size > max_bytes:
                rejected.append({'filename': filename, 'code': 41301, 'message': 'PDF exceeds the per-file size limit'})
                continue
            with temporary.open('rb') as stream:
                if stream.read(5) != b'%PDF-':
                    rejected.append({'filename': filename, 'code': 41501, 'message': 'Uploaded file is not a valid PDF'})
                    continue
            file_hash = digest.hexdigest()
            existing = db.scalar(select(Document).where(Document.library_id == library_id, Document.file_hash == file_hash))
            if existing:
                accepted.append(_document_dict(existing))
                continue
            document = Document(library_id=library_id, category_id=category_id, filename=filename,
                                file_hash=file_hash, file_path='', file_size=size, status='UPLOADED', index_ready=False)
            db.add(document)
            db.flush()
            directory = storage_root / 'users' / str(user.id) / 'libraries' / str(library_id) / 'documents' / str(document.id)
            target = directory / 'source.pdf'
            document.file_path = str(target)
            db.commit()
            directory.mkdir(parents=True, exist_ok=True)
            os.replace(temporary, target)
            accepted.append(document)
            new_ids.append(document.id)
        except Exception:
            db.rollback()
            if 'document' in locals() and document.id:
                db.query(Document).filter(Document.id == document.id, Document.library_id == library_id).delete()
                db.commit()
            rejected.append({'filename': filename, 'code': 50001, 'message': 'PDF could not be stored'})
        finally:
            temporary.unlink(missing_ok=True)
            if 'document' in locals():
                del document
    options = {'userId': user.id, **({'parseMode': parseMode} if parseMode else {})}
    task = create_task(db, library_id, 'ANALYZE', new_ids, options) if new_ids else None
    return {'code': 0, 'message': 'accepted', 'data': {'items': [_document_dict(item) if isinstance(item, Document) else item for item in accepted], 'rejected': rejected, 'taskId': task.id if task else None}}


@router.get('/libraries/{library_id}/documents')
def list_documents(library_id: int, page: int = 1, size: int = 20, category_id: int | None = None,
                   doc_type: str | None = None, status: str | None = None, year: int | None = None,
                   keyword: str | None = None, sort_by: str = 'createdAt', sort_order: str = 'desc',
                   db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    sortable = {'createdAt': Document.created_at, 'updatedAt': Document.updated_at, 'title': Document.title, 'year': Document.year}
    if page < 1 or not 1 <= size <= 100 or sort_by not in sortable or sort_order not in {'asc', 'desc'} or (keyword and len(keyword) > 200):
        raise AppError(400, 40001, 'Invalid document query')
    query = select(Document).where(Document.library_id == library_id)
    for column, value in ((Document.category_id, category_id), (Document.doc_type, doc_type), (Document.status, status), (Document.year, year)):
        if value is not None:
            query = query.where(column == value)
    if keyword:
        pattern = '%' + keyword.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        query = query.where(or_(Document.title.like(pattern, escape='\\'), Document.authors.like(pattern, escape='\\')))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    order = sortable[sort_by].asc() if sort_order == 'asc' else sortable[sort_by].desc()
    items = db.scalars(query.order_by(order, Document.id.asc()).offset((page - 1) * size).limit(size)).all()
    return {'code': 0, 'message': 'ok', 'data': {'items': [_document_dict(item) for item in items], 'total': total, 'page': page, 'size': size}}


@router.post('/libraries/{library_id}/search')
def search_library(library_id: int, payload: SearchRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    payload = payload.model_dump(exclude_none=True)
    query = str(payload.get('query') or '').strip()
    if not query or len(query) > 4000:
        raise AppError(400, 40001, 'Search query is required and limited to 4000 characters')
    requested = payload.get('docIds')
    if requested is not None and (not isinstance(requested, list) or not requested or len(requested) > 20 or
                                  any(type(value) is not int or value <= 0 for value in requested)):
        raise AppError(400, 40001, 'Select between 1 and 20 document IDs')
    top_k = payload.get('topK', 8)
    if type(top_k) is not int or not 1 <= top_k <= 20:
        raise AppError(400, 40001, 'topK must be between 1 and 20')
    documents = db.scalars(select(Document).where(Document.library_id == library_id,
                          Document.index_ready == True, Document.status == 'READY',
                          Document.index_version.is_not(None))).all()
    versions = {document.id: document.index_version for document in documents}
    if requested is not None:
        if not set(requested).issubset(versions):
            raise AppError(404, 40401, 'One or more indexed documents were not found')
        versions = {doc_id: versions[doc_id] for doc_id in dict.fromkeys(requested)}
    results = vector_search(user.id, library_id, query, versions, top_k)
    by_id = {document.id: document for document in documents}
    for item in results:
        document = by_id[item['docId']]
        item['title'] = document.title
        item['docType'] = document.doc_type
    return {'code': 0, 'message': 'ok', 'data': {'items': results}}


@router.get('/libraries/{library_id}/dimensions')
def list_dimensions(library_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    items = db.scalars(select(Dimension).where(Dimension.library_id == library_id).order_by(Dimension.sort_no)).all()
    return {'code': 0, 'message': 'ok', 'data': {'items': [{'key': item.dim_key, 'label': item.label, 'description': item.description, 'required': bool(item.required)} for item in items]}}


@router.put('/libraries/{library_id}/dimensions')
def replace_dimensions(library_id: int, payload: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    items = payload.get('items')
    if not isinstance(items, list) or not items or len(items) > 8 or any(not isinstance(item, dict) for item in items):
        raise AppError(400, 40001, 'Dimensions must contain between 1 and 8 items')
    keys = [str(item.get('key') or '').strip() for item in items]
    if any(not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', key) for key in keys) or len(keys) != len(set(keys)):
        raise AppError(400, 40001, 'Dimension keys must be unique lowercase identifiers')
    db.query(Dimension).filter(Dimension.library_id == library_id).delete(synchronize_session=False)
    dimensions = [Dimension(library_id=library_id, dim_key=key, label=str(item.get('label') or key)[:64], description=str(item.get('description') or '')[:255] or None, required=bool(item.get('required', True)), sort_no=index) for index, (key, item) in enumerate(zip(keys, items))]
    db.add_all(dimensions)
    mark_stale(db, library_id)
    db.commit()
    return {'code': 0, 'message': 'ok', 'data': {'count': len(dimensions)}}


@router.get('/documents/{doc_id}')
def get_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return {'code': 0, 'message': 'ok', 'data': {'document': _document_dict(_owned_document(db, doc_id, user.id))}}


@router.get('/documents/{doc_id}/file')
def download_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    path = Path(document.file_path).resolve()
    root = Path(get_settings().storage_root).resolve()
    expected = root / 'users' / str(user.id) / 'libraries' / str(document.library_id) / 'documents' / str(doc_id) / 'source.pdf'
    if path != expected.resolve() or not path.is_file():
        raise AppError(404, 40401, 'Document file not found')
    return FileResponse(path, media_type='application/pdf', filename=document.filename,
                        content_disposition_type='inline')


@router.get('/documents/{doc_id}/preview')
def preview_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    pages = _document_artifacts(db, document)[0] if document.parse_artifact_path else []
    text = '\n'.join(item.get('text') or '' for item in pages)
    return {'code': 0, 'message': 'ok', 'data': {'text': text[:3000], 'pageCount': document.page_count, 'toc': [{'page': item['page'], 'section': item['section']} for item in pages if item.get('section') and (item['page'] == 1 or item['section'] != pages[item['page'] - 2].get('section'))], 'parseVersion': document.parse_version, 'status': document.status}}


@router.get('/documents/{doc_id}/parse-status')
def parse_status(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    page_info = []
    if document.parse_version and document.parse_artifact_path:
        try:
            pages, _ = _document_artifacts(db, document)
            page_info = [{key: page.get(key) for key in ('page', 'method', 'quality', 'qualityNote', 'requestedMode')}
                         for page in pages]
        except AppError:
            pass
    methods = {page['method'] or 'PYMUPDF' for page in page_info}
    return {'code': 0, 'message': 'ok', 'data': {'status': document.status, 'pageCount': document.page_count,
            'textChars': document.text_chars, 'parseVersion': document.parse_version, 'errorCode': document.parse_error_code,
            'qaReady': bool(page_info), 'pages': page_info,
            'requestedMode': page_info[0]['requestedMode'] if page_info else None,
            'actualMode': 'MIXED' if len(methods) > 1 else next(iter(methods), None)}}


@router.post('/documents/{doc_id}/reparse', status_code=status.HTTP_202_ACCEPTED)
def reparse_document(doc_id: int, payload: ReparseRequest | None = None,
                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    for task in db.scalars(select(Task).where(Task.library_id == document.library_id,
                           Task.status.in_(['PENDING', 'RUNNING']))):
        if doc_id in (task.payload or {}).get('docIds', []):
            raise AppError(409, 40901, 'Document already has an active task')
    options = {'userId': user.id, **({'parseMode': payload.parseMode} if payload and payload.parseMode else {})}
    task = create_task(db, document.library_id, 'REPARSE', [doc_id], options)
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id, 'docId': doc_id}}


@router.get('/documents/{doc_id}/extraction')
def get_extraction(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    extraction = db.scalar(select(Extraction).where(Extraction.document_id == doc_id))
    dimensions = db.scalars(select(Dimension).where(Dimension.library_id == document.library_id).order_by(Dimension.sort_no)).all()
    allowed = {item.dim_key for item in dimensions}
    fields = {key: value for key, value in (extraction.data or {}).items() if key in allowed} if extraction else {}
    for key, value in fields.items():
        if value.get('parseVersion') and value['parseVersion'] != document.parse_version:
            fields[key] = {**value, 'verified': False, 'needs_review': True, 'matchStatus': 'SOURCE_CHANGED'}
    return {'code': 0, 'message': 'ok', 'data': {'data': fields, 'editedFields': [key for key in (extraction.edited_fields or []) if key in allowed] if extraction else [], 'dimensions': [{'key': item.dim_key, 'label': item.label} for item in dimensions]}}


@router.patch('/documents/{doc_id}/extraction')
def patch_extraction(doc_id: int, payload: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    fields = payload.get('fields')
    if not isinstance(fields, dict) or not fields:
        raise AppError(400, 40001, 'At least one field value is required')
    allowed = set(db.scalars(select(Dimension.dim_key).where(Dimension.library_id == document.library_id)).all())
    if set(fields) - allowed:
        raise AppError(400, 40001, 'Unknown extraction dimension')
    extraction = db.scalar(select(Extraction).where(Extraction.document_id == doc_id))
    if extraction is None:
        raise AppError(409, 40901, 'Extraction is not available')
    values = dict(extraction.data or {})
    edited = set(extraction.edited_fields or [])
    for key, item in fields.items():
        if not isinstance(item, dict) or set(item) != {'value'}:
            raise AppError(400, 40001, 'Only the value property can be edited')
        value = item['value']
        if not isinstance(value, str) or not value.strip() or len(value) > 4000:
            raise AppError(400, 40001, 'Field value must contain 1 to 4000 characters')
        values[key] = {**(values.get(key) or {}), 'value': value, 'source': 'manual',
                       'verified': False, 'needs_review': True}
        edited.add(key)
    extraction.data = values
    extraction.edited_fields = sorted(edited)
    mark_stale(db, document.library_id)
    db.commit()
    return {'code': 0, 'message': 'ok', 'data': {'editedFields': extraction.edited_fields}}


@router.post('/documents/{doc_id}/extraction/retry', status_code=status.HTTP_202_ACCEPTED)
def retry_extraction(doc_id: int, payload: RetryExtractionRequest | None = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    options = payload.model_dump(exclude_none=True) if payload else {}
    _validate_dim_keys(db, document.library_id, options.get('dimKeys'))
    validate_ref(options.get('modelRef'))
    task = create_task(db, document.library_id, 'EXTRACT', [doc_id], {'userId': user.id, **options})
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id}}


@router.post('/libraries/{library_id}/extract', status_code=status.HTTP_202_ACCEPTED)
def extract_library(library_id: int, payload: ExtractRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    payload = payload.model_dump(exclude_none=True)
    _validate_dim_keys(db, library_id, payload.get('dimKeys'))
    validate_ref(payload.get('modelRef'))
    doc_ids = payload.get('docIds')
    if doc_ids is None:
        doc_ids = db.scalars(select(Document.id).where(Document.library_id == library_id, Document.status.in_(['PARSED', 'EXTRACTED', 'READY']))).all()
    if not isinstance(doc_ids, (list, tuple)) or any(type(value) is not int or value <= 0 for value in doc_ids):
        raise AppError(400, 40001, 'Invalid document IDs')
    doc_ids = list(dict.fromkeys(doc_ids))
    if not doc_ids or len(doc_ids) > 20:
        raise AppError(400, 40001, 'Select between 1 and 20 documents')
    owned = db.scalars(select(Document.id).where(Document.library_id == library_id, Document.id.in_(doc_ids))).all()
    if set(owned) != set(doc_ids):
        raise AppError(404, 40401, 'One or more documents were not found')
    task = create_task(db, library_id, 'EXTRACT', doc_ids, {'userId': user.id,
                           **{key: value for key, value in payload.items() if key != 'docIds'}})
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id, 'total': len(doc_ids)}}


def _validate_dim_keys(db: Session, library_id: int, keys: object) -> None:
    if keys is None:
        return
    if not isinstance(keys, list) or not keys or len(keys) > 8 or any(not isinstance(key, str) for key in keys):
        raise AppError(400, 40001, 'Invalid dimension keys')
    allowed = set(db.scalars(select(Dimension.dim_key).where(Dimension.library_id == library_id)).all())
    if len(keys) != len(set(keys)) or not set(keys).issubset(allowed):
        raise AppError(400, 40001, 'Unknown or duplicate dimension keys')


@router.get('/tasks/{task_id}/events')
async def task_events(task_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    task = db.scalar(select(Task).join(Library).where(Task.id == task_id, Library.user_id == user.id))
    if task is None:
        raise AppError(404, 40401, 'Task not found')

    async def stream():
        previous = None
        for _ in range(900):
            with SessionLocal() as session:
                current = session.get(Task, task_id)
                if current is None:
                    return
                payload = {'taskId': task_id, 'status': current.status, 'current': current.progress,
                           'total': current.total, 'percent': round(100 * current.progress / max(1, current.total)),
                           'stage': (current.result or {}).get('stage')}
                finished = current.status in {'SUCCEEDED', 'FAILED', 'PARTIAL_FAILED', 'PARTIAL', 'CANCELED'}
            serialized = json.dumps(payload)
            if serialized != previous or finished:
                yield ('event: task_finished\n' if finished else 'event: task_progress\n') + 'data: ' + serialized + '\n\n'
                previous = serialized
            if finished:
                return
            await asyncio.sleep(2)

    return StreamingResponse(stream(), media_type='text/event-stream', headers={'Cache-Control': 'no-cache'})


@router.post('/documents/{doc_id}/reindex', status_code=status.HTTP_202_ACCEPTED)
def reindex_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    if not document.parse_artifact_path:
        raise AppError(409, 40901, 'Document has not completed semantic parsing')
    task = create_task(db, document.library_id, 'INDEX', [doc_id], {'userId': user.id})
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id}}


@router.get('/documents/{doc_id}/index-status')
def document_index_status(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    chunks = _document_artifacts(db, document)[1] if document.parse_artifact_path else []
    try:
        count = indexed_chunk_count(doc_id, document.index_version)
    except Exception as exc:
        raise AppError(503, 50301, 'Vector index unavailable') from exc
    return {'code': 0, 'message': 'ok', 'data': {'indexReady': bool(document.index_ready and count == len(chunks) and count > 0), 'indexVersion': document.index_version, 'expectedChunkCount': len(chunks), 'indexedChunkCount': count}}

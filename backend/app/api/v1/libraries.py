import hashlib
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.errors import AppError
from app.db import get_db
from app.dependencies import get_current_user
from app.models.library import Dimension, Document, Extraction, Library, Task
from app.models.user import User
from app.services.indexing import get_collection, search as vector_search
from app.services.jobs import create_task


router = APIRouter(tags=['libraries', 'documents', 'tasks'])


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
    return {'id': document.id, 'libraryId': document.library_id, 'filename': document.filename, 'title': document.title, 'authors': document.authors, 'year': document.year, 'pageCount': document.page_count, 'textChars': document.text_chars, 'status': document.status, 'indexReady': bool(document.index_ready), 'errorMessage': document.error_message, 'createdAt': document.created_at.isoformat() if document.created_at else None}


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


@router.get('/libraries')
def list_libraries(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    libraries = db.scalars(select(Library).where(Library.user_id == user.id).order_by(Library.updated_at.desc())).all()
    return {'code': 0, 'message': 'ok', 'data': {'items': [{'id': item.id, 'name': item.name, 'topic': item.topic, 'description': item.description} for item in libraries]}}


@router.post('/libraries/{library_id}/documents', status_code=status.HTTP_202_ACCEPTED)
async def upload_documents(library_id: int, files: list[UploadFile] = File(...), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    settings = get_settings()
    if not files or len(files) > settings.max_files_per_upload:
        raise AppError(400, 40001, 'Invalid upload batch size')
    accepted = []
    rejected = []
    validated = []
    max_bytes = settings.max_upload_mb * 1024 * 1024
    storage_root = Path(settings.storage_root).resolve()
    for upload in files:
        filename = Path(upload.filename or 'document.pdf').name[:255]
        if Path(filename).suffix.lower() != '.pdf':
            rejected.append({'filename': filename, 'code': 41501, 'message': 'Only PDF files are supported'})
            continue
        content = await upload.read(max_bytes + 1)
        if len(content) > max_bytes:
            rejected.append({'filename': filename, 'code': 41301, 'message': 'PDF exceeds the per-file size limit'})
            continue
        if not content.startswith(b'%PDF-'):
            rejected.append({'filename': filename, 'code': 41501, 'message': 'Uploaded file is not a valid PDF'})
            continue
        validated.append((filename, content))
    pending_files = []
    for filename, content in validated:
        file_hash = hashlib.sha256(content).hexdigest()
        existing = db.scalar(select(Document).where(Document.library_id == library_id, Document.file_hash == file_hash))
        if existing:
            accepted.append(_document_dict(existing))
            continue
        try:
            with db.begin_nested():
                document = Document(library_id=library_id, filename=filename, file_hash=file_hash, file_path='', file_size=len(content), status='UPLOADED', index_ready=False)
                db.add(document)
                db.flush()
                directory = storage_root / 'users' / str(user.id) / 'libraries' / str(library_id) / 'documents' / str(document.id)
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / 'source.pdf'
                temporary = directory / (uuid.uuid4().hex + '.tmp')
                with temporary.open('wb') as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                document.file_path = str(target)
            pending_files.append((temporary, target, document))
        except OSError:
            rejected.append({'filename': filename, 'code': 50001, 'message': 'PDF could not be stored'})
    db.commit()
    new_ids = []
    for temporary, target, document in pending_files:
        try:
            os.replace(temporary, target)
            accepted.append(document)
            new_ids.append(document.id)
        except OSError:
            document.status = 'FAILED'
            document.error_message = 'PDF could not be moved into persistent storage'
            db.commit()
            rejected.append({'filename': document.filename, 'code': 50001, 'message': 'PDF could not be stored'})
    task = create_task(db, library_id, 'ANALYZE', new_ids, {'userId': user.id}) if new_ids else None
    return {'code': 0, 'message': 'accepted', 'data': {'items': [_document_dict(item) if isinstance(item, Document) else item for item in accepted], 'rejected': rejected, 'taskId': task.id if task else None}}


@router.get('/libraries/{library_id}/documents')
def list_documents(library_id: int, page: int = 1, size: int = 20, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    size = max(1, min(size, 100))
    query = select(Document).where(Document.library_id == library_id).order_by(Document.created_at.desc())
    items = db.scalars(query.offset((max(1, page) - 1) * size).limit(size)).all()
    return {'code': 0, 'message': 'ok', 'data': {'items': [_document_dict(item) for item in items], 'page': max(1, page), 'size': size}}


@router.post('/libraries/{library_id}/search')
def search_library(library_id: int, payload: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    query = str(payload.get('query') or '').strip()
    if not query or len(query) > 4000:
        raise AppError(400, 40001, 'Search query is required and limited to 4000 characters')
    results = vector_search(user.id, library_id, query, payload.get('docIds'), max(1, min(int(payload.get('topK', 8)), 50)))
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
    if not isinstance(items, list) or not items or len(items) > 8:
        raise AppError(400, 40001, 'Dimensions must contain between 1 and 8 items')
    keys = [str(item.get('key') or '').strip() for item in items]
    if any(not key or len(key) > 32 for key in keys) or len(keys) != len(set(keys)):
        raise AppError(400, 40001, 'Dimension keys must be unique and at most 32 characters')
    db.query(Dimension).filter(Dimension.library_id == library_id).delete(synchronize_session=False)
    dimensions = [Dimension(library_id=library_id, dim_key=key, label=str(item.get('label') or key)[:64], description=str(item.get('description') or '')[:255] or None, required=bool(item.get('required', True)), sort_no=index) for index, (key, item) in enumerate(zip(keys, items))]
    db.add_all(dimensions)
    db.commit()
    return {'code': 0, 'message': 'ok', 'data': {'count': len(dimensions)}}


@router.get('/documents/{doc_id}')
def get_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return {'code': 0, 'message': 'ok', 'data': {'document': _document_dict(_owned_document(db, doc_id, user.id))}}


@router.get('/documents/{doc_id}/preview')
def preview_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    pages = document.parsed_pages or []
    text = '\n'.join(item.get('text') or '' for item in pages)
    return {'code': 0, 'message': 'ok', 'data': {'text': text[:3000], 'pageCount': document.page_count, 'parseVersion': document.parse_version, 'status': document.status}}


@router.get('/documents/{doc_id}/parse-status')
def parse_status(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    return {'code': 0, 'message': 'ok', 'data': {'status': document.status, 'pageCount': document.page_count, 'textChars': document.text_chars, 'parseVersion': document.parse_version, 'errorCode': document.parse_error_code}}


@router.post('/documents/{doc_id}/reparse', status_code=status.HTTP_202_ACCEPTED)
def reparse_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    task = create_task(db, document.library_id, 'REPARSE', [doc_id], {'userId': user.id})
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id, 'docId': doc_id}}


@router.get('/documents/{doc_id}/extraction')
def get_extraction(doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    extraction = db.scalar(select(Extraction).where(Extraction.document_id == doc_id))
    dimensions = db.scalars(select(Dimension).where(Dimension.library_id == document.library_id).order_by(Dimension.sort_no)).all()
    return {'code': 0, 'message': 'ok', 'data': {'data': extraction.data if extraction else {}, 'editedFields': extraction.edited_fields if extraction else [], 'dimensions': [{'key': item.dim_key, 'label': item.label} for item in dimensions]}}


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
        value = str(item['value']).strip()
        if not value or len(value) > 4000:
            raise AppError(400, 40001, 'Field value must contain 1 to 4000 characters')
        values[key] = {**(values.get(key) or {}), 'value': value, 'source': 'manual'}
        edited.add(key)
    extraction.data = values
    extraction.edited_fields = sorted(edited)
    db.commit()
    return {'code': 0, 'message': 'ok', 'data': {'editedFields': extraction.edited_fields}}


@router.post('/documents/{doc_id}/extraction/retry', status_code=status.HTTP_202_ACCEPTED)
def retry_extraction(doc_id: int, payload: dict | None = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    document = _owned_document(db, doc_id, user.id)
    options = payload or {}
    task = create_task(db, document.library_id, 'EXTRACT', [doc_id], {'userId': user.id, 'dimKeys': options.get('dimKeys')})
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id}}


@router.post('/libraries/{library_id}/extract', status_code=status.HTTP_202_ACCEPTED)
def extract_library(library_id: int, payload: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _owned_library(db, library_id, user.id)
    doc_ids = payload.get('docIds')
    if doc_ids is None:
        doc_ids = db.scalars(select(Document.id).where(Document.library_id == library_id, Document.status.in_(['PARSED', 'EXTRACTED', 'READY']))).all()
    doc_ids = list(dict.fromkeys(int(value) for value in doc_ids))
    if not doc_ids or len(doc_ids) > 20:
        raise AppError(400, 40001, 'Select between 1 and 20 documents')
    owned = db.scalars(select(Document.id).where(Document.library_id == library_id, Document.id.in_(doc_ids))).all()
    if set(owned) != set(doc_ids):
        raise AppError(404, 40401, 'One or more documents were not found')
    task = create_task(db, library_id, 'EXTRACT', doc_ids, {'userId': user.id, 'dimKeys': payload.get('dimKeys')})
    return {'code': 0, 'message': 'accepted', 'data': {'taskId': task.id, 'total': len(doc_ids)}}


@router.get('/tasks/{task_id}')
def get_task(task_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    task = db.scalar(select(Task).join(Library, Library.id == Task.library_id).where(Task.id == task_id, Library.user_id == user.id))
    if task is None:
        raise AppError(404, 40401, 'Task not found')
    return {'code': 0, 'message': 'ok', 'data': {'taskId': task.id, 'type': task.type, 'status': task.status, 'progress': task.progress, 'total': task.total, 'stages': (task.result or {}).get('stages', {}), 'result': task.result or {}}}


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
    count = get_collection().count(where={'doc_id': int(doc_id)})
    return {'code': 0, 'message': 'ok', 'data': {'indexReady': bool(document.index_ready), 'indexVersion': document.index_version, 'indexedChunkCount': count}}
